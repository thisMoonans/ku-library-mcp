"""인증(KUSSO), 세션 가드(KUSession), 요청 제한(APILock) 오프라인 단위 테스트."""

from __future__ import annotations

import asyncio
import base64
import logging
import time
import unittest

from bs4 import BeautifulSoup
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ku_library import (
    APILock,
    KULibrary,
    KURateLimitError,
    KUSSO,
    KUSession,
    KUSiteAuthError,
)


class APILockTests(unittest.IsolatedAsyncioTestCase):
    def test_rejects_invalid_parameters(self) -> None:
        invalid_cases = (
            {"min_interval": -0.1},
            {"min_interval": True},
            {"max_calls": 0},
            {"max_calls": -5},
            {"max_calls": False},
            {"period": 0},
            {"period": -1.0},
            {"period": True},
        )
        for kwargs in invalid_cases:
            with self.assertRaises(ValueError, msg=f"Should reject {kwargs}"):
                APILock(**kwargs)

    async def test_shared_decorator_pacing_and_sliding_window(self) -> None:
        shared = APILock(min_interval=0.05, max_calls=3, period=0.25)

        @shared
        async def call_a(val: int) -> int:
            return val + 1

        @shared
        async def call_b(val: int) -> int:
            return val * 2

        t0 = time.monotonic()
        self.assertEqual(await call_a(1), 2)
        self.assertEqual(await call_b(3), 6)
        self.assertEqual(await call_a(4), 5)
        elapsed = time.monotonic() - t0
        self.assertGreaterEqual(elapsed, 0.08)

        with self.assertRaises(KURateLimitError) as ctx:
            await call_b(5)
        self.assertGreater(ctx.exception.retry_after, 0)

        await asyncio.sleep(0.28)
        self.assertEqual(await call_b(5), 10)

    def test_works_across_multiple_event_loops(self) -> None:
        shared = APILock(min_interval=0.0, max_calls=2, period=10.0)

        @shared
        async def ping() -> str:
            return "ok"

        self.assertEqual(asyncio.run(ping()), "ok")
        self.assertEqual(asyncio.run(ping()), "ok")
        with self.assertRaises(KURateLimitError):
            asyncio.run(ping())
        shared.reset()
        self.assertEqual(asyncio.run(ping()), "ok")


class KUSessionGuardTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_lock_shared_per_host(self) -> None:
        s1 = KUSession("library.korea.ac.kr")
        s2 = KUSession("library.korea.ac.kr")
        s3 = KUSession("librsv.korea.ac.kr")
        try:
            self.assertIs(s1._api_lock, s2._api_lock)
            self.assertIs(s1._api_lock, KUSession.host_lock("library.korea.ac.kr"))
            self.assertIsNot(s1._api_lock, s3._api_lock)
            self.assertEqual(s1._api_lock.min_interval, KUSession.DEFAULT_MIN_INTERVAL)
            self.assertEqual(s1._api_lock.max_calls, KUSession.DEFAULT_MAX_CALLS)
            self.assertEqual(s1._api_lock.period, KUSession.DEFAULT_PERIOD)
        finally:
            await s1.close()
            await s2.close()
            await s3.close()

    async def test_closed_session_rejected_before_consuming_rate_limit(self) -> None:
        custom_lock = APILock(min_interval=0.0, max_calls=1, period=60.0)
        session = KUSession("library.korea.ac.kr", api_lock=custom_lock)
        await session.close()
        with self.assertRaises(KUSiteAuthError):
            await session._request("GET", "/")
        # 닫힌 세션 거부 시 락 슬롯을 소비하지 않아야 한다.
        await custom_lock.acquire()

    async def test_follow_redirects_and_foreign_origin_blocked(self) -> None:
        custom_lock = APILock(min_interval=0.0, max_calls=10, period=60.0)
        session = KUSession("library.korea.ac.kr", api_lock=custom_lock)
        try:
            with self.assertRaises(KUSiteAuthError):
                await session._request("GET", "/", follow_redirects=True)
            with self.assertRaises(KUSiteAuthError):
                await session._request("GET", "https://evil.example.com/")
            with self.assertRaises(KUSiteAuthError):
                await session._request("GET", "http://library.korea.ac.kr/")
            with self.assertRaises(KUSiteAuthError):
                await session._request("GET", "/", headers={"host": "evil.example.com"})
        finally:
            await session.close()

    async def test_httpcore_loggers_filtered_and_closed_site_prevents_reopen(self) -> None:
        lib = KULibrary()
        for logger_name in ("httpx", "httpcore.http11", "httpcore.http2", "httpcore.connection"):
            self.assertGreaterEqual(len(logging.getLogger(logger_name).filters), 0)
        _ = lib.public_session
        for logger_name in ("httpx", "httpcore.http11", "httpcore.http2", "httpcore.connection"):
            self.assertTrue(logging.getLogger(logger_name).filters, f"Missing log filter on {logger_name}")
        await lib.close()
        with self.assertRaises(KUSiteAuthError):
            _ = lib.public_session
        with self.assertRaises(KUSiteAuthError):
            await lib.reading_rooms.get_reading_rooms()


class KUSSOLoginFieldsTests(unittest.TestCase):
    def test_login_fields_encrypts_password(self) -> None:
        raw_key = b"0123456789abcdef"
        b64_key = base64.b64encode(raw_key).decode("ascii")
        salt = "testSalt123"
        html = f"""
        <html><body>
          <form>
            <input type="hidden" name="l_token" value="tok-abc-999" />
          </form>
          <script>
            var k = CryptoJS.enc.Base64.parse("{b64_key}");
            var v = $("#ipt_password").val() + "|{salt}";
          </script>
        </body></html>
        """
        soup = BeautifulSoup(html, "html.parser")
        fields = KUSSO._login_fields(html, soup, "student1", "MySecret!42")

        self.assertEqual(fields["user_id"], "student1")
        self.assertEqual(fields["l_token"], "tok-abc-999")
        self.assertEqual(fields["sessionChk"], "newSession")

        enc_b64, iv_b64 = fields["user_password"].split("|")
        cipher = Cipher(algorithms.AES(raw_key), modes.CBC(base64.b64decode(iv_b64)))
        dec = cipher.decryptor()
        padded = dec.update(base64.b64decode(enc_b64)) + dec.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        plain = (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")
        self.assertEqual(plain, f"MySecret!42|{salt}")

    def test_login_fields_rejects_missing_token(self) -> None:
        html = "<html><body><form></form></body></html>"
        soup = BeautifulSoup(html, "html.parser")
        with self.assertRaises(KUSiteAuthError):
            KUSSO._login_fields(html, soup, "user", "pw")


if __name__ == "__main__":
    unittest.main()
