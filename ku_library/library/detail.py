"""도서 상세 페이지 적재 및 캐시 조회 서비스 (비로그인)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from bs4 import BeautifulSoup, Tag

from ..auth import KUCommunicationError, KUSite
from .cache import BookCache, CachedHoldingKeys
from .common import CID_RE, LIBRARY_HOST, text
from .errors import KULibraryDetailError

__all__ = ["BookDetailService"]


@dataclass(frozen=True)
class _HoldingRecord:
    item: dict
    keys: CachedHoldingKeys


class BookDetailService:
    """도서 상세 페이지 파싱, 캐시 적재(`fetch_book_detail`) 및 순수 조회(`get_book_detail`)."""

    DETAIL_PATH = "/detail/"
    _RESERVE_CALL_RE = re.compile(
        r"userRequest\(\s*'reserve'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*\)"
    )
    _SIMPLE_LOAN_CALL_RE = re.compile(
        r"userRequest\(\s*'brief'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*,\s*'([^']*)'\s*\)"
    )

    def __init__(self, site: KUSite, cache: BookCache) -> None:
        self._site = site
        self._cache = cache

    @staticmethod
    def _parse_item_meta(detail_root: Tag) -> dict[str, str]:
        meta: dict[str, str] = {}
        meta_root = detail_root.select_one(".item-meta")
        if meta_root is None:
            return meta
        for row in meta_root.select(".d-lg-flex"):
            if row.find_parent(class_="item-marc-detail") is not None:
                continue
            key_node = row.select_one(".item-meta-key")
            val_node = row.select_one(".item-meta-value")
            if key_node is None or val_node is None:
                continue
            key = text(key_node)
            val = text(val_node)
            if not key or not val:
                continue
            if key in meta:
                meta[key] = f"{meta[key]} / {val}"
            else:
                meta[key] = val
        return meta

    @staticmethod
    def _parse_overview_info(soup: BeautifulSoup) -> dict[str, str]:
        details: dict[str, str] = {}
        overview_root = soup.select_one(".item-overview-info")
        if overview_root is None:
            return details
        for block in overview_root.select(".item-overview-info-block"):
            heading = block.select_one("h4")
            body = block.select_one(".item-overview-info-block-body .inner-area")
            if heading is None or body is None:
                continue
            title = text(heading)
            if not title:
                continue
            clone = BeautifulSoup(str(body), "html.parser")
            for tag in clone.select("svg, script, style"):
                tag.decompose()
            for span in list(clone.select("span")):
                if "정보제공" in span.get_text():
                    span.decompose()
            pre = clone.select_one("pre")
            if pre is not None:
                lines = [line.rstrip() for line in pre.get_text().splitlines()]
                body_text = "\n".join(lines).strip()
            else:
                paragraphs = [text(p) for p in clone.select("p")]
                paragraphs = [p for p in paragraphs if p]
                body_text = "\n\n".join(paragraphs) if paragraphs else text(clone)
            if body_text:
                details[title] = body_text
        return details

    @classmethod
    def _parse_holdings_from_soup(cls, soup: BeautifulSoup) -> list[_HoldingRecord]:
        locs = soup.select_one("#locs-1")
        if locs is None:
            return []
        tbody = locs.select_one("tbody")
        if tbody is None:
            return []

        records: list[_HoldingRecord] = []
        for tr in tbody.find_all("tr", recursive=False):
            tds = tr.find_all("td", recursive=False)
            if not tds:
                continue
            if len(tds) == 1 and tds[0].has_attr("colspan"):
                continue
            if len(tds) < 7:
                raise KULibraryDetailError(
                    "소장 목록 테이블의 열 구조가 예상과 다릅니다.",
                    code="PARSE_ERROR",
                )

            def cell_text(td: Tag) -> str:
                clone = BeautifulSoup(str(td), "html.parser")
                for lbl in clone.select(".th-item"):
                    lbl.decompose()
                return text(clone)

            location = cell_text(tds[1])
            call_number = cell_text(tds[2]) or None
            reg_raw = cell_text(tds[3])
            reg_clean = re.sub(r"\s*\(\s*[\d,]+\s*회\s*대출\s*\)\s*$", "", reg_raw).strip()
            registration_number = reg_clean or None
            status = cell_text(tds[4]) or None
            due_date = cell_text(tds[5]) or None

            reserve_td = tds[6]
            reserve_accessno = reserve_mainno = None
            for link in reserve_td.select("a[href]"):
                match = cls._RESERVE_CALL_RE.search(str(link.get("href", "")))
                if match:
                    reserve_accessno, reserve_mainno, _ = match.groups()
                    break

            sl_accessno = sl_mainno = sl_location = None
            if len(tds) >= 8:
                for link in tds[7].select("a[href]"):
                    match = cls._SIMPLE_LOAN_CALL_RE.search(str(link.get("href", "")))
                    if match:
                        a_no, m_no, loc = (v.strip() for v in match.groups())
                        if a_no and m_no and loc:
                            sl_accessno, sl_mainno, sl_location = a_no, m_no, loc
                        break

            reserve_clone = BeautifulSoup(str(reserve_td), "html.parser")
            for node in reserve_clone.select(".th-item, .item-modal"):
                node.decompose()
            reserve_text = text(reserve_clone)

            can_reserve = reserve_accessno is not None or ("예약가능" in reserve_text)
            can_simple_loan = bool(sl_accessno and sl_mainno and sl_location)
            count_match = re.search(r"(\d+)\s*명\s*예약중", reserve_text)
            if count_match:
                reservation_count: int | None = int(count_match.group(1))
            elif can_reserve:
                reservation_count = 0
            else:
                reservation_count = None

            records.append(_HoldingRecord(
                item={
                    "location": location,
                    "call_number": call_number,
                    "registration_number": registration_number,
                    "status": status,
                    "due_date": due_date,
                    "can_reserve": can_reserve,
                    "reservation_count": reservation_count,
                    "can_simple_loan": can_simple_loan,
                },
                keys=CachedHoldingKeys(
                    reserve_accessno=reserve_accessno,
                    reserve_mainno=reserve_mainno,
                    simple_loan_accessno=sl_accessno,
                    simple_loan_mainno=sl_mainno,
                    simple_loan_location=sl_location,
                ),
            ))
        return records

    @classmethod
    def _parse_detail_sections(
        cls,
        html: str,
    ) -> tuple[str, dict[str, str], dict[str, str], list[_HoldingRecord]]:
        soup = BeautifulSoup(html, "html.parser")
        detail_root = soup.select_one(".item-detail")
        if detail_root is None:
            raise KULibraryDetailError(
                "도서 상세 정보를 찾지 못했습니다.",
                code="PARSE_ERROR",
            )
        title_node = detail_root.select_one(".item-title h2")
        if title_node is None:
            raise KULibraryDetailError(
                "도서 상세 페이지 제목을 찾지 못했습니다.",
                code="PARSE_ERROR",
            )
        title_clone = BeautifulSoup(str(title_node), "html.parser")
        for badge in title_clone.select(".item-meta-value"):
            badge.decompose()
        title = text(title_clone)
        if not title:
            raise KULibraryDetailError(
                "도서 상세 페이지 제목이 비어 있습니다.",
                code="PARSE_ERROR",
            )
        metadata = cls._parse_item_meta(detail_root)
        details = cls._parse_overview_info(soup)
        records = cls._parse_holdings_from_soup(soup)
        return title, metadata, details, records

    async def fetch_book_detail(self, cid: str) -> dict:
        """도서 상세 페이지를 조회해 캐시 딕셔너리에 적재(갱신)하고 조회 가능한 키 목록을 반환한다."""
        cleaned = cid.strip()
        if not CID_RE.fullmatch(cleaned):
            raise ValueError("자료 식별자(cid) 형식이 올바르지 않습니다.")
        entry = self._cache.get(cleaned)
        if entry is None:
            raise KULibraryDetailError(
                "해당 자료(cid)의 자료유형 정보가 캐시에 없습니다. 먼저 검색 또는 도서 목록 도구로 도서를 조회하세요.",
                code="NOT_CACHED",
            )

        try:
            response = await self._site.public_session._request(
                "GET",
                self.DETAIL_PATH,
                params={"cid": cleaned, "ctype": entry.ctype},
                headers={"referer": f"https://{LIBRARY_HOST}/"},
            )
        except KUCommunicationError as exc:
            if exc.status_code == 404:
                raise KULibraryDetailError(
                    "해당 도서 상세 페이지를 찾을 수 없습니다.",
                    code="NOT_FOUND",
                ) from None
            raise
        if response.is_redirect:
            raise KULibraryDetailError(
                "도서 상세 페이지가 리다이렉트되어 유효한 자료를 확인할 수 없습니다.",
                code="NOT_FOUND",
            )
        title, metadata, details, records = self._parse_detail_sections(response.text)
        sections: dict[str, Any] = {
            "기본정보": metadata,
            "소장정보": [{"id": idx, **r.item} for idx, r in enumerate(records, 1)],
        }
        for key, value in details.items():
            if key not in sections:
                sections[key] = value
        entry.title = title
        entry.detail_sections = sections
        entry.holdings = [r.keys for r in records]
        return {
            "title": title,
            "available_fields": list(sections.keys()),
        }

    def get_book_detail(self, cid: str, fields: list[str]) -> dict:
        """fetch_book_detail로 적재된 캐시 딕셔너리에서 요청한 항목(fields)만 순수 조회해 반환한다."""
        cleaned = cid.strip()
        if not CID_RE.fullmatch(cleaned):
            raise ValueError("자료 식별자(cid) 형식이 올바르지 않습니다.")
        requested_keys: list[str] = []
        seen: set[str] = set()
        for key in fields:
            k = key.strip()
            if k and k not in seen:
                seen.add(k)
                requested_keys.append(k)
        if not requested_keys:
            raise ValueError("조회할 항목(fields)을 1개 이상 지정해야 합니다.")
        entry = self._cache.get(cleaned)
        if entry is None:
            raise KULibraryDetailError(
                "해당 자료(cid)의 자료유형 정보가 캐시에 없습니다. 먼저 검색 또는 도서 목록 도구로 도서를 조회하세요.",
                code="NOT_CACHED",
            )
        sections = entry.detail_sections or {}
        selected_keys = [k for k in requested_keys if k in sections]
        missing_keys = [k for k in requested_keys if k not in sections]
        if missing_keys:
            missing_str = ", ".join(missing_keys)
            if not sections:
                msg = f"요청한 항목이 캐시에 없습니다({missing_str}). 먼저 fetch_book_detail을 호출해 상세 정보를 적재하세요."
            else:
                available_str = ", ".join(sections.keys())
                msg = (
                    f"요청한 항목이 캐시에 없습니다({missing_str}). "
                    f"현재 캐시된 항목: [{available_str}] (최신화가 필요하면 fetch_book_detail을 호출하세요)."
                )
            raise KULibraryDetailError(msg, code="NOT_CACHED")
        return {
            "title": entry.title or "",
            "data": {k: BookCache.clone_section_value(sections[k]) for k in selected_keys},
        }
