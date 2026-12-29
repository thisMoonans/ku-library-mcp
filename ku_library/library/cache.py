"""도서 식별자(cid/ctype), 상세 섹션, 소장 내부 키를 보관하는 통합 캐시."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

from .common import CID_RE, CTYPE_RE
from .errors import KULibraryReservationError, KULibrarySimpleLoanError

__all__ = ["BookCache", "BookCacheEntry", "CachedHoldingKeys"]


@dataclass(frozen=True)
class CachedHoldingKeys:
    reserve_accessno: str | None = None
    reserve_mainno: str | None = None
    simple_loan_accessno: str | None = None
    simple_loan_mainno: str | None = None
    simple_loan_location: str | None = None


@dataclass
class BookCacheEntry:
    ctype: str
    holdings: list[CachedHoldingKeys] | None = None
    title: str | None = None
    detail_sections: dict[str, Any] | None = None


class BookCache:
    """LRU 방식의 도서 메타·상세·소장 키 캐시."""

    _MAX_ENTRIES = 1000

    def __init__(self) -> None:
        self._entries: OrderedDict[str, BookCacheEntry] = OrderedDict()

    @staticmethod
    def clone_section_value(value: Any) -> Any:
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, list):
            return [dict(item) if isinstance(item, dict) else item for item in value]
        return value

    def put_ctype(self, cid: str | None, ctype: str | None) -> None:
        if not isinstance(cid, str) or not isinstance(ctype, str):
            return
        cid = cid.strip()
        ctype = ctype.strip()
        if not CID_RE.fullmatch(cid) or not CTYPE_RE.fullmatch(ctype):
            return
        existing = self._entries.get(cid)
        if existing is not None:
            existing.ctype = ctype
            self._entries.move_to_end(cid)
            return
        self._entries[cid] = BookCacheEntry(ctype=ctype)
        while len(self._entries) > self._MAX_ENTRIES:
            self._entries.popitem(last=False)

    def get(self, cid: str) -> BookCacheEntry | None:
        entry = self._entries.get(cid)
        if entry is not None:
            self._entries.move_to_end(cid)
        return entry

    def copy_from(self, other: "BookCache") -> None:
        for cid, entry in other._entries.items():
            self._entries[cid] = BookCacheEntry(
                ctype=entry.ctype,
                holdings=list(entry.holdings) if entry.holdings is not None else None,
                title=entry.title,
                detail_sections=(
                    {k: self.clone_section_value(v) for k, v in entry.detail_sections.items()}
                    if entry.detail_sections is not None
                    else None
                ),
            )
            self._entries.move_to_end(cid)
        while len(self._entries) > self._MAX_ENTRIES:
            self._entries.popitem(last=False)

    def invalidate_detail(self, cid: str | None = None) -> None:
        """상태 변경 액션 후 정적 정보는 유지하고 '소장정보' 섹션과 내부 소장 키만 부분 무효화한다."""
        targets = (
            [self._entries.get(cid.strip())]
            if cid is not None
            else list(self._entries.values())
        )
        for entry in targets:
            if entry is None:
                continue
            if entry.detail_sections is not None:
                entry.detail_sections.pop("소장정보", None)
            entry.holdings = None

    def _get_holding_entry(
        self, cid: str, holding_id: int, error_cls: type[RuntimeError]
    ) -> CachedHoldingKeys:
        cleaned = cid.strip()
        if not CID_RE.fullmatch(cleaned):
            raise ValueError("자료 식별자(cid) 형식이 올바르지 않습니다.")
        if not isinstance(holding_id, int) or isinstance(holding_id, bool) or holding_id < 1:
            raise ValueError("holding_id는 1 이상의 정수여야 합니다.")
        entry = self._entries.get(cleaned)
        if entry is None or entry.holdings is None:
            raise error_cls(
                "해당 도서의 소장 목록이 캐시에 없습니다. 먼저 fetch_book_detail 후 get_book_detail(fields=['소장정보'])로 소장 정보를 조회하세요.",
                code="NOT_CACHED",
            )
        if holding_id > len(entry.holdings):
            raise ValueError(f"holding_id({holding_id})가 소장 목록 범위(1~{len(entry.holdings)})를 벗어났습니다.")
        return entry.holdings[holding_id - 1]

    def get_reservation_keys(self, cid: str, holding_id: int) -> tuple[str, str]:
        """통합 캐시에서 (cid, holding_id)에 대응하는 내부 예약 (accessno, mainno)를 반환한다."""
        keys = self._get_holding_entry(cid, holding_id, KULibraryReservationError)
        if not keys.reserve_accessno or not keys.reserve_mainno:
            raise KULibraryReservationError(
                "선택한 소장 행은 현재 예약할 수 없는 상태입니다.",
                code="UNAVAILABLE",
            )
        return keys.reserve_accessno, keys.reserve_mainno

    def get_simple_loan_keys(self, cid: str, holding_id: int) -> tuple[str, str, str]:
        """통합 캐시에서 (cid, holding_id)에 대응하는 내부 간편대출 (accessno, mainno, location)을 반환한다."""
        keys = self._get_holding_entry(cid, holding_id, KULibrarySimpleLoanError)
        if not keys.simple_loan_accessno or not keys.simple_loan_mainno or not keys.simple_loan_location:
            raise KULibrarySimpleLoanError(
                "선택한 소장 행은 현재 간편대출을 신청할 수 없는 상태입니다.",
                code="UNAVAILABLE",
            )
        return keys.simple_loan_accessno, keys.simple_loan_mainno, keys.simple_loan_location
