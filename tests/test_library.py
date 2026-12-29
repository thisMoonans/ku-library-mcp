"""도서관·열람실 HTML/JSON 파서, BookCache, 좌석배치도 렌더러 오프라인 단위 테스트."""

from __future__ import annotations

import base64
import io
import json
import unittest

from PIL import Image

from ku_library import (
    KULibrary,
    KULibraryDetailError,
    KULibraryReadingRoomError,
    KULibraryReservationError,
    KULibrarySimpleLoanError,
)
from ku_library.library.cache import BookCache, CachedHoldingKeys
from ku_library.library.catalog import CatalogService
from ku_library.library.detail import BookDetailService
from ku_library.library.loans import LoanService
from ku_library.library.notices import NoticeService
from ku_library.library.reading_rooms import ReadingRoomService
from ku_library.library.reservations import BookReservationService
from ku_library.library.seat_map import SeatMapRenderer
from ku_library.library.simple_loans import SimpleLoanService


class BookCacheTests(unittest.TestCase):
    def test_put_copy_and_partial_invalidate(self) -> None:
        cache = BookCache()
        cache.put_ctype("12345", "1")
        entry = cache.get("12345")
        self.assertIsNotNone(entry)
        entry.title = "테스트 도서"
        entry.detail_sections = {
            "기본정보": {"저자": "홍길동"},
            "소장정보": [{"id": 1, "location": "중앙도서관"}],
        }
        entry.holdings = [
            CachedHoldingKeys(
                reserve_accessno="1001",
                reserve_mainno="2002",
                simple_loan_accessno="1001",
                simple_loan_mainno="2002",
                simple_loan_location="0001",
            )
        ]

        self.assertEqual(cache.get_reservation_keys("12345", 1), ("1001", "2002"))
        self.assertEqual(cache.get_simple_loan_keys("12345", 1), ("1001", "2002", "0001"))

        clone = BookCache()
        clone.copy_from(cache)
        self.assertEqual(clone.get_reservation_keys("12345", 1), ("1001", "2002"))

        cache.invalidate_detail("12345")
        entry_after = cache.get("12345")
        self.assertIn("기본정보", entry_after.detail_sections)
        self.assertNotIn("소장정보", entry_after.detail_sections)
        with self.assertRaises(KULibraryReservationError) as r_ctx:
            cache.get_reservation_keys("12345", 1)
        self.assertEqual(r_ctx.exception.code, "NOT_CACHED")
        with self.assertRaises(KULibrarySimpleLoanError) as s_ctx:
            cache.get_simple_loan_keys("12345", 1)
        self.assertEqual(s_ctx.exception.code, "NOT_CACHED")

    def test_unavailable_holding_keys(self) -> None:
        cache = BookCache()
        cache.put_ctype("999", "1")
        cache.get("999").holdings = [CachedHoldingKeys()]
        with self.assertRaises(KULibraryReservationError) as r_ctx:
            cache.get_reservation_keys("999", 1)
        self.assertEqual(r_ctx.exception.code, "UNAVAILABLE")
        with self.assertRaises(KULibrarySimpleLoanError) as s_ctx:
            cache.get_simple_loan_keys("999", 1)
        self.assertEqual(s_ctx.exception.code, "UNAVAILABLE")


class CatalogAndDetailParserTests(unittest.TestCase):
    def test_parse_search_books_html(self) -> None:
        html = """
        <div class="facets-header">검색결과 총 42건</div>
        <div class="items list">
          <div class="item book">
            <div class="item-title"><h4><a href="/detail/?cid=1001&ctype=1">파이썬 입문</a></h4></div>
            <div class="item-author">김고대</div>
            <div class="item-pub">한빛미디어 (2024)</div>
            <div class="item-type">단행본 / 대출 <span class="number">15</span></div>
            <div class="item-loc">
              <span class="item-loc-trigger">전체</span>
              <span class="item-loc-trigger">중앙도서관</span>
              <span class="item-loc-trigger">과학도서관</span>
            </div>
          </div>
        </div>
        """
        result, ctypes = CatalogService._parse_search_html(html, page=1, display=20)
        self.assertEqual(result["total_count"], 42)
        self.assertEqual(result["pg_max"], 3)
        self.assertEqual(ctypes, [("1001", "1")])
        book = result["items"][0]
        self.assertEqual(book["cid"], "1001")
        self.assertEqual(book["title"], "파이썬 입문")
        self.assertEqual(book["publisher"], "한빛미디어")
        self.assertEqual(book["year"], 2024)
        self.assertEqual(book["loan_count"], 15)
        self.assertEqual(book["libraries"], ["중앙도서관", "과학도서관"])

    def test_parse_database_html(self) -> None:
        db_obj = {
            "message": "success",
            "totalRecords": 2,
            "records": [
                {
                    "dbId": "db1",
                    "dbName": "IEEE Xplore",
                    "dbAltName": ["IEEE"],
                    "dbTypeId": ["t1"],
                    "dbType": ["학술DB"],
                    "dbSubjectCode": ["100100"],
                    "dbSubject": ["공학"],
                    "dbInitial": "I",
                    "dbProvider": "IEEE",
                    "dbDesc1": "전자공학 논문 DB",
                    "dbURL": "https://ieeexplore.ieee.org/",
                },
                {
                    "dbId": "db2",
                    "dbName": "DBpia",
                    "dbAltName": [],
                    "dbTypeId": ["t1"],
                    "dbType": ["학술DB"],
                    "dbSubjectCode": ["100200"],
                    "dbSubject": ["인문"],
                    "dbInitial": "D",
                    "dbProvider": "누리미디어",
                    "dbDesc1": "국내 학술지",
                    "dbURL": "https://www.dbpia.co.kr/",
                },
            ],
        }
        html = f"<script>const dbJson = {json.dumps(db_obj, ensure_ascii=False)};</script>"
        result = CatalogService._parse_database_html(
            html, query="IEEE", field="DB", db_type="", subject_code="",
            initial="all", page=1, display=20, include_filter_options=False,
        )
        self.assertEqual(result["total_count"], 1)
        self.assertEqual(result["items"][0]["name"], "IEEE Xplore")

    def test_parse_detail_and_cached_lookup(self) -> None:
        html = """
        <div class="item-detail">
          <div class="item-title"><h2>알고리즘 개론 <span class="item-meta-value">단행본</span></h2></div>
          <div class="item-meta">
            <div class="d-lg-flex">
              <div class="item-meta-key">저자</div>
              <div class="item-meta-value">CLRS</div>
            </div>
          </div>
        </div>
        <div class="item-overview-info">
          <div class="item-overview-info-block">
            <h4>목차</h4>
            <div class="item-overview-info-block-body"><div class="inner-area"><pre>1장 기초\n2장 정렬</pre></div></div>
          </div>
        </div>
        <div id="locs-1">
          <table><tbody>
            <tr>
              <td>1</td>
              <td>중앙도서관</td>
              <td>005.1 A12</td>
              <td>EM001234 (3회 대출)</td>
              <td>대출중</td>
              <td>2026-12-31</td>
              <td><a href="javascript:userRequest('reserve','111','222','333')">예약가능(1명 예약중)</a></td>
              <td><a href="javascript:userRequest('brief','111','222','0001')">간편대출</a></td>
            </tr>
          </tbody></table>
        </div>
        """
        title, meta, details, records = BookDetailService._parse_detail_sections(html)
        self.assertEqual(title, "알고리즘 개론")
        self.assertEqual(meta["저자"], "CLRS")
        self.assertEqual(details["목차"], "1장 기초\n2장 정렬")
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0].item["can_reserve"])
        self.assertEqual(records[0].item["reservation_count"], 1)
        self.assertTrue(records[0].item["can_simple_loan"])
        self.assertEqual(records[0].keys.reserve_accessno, "111")
        self.assertEqual(records[0].keys.simple_loan_location, "0001")

        lib = KULibrary()
        lib._book_cache.put_ctype("555", "1")
        entry = lib._book_cache.get("555")
        entry.title = title
        entry.detail_sections = {"기본정보": meta, "목차": details["목차"]}
        got = lib.details.get_book_detail("555", ["목차"])
        self.assertEqual(got["title"], "알고리즘 개론")
        self.assertEqual(got["data"]["목차"], "1장 기초\n2장 정렬")
        with self.assertRaises(KULibraryDetailError) as ctx:
            lib.details.get_book_detail("555", ["없는항목"])
        self.assertEqual(ctx.exception.code, "NOT_CACHED")


class MyLibraryParserTests(unittest.TestCase):
    def test_parse_loans_and_changes(self) -> None:
        html = """
        <div class="kboard-total-count">전체 1</div>
        <table>
          <thead><tr><th class="kboard-list-status-10">상태</th></tr></thead>
          <tbody>
            <tr>
              <td class="kboard-list-no-9">005.1 P12</td>
              <td class="kboard-list-no-9">EM900001</td>
              <td class="kboard-list-title"><a href="/detail/?cid=10&ctype=1">클린 코드 / 로버트 마틴</a></td>
              <td class="kboard-list-location-9">중앙도서관</td>
              <td class="kboard-list-date">2026-12-01</td>
              <td class="kboard-list-date">2026-12-15</td>
              <td class="kboard-list-count-3">0</td>
              <td class="kboard-list-status-10"><a class="exec-api-procedure" data-no="LN123">연장</a></td>
            </tr>
          </tbody>
        </table>
        """
        _, total, before = LoanService._parse_loans_html(html)
        self.assertEqual(total, 1)
        self.assertEqual(before[0].item["registration_number"], "EM900001")
        self.assertTrue(before[0].item["can_renew"])
        self.assertEqual(before[0].data_no, "LN123")

        after_html = html.replace("2026-12-15", "2026-12-29").replace(">0<", ">1<")
        _, _, after = LoanService._parse_loans_html(after_html)
        changes = LoanService._loan_changes(before, after)
        self.assertEqual(changes[0]["status"], "renewed")
        self.assertEqual(changes[0]["due_date"], "2026-12-29")

    def test_parse_reservation_modal_and_list(self) -> None:
        modal = """
        <script>
          var url = "/book-reserve/?cmd=request&apikey=SECRET_KEY&accessno=111&mainno=222";
        </script>
        """
        self.assertEqual(
            BookReservationService._parse_reserve_modal_apikey(modal, "111", "222"),
            "SECRET_KEY",
        )

        list_html = """
        <div class="entry-content reservation-list">
          <div class="kboard-total-count">전체 1</div>
          <div class="kboard-list"><table><tbody>
            <tr>
              <td class="kboard-list-title"><a href="/detail/?cid=77&ctype=1">컴퓨터 구조 / 패터슨</a></td>
              <td class="kboard-list-location-9">과학도서관</td>
              <td class="kboard-list-no-9">004.2 P11</td>
              <td class="kboard-list-date">2026-12-20</td>
              <td class="kboard-list-date">-</td>
              <td class="kboard-list-date">-</td>
              <td class="kboard-list-priority-4">1</td>
              <td class="kboard-list-status-4">예약중</td>
              <td class="kboard-list-function"><a class="exec-api-procedure" data-no="R99">취소</a></td>
            </tr>
          </tbody></table></div>
        </div>
        """
        _, total, recs = BookReservationService._parse_reservations_html(list_html)
        self.assertEqual(total, 1)
        self.assertEqual(recs[0].item["title"], "컴퓨터 구조")
        self.assertEqual(recs[0].item["rank"], 1)
        self.assertTrue(recs[0].item["can_cancel"])
        self.assertEqual(recs[0].data_no, "R99")

    def test_parse_simple_loan_modal_and_notices(self) -> None:
        modal = """
        <input type="radio" id="loc2" name="receive_location_code" value="0002" />
        <label for="loc2">중앙도서관 스마트대출반납기</label>
        <input type="radio" id="loc3" name="receive_location_code" value="0003" disabled />
        <script>
          var url = "/loan-request-brief/?cmd=request&apikey=SL_KEY&accessno=11&mainno=22";
        </script>
        """
        key, opts = SimpleLoanService._parse_simple_loan_modal(modal, "11", "22")
        self.assertEqual(key, "SL_KEY")
        self.assertEqual(opts, {"0002": "중앙도서관 스마트대출반납기"})

        notice_html = """
        <div class="entry-content private-notice">
          <div class="kboard-total-count">전체 2</div>
          <div class="kboard-list"><table><tbody>
            <tr>
              <td class="kboard-list-title"><a href="/notice/1">예약도서 도착 안내</a></td>
              <td class="kboard-list-date">2026-12-27</td>
              <td class="kboard-list-date">-</td>
            </tr>
            <tr>
              <td class="kboard-list-title"><a href="/notice/2">반납 예정 안내</a></td>
              <td class="kboard-list-date">2026-12-20</td>
              <td class="kboard-list-date">2026-12-21</td>
            </tr>
          </tbody></table></div>
        </div>
        """
        _, total, items = NoticeService._parse_private_notices_html(notice_html)
        self.assertEqual(total, 2)
        self.assertIsNone(items[0]["read_date"])
        self.assertEqual(items[1]["read_date"], "2026-12-21")


class ReadingRoomAndSeatMapTests(unittest.TestCase):
    def test_parse_room_summary(self) -> None:
        parsed = ReadingRoomService._parse_room({
            "code": 101,
            "name": "제1열람실",
            "available": 100,
            "inUse": 35,
            "noteBookYN": "Y",
            "startTm": "0600",
            "endTm": "2300",
            "maxMi": 240,
            "dayOff": "",
        })
        self.assertEqual(parsed["room_code"], 101)
        self.assertEqual(parsed["available_seats"], 65)
        self.assertTrue(parsed["notebook_allowed"])
        self.assertEqual(parsed["open_time"], "06:00")
        self.assertEqual(parsed["close_time"], "23:00")

        with self.assertRaises(KULibraryReadingRoomError) as ctx_bool:
            ReadingRoomService._parse_room({"code": True, "name": "bad"})
        self.assertEqual(ctx_bool.exception.code, "PARSE_ERROR")

        with self.assertRaises(KULibraryReadingRoomError) as ctx_num:
            ReadingRoomService._parse_room({"code": 1, "available": "N/A"})
        self.assertEqual(ctx_num.exception.code, "PARSE_ERROR")

    def test_seat_map_renderer_produces_valid_jpegs(self) -> None:
        raw_seats = [
            {"code": 1, "name": "1", "xpos": 100, "ypos": 100, "width": 60, "height": 42, "state": 0},
            {
                "code": 2, "name": "2", "xpos": 200, "ypos": 100, "width": 60, "height": 42,
                "state": 1, "seatTime": {"expireTime": 1798444800000},
            },
        ]
        b64_map = SeatMapRenderer.render_seat_map_jpeg(raw_seats, None)
        img = Image.open(io.BytesIO(base64.b64decode(b64_map)))
        self.assertEqual(img.format, "JPEG")
        self.assertGreater(img.width, 0)

        # 투명 PNG 미니맵을 흰 배경 RGB JPEG로 정규화
        rgba_buf = io.BytesIO()
        Image.new("RGBA", (120, 80), (0, 128, 255, 128)).save(rgba_buf, format="PNG")
        b64_mini = SeatMapRenderer.normalize_minimap_jpeg(rgba_buf.getvalue())
        self.assertIsNotNone(b64_mini)
        mini = Image.open(io.BytesIO(base64.b64decode(b64_mini)))
        self.assertEqual(mini.format, "JPEG")
        self.assertEqual(mini.mode, "RGB")


if __name__ == "__main__":
    unittest.main()
