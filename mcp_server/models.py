"""에이전트에 공개할 입력·출력 계약. HTML과 인증 토큰은 포함하지 않는다."""

from typing import Any, Generic, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class PublicOutput(BaseModel):
    # 허용한 필드만 직렬화한다. 내부 반환값에 필드가 추가되어도 자동 공개하지 않는다.
    model_config = ConfigDict(extra="ignore", strict=True)


class NoInput(ToolInput):
    pass


class PaginationInput(ToolInput):
    page: int = Field(default=1, ge=1, description="조회할 페이지. 첫 페이지는 1.")
    page_size: int = Field(default=20, ge=1, le=50, description="페이지당 도서 수. 최대 50.")


class BookSearchInput(PaginationInput):
    query: str | None = Field(default=None, description="전체 필드(TOTAL) 검색어. title·author·publisher·toc와 함께 최소 1개, 최대 3개까지 조합할 수 있다.")
    title: str | None = Field(default=None, description="서명 검색어.")
    author: str | None = Field(default=None, description="저자 검색어.")
    publisher: str | None = Field(default=None, description="출판사 검색어.")
    toc: str | None = Field(default=None, description="목차 검색어.")
    match_type: Literal["keyword", "prefix", "exact"] = Field(default="keyword", description="검색 방식: keyword(키워드), prefix(전방일치), exact(완전일치).")
    material_types: list[Literal["book", "thesis", "serial", "old_book", "non_book"]] | None = Field(
        default=None,
        description="자료유형 복수 필터: book(단행본), thesis(학위논문), serial(연간물), old_book(고서), non_book(비도서). 미지정 시 전체.",
    )
    language: Literal["all", "kor", "chi", "jpn", "eng", "ger", "fre", "spa", "rus", "other"] = Field(default="all", description="언어 필터. 기본값 all(전체).")
    library: Literal["all", "central", "cdl", "science", "medical", "sejong"] = Field(
        default="all",
        description="소장처 필터: all(전체), central(중앙도서관), cdl(학술정보관), science(과학도서관), medical(의학도서관), sejong(세종학술정보원).",
    )
    from_year: int | None = Field(default=None, ge=1000, le=9999, description="출판 시작 연도(4자리 정수, 예: 2020).")
    to_year: int | None = Field(default=None, ge=1000, le=9999, description="출판 종료 연도(4자리 정수, 예: 2026).")
    sort_by: Literal["default", "publisher_year", "title", "author", "publisher"] = Field(
        default="default",
        description="정렬 기준: default(사이트 기본), publisher_year(발행년도), title(서명), author(저자), publisher(출판사).",
    )
    sort_order: Literal["default", "asc", "desc"] = Field(
        default="default",
        description="정렬 순서: default(자동), asc(오름차순), desc(내림차순). sort_by만 지정하면 publisher_year는 desc, 나머지는 asc로 자동 적용한다.",
    )

    @model_validator(mode="after")
    def validate_search_conditions(self):
        conds = [v.strip() for v in (self.query, self.title, self.author, self.publisher, self.toc) if isinstance(v, str) and v.strip()]
        if not conds:
            raise ValueError("query, title, author, publisher, toc 중 최소 1개 이상의 검색어를 입력해야 합니다.")
        if len(conds) > 3:
            raise ValueError("검색 조건(query/title/author/publisher/toc)은 최대 3개까지 조합할 수 있습니다.")
        if self.from_year is not None and self.to_year is not None and self.from_year > self.to_year:
            raise ValueError("from_year는 to_year보다 클 수 없습니다.")
        if self.sort_by == "default" and self.sort_order != "default":
            raise ValueError("sort_order는 sort_by를 지정했을 때만 사용할 수 있습니다.")
        return self


class CourseSearchInput(PaginationInput):
    query: str = Field(pattern=r"\S", description="지정도서 또는 참고도서의 검색어.")
    page_size: int = Field(default=12, ge=1, le=50, description="페이지당 결과 수.")
    field: Literal["all", "title", "course", "professor", "department"] = Field(default="all", description="전체·서명·강의명·교수명·개설학과 중 검색할 항목.")
    sort_by: Literal["default", "title", "course", "professor", "department"] = Field(default="default", description="정렬 기준. default는 사이트 기본 순서.")
    sort_order: Literal["default", "asc", "desc"] = Field(default="default", description="정렬 순서(default=기본, asc=오름차순, desc=내림차순).")


class FacetChoice(ToolInput):
    value: str = Field(min_length=1, description="facet_options 응답에서 받은 value. 임의로 만들지 않는다.")
    id: str = Field(min_length=1, description="같은 facet_options 항목에서 받은 id.")


class ElectronicSearchInput(PaginationInput):
    query: str = Field(default="", description="검색어. 빈 문자열이면 목록을 조회한다.")
    page_size: int = Field(default=10, ge=1, le=50, description="페이지당 결과 수.")
    sort_by: Literal["relevance", "title"] = Field(default="relevance", description="관련도 또는 제목 순서.")
    initial: str = Field(default="", description="초성 탐색: A-Z, 가/나/다/라/마/바/사/아/자/차/카/타/파/하, 0(기타). 검색어와 동시 사용 불가.")
    subject: FacetChoice | None = Field(default=None, description="주제 필터. 먼저 facet_options=subject로 후보를 조회한다.")
    database: FacetChoice | None = Field(default=None, description="제공 DB 필터. 먼저 facet_options=database로 후보를 조회한다.")
    facet_options: Literal["", "subject", "material_type", "database"] = Field(default="", description="지정한 종류의 실제 필터 후보를 응답에 포함한다.")

    @model_validator(mode="after")
    def exclusive_search(self):
        if self.query.strip() and self.initial:
            raise ValueError("검색어와 초성 탐색은 동시에 사용할 수 없습니다.")
        return self


class JournalSearchInput(ElectronicSearchInput):
    field: Literal["keyword", "title", "issn", "subject", "publisher"] = Field(default="keyword", description="검색 항목: 키워드·제목·ISSN·주제·출판사.")
    material_type: Literal["Journal", "Newsletter", "Newspaper", "Proceedings", "Report"] | None = Field(default=None, description="전자저널 자료유형 필터.")


class EbookSearchInput(ElectronicSearchInput):
    field: Literal["keyword", "title", "isbn", "author", "subject", "publisher"] = Field(default="keyword", description="검색 항목: 키워드·제목·ISBN·저자·주제·출판사.")
    material_type: Literal["Audio Book", "Book", "Book Series", "Streaming Audio", "Streaming Video"] | None = Field(default=None, description="전자책·이러닝 자료유형 필터.")


class DatabaseSearchInput(PaginationInput):
    query: str = Field(default="", description="검색어. 빈 문자열이면 전체 목록을 조회한다.")
    field: Literal["all", "name", "subject", "provider", "description"] = Field(default="all", description="전체·DB명·주제·제공사·설명 중 검색할 항목.")
    type_id: str = Field(default="", description="filter_options.db_types에서 받은 value. 빈 문자열은 전체.")
    subject_code: str = Field(default="", description="filter_options.subjects에서 받은 value. 빈 문자열은 전체.")
    initial: str = Field(default="all", description="all(전체), etc(기타), A-Z 또는 한글 초성.")
    include_filter_options: bool = Field(default=False, description="실제 자료유형·주제·초성 필터 후보를 함께 반환한다.")


class CollectionInput(PaginationInput):
    query: str = Field(default="", description="선택 검색어. 빈 문자열이면 목록 조회.")
    page_size: int = Field(default=12, ge=1, le=50, description="페이지당 결과 수.")
    field: Literal["title", "author"] = Field(default="title", description="query 지정 시 검색 대상 필드(서명 또는 저자).")
    category: Literal["total", "general-philosophy-religion", "language-social-science", "basic-science-tech", "art-culture-history"] = Field(default="total", description="전체, 총류·철학·종교, 언어·사회과학, 자연·기술과학, 예술·문화·역사.")


class RenewLoanInput(ToolInput):
    registration_number: str = Field(pattern=r"\S", description="get_loans()에서 반환한 도서 등록번호. 제목이나 청구기호가 아니다.")


class ToolError(PublicOutput):
    code: Literal[
        "UNKNOWN_TOOL", "INVALID_ARGUMENT", "AUTH_FAILED", "COMMUNICATION_ERROR",
        "RATE_LIMITED", "PARSE_ERROR", "NOT_FOUND", "NOT_CACHED", "UNAVAILABLE",
        "ACTION_ERROR", "ACTION_UNCONFIRMED", "INVALID_RESPONSE", "INTERNAL_ERROR",
    ]
    message: str
    retryable: bool = False
    submitted: bool = Field(
        default=False,
        description="비멱등 요청이 서버에 제출되었을 가능성이 있는지 여부. true이면 자동 재시도하지 말고 조회 도구로 상태를 확인한다.",
    )


Data = TypeVar("Data")


class ToolReply(PublicOutput, Generic[Data]):
    ok: bool = Field(description="도구 실행·응답 검증 성공 여부. 연장 승인 여부는 data.success를 확인한다.")
    data: Data | None = None
    error: ToolError | None = None


class CreateSessionInput(ToolInput):
    site: Literal["library"] = Field(
        default="library",
        description="세션을 생성할 대상 사이트. library=도서관(library.korea.ac.kr).",
    )


class SessionStatus(PublicOutput):
    sso_authenticated: bool = Field(description="고려대학교 SSO 로그인 여부.")
    library_authenticated: bool = Field(description="도서관(library.korea.ac.kr) 세션 유효 여부.")


class Book(PublicOutput):
    cid: str
    title: str
    author: str | None
    publisher: str | None
    year: int | None
    material_type: str | None
    loan_count: int | None
    libraries: list[str]


class CourseBook(PublicOutput):
    cid: str
    title: str
    course: str | None
    professor: str | None
    department: str | None


class CollectionBook(PublicOutput):
    cid: str
    title: str
    author: str | None
    publisher: str | None
    year: int | None
    rank: int | None


class Provider(PublicOutput):
    name: str
    coverage: str | None
    url: str


class ElectronicResource(PublicOutput):
    title: str
    material_type: str | None
    publisher: str | None
    subjects: str | None
    providers: list[Provider]


class Journal(ElectronicResource):
    issn: str | None
    peer_reviewed: bool | None
    frequency: str | None


class Ebook(ElectronicResource):
    isbn: list[str]
    authors: str | None


class Database(PublicOutput):
    name: str
    alternate_names: list[str]
    types: list[str]
    subjects: list[str]
    provider: str | None
    description: str | None
    url: str | None


class FilterOption(PublicOutput):
    value: str
    label: str


class DatabaseFilters(PublicOutput):
    db_types: list[FilterOption]
    subjects: list[FilterOption]
    initials: list[FilterOption]


Item = TypeVar("Item")


class SearchPage(PublicOutput, Generic[Item]):
    total_count: int | None = Field(description="전체 건수. 원문에 건수가 없으면 null.")
    items: list[Item]


class PagedList(PublicOutput, Generic[Item]):
    total_count: int
    pg_max: int = Field(ge=1, description="마지막 페이지 번호.")
    items: list[Item]


class MessageResult(PublicOutput):
    message: str


class CancelResult(PublicOutput):
    success: bool
    message: str
    cancelled: bool = Field(description="취소 요청 후 목록을 재조회해 취소 버튼이 사라졌는지 관찰한 결과.")


class BookSearchPage(SearchPage[Book]):
    pg_max: int | None = Field(default=None, description="최대 페이지 번호. 전체 건수를 알 수 없으면 null.")


class ElectronicPage(SearchPage[Item], Generic[Item]):
    facet_options: list[FacetChoice] | None = None


class DatabasePage(SearchPage[Database]):
    filter_options: DatabaseFilters | None = None


class Loan(PublicOutput):
    registration_number: str
    title: str
    author: str | None
    location: str
    call_number: str
    loan_date: str
    due_date: str
    renewal_count: int
    can_renew: bool = Field(description="현재 HTML에 연장 버튼이 있는지 여부. 서버의 최종 승인이 아니다.")


class Loans(PublicOutput):
    total_count: int
    items: list[Loan] = Field(description="첫 페이지 최대 30권. total_count가 30보다 크면 일부 목록이다.")


class RenewalChange(PublicOutput):
    registration_number: str
    due_date: str | None
    renewal_count: int | None
    previous_due_date: str
    previous_renewal_count: int
    status: Literal["renewed", "unchanged", "not_found"] = Field(
        description="실행 전후 HTML 비교 결과(renewed=연장 확인, unchanged=변동 없음, not_found=목록에서 사라짐)."
    )


class RenewalResult(PublicOutput):
    success: bool = Field(description="사이트 연장 API의 success. 각 도서의 실제 변경은 items에서 확인한다.")
    message: str
    items: list[RenewalChange]


class FetchBookDetailInput(ToolInput):
    cid: str = Field(min_length=1, max_length=64, description="검색 또는 도서 목록 도구에서 받은 자료 식별자(cid).")


class FetchBookDetailResult(PublicOutput):
    title: str
    available_fields: list[str] = Field(description="서버 캐시에 적재된 전체 항목 키 목록(예: ['기본정보', '소장정보', '책소개', '저자소개', '목차']).")


class BookDetailInput(ToolInput):
    cid: str = Field(min_length=1, max_length=64, description="검색 또는 도서 목록 도구에서 받은 자료 식별자(cid).")
    fields: list[str] = Field(
        min_length=1,
        max_length=20,
        description="fetch_book_detail이 반환한 available_fields 중 조회할 항목 키 목록(필수, 예: ['소장정보'], ['기본정보'], ['책소개']).",
    )


class BookDetail(PublicOutput):
    title: str
    data: dict[str, Any] = Field(description="캐시 딕셔너리에서 꺼낸 요청 항목(fields) 데이터.")


class ReserveBookInput(ToolInput):
    cid: str = Field(min_length=1, max_length=64, description="get_book_detail로 조회한 도서의 자료 식별자(cid).")
    holding_id: int = Field(ge=1, description="get_book_detail(fields=['소장정보']) 응답의 소장정보 항목 id(1부터 시작).")


class BookReservationListInput(ToolInput):
    query: str | None = Field(default=None, max_length=200, description="도서 예약내역 검색어(선택). 비우면 전체 예약내역을 조회한다.")
    field: Literal["title", "author"] = Field(default="title", description="query 지정 시 검색 대상 필드.")
    from_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="예약일 시작(YYYY-MM-DD, 선택).")
    to_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="예약일 종료(YYYY-MM-DD, 선택).")
    page: int = Field(default=1, ge=1, le=500, description="페이지 번호(1부터 시작).")
    page_size: Literal[10, 20, 30, 50] = Field(default=30, description="페이지당 표시 건수.")
    active_only: bool = Field(default=True, description="true이면 과거 이용자취소 등 종료 이력을 응답에서 제외하고 현재 유효한 예약만 반환한다.")


class BookReservationItem(PublicOutput):
    id: int = Field(ge=1, description="예약 항목 번호(1부터 시작). cancel_book_reservation 호출 시 reservation_id로 사용한다.")
    title: str
    author: str | None
    location: str
    call_number: str | None
    reserved_date: str | None
    notified_date: str | None
    pickup_deadline: str | None
    rank: int | None
    status: str
    can_cancel: bool = Field(description="현재 HTML에 취소 버튼이 있는지 여부. 도착통보 후에는 직접 취소할 수 없다.")


class CancelBookReservationInput(ToolInput):
    reservation_id: int = Field(ge=1, description="get_book_reservations 응답의 items 항목 id(1부터 시작).")


class SimpleLoanRequestInput(ToolInput):
    cid: str = Field(min_length=1, max_length=64, description="get_book_detail로 조회한 도서의 자료 식별자(cid).")
    holding_id: int = Field(ge=1, description="get_book_detail(fields=['소장정보']) 응답의 소장정보 항목 id(1부터 시작).")
    pickup_location: Literal["0002", "0003", "0005", "0006", "0012"] = Field(
        description=(
            "간편대출 수령처 코드. "
            "0002=중앙도서관 스마트대출반납기(1층), "
            "0003=백주년기념관 스마트대출반납기(지하), "
            "0005=하나스퀘어 스마트대출반납기(지하), "
            "0006=의학도서관 스마트대출반납기(1층), "
            "0012=세종학술정보원 스마트대출반납기(1층)."
        )
    )


class SimpleLoanListInput(ToolInput):
    query: str | None = Field(default=None, max_length=200, description="간편대출 내역 검색어(선택). 비우면 전체 내역을 조회한다.")
    field: Literal["title", "author"] = Field(default="title", description="query 지정 시 검색 대상 필드.")
    from_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="신청일 시작(YYYY-MM-DD, 선택).")
    to_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="신청일 종료(YYYY-MM-DD, 선택).")
    page: int = Field(default=1, ge=1, le=500, description="페이지 번호(1부터 시작).")
    page_size: Literal[10, 20, 30, 50] = Field(default=30, description="페이지당 표시 건수.")
    active_only: bool = Field(default=True, description="true이면 대출완료·회수완료·취소 등 종료 이력을 응답에서 제외하고 현재 진행 중인 신청만 반환한다.")


class SimpleLoanItem(PublicOutput):
    id: int = Field(ge=1, description="간편대출 항목 번호(1부터 시작). cancel_simple_loan 호출 시 request_id로 사용한다.")
    title: str
    author: str | None
    pickup_location: str
    call_number: str | None
    requested_date: str | None
    available_date: str | None
    loan_date: str | None
    cancelled_date: str | None
    status: str
    can_cancel: bool = Field(description="현재 HTML에 취소 버튼이 있는지 여부. 도착통보 후에는 직접 취소할 수 없다.")


class LoanHistoryInput(ToolInput):
    query: str | None = Field(default=None, max_length=200, description="전체대출내역 검색어(선택). 비우면 전체 이력을 조회한다.")
    field: Literal["title", "author"] = Field(default="title", description="query 지정 시 검색 대상 필드.")
    from_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="대출일 시작(YYYY-MM-DD, 선택).")
    to_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="대출일 종료(YYYY-MM-DD, 선택).")
    sort_by: Literal["default", "title", "author", "loan_date", "return_date"] = Field(default="default", description="정렬 기준 항목.")
    sort_order: Literal["default", "desc", "asc"] = Field(default="default", description="정렬 순서(desc=내림차순, asc=오름차순).")
    page: int = Field(default=1, ge=1, le=500, description="페이지 번호(1부터 시작).")
    page_size: Literal[10, 20, 30, 50] = Field(default=30, description="페이지당 표시 건수.")


class LoanHistoryItem(PublicOutput):
    cid: str | None = Field(description="도서 자료 식별자(cid). fetch_book_detail에 그대로 사용할 수 있다.")
    title: str
    author: str | None
    location: str
    call_number: str | None
    registration_number: str | None
    loan_date: str | None
    return_date: str | None


class CancelSimpleLoanInput(ToolInput):
    request_id: int = Field(ge=1, description="get_simple_loans 응답의 items 항목 id(1부터 시작).")


class NoticeListInput(ToolInput):
    query: str | None = Field(default=None, max_length=200, description="개인 공지 제목 검색어(선택). 비우면 전체 공지를 조회한다.")
    from_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="작성일 시작(YYYY-MM-DD, 선택).")
    to_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$", description="작성일 종료(YYYY-MM-DD, 선택).")
    sort_by: Literal["default", "date", "title"] = Field(default="default", description="정렬 기준(default=사이트 기본, date=작성일, title=제목).")
    sort_order: Literal["default", "desc", "asc"] = Field(default="default", description="정렬 순서(desc=내림차순, asc=오름차순).")
    page: int = Field(default=1, ge=1, le=500, description="페이지 번호(1부터 시작).")
    page_size: Literal[10, 30, 50, 100] = Field(default=10, description="페이지당 표시 건수.")
    unread_only: bool = Field(default=False, description="true이면 현재 페이지에서 미확인(read_date가 null) 공지만 필터링해 반환한다.")


class NoticeItem(PublicOutput):
    title: str
    created_date: str | None = Field(description="작성일(YYYY-MM-DD).")
    read_date: str | None = Field(description="확인일(YYYY-MM-DD). 미확인 공지는 null.")


class ReadingRoomsInput(ToolInput):
    library_code: int | None = Field(
        default=None,
        ge=1,
        description="특정 도서관만 조회할 때 지정하는 도서관 코드(선택). 생략하면 전체 도서관의 열람실 현황을 반환한다.",
    )


class ReadingRoomSummary(PublicOutput):
    room_code: int = Field(ge=1, description="열람실 코드. get_room_seats 호출에 사용한다.")
    name: str
    total_seats: int = Field(ge=0)
    in_use: int = Field(ge=0)
    available_seats: int = Field(ge=0)
    notebook_allowed: bool
    open_time: str | None
    close_time: str | None
    max_minutes: int | None
    day_off: str | None


class LibraryReadingRooms(PublicOutput):
    library_code: int = Field(ge=1)
    library_name: str
    total_seats: int = Field(ge=0)
    in_use: int = Field(ge=0)
    available_seats: int = Field(ge=0)
    rooms: list[ReadingRoomSummary]


class ReadingRoomsResult(PublicOutput):
    libraries: list[LibraryReadingRooms]


class RoomSeatsInput(ToolInput):
    room_code: int = Field(ge=1, description="get_reading_rooms에서 반환된 열람실 코드(room_code).")
    include_image: bool = Field(
        default=True,
        description="true이면 좌석 배치도 합성 이미지(및 미니맵)를 응답에 함께 첨부한다.",
    )
    include_in_use_seats: bool = Field(
        default=False,
        description="true이면 사용 중인 좌석의 반납예정시각 목록까지 함께 반환한다.",
    )


class InUseSeatInfo(PublicOutput):
    seat_no: str
    is_pc: bool
    expire_time: str | None = Field(description="반납예정시각(YYYY-MM-DD HH:MM, KST).")


class RoomSeatsResult(PublicOutput):
    room_code: int = Field(ge=1)
    library_name: str | None
    room_name: str | None
    total_seats: int = Field(ge=0)
    in_use_count: int = Field(ge=0)
    available_count: int = Field(ge=0)
    available_seat_numbers: list[str]
    in_use_seats: list[InUseSeatInfo] | None = None
