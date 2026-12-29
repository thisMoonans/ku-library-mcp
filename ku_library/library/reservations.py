"""도서 예약 신청·내역 조회·취소 서비스."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from ..auth import KUCommunicationError, KURateLimitError, KUSession, KUSite, KUSiteAuthError
from .cache import BookCache
from .common import (
    LIBRARY_HOST,
    NUMERIC_ID_RE,
    call_apitools_json,
    extract_apitools_access_key,
    extract_pg_max,
    parse_content_blue_message,
    text,
    validate_my_list_params,
)
from .errors import KULibraryReservationError

__all__ = ["BookReservationService"]


@dataclass(frozen=True)
class _ReservationRecord:
    item: dict
    data_no: str | None
    cid: str | None
    ctype: str | None


class BookReservationService:
    """도서 예약 신청·예약내역 조회·예약 취소."""

    BOOK_RESERVE_PATH = "/book-reserve/"
    RESERVATION_LIST_PATH = "/my-library/loan/reservation-list/"
    _RESERVE_URL_RE = re.compile(r'var\s+url\s*=\s*["\'](/book-reserve/\?[^"\']+)["\']')

    def __init__(self, site: KUSite, cache: BookCache) -> None:
        self._site = site
        self._cache = cache
        self._reservation_cache: dict[int, str] = {}

    def copy_cache_from(self, other: "BookReservationService") -> None:
        self._reservation_cache = dict(other._reservation_cache)

    @classmethod
    def _parse_reserve_modal_apikey(cls, html: str, accessno: str, mainno: str) -> str:
        soup = BeautifulSoup(html, "html.parser")
        keys: set[str] = set()
        for script in soup.select("script:not([src])"):
            source = script.get_text()
            for match in cls._RESERVE_URL_RE.finditer(source):
                parsed = urlsplit(match.group(1))
                query = parse_qs(parsed.query)
                if query.get("cmd") != ["request"]:
                    continue
                if query.get("accessno") != [accessno] or query.get("mainno") != [mainno]:
                    continue
                apikeys = query.get("apikey", [])
                if len(apikeys) == 1 and apikeys[0].strip():
                    keys.add(apikeys[0].strip())
        if len(keys) != 1:
            raise KULibraryReservationError(
                "도서예약 신청 페이지에서 유효한 예약 요청 키를 찾지 못했습니다.",
                code="ACTION_ERROR",
            )
        return keys.pop()

    async def reserve_book(self, cid: str, holding_id: int) -> dict:
        """캐시된 도서(cid)의 소장 행(holding_id)에 대해 예약 모달에서 apikey를 받아 예약을 신청한다."""
        session = self._site.require_session()
        cleaned_cid = cid.strip()
        accessno, mainno = self._cache.get_reservation_keys(cleaned_cid, holding_id)
        accessno = accessno.strip()
        mainno = mainno.strip()
        if not NUMERIC_ID_RE.fullmatch(accessno) or not NUMERIC_ID_RE.fullmatch(mainno):
            raise ValueError("예약 식별자 형식이 올바르지 않습니다.")

        async with self._site.lock:
            try:
                modal_resp = await session._request(
                    "GET",
                    self.BOOK_RESERVE_PATH,
                    params={"accessno": accessno, "mainno": mainno},
                    headers={"referer": f"https://{LIBRARY_HOST}/detail/"},
                )
                if modal_resp.is_redirect:
                    raise KUSiteAuthError("도서예약 페이지가 리다이렉트되었습니다. 로그인 상태를 확인하세요.")
                apikey = self._parse_reserve_modal_apikey(modal_resp.text, accessno, mainno)

                params = {
                    "cmd": "request",
                    "apikey": apikey,
                    "accessno": accessno,
                    "mainno": mainno,
                }
                try:
                    resp = await session._request(
                        "GET",
                        self.BOOK_RESERVE_PATH,
                        params=params,
                        headers={"referer": str(modal_resp.url)},
                    )
                    if resp.is_redirect:
                        raise KULibraryReservationError(
                            "도서예약 신청 응답이 리다이렉트되었습니다.",
                            code="ACTION_UNCONFIRMED",
                            submitted=True,
                        )
                    message = parse_content_blue_message(
                        resp.text,
                        error_cls=KULibraryReservationError,
                        unconfirmed_code="ACTION_UNCONFIRMED",
                        label="도서예약",
                    )
                except KURateLimitError:
                    raise
                except (KULibraryReservationError, KUSiteAuthError, KUCommunicationError):
                    raise KULibraryReservationError(
                        "도서예약 요청이 제출되었을 수 있으나 결과를 확인하지 못했습니다. "
                        "자동 재시도하지 말고 get_book_reservations로 현재 상태를 확인하세요.",
                        code="ACTION_UNCONFIRMED",
                        submitted=True,
                    ) from None

                for secret in (apikey, accessno, mainno):
                    if secret:
                        message = message.replace(secret, "[redacted]")
                return {"message": message}
            finally:
                self._cache.invalidate_detail(cleaned_cid)

    @staticmethod
    def _parse_reservations_html(html: str) -> tuple[BeautifulSoup, int, list[_ReservationRecord]]:
        soup = BeautifulSoup(html, "html.parser")
        container = soup.select_one(".entry-content.reservation-list")
        if container is None:
            raise KULibraryReservationError(
                "예약내역 페이지 구조를 확인하지 못했습니다. 로그인 상태를 확인하세요.",
                code="ACTION_ERROR",
            )
        counts = container.select(".kboard-total-count")
        tables = container.select(".kboard-list table")
        if len(counts) != 1 or len(tables) != 1:
            raise KULibraryReservationError(
                "예약내역 건수 또는 테이블을 찾지 못했습니다.",
                code="ACTION_ERROR",
            )
        match = re.search(r"전체\s*([0-9][0-9,]*)", text(counts[0]))
        if match is None:
            raise KULibraryReservationError(
                "예약내역 전체 건수를 해석하지 못했습니다.",
                code="ACTION_ERROR",
            )
        total = int(match.group(1).replace(",", ""))
        records: list[_ReservationRecord] = []

        for row in tables[0].select("tbody > tr"):
            title_td = row.select_one(":scope > td.kboard-list-title")
            if title_td is None:
                if total == 0:
                    continue
                raise KULibraryReservationError(
                    "예약내역에 해석할 수 없는 행이 있습니다.",
                    code="ACTION_ERROR",
                )
            links = title_td.select(":scope > a[href]")
            locations = row.select(":scope > td.kboard-list-location-9")
            call_nos = row.select(":scope > td.kboard-list-no-9")
            dates = row.select(":scope > td.kboard-list-date")
            priorities = row.select(":scope > td.kboard-list-priority-4")
            statuses = row.select(":scope > td.kboard-list-status-4")
            funcs = row.select(":scope > td.kboard-list-function")
            if (len(links), len(locations), len(call_nos), len(dates), len(priorities), len(statuses), len(funcs)) != (1, 1, 1, 3, 1, 1, 1):
                raise KULibraryReservationError(
                    "예약내역 행의 필수 열을 확인하지 못했습니다.",
                    code="ACTION_ERROR",
                )

            detail_url = urljoin(f"https://{LIBRARY_HOST}/", str(links[0]["href"]))
            parsed = urlsplit(detail_url)
            cid = ctype = None
            if parsed.scheme == "https" and parsed.netloc == LIBRARY_HOST and parsed.path == "/detail/":
                q = parse_qs(parsed.query)
                if len(q.get("cid", [])) == 1:
                    cid = q["cid"][0].strip() or None
                if len(q.get("ctype", [])) == 1:
                    ctype = q["ctype"][0].strip() or None

            label = text(links[0])
            title, sep, author = label.rpartition(" / ")

            def opt_date(node: Tag) -> str | None:
                val = text(node)
                return None if not val or val == "-" else val

            rank_text = text(priorities[0])
            rank = int(rank_text) if rank_text.isascii() and rank_text.isdigit() else None
            status_text = text(statuses[0])

            buttons = funcs[0].select("a.exec-api-procedure[data-no]")
            if len(buttons) > 1:
                raise KULibraryReservationError(
                    "한 예약 행에 취소 버튼이 중복되었습니다.",
                    code="ACTION_ERROR",
                )
            data_no = str(buttons[0].get("data-no", "")).strip() if buttons else None
            if data_no == "":
                data_no = None

            records.append(_ReservationRecord(
                item={
                    "title": title if sep else label,
                    "author": (author or None) if sep else None,
                    "location": text(locations[0]),
                    "call_number": text(call_nos[0]) or None,
                    "reserved_date": opt_date(dates[0]),
                    "notified_date": opt_date(dates[1]),
                    "pickup_deadline": opt_date(dates[2]),
                    "rank": rank,
                    "status": status_text,
                    "can_cancel": data_no is not None,
                },
                data_no=data_no,
                cid=cid,
                ctype=ctype,
            ))
        return soup, total, records

    async def _fetch_reservations(
        self,
        session: KUSession,
        *,
        query: str = "",
        field: str = "",
        from_date: str = "",
        to_date: str = "",
        page: int = 1,
        display: int = 30,
    ) -> tuple[BeautifulSoup, int, list[_ReservationRecord]]:
        params = {
            "fi1": field if query else "",
            "q1": query,
            "from_dt": from_date,
            "to_dt": to_date,
            "sortkey": "",
            "sortorder": "",
            "pg": page,
            "display": display,
        }
        response = await session._request(
            "GET",
            self.RESERVATION_LIST_PATH,
            params=params,
            headers={"referer": f"https://{LIBRARY_HOST}/"},
        )
        if response.is_redirect:
            raise KUSiteAuthError("예약내역이 리다이렉트되었습니다. 로그인 상태를 확인하세요.")
        return self._parse_reservations_html(response.text)

    @staticmethod
    def _is_active_reservation(record: _ReservationRecord) -> bool:
        if record.data_no is not None:
            return True
        status = record.item.get("status") or ""
        return not any(tok in status for tok in ("취소", "완료", "만기"))

    async def get_book_reservations(
        self,
        *,
        query: str | None = None,
        field: str = "TI",
        from_date: str | None = None,
        to_date: str | None = None,
        page: int = 1,
        display: int = 30,
        active_only: bool = True,
    ) -> dict:
        """로그인한 이용자의 도서 예약내역을 조회한다."""
        session = self._site.require_session()
        q_clean = (query or "").strip()
        if field not in ("TI", "AU"):
            raise ValueError("검색 필드는 TI(서명) 또는 AU(저자)만 지원합니다.")
        f_dt, t_dt = validate_my_list_params(page, display, (10, 20, 30, 50), from_date, to_date)

        async with self._site.lock:
            soup, total, records = await self._fetch_reservations(
                session,
                query=q_clean, field=field, from_date=f_dt, to_date=t_dt,
                page=page, display=display,
            )
            for rec in records:
                self._cache.put_ctype(rec.cid, rec.ctype)
            selected = [r for r in records if not active_only or self._is_active_reservation(r)]
            self._reservation_cache = {
                idx: r.data_no for idx, r in enumerate(selected, 1) if r.data_no is not None
            }
            return {
                "total_count": total,
                "pg_max": extract_pg_max(soup, total, display),
                "items": [{"id": idx, **r.item} for idx, r in enumerate(selected, 1)],
            }

    async def cancel_book_reservation(self, reservation_id: int) -> dict:
        """최근 get_book_reservations 결과의 reservation_id에 해당하는 도서 예약을 취소하고 재조회해 검증한다."""
        session = self._site.require_session()
        if not isinstance(reservation_id, int) or isinstance(reservation_id, bool) or reservation_id < 1:
            raise ValueError("reservation_id는 1 이상의 정수여야 합니다.")
        data_no = self._reservation_cache.get(reservation_id)
        if not data_no:
            raise KULibraryReservationError(
                "해당 reservation_id의 취소 정보가 캐시에 없습니다. 먼저 get_book_reservations로 예약내역을 조회하세요.",
                code="NOT_CACHED",
            )

        async with self._site.lock:
            try:
                soup, _, before = await self._fetch_reservations(session, display=50)
                targets = [r for r in before if r.data_no == data_no]
                if len(targets) != 1:
                    raise KULibraryReservationError(
                        "취소 가능한 예약 항목을 최신 예약내역에서 찾지 못했습니다. get_book_reservations로 다시 확인하세요.",
                        code="UNAVAILABLE",
                    )
                access_key = extract_apitools_access_key(
                    soup,
                    section="RESE",
                    directive="RC",
                    error_cls=KULibraryReservationError,
                    error_message="예약내역 페이지에서 취소 요청에 필요한 인증 토큰을 확인하지 못했습니다.",
                    error_code="ACTION_ERROR",
                )
                params = {
                    "cmd": "las",
                    "section": "RESE",
                    "directive": "RC",
                    "param1": data_no,
                    "accessKey": access_key,
                }
                sent = False
                try:
                    result, extra_secrets = await call_apitools_json(
                        session,
                        params,
                        referer=f"https://{LIBRARY_HOST}{self.RESERVATION_LIST_PATH}",
                        error_cls=KULibraryReservationError,
                        unconfirmed_code="ACTION_UNCONFIRMED",
                        label="예약 취소",
                    )
                    sent = True
                    _, _, after = await self._fetch_reservations(session, display=50)
                except KURateLimitError:
                    if not sent:
                        raise
                    raise KULibraryReservationError(
                        "예약 취소 요청이 제출되었을 수 있으나 결과를 확인하지 못했습니다. "
                        "자동 재시도하지 말고 get_book_reservations로 현재 상태를 확인하세요.",
                        code="ACTION_UNCONFIRMED",
                        submitted=True,
                    ) from None
                except (KULibraryReservationError, KUSiteAuthError, KUCommunicationError):
                    raise KULibraryReservationError(
                        "예약 취소 요청이 제출되었을 수 있으나 결과를 확인하지 못했습니다. "
                        "자동 재시도하지 말고 get_book_reservations로 현재 상태를 확인하세요.",
                        code="ACTION_UNCONFIRMED",
                        submitted=True,
                    ) from None

                cancelled = all(r.data_no != data_no for r in after)
                if cancelled:
                    self._reservation_cache.pop(reservation_id, None)
                message = result["message"]
                for secret in (access_key, data_no, *extra_secrets):
                    if secret:
                        message = message.replace(secret, "[redacted]")
                return {
                    "success": bool(result["success"]),
                    "message": message or ("예약 취소 되었습니다." if result["success"] else "예약 취소 요청이 실패했습니다."),
                    "cancelled": cancelled,
                }
            finally:
                self._cache.invalidate_detail()
