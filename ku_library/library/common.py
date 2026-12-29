"""도서관 도메인 서비스들이 공유하는 상수, 검증, HTML 파싱 및 apitools 호출 유틸."""

from __future__ import annotations

import re
from datetime import date
from urllib.parse import parse_qs, urljoin, urlparse

from bs4 import BeautifulSoup, Tag

from ..auth import KURateLimitError, KUSession
from .errors import KULibraryLoanError, KULibrarySearchError

LIBRARY_HOST = "library.korea.ac.kr"
CID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CTYPE_RE = re.compile(r"^[A-Za-z0-9_-]{1,16}$")
NUMERIC_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_PG_MAX_RE = re.compile(r"\bvar\s+pg_max\s*=\s*(\d+)\s*;")


def text(node: Tag | None) -> str:
    return re.sub(r"\s+", " ", node.get_text(" ", strip=False)).strip() if node else ""


def validate_page_display(page: int, display: int) -> None:
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("페이지 번호는 1 이상의 정수여야 합니다.")
    if isinstance(display, bool) or not isinstance(display, int) or display < 1:
        raise ValueError("표시 개수는 1 이상의 정수여야 합니다.")


def validate_my_list_params(
    page: int,
    display: int,
    allowed_displays: tuple[int, ...],
    from_date: str | None,
    to_date: str | None,
) -> tuple[str, str]:
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("페이지 번호는 1 이상이어야 합니다.")
    if isinstance(display, bool) or not isinstance(display, int) or display not in allowed_displays:
        opts = ", ".join(str(n) for n in allowed_displays)
        raise ValueError(f"표시 개수는 {opts} 중 하나여야 합니다.")
    f_dt = (from_date or "").strip()
    t_dt = (to_date or "").strip()
    for dt_val in (f_dt, t_dt):
        if dt_val:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", dt_val):
                raise ValueError("날짜 형식은 YYYY-MM-DD여야 합니다.")
            try:
                date.fromisoformat(dt_val)
            except ValueError:
                raise ValueError("유효하지 않은 날짜입니다.") from None
    if f_dt and t_dt and f_dt > t_dt:
        raise ValueError("시작 일자는 종료 일자보다 이후일 수 없습니다.")
    return f_dt, t_dt


def require_option(value: str, options: frozenset[str], label: str) -> None:
    if not isinstance(value, str) or value not in options:
        raise ValueError(f"지원하지 않는 {label} 값입니다.")


def detail_link(node: Tag | None) -> tuple[str, str | None]:
    if node is None or not text(node):
        raise KULibrarySearchError("자료 제목 또는 상세 링크를 찾지 못했습니다.")
    detail_url = urljoin(f"https://{LIBRARY_HOST}", str(node.get("href", "")))
    parsed = urlparse(detail_url)
    if (
        parsed.scheme != "https" or parsed.netloc != LIBRARY_HOST
        or parsed.path != "/detail/" or parsed.fragment
    ):
        raise KULibrarySearchError("자료 상세 링크가 허용된 경로가 아닙니다.")
    query = parse_qs(parsed.query)
    ids = query.get("cid", [])
    if len(ids) != 1 or not ids[0]:
        raise KULibrarySearchError("자료 식별자(cid)를 해석하지 못했습니다.")
    ctypes = query.get("ctype", [])
    ctype = ctypes[0] if len(ctypes) == 1 else None
    return ids[0], ctype


def collection_total(soup: BeautifulSoup) -> int:
    header = soup.select_one(".items-header .item-count")
    if header is None:
        raise KULibrarySearchError("컬렉션 검색 결과의 전체 건수 영역이 없습니다.")
    match = re.search(r"총\s*([0-9][0-9,]*)\s*건", text(header))
    if not match:
        raise KULibrarySearchError("컬렉션 검색 결과의 전체 건수를 해석하지 못했습니다.")
    return int(match.group(1).replace(",", ""))


def extract_pg_max(soup: BeautifulSoup, total: int, display: int) -> int:
    for script in soup.find_all("script"):
        src = script.string or script.get_text()
        if not src:
            continue
        match = _PG_MAX_RE.search(src)
        if match:
            val = int(match.group(1))
            if val >= 1:
                return val
    last_page = soup.select_one(".kboard-pagination .last-page[data-pageno]")
    if last_page is not None:
        raw = str(last_page.get("data-pageno", "")).strip()
        if raw.isascii() and raw.isdigit() and int(raw) >= 1:
            return int(raw)
    max_seen = 0
    for node in soup.select(".kboard-pagination [data-pageno]"):
        raw = str(node.get("data-pageno", "")).strip()
        if raw.isascii() and raw.isdigit():
            max_seen = max(max_seen, int(raw))
    if max_seen >= 1:
        return max_seen
    return max(1, (total + display - 1) // display)


def extract_apitools_access_key(
    soup: BeautifulSoup,
    *,
    section: str,
    directive: str,
    error_cls: type[RuntimeError],
    error_message: str,
    error_code: str | None = None,
) -> str:
    required_parts = ("/apitools/", "cmd=las", f"section={section}", f"directive={directive}", "param1=")
    keys: set[str] = set()
    for script in soup.select("script:not([src])"):
        source = script.get_text()
        if not all(part in source for part in required_parts):
            continue
        # 실제 페이지는 URL 문자열 끝에 accessKey를 포함한다. JS는 실행하지 않는다.
        for match in re.finditer(r'''[?&]accessKey=([^&\s"'<>]+)''', source):
            keys.update(parse_qs("accessKey=" + match.group(1)).get("accessKey", []))
    if len(keys) != 1 or not next(iter(keys), ""):
        if error_code is not None:
            raise error_cls(error_message, code=error_code)
        raise error_cls(error_message)
    return keys.pop()


def parse_content_blue_message(
    html: str,
    *,
    error_cls: type[RuntimeError],
    unconfirmed_code: str,
    label: str,
) -> str:
    soup = BeautifulSoup(html, "html.parser")
    box = soup.select_one(".content-blue")
    if box is None:
        raise error_cls(
            f"{label} 응답에서 결과 메시지를 찾지 못했습니다.",
            code=unconfirmed_code,
            submitted=True,
        )
    paragraphs = [text(p) for p in box.select("p") if text(p)]
    message = " ".join(paragraphs) if paragraphs else text(box)
    if not message:
        raise error_cls(
            f"{label} 응답 메시지가 비어 있습니다.",
            code=unconfirmed_code,
            submitted=True,
        )
    return message


async def call_apitools_json(
    session: KUSession,
    params: dict[str, str],
    *,
    referer: str,
    error_cls: type[RuntimeError],
    unconfirmed_code: str | None = None,
    label: str,
) -> tuple[dict, list[str]]:
    """/apitools/ 요청을 수행하고 허용된 동일 출처 /n2app/public/apitools/ 리다이렉트(최대 2회)를 따라가 JSON을 반환한다."""
    def _make_error(msg: str) -> RuntimeError:
        if unconfirmed_code is None:
            if issubclass(error_cls, KULibraryLoanError):
                return error_cls(msg, submitted=True)
            return error_cls(msg)
        return error_cls(msg, code=unconfirmed_code, submitted=True)

    secrets: list[str] = []
    # 첫 전송 전에 로컬 APILock에서 거절되면 서버에 제출되지 않은 상태이므로 그대로 전파한다.
    response = await session._request(
        "GET", "/apitools/", params=params, headers={"referer": referer}
    )
    hops = 0
    try:
        while response.is_redirect:
            hops += 1
            if hops > 2:
                raise _make_error(f"{label} 응답의 리다이렉트 횟수가 초과되었습니다.")
            loc = response.headers.get("location", "")
            target = response.url.join(loc)
            if (
                target.scheme != "https"
                or target.host != LIBRARY_HOST
                or target.port not in (None, 443)
                or target.userinfo
                or target.fragment
                or not (
                    target.path.startswith("/n2app/public/apitools/")
                    or target.path.startswith("/apitools/")
                )
            ):
                raise _make_error(f"{label} 응답이 허용되지 않은 경로로 리다이렉트되었습니다.")
            if target.query:
                for vals in parse_qs(target.query.decode("ascii", errors="ignore")).values():
                    for v in vals:
                        if len(v) >= 6:
                            secrets.append(v)
            response = await session._request("GET", target, headers={"referer": referer})
    except KURateLimitError:
        raise _make_error(f"{label} 리다이렉트 확인 중 요청 제한에 도달했습니다.") from None
    try:
        result = response.json()
    except ValueError:
        raise _make_error(f"{label} 응답이 JSON 형식이 아닙니다.") from None
    if (
        not isinstance(result, dict)
        or type(result.get("success")) not in (bool, int)
        or result["success"] not in (0, 1)
        or not isinstance(result.get("message"), str)
    ):
        raise _make_error(f"{label} 응답의 success/message 형식이 올바르지 않습니다.")
    return result, secrets
