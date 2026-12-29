"""도서관 공개 카탈로그 검색·목록 서비스 (비로그인)."""

from __future__ import annotations

import json
import re
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from ..auth import KUSite
from .cache import BookCache
from .common import (
    LIBRARY_HOST,
    collection_total,
    detail_link,
    extract_pg_max,
    require_option,
    text,
    validate_page_display,
)
from .errors import KULibrarySearchError

__all__ = ["CatalogService"]


class CatalogService:
    """소장자료·강의수업자료·전자저널·전자책·학술 DB·컬렉션 검색(비로그인)."""

    SEARCH_PATH = "/datause/advanced-search/advanced-search-form/advanced-search-result/"
    DATABASE_PATH = "/datause/database/database-list/"

    _BOOK_SEARCH_TYPES = frozenset({"KWRD", "FRNT", "EXCT"})
    _BOOK_MATERIAL_TYPES = frozenset({"TOTAL", "m;e", "t", "s", "o", "b;p;v;x;u;c;d"})
    _BOOK_LANGUAGES = frozenset({"TOTAL", "kor", "chi", "jpn", "eng", "ger", "fre", "spa", "rus", "lta;lat;zzz"})
    _BOOK_LIBRARIES = frozenset({"TOTAL", "000AC1CL", "000AC5DC", "000AC2SL", "000AC3ML", "000AC4JL"})
    _BOOK_SORT_KEYS = frozenset({"", "publisher_year", "title", "author", "publisher"})

    _COURSE_PATHS = {
        "designated": "/datause/lecture_class/designated_book/",
        "reference": "/datause/lecture_class/reference_book/",
    }
    _COURSE_FIELDS = frozenset({"all", "TI", "LN", "PN", "DO"})
    # 실제 HTML의 상단/하단 정렬 선택지는 서로 달라 양쪽 값을 모두 보존한다.
    _COURSE_SORT_KEYS = frozenset({
        "", "TI", "LN", "PN", "DO", "title", "author", "publisher", "publisher_year",
    })
    _SORT_ORDERS = frozenset({"", "asc", "desc"})

    _ELECTRONIC_PATHS = {
        "ejournal": "/datause/ejournal/ejournal-search-a/",
        "ebook": "/datause/ebook/ebook-search-a/",
    }
    _ELECTRONIC_FIELDS = {
        "ejournal": frozenset({"keyword", "titlename", "isxn", "subject", "publisher"}),
        "ebook": frozenset({"keyword", "titlename", "isxn", "contributor", "subject", "publisher"}),
    }
    _ELECTRONIC_SORT = frozenset({"relevance", "titlename"})
    _LETTERS = frozenset({
        "", "0", *"ABCDEFGHIJKLMNOPQRSTUVWXYZ",
        "가", "나", "다", "라", "마", "바", "사", "아", "자", "차", "카", "타", "파", "하",
    })
    _ELECTRONIC_TYPES = {
        "ejournal": frozenset({"Journal", "Newsletter", "Newspaper", "Proceedings", "Report"}),
        "ebook": frozenset({"Audio Book", "Book", "Book Series", "Streaming Audio", "Streaming Video"}),
    }

    _DATABASE_FIELDS = frozenset({"", "DB", "SU", "PR", "AB"})
    _DATABASE_TYPE_IDS = frozenset({
        "", "2c91808b8d174f0e018f811aa61e00ff", "2c91808d8d174f17018f811ad91f008c",
        "2c91808b8d174f0e018f811b1a860100", "2c91808b8d174f0e018f811b8af80101",
        "2c91808d8d174f17018f811d2a55008e", "2c91808b8d174f0e018f811cac420103",
        "2c91808d8d174f17018f811b626d008d", "2c91808b8d174f0e018f811c1cd90102",
    })
    _DATABASE_SUBJECT_CODES = frozenset({
        "", "100100", "100200", "100300", "100400", "100500", "100600", "100700", "100800",
    })
    _DATABASE_INITIALS = frozenset({"all", "etc", *_LETTERS - {"", "0"}})

    _COLLECTION_KINDS = frozenset({"new", "pop", "best"})
    _COLLECTION_CATEGORIES = frozenset({
        "total", "general-philosophy-religion", "language-social-science",
        "basic-science-tech", "art-culture-history",
    })
    _COLLECTION_FIELDS = frozenset({"TI", "AU"})

    def __init__(self, site: KUSite, cache: BookCache) -> None:
        self._site = site
        self._cache = cache

    # -------------------------------------------------------------------------
    # 소장자료 검색
    # -------------------------------------------------------------------------

    async def search_books(
        self,
        query: str | None = None,
        *,
        title: str | None = None,
        author: str | None = None,
        publisher: str | None = None,
        toc: str | None = None,
        search_type: str = "KWRD",
        material_types: list[str] | None = None,
        language: str = "TOTAL",
        library: str = "TOTAL",
        from_year: int | None = None,
        to_year: int | None = None,
        sortkey: str = "",
        sortorder: str = "",
        page: int = 1,
        display: int = 20,
    ) -> dict:
        """소장자료를 기본 또는 상세 조건으로 검색하고 서지 정보와 페이지 정보를 반환한다."""
        validate_page_display(page, display)
        require_option(search_type, self._BOOK_SEARCH_TYPES, "검색 방식")
        require_option(language, self._BOOK_LANGUAGES, "언어")
        require_option(library, self._BOOK_LIBRARIES, "소장처")
        require_option(sortkey, self._BOOK_SORT_KEYS, "정렬 기준")
        require_option(sortorder, self._SORT_ORDERS, "정렬 방향")

        conditions: list[tuple[str, str]] = []
        for fi_code, val in (
            ("TOTAL", query),
            ("1", title),
            ("2", author),
            ("3", publisher),
            ("7", toc),
        ):
            if val is not None:
                if not isinstance(val, str):
                    raise ValueError("검색어는 문자열이어야 합니다.")
                cleaned = val.strip()
                if cleaned:
                    conditions.append((fi_code, cleaned))
        if not conditions:
            raise ValueError("검색어는 비어 있을 수 없습니다.")
        if len(conditions) > 3:
            raise ValueError("검색 조건은 최대 3개까지 조합할 수 있습니다.")

        for yr_label, yr in (("from_year", from_year), ("to_year", to_year)):
            if yr is not None and (isinstance(yr, bool) or not isinstance(yr, int) or not (1000 <= yr <= 9999)):
                raise ValueError(f"{yr_label}는 4자리 정수 연도여야 합니다.")
        if from_year is not None and to_year is not None and from_year > to_year:
            raise ValueError("from_year는 to_year보다 클 수 없습니다.")

        if not sortkey and sortorder:
            raise ValueError("sortorder는 sortkey를 지정했을 때만 사용할 수 있습니다.")
        effective_sortorder = sortorder
        if sortkey and not effective_sortorder:
            effective_sortorder = "desc" if sortkey == "publisher_year" else "asc"

        if not material_types:
            mtypes = ["TOTAL"]
        else:
            mtypes = []
            for mt in material_types:
                require_option(mt, self._BOOK_MATERIAL_TYPES, "자료유형")
                if mt not in mtypes:
                    mtypes.append(mt)
            if "TOTAL" in mtypes:
                mtypes = ["TOTAL"]

        params: list[tuple[str, str | int]] = [
            ("verb", "detail"),
            ("target", "catalog"),
            ("st", search_type),
        ]
        for idx, (fi_code, q_val) in enumerate(conditions, 1):
            params.append((f"fi{idx}", fi_code))
            params.append((f"q{idx}", q_val))
        for mt in mtypes:
            params.append(("lmt0[]", mt))
        params.extend([
            ("lmt1", language),
            ("lmt2", library),
            ("rf", str(from_year) if from_year is not None else ""),
            ("rt", str(to_year) if to_year is not None else ""),
            ("pg", page),
            ("display", display),
            ("sortkey", sortkey),
            ("sortorder", effective_sortorder),
        ])

        response = await self._site.public_session._request("GET", self.SEARCH_PATH, params=params)
        if response.is_redirect:
            raise KULibrarySearchError("검색 응답이 리다이렉트되어 결과를 확인하지 못했습니다.")
        result, ctypes = self._parse_search_html(response.text, page, display)
        for cid, ctype in ctypes:
            self._cache.put_ctype(cid, ctype)
        return result

    @staticmethod
    def _parse_search_html(html: str, page: int, display: int) -> tuple[dict, list[tuple[str, str | None]]]:
        def compact(node: Tag | None) -> str:
            return re.sub(r"\s+", " ", node.get_text("", strip=False)).strip() if node else ""

        soup = BeautifulSoup(html, "html.parser")
        header = compact(soup.select_one(".facets-header"))
        count_match = re.search(r"총\s*([0-9][0-9,]*)\s*건", header)
        total_count = int(count_match.group(1).replace(",", "")) if count_match else None

        items = []
        ctypes: list[tuple[str, str | None]] = []
        for card in soup.select(".items.list .item.book"):
            a = card.select_one(".item-title h4 a[href]")
            if a is None or not compact(a):
                raise KULibrarySearchError("검색 결과에서 제목과 상세 링크를 해석하지 못했습니다.")

            detail_url = urljoin(f"https://{LIBRARY_HOST}", str(a["href"]))
            parsed = urlparse(detail_url)
            if parsed.scheme != "https" or parsed.netloc != LIBRARY_HOST or parsed.path != "/detail/":
                raise KULibrarySearchError("검색 결과의 상세 링크 형식이 올바르지 않습니다.")
            q = parse_qs(parsed.query)
            cid = q.get("cid", [None])[0]
            if not cid:
                raise KULibrarySearchError("검색 결과의 자료 식별자를 찾지 못했습니다.")
            ctype_vals = q.get("ctype", [])
            ctypes.append((cid, ctype_vals[0] if len(ctype_vals) == 1 else None))

            pub = compact(card.select_one(".item-pub"))
            year_match = re.search(r"\((\d{4})\)\s*$", pub)
            type_text = compact(card.select_one(".item-type"))
            loans = compact(card.select_one(".item-type .number"))
            locations = [
                name for element in card.select(".item-loc .item-loc-trigger")
                if (name := compact(element)) and name != "전체"
            ]
            items.append({
                "cid": cid,
                "title": compact(a),
                "author": compact(card.select_one(".item-author")) or None,
                "publisher": pub[:year_match.start()].strip() if year_match else (pub or None),
                "year": int(year_match.group(1)) if year_match and year_match.group(1).isascii() else None,
                "material_type": type_text.split("/")[0].strip() or None,
                "loan_count": int(loans.replace(",", "")) if re.fullmatch(r"[0-9][0-9,]*", loans) else None,
                "libraries": list(dict.fromkeys(locations)),
            })

        if not items and (total_count is None or (page - 1) * display < total_count):
            raise KULibrarySearchError("검색 결과 HTML 구조를 해석하지 못했습니다.")

        return {
            "total_count": total_count,
            "pg_max": extract_pg_max(soup, total_count, display) if total_count is not None else None,
            "items": items,
        }, ctypes

    # -------------------------------------------------------------------------
    # 강의수업자료: 지정도서 · 참고도서
    # -------------------------------------------------------------------------

    @staticmethod
    def _parse_course_html(html: str, page: int, display: int) -> tuple[dict, list[tuple[str, str | None]]]:
        soup = BeautifulSoup(html, "html.parser")
        total_count = collection_total(soup)
        container = soup.select_one(".collection.list")
        if container is None:
            raise KULibrarySearchError("강의수업자료의 결과 목록을 찾지 못했습니다.")

        items = []
        ctypes: list[tuple[str, str | None]] = []
        for card in container.select(".collection-item.book"):
            cid, ctype = detail_link(card.select_one(".item-title h4 a[href]"))
            ctypes.append((cid, ctype))
            course = text(card.select_one(".item-count .item-paper-type"))
            professor = text(card.select_one(".item-count .item-author"))
            department = text(card.select_one(".item-count .item-pub.search-department"))
            items.append({
                "cid": cid,
                "title": text(card.select_one(".item-title h4 a[href]")),
                "course": course or None,
                "professor": professor or None,
                "department": department or None,
            })
        if not items and (page - 1) * display < total_count:
            raise KULibrarySearchError("강의수업자료 결과 HTML을 해석하지 못했습니다.")
        return {
            "total_count": total_count,
            "items": items,
        }, ctypes

    async def _search_course_books(
        self, kind: str, query: str, *, field: str, page: int,
        display: int, sortkey: str, sortorder: str,
    ) -> dict:
        validate_page_display(page, display)
        require_option(field, self._COURSE_FIELDS, "검색 필드")
        require_option(sortkey, self._COURSE_SORT_KEYS, "정렬 키")
        require_option(sortorder, self._SORT_ORDERS, "정렬 방향")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("검색어는 비어 있을 수 없습니다.")
        params = {
            "fi1": field, "q1": query.strip(),
            "sortkey": sortkey, "sortorder": sortorder,
            "pg": page, "display": display,
        }
        response = await self._site.public_session._request("GET", self._COURSE_PATHS[kind], params=params)
        if response.is_redirect:
            raise KULibrarySearchError("강의수업자료 검색 응답이 리다이렉트되었습니다.")
        result, ctypes = self._parse_course_html(response.text, page, display)
        for cid, ctype in ctypes:
            self._cache.put_ctype(cid, ctype)
        return result

    async def search_designated_books(
        self, query: str, *, field: str = "all", page: int = 1,
        display: int = 12, sortkey: str = "", sortorder: str = "",
    ) -> dict:
        """지정도서 검색(읽기 전용)."""
        return await self._search_course_books(
            "designated", query, field=field, page=page, display=display,
            sortkey=sortkey, sortorder=sortorder,
        )

    async def search_reference_books(
        self, query: str, *, field: str = "all", page: int = 1,
        display: int = 12, sortkey: str = "", sortorder: str = "",
    ) -> dict:
        """참고도서 검색(읽기 전용)."""
        return await self._search_course_books(
            "reference", query, field=field, page=page, display=display,
            sortkey=sortkey, sortorder=sortorder,
        )

    # -------------------------------------------------------------------------
    # 전자저널 · 전자책/이러닝
    # -------------------------------------------------------------------------

    @classmethod
    def _facet_params(
        cls, kind: str, subject: tuple[str, str] | list[str] | None,
        material_type: str | None, database: tuple[str, str] | list[str] | None,
    ) -> dict[str, str]:
        """값과 데이터 식별자를 분리하지 않는다 (각 facet-data/facet-id 대응)."""
        params = {}
        if subject is not None:
            if (
                not isinstance(subject, (tuple, list)) or len(subject) != 2
                or not all(isinstance(v, str) and v.strip() for v in subject)
            ):
                raise ValueError("subject는 (facet-data, facet-id) 문자열 쌍이어야 합니다.")
            params.update({
                "lmt1": subject[0], "lmt1_caption": "주제분류", "lmt1_id": subject[1],
            })
        if material_type is not None:
            require_option(material_type, cls._ELECTRONIC_TYPES[kind], "자료유형")
            # 실제 HTML은 자료유형 facet-id가 facet-data와 일치한다.
            params.update({
                "lmt2": material_type, "lmt2_caption": "자료유형", "lmt2_id": material_type,
            })
        if database is not None:
            if (
                not isinstance(database, (tuple, list)) or len(database) != 2
                or not all(isinstance(v, str) and v.strip() for v in database)
            ):
                raise ValueError("database는 (facet-data, facet-id) 문자열 쌍이어야 합니다.")
            params.update({
                "lmt3": database[0], "lmt3_caption": "데이터베이스", "lmt3_id": database[1],
            })
        return params

    @staticmethod
    def _parse_electronic_html(
        html: str, page: int, display: int, kind: str,
        facet_options: str = "",
    ) -> dict:
        soup = BeautifulSoup(html, "html.parser")
        header = soup.select_one(".facets-header")
        match = re.search(r"총\s*([0-9][0-9,]*)\s*건", text(header))
        if not match:
            raise KULibrarySearchError("전자자료 검색 결과의 전체 건수를 해석하지 못했습니다.")
        total_count = int(match.group(1).replace(",", ""))
        container = soup.select_one(".items.list")
        if container is None:
            raise KULibrarySearchError("전자자료 검색 결과 목록을 찾지 못했습니다.")
        items = []
        for card in container.select(".item.book"):
            a = card.select_one(".item-title h4 a.view-detail-toggle")
            if a is None:
                raise KULibrarySearchError("전자자료 제목 영역이 없습니다.")
            # 접기/펼치기 아이콘의 문자열은 제목의 일부가 아니다.
            title_node = BeautifulSoup(str(a), "html.parser")
            for icon in title_node.select("i.material-icons"):
                icon.decompose()
            title = text(title_node.select_one("a"))
            if not title:
                raise KULibrarySearchError("전자자료 제목을 해석하지 못했습니다.")

            detail: dict[str, list[str]] = {}
            for row in card.select('[id^="item-detail-"] .item-detail-content-row'):
                key = text(row.select_one(".item-type"))
                value = text(row.select_one(".item-pub"))
                if key:
                    detail.setdefault(key, []).append(value)

            providers = []
            for block in card.select(".item-meta > .item-pub"):
                a_provider = block.select_one("a[href]")
                if a_provider is None:
                    continue
                href = urljoin(f"https://{LIBRARY_HOST}/", str(a_provider["href"]))
                parsed = urlparse(href)
                if parsed.scheme != "https" or parsed.username or parsed.password:
                    raise KULibrarySearchError("전자자료 제공처 링크 형식이 올바르지 않습니다.")
                coverage = text(block.select_one('[title="원문제공기간"]'))
                providers.append({
                    "name": text(a_provider),
                    "coverage": coverage or None,
                    "url": href,
                })

            info = {
                "title": title,
                "material_type": text(card.select_one(".item-meta > .item-type")) or None,
                "publisher": (detail.get("출판사") or [None])[0]
                or text(card.select_one('[id^="item-brief-"] .item-pub')) or None,
                "subjects": (detail.get("주제분류") or [None])[0],
                "providers": providers,
            }
            if kind == "ejournal":
                peer_value = (detail.get("학술저널") or [None])[0]
                info.update({
                    "issn": (detail.get("ISSN") or [None])[0] or (a.get("issn-val") or None),
                    "peer_reviewed": True if peer_value == "Peer Reviewed" else None,
                    "frequency": (detail.get("발행주기") or [None])[0],
                })
            else:
                isbn_values = str(a.get("isbn-val") or "")
                info.update({
                    "isbn": [v for v in isbn_values.split("|") if v],
                    "authors": (detail.get("저자") or [None])[0],
                })
            items.append(info)
        if not items and (page - 1) * display < total_count:
            raise KULibrarySearchError("전자자료 검색 결과 HTML 구조를 해석하지 못했습니다.")
        result: dict = {
            "total_count": total_count,
            "items": items,
        }
        if facet_options:
            parameter = {
                "subject": "lmt1", "material_type": "lmt2", "database": "lmt3",
            }[facet_options]
            result["facet_options"] = [
                {"value": str(link["facet-data"]), "id": str(link["facet-id"])}
                for link in soup.select(f'.link-facet-item[facet-param="{parameter}"][facet-data][facet-id]')
            ]
        return result

    async def _search_electronic_catalog(
        self, kind: str, query: str, *, field: str, page: int, display: int,
        sort: str, letter: str, subject: tuple[str, str] | list[str] | None,
        material_type: str | None, database: tuple[str, str] | list[str] | None,
        facet_options: str,
    ) -> dict:
        validate_page_display(page, display)
        require_option(facet_options, frozenset({"", "subject", "material_type", "database"}), "패싯 조회")
        require_option(field, self._ELECTRONIC_FIELDS[kind], "검색 필드")
        require_option(sort, self._ELECTRONIC_SORT, "정렬 기준")
        require_option(letter, self._LETTERS, "초성")
        if not isinstance(query, str):
            raise ValueError("검색어는 문자열이어야 합니다.")
        if query.strip() and letter:
            raise ValueError("키워드 검색과 초성 탐색은 동시에 사용할 수 없습니다.")
        # 페이지가 실제 GET으로 전송하는 hidden 7개 + 선택된 패싯만 전송.
        params = {
            "fi1": field, "q1": query.strip(), "pg": page, "display": display,
            "sort": sort, "sortorder": "", "let": letter,
        }
        params.update(self._facet_params(kind, subject, material_type, database))
        response = await self._site.public_session._request("GET", self._ELECTRONIC_PATHS[kind], params=params)
        if response.is_redirect:
            raise KULibrarySearchError("전자자료 검색 응답이 리다이렉트되었습니다.")
        return self._parse_electronic_html(
            response.text, page, display, kind, facet_options,
        )

    async def search_ejournals(
        self, query: str = "", *, field: str = "keyword", page: int = 1,
        display: int = 10, sort: str = "relevance", letter: str = "",
        subject: tuple[str, str] | list[str] | None = None, material_type: str | None = None,
        database: tuple[str, str] | list[str] | None = None, facet_options: str = "",
    ) -> dict:
        """전자저널 목록/검색(원문 접근 없음)."""
        return await self._search_electronic_catalog(
            "ejournal", query, field=field, page=page, display=display,
            sort=sort, letter=letter, subject=subject,
            material_type=material_type, database=database,
            facet_options=facet_options,
        )

    async def search_ebooks(
        self, query: str = "", *, field: str = "keyword", page: int = 1,
        display: int = 10, sort: str = "relevance", letter: str = "",
        subject: tuple[str, str] | list[str] | None = None, material_type: str | None = None,
        database: tuple[str, str] | list[str] | None = None, facet_options: str = "",
    ) -> dict:
        """전자책·이러닝 목록/검색(원문 접근 없음)."""
        return await self._search_electronic_catalog(
            "ebook", query, field=field, page=page, display=display,
            sort=sort, letter=letter, subject=subject,
            material_type=material_type, database=database,
            facet_options=facet_options,
        )

    # -------------------------------------------------------------------------
    # 데이터베이스: HTML에 내장된 JSON의 로컬 필터
    # -------------------------------------------------------------------------

    @staticmethod
    def _database_records(html: str) -> list[dict]:
        soup = BeautifulSoup(html, "html.parser")
        matches = []
        for script in soup.select("script"):
            src = script.string or ""
            match = re.search(r"\bconst\s+dbJson\s*=\s*", src)
            if match:
                matches.append((src, match.end()))
        if len(matches) != 1:
            raise KULibrarySearchError("DB 내장 JSON 데이터 정의를 유일하게 찾지 못했습니다.")
        src, pos = matches[0]
        try:
            obj, _ = json.JSONDecoder().raw_decode(src[pos:].lstrip())
        except (ValueError, TypeError) as exc:
            raise KULibrarySearchError("DB 내장 JSON을 해석하지 못했습니다.") from exc
        if (
            not isinstance(obj, dict) or obj.get("message") != "success"
            or isinstance(obj.get("totalRecords"), bool)
            or not isinstance(obj.get("totalRecords"), int)
            or not isinstance(obj.get("records"), list)
            or obj["totalRecords"] != len(obj["records"])
        ):
            raise KULibrarySearchError("DB 내장 JSON 건수 또는 응답 규격이 올바르지 않습니다.")
        for record in obj["records"]:
            if not isinstance(record, dict):
                raise KULibrarySearchError("DB 레코드가 객체가 아닙니다.")
            if not all(isinstance(record.get(k), str) and record[k] for k in ("dbId", "dbName")):
                raise KULibrarySearchError("DB 레코드의 식별자나 이름이 없습니다.")
            for k in ("dbAltName", "dbTypeId", "dbType", "dbSubjectCode", "dbSubject"):
                if not isinstance(record.get(k), list):
                    raise KULibrarySearchError(f"DB 레코드의 {k} 타입이 올바르지 않습니다.")
        return obj["records"]

    @classmethod
    def _parse_database_html(
        cls, html: str, query: str, field: str,
        db_type: str, subject_code: str, initial: str, page: int, display: int,
        include_filter_options: bool = False,
    ) -> dict:
        records = cls._database_records(html)
        needle = query.casefold()

        matched = []
        for record in records:
            if db_type and db_type not in record["dbTypeId"]:
                continue
            if subject_code and subject_code not in record["dbSubjectCode"]:
                continue
            if initial != "all":
                db_initial = record.get("dbInitial") or ""
                if initial == "etc":
                    if re.match(r"^[가-하A-Z]", db_initial):
                        continue
                elif db_initial != initial:
                    continue
            if needle:
                candidates = {
                    "DB": [record.get("dbName"), *(record.get("dbAltName") or [])],
                    "SU": record.get("dbSubject") or [],
                    "PR": [record.get("dbProvider")],
                    "AB": [record.get("dbDesc1")],
                }
                values = candidates.get(field) if field else [v for group in candidates.values() for v in group]
                if not any(needle in str(v).casefold() for v in values if v is not None):
                    continue
            matched.append({
                "name": record["dbName"],
                "alternate_names": record["dbAltName"],
                "types": record["dbType"],
                "subjects": record["dbSubject"],
                "provider": record.get("dbProvider"),
                "description": record.get("dbDesc1"),
                "url": record.get("dbURL"),
            })
        result: dict = {
            "total_count": len(matched),
            "items": matched[(page - 1) * display:page * display],
        }
        if include_filter_options:
            soup = BeautifulSoup(html, "html.parser")
            result["filter_options"] = {
                "db_types": [
                    {"value": str(e["data-dbtype"]), "label": text(e)}
                    for e in soup.select(".content-header-bar .sel-db-type[data-dbtype]")
                ],
                "subjects": [
                    {"value": str(e["data-subjectid"]), "label": text(e)}
                    for e in soup.select(".content-header-subject .sel-db-subject[data-subjectid]")
                ],
                "initials": [
                    {"value": str(e["data-char"]), "label": text(e)}
                    for e in soup.select(".submit-a2z[data-char]")
                ],
            }
        return result

    async def search_databases(
        self, query: str = "", *, field: str = "", db_type: str = "",
        subject_code: str = "", initial: str = "all",
        page: int = 1, display: int = 20, include_filter_options: bool = False,
    ) -> dict:
        """학술 DB 검색: HTML 1회 GET 후 내장 dbJson 필터."""
        validate_page_display(page, display)
        require_option(field, self._DATABASE_FIELDS, "DB 검색 필드")
        require_option(db_type, self._DATABASE_TYPE_IDS, "DB 자료유형")
        require_option(subject_code, self._DATABASE_SUBJECT_CODES, "DB 주제 코드")
        require_option(initial, self._DATABASE_INITIALS, "DB 초성")
        if not isinstance(query, str):
            raise ValueError("검색어는 문자열이어야 합니다.")
        response = await self._site.public_session._request("GET", self.DATABASE_PATH)
        if response.is_redirect:
            raise KULibrarySearchError("DB 목록 응답이 리다이렉트되었습니다.")
        return self._parse_database_html(
            response.text, query.strip(), field,
            db_type, subject_code, initial, page, display, include_filter_options,
        )

    # -------------------------------------------------------------------------
    # 신착 · 인기 · 베스트 대출도서
    # -------------------------------------------------------------------------

    @staticmethod
    def _parse_collection_html(html: str, page: int, display: int) -> tuple[dict, list[tuple[str, str | None]]]:
        soup = BeautifulSoup(html, "html.parser")
        total_count = collection_total(soup)
        container = soup.select_one(".collection.list")
        if container is None:
            raise KULibrarySearchError("컬렉션 도서 목록을 찾지 못했습니다.")
        items = []
        ctypes: list[tuple[str, str | None]] = []
        for card in container.select(".collection-item.book"):
            a = card.select_one(".item-title h4 a[href]")
            cid, ctype = detail_link(a)
            ctypes.append((cid, ctype))
            pub = text(card.select_one(".item-meta > .item-pub"))
            year_match = re.search(r"\((\d{4})\)\s*$", pub)
            rank = text(card.select_one(".item-ranking"))
            items.append({
                "cid": cid,
                "title": text(a),
                "author": text(card.select_one(".item-meta > .item-author")) or None,
                "publisher": pub[:year_match.start()].strip() if year_match else pub or None,
                "year": int(year_match.group(1)) if year_match and year_match.group(1).isascii() else None,
                "rank": int(rank) if rank.isascii() and rank.isdigit() else None,
            })
        if not items and (page - 1) * display < total_count:
            raise KULibrarySearchError("컬렉션 도서 결과 HTML을 해석하지 못했습니다.")
        return {
            "total_count": total_count,
            "items": items,
        }, ctypes

    async def _get_collection_books(
        self, kind: str, *, query: str, field: str,
        category: str, page: int, display: int,
    ) -> dict:
        validate_page_display(page, display)
        require_option(category, self._COLLECTION_CATEGORIES, "컬렉션 주제")
        require_option(field, self._COLLECTION_FIELDS, "검색 필드")
        if not isinstance(query, str):
            raise ValueError("검색어는 문자열이어야 합니다.")
        query = query.strip()
        if kind not in self._COLLECTION_KINDS:
            raise ValueError("지원하지 않는 컬렉션입니다.")
        path = f"/datause/collection/{kind}/{category}/"
        params = {
            "fi1": field if query else "", "q1": query,
            "sortkey": "", "sortorder": "",  # 사이트 기본 정렬 그대로 유지
            "pg": page, "display": display, "deptcode": "",
        }
        response = await self._site.public_session._request("GET", path, params=params)
        if response.is_redirect:
            raise KULibrarySearchError("컬렉션 검색 응답이 리다이렉트되었습니다.")
        result, ctypes = self._parse_collection_html(response.text, page, display)
        for cid, ctype in ctypes:
            self._cache.put_ctype(cid, ctype)
        return result

    async def get_new_books(
        self, *, query: str = "", field: str = "TI", category: str = "total",
        page: int = 1, display: int = 12,
    ) -> dict:
        """신착도서 목록."""
        return await self._get_collection_books(
            "new", query=query, field=field, category=category, page=page, display=display,
        )

    async def get_popular_books(
        self, *, query: str = "", field: str = "TI", category: str = "total",
        page: int = 1, display: int = 12,
    ) -> dict:
        """인기도서 목록."""
        return await self._get_collection_books(
            "pop", query=query, field=field, category=category, page=page, display=display,
        )

    async def get_most_borrowed_books(
        self, *, query: str = "", field: str = "TI", category: str = "total",
        page: int = 1, display: int = 12,
    ) -> dict:
        """베스트 대출도서(최다 대출 도서) 목록."""
        return await self._get_collection_books(
            "best", query=query, field=field, category=category, page=page, display=display,
        )
