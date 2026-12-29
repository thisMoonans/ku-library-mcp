"""도서관 개인 공지 조회 서비스."""

from __future__ import annotations

import re

from bs4 import BeautifulSoup, Tag

from ..auth import KUSite, KUSiteAuthError
from .common import LIBRARY_HOST, extract_pg_max, text, validate_my_list_params
from .errors import KULibrarySearchError

__all__ = ["NoticeService"]


class NoticeService:
    """로그인한 이용자의 개인 공지 조회."""

    PRIVATE_NOTICE_PATH = "/my-library/private-notice/"

    def __init__(self, site: KUSite) -> None:
        self._site = site

    @staticmethod
    def _parse_private_notices_html(html: str) -> tuple[BeautifulSoup, int, list[dict]]:
        soup = BeautifulSoup(html, "html.parser")
        container = soup.select_one(".entry-content.privat-notice, .entry-content.private-notice")
        if container is None:
            raise KULibrarySearchError("개인 공지 정보를 찾지 못했습니다.")
        count_node = container.select_one(".item-check-functions, .kboard-total-count")
        tables = container.select(".kboard-list table")
        if count_node is None or len(tables) != 1:
            raise KULibrarySearchError("개인 공지 건수 또는 테이블을 찾지 못했습니다.")
        match = re.search(r"전체\s*([0-9][0-9,]*)", text(count_node))
        if match is None:
            raise KULibrarySearchError("개인 공지 전체 건수를 해석하지 못했습니다.")
        total = int(match.group(1).replace(",", ""))
        items: list[dict] = []

        def opt_text(node: Tag) -> str | None:
            val = text(node)
            return None if not val or val == "-" else val

        for row in tables[0].select("tbody > tr"):
            title_td = row.select_one(":scope > td.kboard-list-title")
            if title_td is None:
                if total == 0:
                    continue
                raise KULibrarySearchError("개인 공지 목록에 해석할 수 없는 행이 있습니다.")
            links = title_td.select(":scope > a[href]")
            dates = row.select(":scope > td.kboard-list-date")
            if len(links) != 1 or len(dates) != 2:
                raise KULibrarySearchError("개인 공지 행의 필수 열을 확인하지 못했습니다.")
            created_date = opt_text(dates[0])
            read_date = opt_text(dates[1])
            items.append({
                "title": text(links[0]),
                "created_date": created_date,
                "read_date": read_date,
            })
        return soup, total, items

    async def get_my_notices(
        self,
        *,
        query: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
        sort_by: str = "",
        sort_order: str = "",
        page: int = 1,
        display: int = 10,
        unread_only: bool = False,
    ) -> dict:
        """로그인한 이용자의 개인 공지 목록을 조회한다."""
        session = self._site.require_session()
        q_clean = (query or "").strip()
        if sort_by not in ("", "date", "title"):
            raise ValueError("정렬 항목은 date(작성일) 또는 title(제목)만 지원합니다.")
        if sort_order not in ("", "desc", "asc"):
            raise ValueError("정렬 순서는 desc 또는 asc여야 합니다.")
        f_dt, t_dt = validate_my_list_params(page, display, (10, 30, 50, 100), from_date, to_date)

        params = {
            "fi1": "TI" if q_clean else "",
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
                self.PRIVATE_NOTICE_PATH,
                params=params,
                headers={"referer": f"https://{LIBRARY_HOST}/"},
            )
            if response.is_redirect:
                raise KUSiteAuthError("개인 공지 조회가 리다이렉트되었습니다. 로그인 세션을 확인하세요.")
            soup, total, items = self._parse_private_notices_html(response.text)
            if unread_only:
                items = [item for item in items if item["read_date"] is None]
            return {
                "total_count": total,
                "pg_max": extract_pg_max(soup, total, display),
                "items": items,
            }
