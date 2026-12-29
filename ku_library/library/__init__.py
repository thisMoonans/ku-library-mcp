"""고려대학교 도서관(library.korea.ac.kr) 클라이언트와 도메인 서비스 패키지."""

from __future__ import annotations

from secrets import compare_digest
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from ..auth import KUSSO, KUSession, KUSite, KUSiteAuthError
from .cache import BookCache
from .catalog import CatalogService
from .common import LIBRARY_HOST
from .detail import BookDetailService
from .errors import (
    KULibraryDetailError,
    KULibraryLoanError,
    KULibraryReadingRoomError,
    KULibraryReservationError,
    KULibrarySearchError,
    KULibrarySimpleLoanError,
)
from .loans import LoanService
from .notices import NoticeService
from .reading_rooms import ReadingRoomService
from .reservations import BookReservationService
from .simple_loans import SimpleLoanService

__all__ = [
    "KULibrary",
    "BookCache",
    "CatalogService",
    "BookDetailService",
    "LoanService",
    "BookReservationService",
    "SimpleLoanService",
    "NoticeService",
    "ReadingRoomService",
    "KULibrarySearchError",
    "KULibraryLoanError",
    "KULibraryDetailError",
    "KULibraryReservationError",
    "KULibrarySimpleLoanError",
    "KULibraryReadingRoomError",
]


class KULibrary(KUSite):
    """도서관 OAuth 세션 관리와 도메인별 서브 클라이언트 진입점.

    서브 클라이언트:
      - ``catalog``: 소장자료·강의수업자료·전자자료·학술 DB·컬렉션 검색(비로그인)
      - ``details``: 도서 상세 적재·캐시 조회(비로그인)
      - ``loans``: 현재 대출·연장·전체 대출 이력
      - ``reservations``: 도서 예약·내역 조회·취소
      - ``simple_loans``: 간편대출 신청·내역 조회·취소
      - ``notices``: 개인 공지 조회
      - ``reading_rooms``: 열람실 공개 좌석 현황·배치도 조회(비로그인)
    """

    HOST = LIBRARY_HOST
    _AUTHORIZATION_URL = f"https://{KUSSO.HOST}/oauth/Authorization.eps"
    _AUTHORIZATION_FIELDS = frozenset({"response_type", "client_id", "redirect_uri", "scope", "state"})

    def __init__(
        self,
        sso: KUSSO | None = None,
        *,
        reading_rooms: ReadingRoomService | None = None,
    ):
        super().__init__(sso)
        self._book_cache = BookCache()
        self._owns_reading_rooms = reading_rooms is None
        self.catalog = CatalogService(self, self._book_cache)
        self.details = BookDetailService(self, self._book_cache)
        self.loans = LoanService(self, self._book_cache)
        self.reservations = BookReservationService(self, self._book_cache)
        self.simple_loans = SimpleLoanService(self, self._book_cache)
        self.notices = NoticeService(self)
        self.reading_rooms = reading_rooms if reading_rooms is not None else ReadingRoomService()

    def copy_cache_from(self, other: "KULibrary") -> None:
        self._book_cache.copy_from(other._book_cache)
        self.reservations.copy_cache_from(other.reservations)
        self.simple_loans.copy_cache_from(other.simple_loans)
        if self.reading_rooms is not other.reading_rooms:
            self.reading_rooms.copy_cache_from(other.reading_rooms)

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            if self._owns_reading_rooms:
                await self.reading_rooms.close()

    async def _authenticate(self, session: KUSession) -> None:
        if self._sso is None:
            raise KUSiteAuthError("사이트 인증에는 로그인한 KUSSO 객체가 필요합니다.")
        entry = await session._request("GET", "/oauth-login/")
        target, fields = self._authorization_request(entry)
        redirect_uri = httpx.URL(fields["redirect_uri"])
        response = await self._sso._request(
            "GET", target, params=fields,
            headers={"referer": f"https://{self.HOST}/"},
        )
        method, callback_fields = self._callback_fields(response, redirect_uri, fields["state"])
        headers = {"referer": f"https://{KUSSO.HOST}/"}
        if method == "POST":
            headers["origin"] = f"https://{KUSSO.HOST}"
            await session._request(method, redirect_uri, data=callback_fields, headers=headers)
        else:
            await session._request(
                method, redirect_uri.copy_with(query=None), params=callback_fields, headers=headers
            )
        # create_session()이 이어서 홈페이지의 로그아웃 링크로 로그인 상태를 검증한다.

    @staticmethod
    def _hidden_fields(form: Tag) -> dict[str, str]:
        inputs = form.select('input[name]:not([disabled])')
        if any(str(node.get("type", "text")).lower() != "hidden" for node in inputs):
            raise KUSiteAuthError("인증 응답에 예상하지 않은 입력 필드가 있습니다.")
        fields = {str(node["name"]): str(node.get("value") or "") for node in inputs}
        if len(fields) != len(inputs):
            raise KUSiteAuthError("인증 필드 이름이 중복되었습니다.")
        return fields

    @classmethod
    def _authorization_request(cls, response: httpx.Response) -> tuple[httpx.URL, dict[str, str]]:
        if response.is_redirect:
            raise KUSiteAuthError("도서관 로그인 진입 응답이 예상 형식과 다릅니다.")
        forms = BeautifulSoup(response.text, "html.parser").select("#sso-oauth-login-form")
        if len(forms) != 1:
            raise KUSiteAuthError("도서관의 SSO 로그인 폼을 식별하지 못했습니다.")
        form = forms[0]
        try:
            target = response.url.join(str(form.get("action", "")))
            fields = cls._hidden_fields(form)
            redirect_uri = httpx.URL(fields.get("redirect_uri", ""))
        except httpx.InvalidURL:
            raise KUSiteAuthError("도서관 인증 주소 형식이 올바르지 않습니다.") from None
        if str(form.get("method", "get")).upper() != "GET" or target != httpx.URL(cls._AUTHORIZATION_URL):
            raise KUSiteAuthError("허용되지 않은 도서관 SSO 요청 경로 또는 전송 방식입니다.")
        if set(fields) != cls._AUTHORIZATION_FIELDS or not all(fields.values()) or fields["response_type"] != "code":
            raise KUSiteAuthError("도서관 OAuth 인증 필드가 예상 규격과 다릅니다.")
        if (
            redirect_uri.scheme != "https" or redirect_uri.host != cls.HOST
            or redirect_uri.port not in (None, 443) or redirect_uri.userinfo
            or redirect_uri.fragment
            or not redirect_uri.path.startswith("/oauth-login/")
            or any(part in {".", ".."} for part in redirect_uri.path.split("/"))
            or "\\" in redirect_uri.path
        ):
            raise KUSiteAuthError("허용되지 않은 도서관 인증 콜백 주소입니다.")
        if redirect_uri.query:
            try:
                q_pairs = parse_qsl(redirect_uri.query.decode("ascii"), keep_blank_values=True)
            except UnicodeError:
                raise KUSiteAuthError("허용되지 않은 도서관 인증 콜백 주소입니다.") from None
            q_dict = dict(q_pairs)
            returl = q_dict.get("returl", "")
            if (
                len(q_dict) != len(q_pairs)
                or set(q_dict) != {"returl"}
                or not returl.startswith("/")
                or returl.startswith("//")
                or "\\" in returl
            ):
                raise KUSiteAuthError("허용되지 않은 도서관 인증 콜백 주소입니다.")
        return target, fields

    @classmethod
    def _callback_fields(
        cls, response: httpx.Response, redirect_uri: httpx.URL, expected_state: str
    ) -> tuple[str, dict[str, str]]:
        base_redirect = redirect_uri.copy_with(query=None)
        expected_q = dict(parse_qsl(redirect_uri.query.decode("ascii"), keep_blank_values=True)) if redirect_uri.query else {}
        try:
            if response.is_redirect:
                target = response.url.join(response.headers["location"])
                if target.fragment or target.copy_with(query=None) != base_redirect:
                    raise KUSiteAuthError("도서관 인증 콜백 주소가 최초 요청과 다릅니다.")
                pairs = parse_qsl(target.query.decode("ascii"), keep_blank_values=True)
                fields = dict(pairs)
                if len(fields) != len(pairs):
                    raise KUSiteAuthError("인증 콜백 필드 이름이 중복되었습니다.")
                for k, v in expected_q.items():
                    if fields.get(k) != v:
                        raise KUSiteAuthError("도서관 인증 콜백 주소가 최초 요청과 다릅니다.")
                method = "GET"
            else:
                forms = [
                    form for form in BeautifulSoup(response.text, "html.parser").select("form[action]")
                    if response.url.join(str(form["action"])) in (redirect_uri, base_redirect)
                ]
                if len(forms) != 1 or str(forms[0].get("method", "get")).upper() != "POST":
                    raise KUSiteAuthError("지원하지 않는 도서관 인증 응답입니다.")
                fields = cls._hidden_fields(forms[0])
                method = "POST"
        except (httpx.InvalidURL, UnicodeError, KeyError):
            raise KUSiteAuthError("도서관 인증 콜백 형식을 해석하지 못했습니다.") from None
        expected_keys = {"code", "state"} | (set(expected_q) if method == "GET" else set())
        if set(fields) != expected_keys or not fields.get("code"):
            raise KUSiteAuthError("도서관 인증 응답의 필수 필드를 확인하지 못했습니다.")
        if not compare_digest(fields["state"].encode(), expected_state.encode()):
            raise KUSiteAuthError("도서관 인증 응답이 최초 요청의 state와 일치하지 않습니다.")
        return method, fields

    async def _check_session(self, session: KUSession) -> bool:
        response = await session._request("GET", "/")
        if response.is_redirect:
            return False
        soup = BeautifulSoup(response.text, "html.parser")
        for link in soup.select("a[href]"):
            address = urlsplit(urljoin(str(response.url), str(link["href"])))
            if (
                address.scheme == "https"
                and address.netloc == self.HOST
                and address.path.rstrip("/") == "/logout"
            ):
                return True
        return False
