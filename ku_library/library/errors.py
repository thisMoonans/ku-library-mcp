"""고려대학교 도서관 도메인 예외 정의."""

from __future__ import annotations

__all__ = [
    "KULibrarySearchError",
    "KULibraryLoanError",
    "KULibraryDetailError",
    "KULibraryReservationError",
    "KULibrarySimpleLoanError",
    "KULibraryReadingRoomError",
]


class KULibrarySearchError(RuntimeError):
    pass


class KULibraryLoanError(RuntimeError):
    def __init__(self, message: str, *, submitted: bool = False):
        super().__init__(message)
        # True이면 요청이 서버에 도달했을 수 있으므로 재시도 전에 목록을 확인한다.
        self.submitted = submitted


class KULibraryDetailError(RuntimeError):
    def __init__(self, message: str, *, code: str = "PARSE_ERROR"):
        super().__init__(message)
        self.code = code


class KULibraryReservationError(RuntimeError):
    def __init__(self, message: str, *, code: str = "ACTION_ERROR", submitted: bool = False):
        super().__init__(message)
        self.code = code
        self.submitted = submitted


class KULibrarySimpleLoanError(RuntimeError):
    def __init__(self, message: str, *, code: str = "ACTION_ERROR", submitted: bool = False):
        super().__init__(message)
        self.code = code
        self.submitted = submitted


class KULibraryReadingRoomError(RuntimeError):
    def __init__(self, message: str, *, code: str = "ACTION_ERROR"):
        super().__init__(message)
        self.code = code
