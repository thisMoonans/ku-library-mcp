"""열람실 좌석배치도와 미니맵 이미지 합성 렌더러."""

from __future__ import annotations

import base64
import io

from PIL import Image, ImageDraw, ImageFont

__all__ = ["SeatMapRenderer"]

_CANVAS_REF_W = 1920.0
_CANVAS_REF_H = 910.0
_TARGET_MAX_W = 1280
_MINIMAP_MAX_W = 800
_FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "C:/Windows/Fonts/arialbd.ttf",
)


def _is_num(val: object) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


class SeatMapRenderer:
    """열람실 배경·좌석 데이터와 미니맵을 Base64 JPEG 이미지로 렌더링한다."""

    @staticmethod
    def _load_font(size: int) -> ImageFont.ImageFont:
        for path in _FONT_PATHS:
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
        return ImageFont.load_default()

    @classmethod
    def render_seat_map_jpeg(
        cls,
        raw_seats: list[dict],
        bg_bytes: bytes | None,
    ) -> str:
        """배치도 배경 이미지(없으면 단색 캔버스) 위에 좌석 상태와 번호를 합성해 Base64 JPEG로 반환한다."""
        default_size = (_TARGET_MAX_W, int(_TARGET_MAX_W * _CANVAS_REF_H / _CANVAS_REF_W))
        if bg_bytes:
            try:
                canvas = Image.open(io.BytesIO(bg_bytes)).convert("RGB")
            except OSError:
                canvas = Image.new("RGB", default_size, (239, 235, 234))
        else:
            canvas = Image.new("RGB", default_size, (239, 235, 234))

        if canvas.width > _TARGET_MAX_W:
            new_h = max(1, round(canvas.height * (_TARGET_MAX_W / canvas.width)))
            canvas = canvas.resize((_TARGET_MAX_W, new_h), Image.Resampling.LANCZOS)

        legend_h = 34
        out = Image.new("RGB", (canvas.width, canvas.height + legend_h), (245, 245, 245))
        out.paste(canvas, (0, 0))
        draw = ImageDraw.Draw(out)

        ref_w = _CANVAS_REF_W
        ref_h = _CANVAS_REF_H
        for s in raw_seats:
            if _is_num(s.get("xpos")) and _is_num(s.get("width")):
                ref_w = max(ref_w, float(s["xpos"]) + float(s["width"]))
            if _is_num(s.get("ypos")) and _is_num(s.get("height")):
                ref_h = max(ref_h, float(s["ypos"]) + float(s["height"]))

        sx = canvas.width / ref_w
        sy = canvas.height / ref_h
        seat_font = cls._load_font(max(10, int(13 * min(sx, sy) * 1.4)))

        for s in raw_seats:
            if not _is_num(s.get("xpos")) or not _is_num(s.get("ypos")):
                continue
            w = float(s["width"]) if _is_num(s.get("width")) and float(s["width"]) > 0 else 60.0
            h = float(s["height"]) if _is_num(s.get("height")) and float(s["height"]) > 0 else 42.0
            x0 = int(round(float(s["xpos"]) * sx))
            y0 = int(round(float(s["ypos"]) * sy))
            x1 = max(x0 + 4, int(round((float(s["xpos"]) + w) * sx)) - 1)
            y1 = max(y0 + 4, int(round((float(s["ypos"]) + h) * sy)) - 1)

            raw_state = s.get("state")
            if isinstance(raw_state, int) and not isinstance(raw_state, bool):
                state = raw_state
            elif isinstance(raw_state, str) and raw_state.strip().isascii() and raw_state.strip().isdigit():
                state = int(raw_state.strip())
            else:
                state = 0
            in_use = isinstance(s.get("seatTime"), dict)
            if in_use:
                fill, outline = (166, 166, 166), (125, 125, 125)
            elif state == 0:
                fill, outline = (76, 142, 203), (0, 101, 167)
            else:
                fill, outline = (111, 161, 49), (90, 142, 34)

            draw.rectangle([x0, y0, x1, y1], fill=fill, outline=outline, width=2)
            label = str(s.get("name") or s.get("code") or "").strip()
            if label:
                bbox = draw.textbbox((0, 0), label, font=seat_font)
                tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
                tx = x0 + (x1 - x0 - tw) / 2
                ty = y0 + (y1 - y0 - th) / 2 - bbox[1]
                draw.text((tx, ty), label, fill=(255, 255, 255), font=seat_font)

        # 기본 시스템 폰트에서도 깨지지 않도록 하단 범례는 영문 ASCII로 표시한다.
        legend_font = cls._load_font(13)
        ly = canvas.height + 9
        lx = 16
        for fill, outline, text in (
            ((76, 142, 203), (0, 101, 167), "Available"),
            ((166, 166, 166), (125, 125, 125), "In Use"),
            ((111, 161, 49), (90, 142, 34), "Unavailable/Repair"),
        ):
            draw.rectangle([lx, ly, lx + 16, ly + 16], fill=fill, outline=outline, width=2)
            draw.text((lx + 22, ly), text, fill=(40, 40, 40), font=legend_font)
            lx += 22 + len(text) * 8 + 20

        buf = io.BytesIO()
        out.save(buf, format="JPEG", quality=82, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    @staticmethod
    def normalize_minimap_jpeg(img_bytes: bytes | None) -> str | None:
        """미니맵 이미지(투명 PNG 포함)를 흰 배경의 RGB JPEG(Base64)로 변환한다."""
        if not img_bytes:
            return None
        try:
            src = Image.open(io.BytesIO(img_bytes))
            if src.mode in ("RGBA", "LA") or (src.mode == "P" and "transparency" in src.info):
                rgba = src.convert("RGBA")
                canvas = Image.new("RGB", rgba.size, (255, 255, 255))
                canvas.paste(rgba, mask=rgba.split()[3])
            else:
                canvas = src.convert("RGB")
        except OSError:
            return None
        if canvas.width > _MINIMAP_MAX_W:
            new_h = max(1, round(canvas.height * (_MINIMAP_MAX_W / canvas.width)))
            canvas = canvas.resize((_MINIMAP_MAX_W, new_h), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=85, optimize=True)
        return base64.b64encode(buf.getvalue()).decode("ascii")
