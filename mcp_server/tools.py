"""도서관 구현과 MCP 전송 계층 사이의 명시적 도구 경계."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ValidationError

from ku_library import KUCommunicationError, KURateLimitError, KUSSO, KUSiteAuthError
from ku_library import (
    KULibrary, KULibraryDetailError, KULibraryLoanError, KULibraryReadingRoomError,
    KULibraryReservationError, KULibrarySearchError, KULibrarySimpleLoanError,
)
from ku_library.library import ReadingRoomService
from . import models

__all__ = ["ToolService", "TOOL_SPECS"]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    input_model: type[BaseModel]
    output_model: type[BaseModel]
    description: str
    read_only: bool = True
    destructive: bool = False

    @property
    def reply_model(self) -> type[BaseModel]:
        return models.ToolReply[self.output_model]


# 이 목록만 MCP에 공개한다. KULibrary의 메서드를 자동 검색·노출하지 않는다.
TOOL_SPECS = (
    ToolSpec("search_books", models.BookSearchInput, models.BookSearchPage, "도서관 소장자료를 기본 또는 상세 조건으로 검색한다. 로그인 불필요. query(전체)뿐 아니라 title·author·publisher·toc(최대 3개 조합), 검색 방식(match_type), 자료유형(material_types), 언어(language), 소장처(library), 출판연도(from_year/to_year), 정렬(sort_by/sort_order)을 지원하며 cid, 서지 정보, pg_max를 반환한다."),
    ToolSpec("search_designated_books", models.CourseSearchInput, models.SearchPage[models.CourseBook], "강의 지정도서를 검색한다. 로그인 불필요. 강의명·교수·개설학과와 cid를 반환한다."),
    ToolSpec("search_reference_books", models.CourseSearchInput, models.SearchPage[models.CourseBook], "강의 참고도서를 검색한다. 로그인 불필요. 강의명·교수·개설학과와 cid를 반환한다."),
    ToolSpec("search_ejournals", models.JournalSearchInput, models.ElectronicPage[models.Journal], "전자저널 목록·서지·제공처를 조회한다. 로그인 불필요. 원문을 다운로드하지 않는다. 주제·제공 DB 필터는 먼저 facet_options로 후보를 받고 value/id를 그대로 사용한다."),
    ToolSpec("search_ebooks", models.EbookSearchInput, models.ElectronicPage[models.Ebook], "전자책·이러닝 목록·서지·제공처를 조회한다. 로그인 불필요. 원문을 다운로드하지 않는다. 필터 식별자는 facet_options에서 조회한다."),
    ToolSpec("search_databases", models.DatabaseSearchInput, models.DatabasePage, "학술 DB 목록을 검색한다. 로그인 불필요. type_id·subject_code는 include_filter_options=true로 받은 후보를 사용한다."),
    ToolSpec("get_new_books", models.CollectionInput, models.SearchPage[models.CollectionBook], "신착도서 목록을 사이트 기본 순서로 조회한다. 로그인 불필요. 검색어·주제 필터는 선택사항이다."),
    ToolSpec("get_popular_books", models.CollectionInput, models.SearchPage[models.CollectionBook], "인기도서 목록을 사이트 기본 순서로 조회한다. 로그인 불필요. 베스트 대출도서 목록(get_most_borrowed_books)과 구분한다."),
    ToolSpec("get_most_borrowed_books", models.CollectionInput, models.SearchPage[models.CollectionBook], "베스트 대출도서(최다 대출 도서) 목록을 사이트 기본 순서로 조회한다. 로그인 불필요. 검색어·주제 필터는 선택사항이다."),
    ToolSpec("fetch_book_detail", models.FetchBookDetailInput, models.FetchBookDetailResult, "특정 도서(cid)의 상세 페이지를 비로그인으로 조회해 서버 캐시 딕셔너리에 적재(또는 최신 갱신)하고, 조회 가능한 항목 키 목록(available_fields)만 가볍게 반환한다."),
    ToolSpec("get_book_detail", models.BookDetailInput, models.BookDetail, "fetch_book_detail로 서버 캐시 딕셔너리에 적재된 도서(cid)에서 요청한 항목(fields)만 순수 조회해 반환한다. 네트워크 요청을 수행하지 않으며, 요청 항목 중 캐시에 없는 키가 있으면 NOT_CACHED 오류로 누락 키와 현재 캐시된 항목을 안내한다."),
    ToolSpec("reserve_book", models.ReserveBookInput, models.MessageResult, "get_book_detail(fields=['소장정보'])로 조회한 도서의 특정 소장 행(holding_id)을 실제로 예약 신청한다. login 및 create_session(site='library') 선행 필수. 사용자 의사에 따라 실행하며, 비멱등 작업이므로 오류·시간초과 시 자동 재시도하지 말고 get_book_reservations로 상태를 확인한다.", read_only=False),
    ToolSpec("get_book_reservations", models.BookReservationListInput, models.PagedList[models.BookReservationItem], "로그인한 이용자의 도서 예약내역을 조회·검색한다. login 및 create_session(site='library') 선행 필수. query·field·from_date·to_date로 서버 검색을 지원하며, 기본값 active_only=true로 과거 취소 이력을 제외해 반환한다."),
    ToolSpec("cancel_book_reservation", models.CancelBookReservationInput, models.CancelResult, "get_book_reservations 결과의 reservation_id에 해당하는 도서 예약을 실제로 취소하고 재조회해 검증한다. login 및 create_session(site='library') 선행 필수. 사용자 의사에 따라 실행하며, 불명확한 오류 시 자동 재시도하지 말고 get_book_reservations로 상태를 확인한다.", read_only=False, destructive=True),
    ToolSpec("request_simple_loan", models.SimpleLoanRequestInput, models.MessageResult, "get_book_detail(fields=['소장정보'])로 조회한 도서의 특정 소장 행(holding_id)에 대해 지정한 수령처 코드(pickup_location)로 간편대출을 실제로 신청한다. login 및 create_session(site='library') 선행 필수. 사용자 의사에 따라 실행하며, 비멱등 작업이므로 오류·시간초과 시 자동 재시도하지 말고 get_simple_loans로 상태를 확인한다.", read_only=False),
    ToolSpec("get_simple_loans", models.SimpleLoanListInput, models.PagedList[models.SimpleLoanItem], "로그인한 이용자의 간편대출 신청내역을 조회·검색한다. login 및 create_session(site='library') 선행 필수. query·field·from_date·to_date로 서버 검색을 지원하며, 기본값 active_only=true로 대출완료·회수완료·취소 등 종료 이력을 제외해 반환한다."),
    ToolSpec("cancel_simple_loan", models.CancelSimpleLoanInput, models.CancelResult, "get_simple_loans 결과의 request_id에 해당하는 간편대출 신청을 실제로 취소하고 재조회해 검증한다. login 및 create_session(site='library') 선행 필수. 사용자 의사에 따라 실행하며, 불명확한 오류 시 자동 재시도하지 말고 get_simple_loans로 상태를 확인한다.", read_only=False, destructive=True),
    ToolSpec("login", models.NoInput, models.SessionStatus, "서버에 설정된 KU_PORTAL_ID·KU_PORTAL_PW로 고려대학교 SSO 로그인만 수행해 SSO 토큰을 확보한다. 사이트 세션은 자동 생성하지 않으므로 사용할 사이트에 대해 create_session을 별도로 호출해야 한다. 자격 증명을 도구 인자로 받거나 반환하지 않는다.", read_only=False),
    ToolSpec("create_session", models.CreateSessionInput, models.SessionStatus, "login으로 확보한 SSO 토큰을 사용해 도서관(library) 사이트의 세션을 명시적으로 생성한다. login 선행 필수.", read_only=False),
    ToolSpec("get_session_status", models.NoInput, models.SessionStatus, "현재 SSO 로그인 여부와 library 사이트 세션의 유효성을 확인한다. 로그인하거나 세션을 자동 생성하지 않는다."),
    ToolSpec("get_loans", models.NoInput, models.Loans, "로그인한 이용자의 현재 대출 목록과 반납예정일을 조회한다. login 및 create_session(site='library') 선행 필수. 첫 페이지 최대 30권이며 total_count는 전체 건수다. can_renew는 HTML 연장 버튼 존재 여부로 최종 승인 보장이 아니다."),
    ToolSpec("get_loan_history", models.LoanHistoryInput, models.PagedList[models.LoanHistoryItem], "로그인한 이용자의 전체대출내역(과거 대출·반납 이력)을 조회·검색한다. login 및 create_session(site='library') 선행 필수. 서명·저자·대출일 기간 검색, 정렬(title/author/loan_date/return_date), 페이지 이동(pg_max 포함)을 지원하며 각 도서의 cid를 캐시에 기록한다."),
    ToolSpec("renew_loan", models.RenewLoanInput, models.RenewalResult, "등록번호 한 권의 대출 기간 연장을 실제로 요청한다. login 및 create_session(site='library') 선행 필수. get_loans에서 등록번호를 확인하고 사용자의 연장 의사에 따라 실행한다. 최신 HTML에서 같은 행의 버튼을 찾아 요청하고 재조회한다. success는 서버 결과, items는 관찰된 변경이다. 30권 초과 시 중단. 불명확한 결과는 자동 재시도하지 않는다.", read_only=False),
    ToolSpec("renew_all_loans", models.NoInput, models.RenewalResult, "현재 대출 도서에 사이트의 일괄 연장 요청을 한 번 실행한다. login 및 create_session(site='library') 선행 필수. 사용자가 일괄 연장을 원할 때만 사용한다. 개별 도서를 순회하지 않는다. 일부만 연장될 수 있으므로 items의 status를 확인한다. 30권 초과 시 중단. 불명확한 결과는 자동 재시도하지 않는다.", read_only=False),
    ToolSpec("get_my_notices", models.NoticeListInput, models.PagedList[models.NoticeItem], "로그인한 이용자의 개인 공지(대출중지·연체·간편대출 도착·예약 도착 안내 등) 목록을 조회·검색한다. login 및 create_session(site='library') 선행 필수. 제목 검색(query), 작성일 기간(from_date/to_date), 정렬(date/title), 페이지 이동(pg_max 포함), 미확인 필터(unread_only)를 지원한다."),
    ToolSpec("get_reading_rooms", models.ReadingRoomsInput, models.ReadingRoomsResult, "고려대학교 도서관 전체 또는 특정 도서관의 열람실별 좌석 현황(전체·사용 중·잔여 좌석, 운영시간, 노트북 가능 여부)을 비로그인으로 조회한다. 각 열람실의 room_code는 get_room_seats 호출에 사용한다."),
    ToolSpec("get_room_seats", models.RoomSeatsInput, models.RoomSeatsResult, "특정 열람실(room_code)의 잔여 좌석 번호 목록과 합성 좌석배치도 이미지(및 미니맵)를 비로그인으로 조회한다. get_reading_rooms로 먼저 room_code를 확인한다."),
)
_TOOLS = MappingProxyType({spec.name: spec for spec in TOOL_SPECS})
_BOOK_MATCH_TYPES = {"keyword": "KWRD", "prefix": "FRNT", "exact": "EXCT"}
_BOOK_MATERIAL_TYPES = {"book": "m;e", "thesis": "t", "serial": "s", "old_book": "o", "non_book": "b;p;v;x;u;c;d"}
_BOOK_LANGUAGES = {"all": "TOTAL", "kor": "kor", "chi": "chi", "jpn": "jpn", "eng": "eng", "ger": "ger", "fre": "fre", "spa": "spa", "rus": "rus", "other": "lta;lat;zzz"}
_BOOK_LIBRARIES = {"all": "TOTAL", "central": "000AC1CL", "cdl": "000AC5DC", "science": "000AC2SL", "medical": "000AC3ML", "sejong": "000AC4JL"}
_COURSE_FIELDS = {"all": "all", "title": "TI", "course": "LN", "professor": "PN", "department": "DO"}
_DATABASE_FIELDS = {"all": "", "name": "DB", "subject": "SU", "provider": "PR", "description": "AB"}
_ELECTRONIC_FIELDS = {"keyword": "keyword", "title": "titlename", "issn": "isxn", "isbn": "isxn", "author": "contributor", "subject": "subject", "publisher": "publisher"}
_READING_ROOM_TOOLS = frozenset({"get_reading_rooms", "get_room_seats"})


class ToolService:
    """서버 프로세스 하나에서 개인 사용자 한 명의 세션을 관리한다."""

    def __init__(self):
        self._reading_rooms = ReadingRoomService()
        self._library = KULibrary(reading_rooms=self._reading_rooms)
        self._sso: KUSSO | None = None
        self._lock = asyncio.Lock()

    @staticmethod
    def _error(
        spec: ToolSpec | None,
        code: str,
        message: str,
        *,
        submitted: bool = False,
        retryable: bool = False,
    ) -> models.ToolReply:
        reply = spec.reply_model if spec else models.ToolReply[dict]
        return reply(ok=False, error=models.ToolError(
            code=code,
            message=message,
            retryable=retryable,
            submitted=submitted,
        ))

    async def invoke(
        self,
        name: str,
        arguments: dict | None = None,
    ) -> tuple[models.ToolReply, list[tuple[str, str]]]:
        spec = _TOOLS.get(name)
        if spec is None:
            return self._error(None, "UNKNOWN_TOOL", "공개되지 않은 도구입니다."), []
        try:
            request = spec.input_model.model_validate({} if arguments is None else arguments)
        except ValidationError as exc:
            # 오류의 입력값과 Pydantic 원문은 자격 증명 등을 포함할 수 있어 반환하지 않는다.
            fields = sorted({".".join(map(str, e["loc"])) or "arguments" for e in exc.errors()})
            return self._error(spec, "INVALID_ARGUMENT", "입력 스키마를 확인하세요: " + ", ".join(fields)), []

        # 열람실 공개 조회(librsv.korea.ac.kr)는 별도 호스트·락·APILock을 쓰므로
        # 도서관 메인(library.korea.ac.kr) 요청과 동시 실행을 허용한다.
        async with AsyncExitStack() as stack:
            if spec.name not in _READING_ROOM_TOOLS:
                await stack.enter_async_context(self._lock)
            media: list[tuple[str, str]] = []
            try:
                raw_result = await self._dispatch(spec, request)
                if spec.name == "get_room_seats":
                    data, media = raw_result
                else:
                    data = raw_result
            except KULibraryLoanError as exc:
                if exc.submitted:
                    return self._error(spec, "ACTION_UNCONFIRMED", "연장 요청이 제출되었을 수 있습니다. 자동 재시도하지 말고 get_loans로 상태를 확인하세요.", submitted=True), []
                return self._error(spec, "ACTION_ERROR", "대출 행·등록번호·연장 버튼 또는 전체 목록을 확인할 수 없습니다. get_loans로 등록번호와 30권 제한을 확인하세요."), []
            except KUSiteAuthError as exc:
                # 라이브러리가 정의한 고정 오류 문구에는 자격 증명이 포함되지 않는다.
                # 설정 누락·세션 미생성·SSO 실패를 같은 메시지로 숨기지 않는다.
                message = str(exc)
                if "create_session()" in message:
                    message = "먼저 login으로 SSO 로그인한 뒤 create_session으로 도서관 세션을 생성하세요."
                return self._error(spec, "AUTH_FAILED", message), []
            except KURateLimitError as exc:
                return self._error(spec, "RATE_LIMITED", str(exc), retryable=True), []
            except KUCommunicationError as exc:
                suffix = f" (HTTP {exc.status_code})" if exc.status_code is not None else ""
                return self._error(spec, "COMMUNICATION_ERROR", f"학교 서버 통신에 실패했습니다.{suffix}", retryable=spec.read_only), []
            except KULibraryDetailError as exc:
                return self._error(spec, exc.code, str(exc)), []
            except KULibraryReservationError as exc:
                return self._error(spec, exc.code, str(exc), submitted=exc.submitted), []
            except KULibrarySimpleLoanError as exc:
                return self._error(spec, exc.code, str(exc), submitted=exc.submitted), []
            except KULibraryReadingRoomError as exc:
                return self._error(spec, exc.code, str(exc)), []
            except KULibrarySearchError:
                return self._error(spec, "PARSE_ERROR", "도서관 검색 응답 구조를 해석하지 못했습니다."), []
            except ValueError as exc:
                return self._error(spec, "INVALID_ARGUMENT", str(exc)), []
            except Exception:
                if spec.name in {"renew_loan", "renew_all_loans"}:
                    return self._error(spec, "ACTION_UNCONFIRMED", "연장 처리 중 오류가 발생했습니다. 자동 재시도하지 말고 get_loans로 상태를 확인하세요.", submitted=True), []
                if spec.name in {"reserve_book", "cancel_book_reservation"}:
                    return self._error(spec, "ACTION_UNCONFIRMED", "도서 예약 처리 중 오류가 발생했습니다. 자동 재시도하지 말고 get_book_reservations로 상태를 확인하세요.", submitted=True), []
                if spec.name in {"request_simple_loan", "cancel_simple_loan"}:
                    return self._error(spec, "ACTION_UNCONFIRMED", "간편대출 처리 중 오류가 발생했습니다. 자동 재시도하지 말고 get_simple_loans로 상태를 확인하세요.", submitted=True), []
                return self._error(spec, "INTERNAL_ERROR", "도구 실행 중 내부 오류가 발생했습니다."), []
            try:
                output = spec.output_model.model_validate(data)
            except ValidationError:
                loan_mut = spec.name in {"renew_loan", "renew_all_loans"}
                res_mut = spec.name in {"reserve_book", "cancel_book_reservation"}
                sl_mut = spec.name in {"request_simple_loan", "cancel_simple_loan"}
                suffix = (
                    " 연장을 재시도하기 전에 get_loans로 상태를 확인하세요." if loan_mut else
                    " 재시도하기 전에 get_book_reservations로 상태를 확인하세요." if res_mut else
                    " 재시도하기 전에 get_simple_loans로 상태를 확인하세요." if sl_mut else ""
                )
                return self._error(
                    spec, "INVALID_RESPONSE", "공개 응답 스키마와 일치하지 않습니다." + suffix,
                    submitted=loan_mut or res_mut or sl_mut,
                ), []
            return spec.reply_model(ok=True, data=output), media

    async def _dispatch(self, spec: ToolSpec, request: BaseModel) -> Any:
        handler = self._HANDLERS[spec.name]
        return await handler(self, spec, request)

    async def _handle_search_books(self, spec: ToolSpec, request: models.BookSearchInput) -> dict:
        return await self._library.catalog.search_books(
            query=request.query,
            title=request.title,
            author=request.author,
            publisher=request.publisher,
            toc=request.toc,
            search_type=_BOOK_MATCH_TYPES[request.match_type],
            material_types=[_BOOK_MATERIAL_TYPES[m] for m in request.material_types] if request.material_types else None,
            language=_BOOK_LANGUAGES[request.language],
            library=_BOOK_LIBRARIES[request.library],
            from_year=request.from_year,
            to_year=request.to_year,
            sortkey="" if request.sort_by == "default" else request.sort_by,
            sortorder="" if request.sort_order == "default" else request.sort_order,
            page=request.page,
            display=request.page_size,
        )

    async def _handle_course_search(self, spec: ToolSpec, request: models.CourseSearchInput) -> dict:
        params = request.model_dump()
        params["display"] = params.pop("page_size")
        params["field"] = _COURSE_FIELDS[params["field"]]
        sort_by = params.pop("sort_by")
        params["sortkey"] = "" if sort_by == "default" else _COURSE_FIELDS[sort_by]
        sort_order = params.pop("sort_order")
        params["sortorder"] = "" if sort_order == "default" else sort_order
        return await getattr(self._library.catalog, spec.name)(**params)

    async def _handle_electronic_search(self, spec: ToolSpec, request: models.ElectronicSearchInput) -> dict:
        params = request.model_dump()
        params["display"] = params.pop("page_size")
        params["field"] = _ELECTRONIC_FIELDS[params["field"]]
        params["sort"] = "titlename" if params.pop("sort_by") == "title" else "relevance"
        params["letter"] = params.pop("initial")
        for key in ("subject", "database"):
            if params[key] is not None:
                params[key] = [params[key]["value"], params[key]["id"]]
        return await getattr(self._library.catalog, spec.name)(**params)

    async def _handle_database_search(self, spec: ToolSpec, request: models.DatabaseSearchInput) -> dict:
        params = request.model_dump()
        params["display"] = params.pop("page_size")
        params["field"] = _DATABASE_FIELDS[params["field"]]
        params["db_type"] = params.pop("type_id")
        return await self._library.catalog.search_databases(**params)

    async def _handle_collection(self, spec: ToolSpec, request: models.CollectionInput) -> dict:
        params = request.model_dump()
        params["display"] = params.pop("page_size")
        params["field"] = {"title": "TI", "author": "AU"}[params["field"]]
        return await getattr(self._library.catalog, spec.name)(**params)

    async def _handle_fetch_book_detail(self, spec: ToolSpec, request: models.FetchBookDetailInput) -> dict:
        return await self._library.details.fetch_book_detail(request.cid.strip())

    async def _handle_get_book_detail(self, spec: ToolSpec, request: models.BookDetailInput) -> dict:
        return self._library.details.get_book_detail(request.cid.strip(), fields=request.fields)

    async def _handle_reserve_book(self, spec: ToolSpec, request: models.ReserveBookInput) -> dict:
        return await self._library.reservations.reserve_book(request.cid.strip(), request.holding_id)

    async def _handle_get_book_reservations(self, spec: ToolSpec, request: models.BookReservationListInput) -> dict:
        return await self._library.reservations.get_book_reservations(
            query=request.query,
            field={"title": "TI", "author": "AU"}[request.field],
            from_date=request.from_date,
            to_date=request.to_date,
            page=request.page,
            display=request.page_size,
            active_only=request.active_only,
        )

    async def _handle_cancel_book_reservation(self, spec: ToolSpec, request: models.CancelBookReservationInput) -> dict:
        return await self._library.reservations.cancel_book_reservation(request.reservation_id)

    async def _handle_request_simple_loan(self, spec: ToolSpec, request: models.SimpleLoanRequestInput) -> dict:
        return await self._library.simple_loans.request_simple_loan(
            request.cid.strip(), request.holding_id, request.pickup_location
        )

    async def _handle_get_simple_loans(self, spec: ToolSpec, request: models.SimpleLoanListInput) -> dict:
        return await self._library.simple_loans.get_simple_loans(
            query=request.query,
            field={"title": "TI", "author": "AU"}[request.field],
            from_date=request.from_date,
            to_date=request.to_date,
            page=request.page,
            display=request.page_size,
            active_only=request.active_only,
        )

    async def _handle_cancel_simple_loan(self, spec: ToolSpec, request: models.CancelSimpleLoanInput) -> dict:
        return await self._library.simple_loans.cancel_simple_loan(request.request_id)

    async def _handle_login(self, spec: ToolSpec, request: models.NoInput) -> dict:
        # 서버 시작·공개 검색·tools/list는 자격 증명을 읽거나 로그인하지 않는다.
        # login은 SSO 토큰만 확보하며 사이트 세션은 자동 생성하지 않는다.
        sso = KUSSO()
        try:
            await sso.login()
        except BaseException:
            await sso.close()
            raise
        old_library, old_sso = self._library, self._sso
        new_library = KULibrary(sso, reading_rooms=self._reading_rooms)
        new_library.copy_cache_from(old_library)
        self._library, self._sso = new_library, sso
        try:
            await old_library.close()
        finally:
            if old_sso is not None:
                await old_sso.close()
        return {
            "sso_authenticated": True,
            "library_authenticated": False,
        }

    async def _handle_create_session(self, spec: ToolSpec, request: models.CreateSessionInput) -> dict:
        if self._sso is None or not self._sso.is_authenticated:
            raise KUSiteAuthError("먼저 login 도구로 SSO 로그인을 수행하세요.")
        if request.site == "library":
            await self._library.create_session()
            return {
                "sso_authenticated": True,
                "library_authenticated": True,
            }
        raise ValueError("지원하지 않는 사이트입니다.")

    async def _handle_get_session_status(self, spec: ToolSpec, request: models.NoInput) -> dict:
        return {
            "sso_authenticated": self._sso is not None and self._sso.is_authenticated,
            "library_authenticated": await self._library.check_session(),
        }

    async def _handle_get_loans(self, spec: ToolSpec, request: models.NoInput) -> dict:
        return await self._library.loans.get_loans()

    async def _handle_get_loan_history(self, spec: ToolSpec, request: models.LoanHistoryInput) -> dict:
        return await self._library.loans.get_loan_history(
            query=request.query,
            field={"title": "TI", "author": "AU"}[request.field],
            from_date=request.from_date,
            to_date=request.to_date,
            sort_by={"default": "", "title": "title", "author": "author", "loan_date": "ldate", "return_date": "rdate"}[request.sort_by],
            sort_order={"default": "", "desc": "desc", "asc": "asc"}[request.sort_order],
            page=request.page,
            display=request.page_size,
        )

    async def _handle_renew_loan(self, spec: ToolSpec, request: models.RenewLoanInput) -> dict:
        return await self._library.loans.renew_loans(registration_number=request.registration_number.strip())

    async def _handle_renew_all_loans(self, spec: ToolSpec, request: models.NoInput) -> dict:
        return await self._library.loans.renew_loans(renew_all=True)

    async def _handle_get_my_notices(self, spec: ToolSpec, request: models.NoticeListInput) -> dict:
        return await self._library.notices.get_my_notices(
            query=request.query,
            from_date=request.from_date,
            to_date=request.to_date,
            sort_by={"default": "", "date": "date", "title": "title"}[request.sort_by],
            sort_order={"default": "", "desc": "desc", "asc": "asc"}[request.sort_order],
            page=request.page,
            display=request.page_size,
            unread_only=request.unread_only,
        )

    async def _handle_get_reading_rooms(self, spec: ToolSpec, request: models.ReadingRoomsInput) -> dict:
        return await self._library.reading_rooms.get_reading_rooms(library_code=request.library_code)

    async def _handle_get_room_seats(
        self,
        spec: ToolSpec,
        request: models.RoomSeatsInput,
    ) -> tuple[dict, list[tuple[str, str]]]:
        return await self._library.reading_rooms.get_room_seats(
            request.room_code,
            include_image=request.include_image,
            include_in_use_seats=request.include_in_use_seats,
        )

    _HANDLERS: MappingProxyType[str, Callable[["ToolService", ToolSpec, Any], Awaitable[Any]]] = MappingProxyType({
        "search_books": _handle_search_books,
        "search_designated_books": _handle_course_search,
        "search_reference_books": _handle_course_search,
        "search_ejournals": _handle_electronic_search,
        "search_ebooks": _handle_electronic_search,
        "search_databases": _handle_database_search,
        "get_new_books": _handle_collection,
        "get_popular_books": _handle_collection,
        "get_most_borrowed_books": _handle_collection,
        "fetch_book_detail": _handle_fetch_book_detail,
        "get_book_detail": _handle_get_book_detail,
        "reserve_book": _handle_reserve_book,
        "get_book_reservations": _handle_get_book_reservations,
        "cancel_book_reservation": _handle_cancel_book_reservation,
        "request_simple_loan": _handle_request_simple_loan,
        "get_simple_loans": _handle_get_simple_loans,
        "cancel_simple_loan": _handle_cancel_simple_loan,
        "login": _handle_login,
        "create_session": _handle_create_session,
        "get_session_status": _handle_get_session_status,
        "get_loans": _handle_get_loans,
        "get_loan_history": _handle_get_loan_history,
        "renew_loan": _handle_renew_loan,
        "renew_all_loans": _handle_renew_all_loans,
        "get_my_notices": _handle_get_my_notices,
        "get_reading_rooms": _handle_get_reading_rooms,
        "get_room_seats": _handle_get_room_seats,
    })

    async def close(self) -> None:
        async with self._lock:
            try:
                await self._library.close()
            finally:
                try:
                    await self._reading_rooms.close()
                finally:
                    if self._sso is not None:
                        try:
                            await self._sso.close()
                        finally:
                            self._sso = None
