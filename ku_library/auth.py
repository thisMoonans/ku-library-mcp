"""고려대학교 SSO 인증과 사이트별 세션 관리.

SSO 파싱·암호화는 SonAIengine/ku-portal-mcp (MIT)를 참고했다.
https://github.com/SonAIengine/ku-portal-mcp
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import os
import re
import time
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from functools import wraps
from typing import ClassVar, ParamSpec, TypeVar
from weakref import WeakKeyDictionary

import httpx
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

__all__ = [
    "APILock", "KUSSO", "KUSession", "KUSite", "KUSiteAuthError",
    "KUCommunicationError", "KURateLimitError",
]


class KUSiteAuthError(RuntimeError):
    pass


class KUCommunicationError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class KURateLimitError(KUCommunicationError):
    def __init__(self, message: str, *, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


_P = ParamSpec("_P")
_T = TypeVar("_T")
_http_request_active: ContextVar[bool] = ContextVar("ku_http_request_active", default=False)


def _redact_http_log(record: logging.LogRecord) -> bool:
    # HTTPX는 INFO 레벨에서 전체 URL을 기록하므로 KU 요청 컨텍스트만 마스킹한다.
    if _http_request_active.get():
        record.msg = "KU HTTP response"
        record.args = ()
    return True


def _handle_http_errors(func: Callable[_P, Awaitable[_T]]) -> Callable[_P, Awaitable[_T]]:
    @wraps(func)
    async def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        token = _http_request_active.set(True)
        try:
            return await func(*args, **kwargs)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            raise KUCommunicationError(
                f"학교 서버가 HTTP {code} 오류를 반환했습니다.", status_code=code
            ) from None
        except httpx.TimeoutException:
            raise KUCommunicationError("학교 서버 요청 시간이 초과되었습니다.") from None
        except httpx.RequestError:
            raise KUCommunicationError("학교 서버 연결에 실패했습니다.") from None
        finally:
            _http_request_active.reset(token)

    return wrapped


_HTTP_LOGGERS = (
    "httpx",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.connection",
    "httpcore.proxy",
    "httpcore.socks",
)


def _origin_client(host: str) -> httpx.AsyncClient:
    async def guard(request: httpx.Request) -> None:
        if (
            request.url.scheme != "https"
            or request.url.host != host
            or request.url.port not in (None, 443)
            or request.url.userinfo
            or request.headers.get("host") != request.url.netloc.decode("ascii")
        ):
            raise KUSiteAuthError("현재 세션에서 허용되지 않은 요청 주소 또는 Host 헤더입니다.")
        sni = request.extensions.get("sni_hostname", host)
        if sni not in (host, host.encode("ascii")):
            raise KUSiteAuthError("현재 세션의 TLS 호스트를 변경할 수 없습니다.")

    for logger_name in _HTTP_LOGGERS:
        logger = logging.getLogger(logger_name)
        if _redact_http_log not in logger.filters:
            logger.addFilter(_redact_http_log)
    return httpx.AsyncClient(
        base_url=f"https://{host}/",
        timeout=30,
        follow_redirects=False,
        headers={
            "user-agent": "Mozilla/5.0",
            "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
        event_hooks={"request": [guard]},
    )


class APILock:
    """호출 간격(min_interval)과 기간당 상한(max_calls / period)을 공유하는 비동기 락.

    같은 APILock 인스턴스를 여러 함수나 세션이 공유하면 호출 간격과 횟수를 함께 제한한다.
    ``await lock.acquire()`` 또는 ``@lock`` 데코레이터 형태로 모두 사용할 수 있다.
    """

    def __init__(
        self,
        *,
        min_interval: float = 0.0,
        max_calls: int | None = None,
        period: float = 60.0,
    ) -> None:
        if isinstance(min_interval, bool) or min_interval < 0:
            raise ValueError("min_interval은 0 이상이어야 합니다.")
        if max_calls is not None and (isinstance(max_calls, bool) or not isinstance(max_calls, int) or max_calls < 1):
            raise ValueError("max_calls는 1 이상의 정수여야 합니다.")
        if isinstance(period, bool) or period <= 0:
            raise ValueError("period는 0보다 커야 합니다.")
        self.min_interval = float(min_interval)
        self.max_calls = max_calls
        self.period = float(period)
        self._locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()
        self._timestamps: deque[float] = deque()
        self._last_call_at = 0.0

    def _event_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        lock = self._locks.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[loop] = lock
        return lock

    async def acquire(self) -> None:
        """호출 슬롯을 확보한다. 기간당 상한을 초과하면 KURateLimitError를 발생시킨다."""
        async with self._event_lock():
            now = time.monotonic()
            if self.max_calls is not None:
                cutoff = now - self.period
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) >= self.max_calls:
                    retry_after = max(0.1, self.period - (now - self._timestamps[0]))
                    wait_sec = math.ceil(retry_after)
                    raise KURateLimitError(
                        f"요청 빈도 제한에 도달했습니다. 약 {wait_sec}초 후 다시 시도하세요.",
                        retry_after=retry_after,
                    )

            if self.min_interval > 0 and self._last_call_at > 0:
                elapsed = now - self._last_call_at
                if elapsed < self.min_interval:
                    await asyncio.sleep(self.min_interval - elapsed)
                    now = time.monotonic()
                    if self.max_calls is not None:
                        cutoff = now - self.period
                        while self._timestamps and self._timestamps[0] <= cutoff:
                            self._timestamps.popleft()

            self._last_call_at = now
            if self.max_calls is not None:
                self._timestamps.append(now)

    def reset(self) -> None:
        """기록된 호출 이력을 초기화한다."""
        self._timestamps.clear()
        self._last_call_at = 0.0

    def __call__(
        self,
        func: Callable[_P, Awaitable[_T]],
    ) -> Callable[_P, Awaitable[_T]]:
        """비동기 함수·메서드에 이 APILock을 적용하는 데코레이터."""
        @wraps(func)
        async def wrapped(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            await self.acquire()
            return await func(*args, **kwargs)

        return wrapped


class KUSession:
    """한 호스트에 제한된 세션. 같은 호스트의 세션은 기본 APILock을 공유한다."""

    DEFAULT_MIN_INTERVAL = 0.5
    DEFAULT_MAX_CALLS = 30
    DEFAULT_PERIOD = 60.0
    _host_locks: ClassVar[dict[str, APILock]] = {}

    @classmethod
    def host_lock(cls, host: str) -> APILock:
        """호스트별 공유 APILock을 반환한다."""
        lock = cls._host_locks.get(host)
        if lock is None:
            lock = APILock(
                min_interval=cls.DEFAULT_MIN_INTERVAL,
                max_calls=cls.DEFAULT_MAX_CALLS,
                period=cls.DEFAULT_PERIOD,
            )
            cls._host_locks[host] = lock
        return lock

    def __init__(self, host: str, *, api_lock: APILock | None = None):
        self._client = _origin_client(host)
        self._lock = asyncio.Lock()
        self._api_lock = api_lock if api_lock is not None else self.host_lock(host)

    @property
    def closed(self) -> bool:
        return self._client.is_closed

    @_handle_http_errors
    async def _request(self, method: str, url: str | httpx.URL, **kwargs) -> httpx.Response:
        if kwargs.pop("follow_redirects", False):
            raise KUSiteAuthError("리다이렉트는 사이트별 인증 절차에서 직접 처리해야 합니다.")
        async with self._lock:
            if self.closed:
                raise KUSiteAuthError("종료된 세션입니다.")
            await self._api_lock.acquire()
            response = await self._client.request(method, url, follow_redirects=False, **kwargs)
            if response.is_error:
                response.raise_for_status()
            return response

    async def close(self) -> None:
        async with self._lock:
            try:
                await self._client.aclose()
            finally:
                self._client.cookies.clear()


class KUSite(ABC):
    """사이트별 인증 절차를 실행하고 전용 세션 수명을 관리한다."""

    HOST: ClassVar[str]

    def __init__(self, sso: KUSSO | None = None):
        self._sso = sso
        self._session: KUSession | None = None
        self._public_session: KUSession | None = None
        self._closed = False
        self._lock = asyncio.Lock()

    @property
    def public_session(self) -> KUSession:
        """로그인 세션과 쿠키를 공유하지 않는 공개 자료 조회용 세션."""
        if self._closed:
            raise KUSiteAuthError("종료된 사이트 클라이언트입니다.")
        if self._public_session is None or self._public_session.closed:
            self._public_session = KUSession(self.HOST)
        return self._public_session

    @property
    def lock(self) -> asyncio.Lock:
        """이 사이트의 세션 및 상태 변경 작업을 직렬화하는 락."""
        return self._lock

    @property
    def session(self) -> KUSession:
        if self._session is None:
            raise KUSiteAuthError("먼저 create_session()으로 사이트 세션을 생성하세요.")
        return self._session

    def require_session(self) -> KUSession:
        """열려 있는 인증 세션을 반환하고, 미생성·종료 상태면 KUSiteAuthError를 발생시킨다."""
        session = self.session
        if session.closed:
            raise KUSiteAuthError("종료된 세션입니다. create_session()으로 사이트 세션을 다시 생성하세요.")
        return session

    async def create_session(self) -> None:
        async with self._lock:
            if self._closed:
                raise KUSiteAuthError("종료된 사이트 클라이언트입니다.")
            if self._session is not None and not self._session.closed:
                if await self._check_session(self._session):
                    return
                await self._session.close()
            self._session = None

            session = KUSession(self.HOST)
            ready = False
            try:
                await self._authenticate(session)
                if not await self._check_session(session):
                    raise KUSiteAuthError("사이트 로그인 상태를 확인하지 못했습니다.")
                self._session = session
                ready = True
            finally:
                if not ready:
                    await session.close()

    @abstractmethod
    async def _authenticate(self, session: KUSession) -> None:
        """구체 사이트의 인증 요청 제출과 응답 검증을 구현한다."""

    @abstractmethod
    async def _check_session(self, session: KUSession) -> bool:
        """구체 사이트의 로그인 상태를 판별한다."""

    async def check_session(self) -> bool:
        async with self._lock:
            if self._session is None or self._session.closed:
                return False
            return await self._check_session(self._session)

    async def close(self) -> None:
        """인증·익명 세션을 모두 종료하고 객체에서 해제한다."""
        async with self._lock:
            self._closed = True
            try:
                if self._session is not None:
                    await self._session.close()
            finally:
                self._session = None
                try:
                    if self._public_session is not None:
                        await self._public_session.close()
                finally:
                    self._public_session = None


class KUSSO:
    """공통 SSO 로그인과 SSO 호스트 전용 통신."""

    HOST = "sso.korea.ac.kr"
    LOGIN_URL = f"https://{HOST}/Login.eps"
    AUTH_URL = f"https://{HOST}/svc/tk/Auth.eps"
    _RELAY_URL = "https://portal.korea.ac.kr/index.jsp"

    def __init__(self):
        self._session = KUSession(self.HOST)
        self._lock = asyncio.Lock()

    @property
    def is_authenticated(self) -> bool:
        """SSO 세션이 열려 있고 유효한 ssosession 쿠키를 보유하고 있는지 반환한다."""
        return not self._session.closed and self._has_session(self._session._client.cookies)

    async def login(self) -> None:
        async with self._lock:
            response = await self._session._request(
                "GET", self.AUTH_URL,
                params={"id": "portal", "ac": "Y", "ifa": "N", "RelayState": self._RELAY_URL},
            )
            if self._login_complete(response):
                return
            if response.is_redirect:
                raise KUSiteAuthError("지원하지 않는 SSO 로그인 진입 응답입니다.")
            soup = BeautifulSoup(response.text, "html.parser")
            user, password = os.getenv("KU_PORTAL_ID"), os.getenv("KU_PORTAL_PW")
            if not user or not password:
                raise KUSiteAuthError("KU_PORTAL_ID와 KU_PORTAL_PW를 설정하세요.")
            fields = self._login_fields(response.text, soup, user, password)
            response = await self._session._request(
                "POST", self.LOGIN_URL, data=fields,
                headers={"origin": f"https://{self.HOST}", "referer": self.AUTH_URL},
            )
            if not self._login_complete(response):
                raise KUSiteAuthError("SSO 로그인이 완료되지 않았거나 추가 인증이 필요합니다.")

    def _login_complete(self, response: httpx.Response) -> bool:
        if BeautifulSoup(response.text, "html.parser").select_one('input[name="ipt_password"]'):
            return False
        if self._has_session(response.cookies):
            return True
        return (
            self._has_session(self._session._client.cookies)
            and response.has_redirect_location
            and response.url.join(response.headers["location"]) == httpx.URL(self._RELAY_URL)
        )

    @staticmethod
    def _has_session(cookies: httpx.Cookies) -> bool:
        return any(
            cookie.name == "ssosession" and cookie.value and not cookie.is_expired()
            for cookie in cookies.jar
        )

    async def _request(self, method: str, url: str | httpx.URL, **kwargs) -> httpx.Response:
        """SSO 쿠키로 한 번 요청하고 응답을 구체 사이트에 반환한다."""
        async with self._lock:
            if self._session.closed:
                raise KUSiteAuthError("종료된 SSO입니다.")
            if not self._has_session(self._session._client.cookies):
                raise KUSiteAuthError("먼저 SSO login()을 호출하세요.")
            return await self._session._request(method, url, **kwargs)

    async def close(self) -> None:
        async with self._lock:
            await self._session.close()

    @staticmethod
    def _encrypt(password: str, key: bytes, salt: str) -> str:
        iv = os.urandom(16)
        padder = padding.PKCS7(128).padder()
        raw = (password + "|" + salt).encode("utf-8")
        padded = padder.update(raw) + padder.finalize()

        encryptor = Cipher(
            algorithms.AES(key),
            modes.CBC(iv),
        ).encryptor()
        encrypted = encryptor.update(padded) + encryptor.finalize()

        return (
            base64.b64encode(encrypted).decode()
            + "|"
            + base64.b64encode(iv).decode()
        )

    @classmethod
    def _login_fields(
        cls,
        html: str,
        soup: BeautifulSoup,
        user_id: str,
        password: str,
    ) -> dict[str, str]:
        key = re.search(
            r"""CryptoJS\.enc\.Base64\.parse\(\s*["']([^"']+)["']\s*\)""",
            html,
        )
        salt = re.search(
            r"""ipt_password["']\)\.val\(\)\s*\+\s*["']\|([^"']+)["']""",
            html,
        )
        token = soup.select_one('input[name="l_token"]')

        if not (key and salt and token and token.get("value")):
            raise KUSiteAuthError(
                "SSO 로그인 폼의 암호화 값 또는 토큰을 찾지 못했습니다."
            )

        try:
            aes_key = base64.b64decode(key.group(1), validate=True)
        except ValueError:
            raise KUSiteAuthError("SSO 암호화 키의 Base64 형식이 올바르지 않습니다.") from None
        if len(aes_key) not in (16, 24, 32):
            raise KUSiteAuthError("SSO 암호화 키 길이가 올바르지 않습니다.")

        return {
            "sessionChk": "newSession",
            "l_token": str(token["value"]).strip(),
            "user_timezone_offset": "-540",
            "user_password": cls._encrypt(
                password, aes_key, salt.group(1)
            ),
            "user_id": user_id,
            "nextChangeSuccess": "N",
        }
