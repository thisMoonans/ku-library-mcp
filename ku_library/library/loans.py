"""도서관 현재 대출 현황·대출 연장·전체 대출 이력 서비스."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from ..auth import KUCommunicationError, KURateLimitError, KUSession, KUSite, KUSiteAuthError
from .cache import BookCache
from .common import (
    LIBRARY_HOST,
    call_apitools_json,
    extract_apitools_access_key,
    extract_pg_max,
    text,
    validate_my_list_params,
)
from .errors import KULibraryLoanError

__all__ = ["LoanService"]


@dataclass(frozen=True)
class _LoanRecord:
    item: dict
    data_no: str | None


class LoanService:
    """현재 대출 조회·연장 및 전체 대출 이력 조회."""

    LOAN_PATH = "/my-library/loan/loan-list/"
    WHOLE_LOAN_LIST_PATH = "/my-library/loan/whole-loan-list/"
    _LOAN_PARAMS = {
        "fi1": "", "q1": "", "from_dt": "", "to_dt": "",
        "sortkey": "", "sortorder": "", "pg": 1, "display": 30,
    }

    def __init__(self, site: KUSite, cache: BookCache) -> None:
        self._site = site
        self._cache = cache

    @staticmethod
    def _parse_loans_html(html: str) -> tuple[BeautifulSoup, int, list[_LoanRecord]]:
        soup = BeautifulSoup(html, "html.parser")
        tables = soup.select("table:has(th.kboard-list-status-10)")
        counts = soup.select(".kboard-total-count")
        if len(tables) != 1 or len(counts) != 1:
            raise KULibraryLoanError("대출 목록을 확인하지 못했습니다. 로그인 상태와 HTML 구조를 확인하세요.")
        match = re.fullmatch(r"전체\s*([0-9][0-9,]*)", text(counts[0]))
        if match is None:
            raise KULibraryLoanError("대출 목록의 전체 건수를 해석하지 못했습니다.")
        total = int(match.group(1).replace(",", ""))
        records = []
        seen = set()
        for row in tables[0].select("tbody > tr"):
            # 빈 목록 안내 행은 허용하되, 부분적으로 깨진 도서 행은 거부한다.
            if not row.select_one("td.kboard-list-title"):
                if total == 0 and not row.select_one("td.kboard-list-no-9"):
                    continue
                raise KULibraryLoanError("대출 목록에 해석할 수 없는 행이 있습니다.")
            numbers = row.select(":scope > td.kboard-list-no-9")
            dates = row.select(":scope > td.kboard-list-date")
            links = row.select(":scope > td.kboard-list-title > a[href]")
            locations = row.select(":scope > td.kboard-list-location-9")
            renewals = row.select(":scope > td.kboard-list-count-3")
            statuses = row.select(":scope > td.kboard-list-status-10")
            if (len(numbers), len(dates), len(links), len(locations), len(renewals), len(statuses)) != (2, 2, 1, 1, 1, 1):
                raise KULibraryLoanError("대출 행의 필수 열을 확인하지 못했습니다.")
            registration = text(numbers[1])
            if not registration or registration in seen:
                raise KULibraryLoanError("대출 목록의 등록번호가 비어 있거나 중복되었습니다.")
            seen.add(registration)
            detail_url = urljoin(f"https://{LIBRARY_HOST}/", str(links[0]["href"]))
            parsed = urlsplit(detail_url)
            if (parsed.scheme != "https" or parsed.netloc != LIBRARY_HOST
                    or parsed.path != "/detail/" or parsed.fragment):
                raise KULibraryLoanError("대출 도서의 상세 링크 형식이 올바르지 않습니다.")
            label = text(links[0])
            title, separator, author = label.rpartition(" / ")
            count = text(renewals[0])
            loan_date, due_date = (text(node) for node in dates)
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", loan_date) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", due_date):
                    raise ValueError
                date.fromisoformat(loan_date)
                date.fromisoformat(due_date)
                if not count.isascii() or not count.isdigit() or not label:
                    raise ValueError
            except ValueError:
                raise KULibraryLoanError("대출일·반납예정일·연장횟수 또는 서명을 해석하지 못했습니다.") from None
            # 모바일 사본의 버튼은 사용하지 않는다. 등록번호와 같은 tr의 상태 열만 본다.
            buttons = statuses[0].select(".exec-api-procedure")
            if len(buttons) > 1:
                raise KULibraryLoanError("한 대출 행에 연장 버튼이 중복되었습니다.")
            records.append(_LoanRecord({
                "registration_number": registration,
                "title": title if separator else label,
                "author": (author or None) if separator else None,
                "location": text(locations[0]),
                "call_number": text(numbers[0]),
                "loan_date": loan_date, "due_date": due_date,
                "renewal_count": int(count), "can_renew": bool(buttons),
            }, str(buttons[0].get("data-no", "")).strip() if buttons else None))
        if len(records) != min(total, 30):
            raise KULibraryLoanError("대출 목록의 전체 건수와 표시된 행 수가 일치하지 않습니다.")
        return soup, total, records

    async def _fetch_loans(self, session: KUSession) -> tuple[BeautifulSoup, int, list[_LoanRecord]]:
        response = await session._request("GET", self.LOAN_PATH, params=dict(self._LOAN_PARAMS))
        if response.is_redirect:
            raise KUSiteAuthError("대출 목록이 리다이렉트되었습니다. 로그인 상태를 확인하세요.")
        return self._parse_loans_html(response.text)

    async def get_loans(self) -> dict:
        """현재 대출 목록의 첫 30권과 전체 건수. can_renew는 HTML 버튼 존재 여부다."""
        session = self._site.require_session()
        async with self._site.lock:
            _, total, records = await self._fetch_loans(session)
            return {"total_count": total, "items": [record.item for record in records]}

    @staticmethod
    def _loan_changes(before: list[_LoanRecord], after: list[_LoanRecord]) -> list[dict]:
        current = {record.item["registration_number"]: record.item for record in after}
        results = []
        for record in before:
            old = record.item
            new = current.get(old["registration_number"])
            # 목록에서 사라진 도서는 연장 성공으로 간주하지 않는다.
            renewed = None if new is None else (
                new["due_date"] > old["due_date"]
                or new["renewal_count"] > old["renewal_count"]
            )
            results.append({
                "registration_number": old["registration_number"],
                "due_date": new["due_date"] if new else None,
                "renewal_count": new["renewal_count"] if new else None,
                "previous_due_date": old["due_date"],
                "previous_renewal_count": old["renewal_count"],
                "status": "not_found" if new is None else ("renewed" if renewed else "unchanged"),
            })
        return results

    async def renew_loans(self, *, registration_number: str | None = None, renew_all: bool = False) -> dict:
        """등록번호 한 권 또는 renew_all=True로 일괄 연장하고 재조회한 상태를 반환한다."""
        session = self._site.require_session()
        if not isinstance(renew_all, bool):
            raise ValueError("renew_all은 bool이어야 합니다.")
        if renew_all:
            if registration_number is not None:
                raise ValueError("일괄 연장에는 등록번호를 지정할 수 없습니다.")
        elif not isinstance(registration_number, str) or not registration_number.strip():
            raise ValueError("등록번호를 지정하거나 renew_all=True를 사용하세요.")
        if registration_number is not None:
            registration_number = registration_number.strip()

        # create_session()과 다른 연장 호출이 조회/요청/재조회 사이에 끼어들지 않도록 한다.
        async with self._site.lock:
            soup, total, before = await self._fetch_loans(session)
            if total > len(before):
                raise KULibraryLoanError("대출이 30권을 초과하여 전체 상태를 비교할 수 없습니다.")
            targets = before if renew_all else [r for r in before if r.item["registration_number"] == registration_number]
            if not renew_all and len(targets) != 1:
                raise KULibraryLoanError("등록번호에 해당하는 대출 도서를 유일하게 찾지 못했습니다.")
            if not targets or (not renew_all and not targets[0].item["can_renew"]):
                return {
                    "success": False, "message": "현재 연장할 수 있는 대출 도서가 없습니다.",
                    "items": self._loan_changes(targets, before),
                }
            data_no = "renewall" if renew_all else targets[0].data_no
            if not renew_all and (not data_no or data_no == "renewall"
                                  or sum(r.data_no == data_no for r in before) != 1):
                raise KULibraryLoanError("대상 도서의 연장 식별자가 없거나 중복되었습니다.")
            access_key = extract_apitools_access_key(
                soup,
                section="LOAN",
                directive="LR",
                error_cls=KULibraryLoanError,
                error_message="현재 대출 페이지에서 연장 요청에 필요한 인증 토큰을 확인하지 못했습니다.",
            )
            params = {
                "cmd": "las", "section": "LOAN", "directive": "LR",
                "param1": data_no, "accessKey": access_key,
            }
            sent = False
            try:
                result, extra_secrets = await call_apitools_json(
                    session,
                    params,
                    referer=f"https://{LIBRARY_HOST}{self.LOAN_PATH}",
                    error_cls=KULibraryLoanError,
                    label="연장",
                )
                sent = True
                _, after_total, after = await self._fetch_loans(session)
                if after_total > len(after):
                    raise KULibraryLoanError("연장 후 전체 대출 상태를 확인할 수 없습니다.")
            except KURateLimitError:
                if not sent:
                    raise
                raise KULibraryLoanError(
                    "연장 요청이 제출되었을 수 있으나 결과를 확인하지 못했습니다. "
                    "재시도 전에 get_loans()로 현재 상태를 확인하세요.",
                    submitted=True,
                ) from None
            except (KULibraryLoanError, KUSiteAuthError, KUCommunicationError):
                raise KULibraryLoanError(
                    "연장 요청이 제출되었을 수 있으나 결과를 확인하지 못했습니다. "
                    "재시도 전에 get_loans()로 현재 상태를 확인하세요.",
                    submitted=True,
                ) from None
            # 서버가 식별자를 메시지에 포함하더라도 공개 반환값에는 노출하지 않는다.
            message = result["message"]
            for secret in (params["accessKey"], data_no, *extra_secrets):
                if secret:
                    message = message.replace(secret, "[redacted]")
            return {
                "success": bool(result["success"]),
                "message": message or ("대출 기간이 연장되었습니다." if result["success"] else "연장 요청이 실패했습니다."),
                "items": self._loan_changes(targets, after),
            }

    @staticmethod
    def _parse_loan_history_html(
        html: str,
    ) -> tuple[BeautifulSoup, int, list[tuple[dict, str | None, str | None]]]:
        soup = BeautifulSoup(html, "html.parser")
        container = soup.select_one(".entry-content.whole-loan-list")
        if container is None:
            raise KULibraryLoanError("전체대출내역 정보를 찾지 못했습니다.")
        counts = container.select(".kboard-total-count")
        tables = container.select(".kboard-list table")
        if len(counts) != 1 or len(tables) != 1:
            raise KULibraryLoanError("전체대출내역 건수 또는 테이블을 찾지 못했습니다.")
        match = re.search(r"전체\s*([0-9][0-9,]*)", text(counts[0]))
        if match is None:
            raise KULibraryLoanError("전체대출내역 전체 건수를 해석하지 못했습니다.")
        total = int(match.group(1).replace(",", ""))
        rows_out: list[tuple[dict, str | None, str | None]] = []

        for row in tables[0].select("tbody > tr"):
            title_td = row.select_one(":scope > td.kboard-list-title")
            if title_td is None:
                if total == 0:
                    continue
                raise KULibraryLoanError("전체대출내역에 해석할 수 없는 행이 있습니다.")
            links = title_td.select(":scope > a[href]")
            locations = row.select(":scope > td.kboard-list-location-9")
            nos = row.select(":scope > td.kboard-list-no-9")
            dates = row.select(":scope > td.kboard-list-date")
            return_types = row.select(":scope > td.kboard-list-type-4")
            return_locs = row.select(":scope > td.kboard-list-status-10")
            if (len(links), len(locations), len(nos), len(dates), len(return_types), len(return_locs)) != (1, 1, 2, 2, 1, 1):
                raise KULibraryLoanError("전체대출내역 행의 필수 열을 확인하지 못했습니다.")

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

            def opt_text(node: Tag) -> str | None:
                val = text(node)
                return None if not val or val == "-" else val

            rows_out.append((
                {
                    "cid": cid,
                    "title": title if sep else label,
                    "author": author or None if sep else None,
                    "location": text(locations[0]),
                    "call_number": opt_text(nos[0]),
                    "registration_number": opt_text(nos[1]),
                    "loan_date": opt_text(dates[0]),
                    "return_date": opt_text(dates[1]),
                },
                cid,
                ctype,
            ))
        return soup, total, rows_out

    async def get_loan_history(
        self,
        *,
        query: str | None = None,
        field: str = "TI",
        from_date: str | None = None,
        to_date: str | None = None,
        sort_by: str = "",
        sort_order: str = "",
        page: int = 1,
        display: int = 30,
    ) -> dict:
        """로그인한 이용자의 전체대출내역(과거 대출·반납 이력)을 조회한다."""
        session = self._site.require_session()
        q_clean = (query or "").strip()
        if field not in ("TI", "AU"):
            raise ValueError("검색 필드는 TI(서명) 또는 AU(저자)만 지원합니다.")
        if sort_by not in ("", "title", "author", "ldate", "rdate"):
            raise ValueError("정렬 항목이 올바르지 않습니다.")
        if sort_order not in ("", "desc", "asc"):
            raise ValueError("정렬 순서는 desc 또는 asc여야 합니다.")
        f_dt, t_dt = validate_my_list_params(page, display, (10, 20, 30, 50), from_date, to_date)

        params = {
            "fi1": field if q_clean else "",
            "q1": q_clean,
            "from_dt": f_dt,
            "to_dt": t_dt,
            "sortkey": sort_by,
            "sortorder": sort_order,
            "pg": str(page),
            "display": str(display),
        }
        async with self._site.lock:
            response = await session._request(
                "GET",
                self.WHOLE_LOAN_LIST_PATH,
                params=params,
                headers={"referer": f"https://{LIBRARY_HOST}/"},
            )
            if response.is_redirect:
                raise KULibraryLoanError("전체대출내역 조회가 리다이렉트되었습니다. 로그인 세션을 확인하세요.")
            soup, total, rows = self._parse_loan_history_html(response.text)
            for _, cid, ctype in rows:
                self._cache.put_ctype(cid, ctype)
            return {
                "total_count": total,
                "pg_max": extract_pg_max(soup, total, display),
                "items": [item for item, _, _ in rows],
            }
