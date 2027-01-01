"""Panel-by-panel comic page assembly for Slavik (Wave 4 / Embro Decision #3).
Combines 2..6 independently generated panel images into one crisp full-resolution comic page
with uniform gutters, panel borders, optional caption strips, and normalized panel coordinates."""
from __future__ import annotations

import io
from typing import Any, Optional, Sequence

from PIL import Image, ImageDraw, ImageOps

from . import art_evidence


def _choose_grid(n: int, layout: str) -> tuple[int, int]:
    key = str(layout or "auto").strip().lower()
    explicit = {
        "2x2": (2, 2),
        "2x1": (2, 1),
        "1x2": (1, 2),
        "1x3": (1, 3),
        "3x1": (3, 1),
        "2x3": (2, 3),
        "3x2": (3, 2),
        "1x4": (1, 4),
    }
    if key in explicit and explicit[key][0] * explicit[key][1] >= n:
        return explicit[key]
    if n <= 1:
        return (1, 1)
    if n == 2:
        return (2, 1)
    if n == 3:
        return (1, 3)
    if n == 4:
        return (2, 2)
    return (2, 3) if n <= 6 else (3, (n + 2) // 3)


def assemble_comic_page(
    panel_images: Sequence[bytes],
    *,
    layout: str = "auto",
    gutter_px: int = 18,
    border_px: int = 3,
    bg_color: tuple[int, int, int] = (248, 248, 246),
    border_color: tuple[int, int, int] = (24, 24, 28),
    cell_width: int = 768,
    captions: Optional[Sequence[str]] = None,
) -> tuple[bytes, str, dict[str, Any]]:
    """Assemble 2..6 separate rendered panels into one clean PNG comic page with panel boxes."""
    if not panel_images:
        raise ValueError("assemble_comic_page requires at least one panel image")
    decoded: list[Image.Image] = []
    caps = list(captions or ())
    for idx, raw in enumerate(panel_images):
        data = raw
        if idx < len(caps) and str(caps[idx] or "").strip():
            data = art_evidence.caption_strip(data, str(caps[idx]).strip())
        with Image.open(io.BytesIO(data)) as im:
            decoded.append(ImageOps.exif_transpose(im).convert("RGB"))

    n = len(decoded)
    cols, rows = _choose_grid(n, layout)
    # Match cell aspect to median panel aspect ratio cleanly.
    ratios = sorted(im.height / max(1, im.width) for im in decoded)
    med_ratio = ratios[len(ratios) // 2]
    cw = max(256, int(cell_width))
    ch = max(256, min(1400, int(round(cw * med_ratio))))
    g = max(4, int(gutter_px))
    b = max(0, int(border_px))

    page_w = g + cols * (cw + g)
    page_h = g + rows * (ch + g)
    page = Image.new("RGB", (page_w, page_h), bg_color)
    draw = ImageDraw.Draw(page)
    panels_meta: list[dict[str, Any]] = []

    for idx, im in enumerate(decoded):
        r, c = divmod(idx, cols)
        # Center a lone last panel spanning the final row when odd count in a 2-column grid (e.g. 3 or 5 panels).
        if r == rows - 1 and idx == n - 1 and c == 0 and cols > 1:
            span_w = cols * cw + (cols - 1) * g
            fitted = ImageOps.fit(im, (span_w, ch), method=Image.Resampling.LANCZOS)
            ox, oy = g, g + r * (ch + g)
            pw, ph = span_w, ch
        else:
            fitted = ImageOps.fit(im, (cw, ch), method=Image.Resampling.LANCZOS)
            ox, oy = g + c * (cw + g), g + r * (ch + g)
            pw, ph = cw, ch
        page.paste(fitted, (ox, oy))
        if b > 0:
            draw.rectangle((ox - b, oy - b, ox + pw + b - 1, oy + ph + b - 1), outline=border_color, width=b)
        panels_meta.append({
            "panel_id": f"p{idx + 1}",
            "reading_order": idx + 1,
            "box": [
                round(ox / page_w, 4),
                round(oy / page_h, 4),
                round((ox + pw) / page_w, 4),
                round((oy + ph) / page_h, 4),
            ],
        })

    buf = io.BytesIO()
    page.save(buf, format="PNG")
    return buf.getvalue(), "image/png", {
        "layout": f"{cols}x{rows}",
        "width": page_w,
        "height": page_h,
        "panel_count": n,
        "panels": panels_meta,
    }
