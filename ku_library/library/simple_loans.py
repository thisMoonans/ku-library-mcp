"""간편대출 신청·신청내역 조회·취소 서비스."""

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
from .errors import KULibrarySimpleLoanError

__all__ = ["SimpleLoanService"]


@dataclass(frozen=True)
class _SimpleLoanRecord:
    item: dict
    req_no: str | None
    cid: str | None
    ctype: str | None


class SimpleLoanService:
    """간편대출 신청·내역 조회·취소."""

    SIMPLE_LOAN_PATH = "/loan-request-brief/"
    SIMPLE_LOAN_LIST_PATH = "/my-library/loan/simple-loan-list/"
    _PICKUP_LOCATION_CODES = frozenset({"0002", "0003", "0005", "0006", "0012"})
    _SIMPLE_LOAN_URL_RE = re.compile(r'var\s+url\s*=\s*["\'](/loan-request-brief/\?[^"\']+)["\']')

    def __init__(self, site: KUSite, cache: BookCache) -> None:
        self._site = site
        self._cache = cache
        self._simple_loan_cache: dict[int, str] = {}

    def copy_cache_from(self, other: "SimpleLoanService") -> None:
        self._simple_loan_cache = dict(other._simple_loan_cache)

    @classmethod
    def _parse_simple_loan_modal(cls, html: str, accessno: str, mainno: str) -> tuple[str, dict[str, str]]:
        soup = BeautifulSoup(html, "html.parser")
        keys: set[str] = set()
        for script in soup.select("script:not([src])"):
            source = script.get_text()
            for match in cls._SIMPLE_LOAN_URL_RE.finditer(source):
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
            raise KULibrarySimpleLoanError(
                "간편대출 신청 페이지에서 유효한 요청 키를 찾지 못했습니다.",
                code="ACTION_ERROR",
            )
        options: dict[str, str] = {}
        for radio in soup.select('input[type="radio"][name="receive_location_code"]:not([disabled])'):
            code = str(radio.get("value", "")).strip()
            if not code:
                continue
            label = ""
            radio_id = str(radio.get("id", "")).strip()
            if radio_id:
                label_node = soup.find("label", attrs={"for": radio_id})
                if label_node is not None:
                    label = text(label_node)
            if not label and radio.parent is not None:
                label = text(radio.parent)
            options[code] = label or code
        return keys.pop(), options

    async def request_simple_loan(
        self,
        cid: str,
        holding_id: int,
        pickup_location: str,
    ) -> dict:
        """캐시된 도서(cid)의 소장 행(holding_id)에 대해 모달에서 apikey와 활성 수령처를 확인한 뒤 간편대출을 신청한다."""
        session = self._site.require_session()
        cleaned_cid = cid.strip()
        accessno, mainno, location = self._cache.get_simple_loan_keys(cleaned_cid, holding_id)
        accessno = accessno.strip()
        mainno = mainno.strip()
        location = location.strip()
        pickup_location = pickup_location.strip()
        if (
            not NUMERIC_ID_RE.fullmatch(accessno)
            or not NUMERIC_ID_RE.fullmatch(mainno)
            or not NUMERIC_ID_RE.fullmatch(location)
        ):
            raise ValueError("간편대출 식별자 형식이 올바르지 않습니다.")
        if pickup_location not in self._PICKUP_LOCATION_CODES:
            raise ValueError("지원하지 않는 수령처 코드입니다.")

        async with self._site.lock:
            try:
                modal_resp = await session._request(
                    "GET",
                    self.SIMPLE_LOAN_PATH,
                    params={"accessno": accessno, "mainno": mainno, "location": location},
                    headers={"referer": f"https://{LIBRARY_HOST}/detail/"},
                )
                if modal_resp.is_redirect:
                    raise KUSiteAuthError("간편대출 신청 페이지가 리다이렉트되었습니다. 로그인 상태를 확인하세요.")
                apikey, available_options = self._parse_simple_loan_modal(modal_resp.text, accessno, mainno)
                if not available_options:
                    raise KULibrarySimpleLoanError(
                        "현재 이용 가능한 간편대출 수령처가 없습니다.",
                        code="UNAVAILABLE",
                    )
                if pickup_location not in available_options:
                    avail_desc = ", ".join(f"{code}({label})" for code, label in available_options.items())
                    raise KULibrarySimpleLoanError(
                        f"선택한 수령처({pickup_location})는 현재 이용할 수 없습니다. 이용 가능한 수령처: {avail_desc}",
                        code="UNAVAILABLE",
                    )

                params = {
                    "cmd": "request",
                    "apikey": apikey,
                    "accessno": accessno,
                    "mainno": mainno,
                    "receive_location": pickup_location,
                }
                try:
                    resp = await session._request(
                        "GET",
                        self.SIMPLE_LOAN_PATH,
                        params=params,
                        headers={"referer": str(modal_resp.url)},
                    )
                    if resp.is_redirect:
                        raise KULibrarySimpleLoanError(
                            "간편대출 신청 응답이 리다이렉트되었습니다.",
                            code="ACTION_UNCONFIRMED",
                            submitted=True,
                        )
                    message = parse_content_blue_message(
                        resp.text,
                        error_cls=KULibrarySimpleLoanError,
                        unconfirmed_code="ACTION_UNCONFIRMED",
                        label="간편대출",
                    )
                except KURateLimitError:
                    raise
                except (KULibrarySimpleLoanError, KUSiteAuthError, KUCommunicationError):
                    raise KULibrarySimpleLoanError(
                        "간편대출 요청이 제출되었을 수 있으나 결과를 확인하지 못했습니다. "
                        "자동 재시도하지 말고 get_simple_loans로 현재 상태를 확인하세요.",
                        code="ACTION_UNCONFIRMED",
                        submitted=True,
                    ) from None

                for secret in (apikey, accessno, mainno, location):
                    if secret:
                        message = message.replace(secret, "[redacted]")
                return {"message": message}
            finally:
                self._cache.invalidate_detail(cleaned_cid)

    @staticmethod
    def _parse_simple_loans_html(html: str) -> tuple[BeautifulSoup, int, list[_SimpleLoanRecord]]:
        soup = BeautifulSoup(html, "html.parser")
        container = soup.select_one(".entry-content.simepl-loan-list, .entry-content.simple-loan-list")
        if container is None:
            raise KULibrarySimpleLoanError(
                "간편대출 내역 페이지 구조를 확인하지 못했습니다. 로그인 상태를 확인하세요.",
                code="ACTION_ERROR",
            )
        counts = container.select(".kboard-total-count")
        tables = container.select(".kboard-list table")
        if len(counts) != 1 or len(tables) != 1:
            raise KULibrarySimpleLoanError(
                "간편대출 내역 건수 또는 테이블을 찾지 못했습니다.",
                code="ACTION_ERROR",
            )
        match = re.search(r"전체\s*([0-9][0-9,]*)", text(counts[0]))
        if match is None:
            raise KULibrarySimpleLoanError(
                "간편대출 내역 전체 건수를 해석하지 못했습니다.",
                code="ACTION_ERROR",
            )
        total = int(match.group(1).replace(",", ""))
        records: list[_SimpleLoanRecord] = []

        for row in tables[0].select("tbody > tr"):
            title_td = row.select_one(":scope > td.kboard-list-title")
            if title_td is None:
                if total == 0:
                    continue
                raise KULibrarySimpleLoanError(
                    "간편대출 내역에 해석할 수 없는 행이 있습니다.",
                    code="ACTION_ERROR",
                )
            links = title_td.select(":scope > a[href]")
            locations = row.select(":scope > td.kboard-list-location-9")
            call_nos = row.select(":scope > td.kboard-list-no-9")
            dates = row.select(":scope > td.kboard-list-date")
            statuses = row.select(":scope > td.kboard-list-status-5")
            funcs = row.select(":scope > td.kboard-list-function")
            if (len(links), len(locations), len(call_nos), len(dates), len(statuses), len(funcs)) != (1, 1, 1, 4, 1, 1):
                raise KULibrarySimpleLoanError(
                    "간편대출 내역 행의 필수 열을 확인하지 못했습니다.",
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

            status_text = text(statuses[0])

            buttons = funcs[0].select("a.exec-api-procedure[data-reqno]")
            if len(buttons) > 1:
                raise KULibrarySimpleLoanError(
                    "한 간편대출 행에 취소 버튼이 중복되었습니다.",
                    code="ACTION_ERROR",
                )
            req_no = str(buttons[0].get("data-reqno", "")).strip() if buttons else None
            if req_no == "":
                req_no = None

            records.append(_SimpleLoanRecord(
                item={
                    "title": title if sep else label,
                    "author": (author or None) if sep else None,
                    "pickup_location": text(locations[0]),
                    "call_number": text(call_nos[0]) or None,
                    "requested_date": opt_date(dates[0]),
                    "available_date": opt_date(dates[1]),
                    "loan_date": opt_date(dates[2]),
                    "cancelled_date": opt_date(dates[3]),
                    "status": status_text,
                    "can_cancel": req_no is not None,
                },
                req_no=req_no,
                cid=cid,
                ctype=ctype,
            ))
        return soup, total, records

    async def _fetch_simple_loans(
        self,
        session: KUSession,
        *,
        query: str = "",
        field: str = "",
        from_date: str = "",
        to_date: str = "",
        page: int = 1,
        display: int = 30,
    ) -> tuple[BeautifulSoup, int, list[_SimpleLoanRecord]]:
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
            self.SIMPLE_LOAN_LIST_PATH,
            params=params,
            headers={"referer": f"https://{LIBRARY_HOST}/"},
        )
        if response.is_redirect:
            raise KUSiteAuthError("간편대출 내역이 리다이렉트되었습니다. 로그인 상태를 확인하세요.")
        return self._parse_simple_loans_html(response.text)

    @staticmethod
    def _is_active_simple_loan(record: _SimpleLoanRecord) -> bool:
        if record.req_no is not None:
            return True
        status = record.item.get("status") or ""
        return not any(tok in status for tok in ("취소", "완료", "만기", "회수"))

    async def get_simple_loans(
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
        """로그인한 이용자의 간편대출 신청내역을 조회한다."""
        session = self._site.require_session()
        q_clean = (query or "").strip()
        if field not in ("TI", "AU"):
            raise ValueError("검색 필드는 TI(서명) 또는 AU(저자)만 지원합니다.")
        f_dt, t_dt = validate_my_list_params(page, display, (10, 20, 30, 50), from_date, to_date)

        async with self._site.lock:
            soup, total, records = await self._fetch_simple_loans(
                session,
                query=q_clean, field=field, from_date=f_dt, to_date=t_dt,
                page=page, display=display,
            )
            for rec in records:
                self._cache.put_ctype(rec.cid, rec.ctype)
            selected = [r for r in records if not active_only or self._is_active_simple_loan(r)]
            self._simple_loan_cache = {
                idx: r.req_no for idx, r in enumerate(selected, 1) if r.req_no is not None
            }
            return {
                "total_count": total,
                "pg_max": extract_pg_max(soup, total, display),
                "items": [{"id": idx, **r.item} for idx, r in enumerate(selected, 1)],
            }

    async def cancel_simple_loan(self, request_id: int) -> dict:
        """최근 get_simple_loans 결과의 request_id에 해당하는 간편대출 신청을 취소하고 재조회해 검증한다."""
        session = self._site.require_session()
        if not isinstance(request_id, int) or isinstance(request_id, bool) or request_id < 1:
            raise ValueError("request_id는 1 이상의 정수여야 합니다.")
        req_no = self._simple_loan_cache.get(request_id)
        if not req_no:
            raise KULibrarySimpleLoanError(
                "해당 request_id의 취소 정보가 캐시에 없습니다. 먼저 get_simple_loans로 간편대출 내역을 조회하세요.",
                code="NOT_CACHED",
            )

        async with self._site.lock:
            try:
                soup, _, before = await self._fetch_simple_loans(session, display=50)
                targets = [r for r in before if r.req_no == req_no]
                if len(targets) != 1:
                    raise KULibrarySimpleLoanError(
                        "취소 가능한 간편대출 항목을 최신 내역에서 찾지 못했습니다. get_simple_loans로 다시 확인하세요.",
                        code="UNAVAILABLE",
                    )
                access_key = extract_apitools_access_key(
                    soup,
                    section="LORE",
                    directive="LC",
                    error_cls=KULibrarySimpleLoanError,
                    error_message="간편대출 내역 페이지에서 취소 요청에 필요한 인증 토큰을 확인하지 못했습니다.",
                    error_code="ACTION_ERROR",
                )
                params = {
                    "cmd": "las",
                    "section": "LORE",
                    "directive": "LC",
                    "param1": req_no,
                    "accessKey": access_key,
                }
                sent = False
                try:
                    result, extra_secrets = await call_apitools_json(
                        session,
                        params,
                        referer=f"https://{LIBRARY_HOST}{self.SIMPLE_LOAN_LIST_PATH}",
                        error_cls=KULibrarySimpleLoanError,
                        unconfirmed_code="ACTION_UNCONFIRMED",
                        label="간편대출 취소",
                    )
                    sent = True
                    _, _, after = await self._fetch_simple_loans(session, display=50)
                except KURateLimitError:
                    if not sent:
                        raise
                    raise KULibrarySimpleLoanError(
                        "간편대출 취소 요청이 제출되었을 수 있으나 결과를 확인하지 못했습니다. "
                        "자동 재시도하지 말고 get_simple_loans로 현재 상태를 확인하세요.",
                        code="ACTION_UNCONFIRMED",
                        submitted=True,
                    ) from None
                except (KULibrarySimpleLoanError, KUSiteAuthError, KUCommunicationError):
                    raise KULibrarySimpleLoanError(
                        "간편대출 취소 요청이 제출되었을 수 있으나 결과를 확인하지 못했습니다. "
                        "자동 재시도하지 말고 get_simple_loans로 현재 상태를 확인하세요.",
                        code="ACTION_UNCONFIRMED",
                        submitted=True,
                    ) from None

                cancelled = all(r.req_no != req_no for r in after)
                if cancelled:
                    self._simple_loan_cache.pop(request_id, None)
                message = result["message"]
                for secret in (access_key, req_no, *extra_secrets):
                    if secret:
                        message = message.replace(secret, "[redacted]")
                return {
                    "success": bool(result["success"]),
                    "message": message or ("간편대출 신청이 취소되었습니다." if result["success"] else "간편대출 취소 요청이 실패했습니다."),
                    "cancelled": cancelled,
                }
            finally:
                self._cache.invalidate_detail()
