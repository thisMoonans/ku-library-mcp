"""열람실 공개 좌석 현황·배치도 조회 서비스 (비로그인 읽기 전용)."""

from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from ..auth import APILock, KUCommunicationError, KURateLimitError, KUSession, KUSiteAuthError
from .errors import KULibraryReadingRoomError
from .seat_map import SeatMapRenderer

__all__ = ["ReadingRoomService"]

_KST = timezone(timedelta(hours=9))
_MAX_IMAGE_CACHE = 64


def _is_int(val: object) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _as_nonneg_int(val: object, *, field_name: str) -> int:
    if val is None or val == "":
        return 0
    if _is_int(val):
        return max(0, int(val))
    if isinstance(val, str) and val.strip().isascii() and val.strip().isdigit():
        return int(val.strip())
    raise KULibraryReadingRoomError(f"열람실 {field_name} 값을 해석하지 못했습니다.", code="PARSE_ERROR")


class ReadingRoomService:
    """고려대학교 도서관 열람실 공개 현황·좌석 배치도 조회 (비로그인 읽기 전용).

    도서관 메인 호스트(library.korea.ac.kr)와 별도 호스트(librsv.korea.ac.kr)용
    공개 KUSession 및 전용 APILock을 사용한다.
    """

    HOST = "librsv.korea.ac.kr"
    ENV_PATH = "/env"
    LIB_STATUS_PATH = "/libraries/lib-status/{lib_code}"
    ROOM_SEATS_PATH = "/libraries/seats/{room_code}"

    def __init__(self, *, api_lock: APILock | None = None) -> None:
        self._api_lock = api_lock if api_lock is not None else KUSession.host_lock(self.HOST)
        self._session: KUSession | None = None
        self._closed = False
        self._lock = asyncio.Lock()
        # room_code -> (lib_name, room_name, bg_img_path, minimap_img_path)
        self._room_cache: dict[int, tuple[str, str, str | None, str | None]] = {}
        # 정적 배경·미니맵 이미지는 메모리에 캐시해 반복 HTTP 요청을 줄인다.
        self._image_cache: OrderedDict[str, bytes] = OrderedDict()

    @property
    def api_lock(self) -> APILock:
        """이 서비스가 사용하는 호스트 전용 APILock."""
        return self._api_lock

    def _get_session(self) -> KUSession:
        if self._closed:
            raise KUSiteAuthError("종료된 열람실 클라이언트입니다.")
        if self._session is None or self._session.closed:
            self._session = KUSession(self.HOST, api_lock=self._api_lock)
        return self._session

    def copy_cache_from(self, other: "ReadingRoomService") -> None:
        self._room_cache = dict(other._room_cache)
        self._image_cache = OrderedDict(other._image_cache)

    async def close(self) -> None:
        """진행 중인 조회가 끝난 뒤 공개 세션을 안전하게 닫는다."""
        async with self._lock:
            self._closed = True
            if self._session is not None:
                try:
                    await self._session.close()
                finally:
                    self._session = None

    async def _get_api_data(self, session: KUSession, path: str, *, label: str):
        response = await session._request(
            "GET",
            path,
            headers={
                "referer": f"https://{self.HOST}/",
                "accept": "application/json, text/plain, */*",
            },
        )
        if response.is_redirect:
            raise KULibraryReadingRoomError(f"{label} 응답이 리다이렉트되었습니다.", code="PARSE_ERROR")
        try:
            payload = json.loads(response.text.lstrip("\ufeff"))
        except ValueError:
            raise KULibraryReadingRoomError(f"{label} 응답이 JSON 형식이 아닙니다.", code="PARSE_ERROR") from None
        if not isinstance(payload, dict) or payload.get("code") != 1 or "data" not in payload:
            raise KULibraryReadingRoomError(f"{label} API가 정상 응답을 반환하지 않았습니다.", code="ACTION_ERROR")
        return payload["data"]

    @staticmethod
    def _clean_rel_path(raw: object) -> str | None:
        if not isinstance(raw, str):
            return None
        s = raw.strip()
        if s.startswith("/") and not s.startswith("//") and "\\" not in s:
            return s
        return None

    @staticmethod
    def _fmt_hhmm(raw: object) -> str | None:
        if not isinstance(raw, str):
            return None
        s = raw.strip()
        if len(s) == 4 and s.isdigit():
            return f"{s[:2]}:{s[2:]}"
        return s or None

    @staticmethod
    def _fmt_epoch_ms(ms: object) -> str | None:
        if not isinstance(ms, (int, float)) or isinstance(ms, bool) or ms <= 0:
            return None
        return datetime.fromtimestamp(ms / 1000.0, tz=_KST).strftime("%Y-%m-%d %H:%M")

    @classmethod
    def _parse_room(cls, raw: dict) -> dict:
        if not isinstance(raw, dict) or not _is_int(raw.get("code")) or raw["code"] < 1:
            raise KULibraryReadingRoomError("열람실 항목 형식을 해석하지 못했습니다.", code="PARSE_ERROR")
        assignable = _as_nonneg_int(raw.get("available"), field_name="배정 가능 좌석 수")
        in_use = _as_nonneg_int(raw.get("inUse"), field_name="사용 중 좌석 수")
        remaining = max(0, assignable - in_use)
        return {
            "room_code": raw["code"],
            "name": str(raw.get("name") or "").strip(),
            "total_seats": assignable,
            "in_use": in_use,
            "available_seats": remaining,
            "notebook_allowed": str(raw.get("noteBookYN") or "").upper() == "Y",
            "open_time": cls._fmt_hhmm(raw.get("startTm")),
            "close_time": cls._fmt_hhmm(raw.get("endTm")),
            "max_minutes": raw["maxMi"] if _is_int(raw.get("maxMi")) else None,
            "day_off": str(raw["dayOff"]).strip() if raw.get("dayOff") else None,
        }

    def _cache_rooms(self, lib_name: str, raw_rooms: list) -> None:
        for raw_r in raw_rooms:
            if not isinstance(raw_r, dict) or not _is_int(raw_r.get("code")) or raw_r["code"] < 1:
                continue
            self._room_cache[raw_r["code"]] = (
                lib_name,
                str(raw_r.get("name") or "").strip(),
                self._clean_rel_path(raw_r.get("bgImg")),
                self._clean_rel_path(raw_r.get("miniMapImg")),
            )

    async def _fetch_image(self, session: KUSession, img_path: str | None) -> bytes | None:
        if not img_path:
            return None
        cached = self._image_cache.get(img_path)
        if cached is not None:
            self._image_cache.move_to_end(img_path)
            return cached
        try:
            response = await session._request(
                "GET",
                img_path,
                headers={"referer": f"https://{self.HOST}/", "accept": "image/*,*/*;q=0.8"},
            )
            if response.is_redirect or not response.content:
                return None
            self._image_cache[img_path] = response.content
            if len(self._image_cache) > _MAX_IMAGE_CACHE:
                self._image_cache.popitem(last=False)
            return response.content
        except KURateLimitError:
            raise
        except (KUCommunicationError, KUSiteAuthError):
            return None

    async def _ensure_room_meta(
        self,
        session: KUSession,
        room_code: int,
    ) -> tuple[str | None, str | None, str | None, str | None]:
        """캐시에 없는 room_code의 도서관명·열람실명·배경·미니맵 경로를 1회 보충한다."""
        cached = self._room_cache.get(room_code)
        if cached is not None:
            return cached
        try:
            env = await self._get_api_data(session, self.ENV_PATH, label="열람실 환경")
            if not isinstance(env, dict) or not isinstance(env.get("seatLib"), list):
                return (None, None, None, None)
            seat_libs = sorted(
                (
                    lib for lib in env["seatLib"]
                    if isinstance(lib, dict) and _is_int(lib.get("code")) and lib["code"] >= 1
                ),
                key=lambda x: (x["rank"] if _is_int(x.get("rank")) else 999, x["code"]),
            )
            last_lib_code = env.get("lastLibCode")
            selected_lib_rooms = env.get("selectedLib") if isinstance(env.get("selectedLib"), list) else None
            if selected_lib_rooms is not None:
                last_name = next(
                    (str(lib.get("name") or "").strip() for lib in seat_libs if lib["code"] == last_lib_code),
                    "",
                )
                self._cache_rooms(last_name, selected_lib_rooms)
                if room_code in self._room_cache:
                    return self._room_cache[room_code]
            for lib in seat_libs:
                lib_code = lib["code"]
                if lib_code == last_lib_code and selected_lib_rooms is not None:
                    continue
                lib_name = str(lib.get("name") or "").strip()
                raw_rooms = await self._get_api_data(
                    session,
                    self.LIB_STATUS_PATH.format(lib_code=lib_code),
                    label=f"{lib_name} 열람실 현황",
                )
                if isinstance(raw_rooms, list):
                    self._cache_rooms(lib_name, raw_rooms)
                    if room_code in self._room_cache:
                        return self._room_cache[room_code]
        except KURateLimitError:
            raise
        except (KUCommunicationError, KUSiteAuthError, KULibraryReadingRoomError):
            pass
        return self._room_cache.get(room_code, (None, None, None, None))

    async def get_reading_rooms(self, *, library_code: int | None = None) -> dict:
        """비로그인으로 고려대학교 도서관 열람실별 좌석 현황을 조회한다."""
        if library_code is not None and (
            not isinstance(library_code, int) or isinstance(library_code, bool) or library_code < 1
        ):
            raise ValueError("library_code는 1 이상의 정수여야 합니다.")

        async with self._lock:
            session = self._get_session()
            env = await self._get_api_data(session, self.ENV_PATH, label="열람실 환경")
            if not isinstance(env, dict) or not isinstance(env.get("seatLib"), list):
                raise KULibraryReadingRoomError("도서관 목록을 해석하지 못했습니다.", code="PARSE_ERROR")

            seat_libs = sorted(
                (
                    lib for lib in env["seatLib"]
                    if isinstance(lib, dict) and _is_int(lib.get("code")) and lib["code"] >= 1
                ),
                key=lambda x: (x["rank"] if _is_int(x.get("rank")) else 999, x["code"]),
            )
            if library_code is not None:
                seat_libs = [lib for lib in seat_libs if lib["code"] == library_code]
                if not seat_libs:
                    raise ValueError(f"지원하지 않는 도서관 코드입니다: {library_code}")

            last_lib_code = env.get("lastLibCode")
            selected_lib_rooms = env.get("selectedLib") if isinstance(env.get("selectedLib"), list) else None

            libraries_out: list[dict] = []
            for lib in seat_libs:
                lib_code = lib["code"]
                lib_name = str(lib.get("name") or "").strip()
                if lib_code == last_lib_code and selected_lib_rooms is not None:
                    raw_rooms = selected_lib_rooms
                else:
                    raw_rooms = await self._get_api_data(
                        session,
                        self.LIB_STATUS_PATH.format(lib_code=lib_code),
                        label=f"{lib_name} 열람실 현황",
                    )
                    if not isinstance(raw_rooms, list):
                        raise KULibraryReadingRoomError("열람실 목록 형식을 해석하지 못했습니다.", code="PARSE_ERROR")

                rooms = [self._parse_room(r) for r in raw_rooms]
                self._cache_rooms(lib_name, raw_rooms)

                libraries_out.append({
                    "library_code": lib_code,
                    "library_name": lib_name,
                    "total_seats": sum(r["total_seats"] for r in rooms),
                    "in_use": sum(r["in_use"] for r in rooms),
                    "available_seats": sum(r["available_seats"] for r in rooms),
                    "rooms": rooms,
                })

            return {"libraries": libraries_out}

    async def get_room_seats(
        self,
        room_code: int,
        *,
        include_image: bool = True,
        include_in_use_seats: bool = False,
    ) -> tuple[dict, list[tuple[str, str]]]:
        """비로그인으로 특정 열람실(room_code)의 좌석 요약과 합성 배치도 이미지를 반환한다."""
        if not isinstance(room_code, int) or isinstance(room_code, bool) or room_code < 1:
            raise ValueError("room_code는 1 이상의 정수여야 합니다.")

        async with self._lock:
            session = self._get_session()
            raw_seats = await self._get_api_data(
                session,
                self.ROOM_SEATS_PATH.format(room_code=room_code),
                label=f"열람실({room_code}) 좌석 목록",
            )
            if not isinstance(raw_seats, list):
                raise KULibraryReadingRoomError("좌석 목록 형식을 해석하지 못했습니다.", code="PARSE_ERROR")

            available_seat_numbers: list[str] = []
            in_use_seats: list[dict] = []

            for raw in raw_seats:
                if not isinstance(raw, dict) or not _is_int(raw.get("code")):
                    raise KULibraryReadingRoomError("좌석 항목 형식을 해석하지 못했습니다.", code="PARSE_ERROR")
                seat_no = str(raw.get("name") or raw["code"]).strip()
                state = _as_nonneg_int(raw.get("state"), field_name="좌석 상태")
                seat_time = raw.get("seatTime") if isinstance(raw.get("seatTime"), dict) else None
                if seat_time is not None:
                    in_use_seats.append({
                        "seat_no": seat_no,
                        "is_pc": str(raw.get("pcSeatYN") or "").upper() == "Y",
                        "expire_time": self._fmt_epoch_ms(seat_time.get("expireTime")),
                    })
                elif state == 0:
                    available_seat_numbers.append(seat_no)

            lib_name, room_name, bg_path, minimap_path = await self._ensure_room_meta(session, room_code)

            bg_bytes = minimap_bytes = None
            if include_image:
                bg_bytes = await self._fetch_image(session, bg_path)
                minimap_bytes = await self._fetch_image(session, minimap_path)

        # CPU 바운드 이미지 합성은 락 밖의 워커 스레드에서 수행해 이벤트 루프와 다른 요청을 막지 않는다.
        media: list[tuple[str, str]] = []
        if include_image:
            b64_jpeg = await asyncio.to_thread(SeatMapRenderer.render_seat_map_jpeg, raw_seats, bg_bytes)
            media.append(("image/jpeg", b64_jpeg))
            if minimap_bytes:
                b64_minimap = await asyncio.to_thread(SeatMapRenderer.normalize_minimap_jpeg, minimap_bytes)
                if b64_minimap:
                    media.append(("image/jpeg", b64_minimap))

        data = {
            "room_code": room_code,
            "library_name": lib_name,
            "room_name": room_name,
            "total_seats": len(raw_seats),
            "in_use_count": len(in_use_seats),
            "available_count": len(available_seat_numbers),
            "available_seat_numbers": available_seat_numbers,
            "in_use_seats": in_use_seats if include_in_use_seats else None,
        }
        return data, media
