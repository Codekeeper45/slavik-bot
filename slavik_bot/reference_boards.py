"""Static, labelled visual references. Only one source is decoded at a time."""
from __future__ import annotations

import io
import math
from collections.abc import Sequence

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps


def _font(px):
    for name in ("DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "NotoSans-Bold.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    raise RuntimeError("Cyrillic bold font unavailable")


def _render(images, labels, ids, cols, tile):
    n = len(images)
    if len(labels) != n or len(ids) != n:
        raise ValueError("labels/ids length mismatch")
    pad, banner = 16, max(34, tile // 12)
    width = cols * (tile + pad) + pad
    height = math.ceil(n / cols) * (tile + banner + pad) + pad
    font = _font(max(18, banner * 3 // 5))
    tiles = []
    with Image.new("RGB", (width, height), "#dedede") as canvas:
        draw = ImageDraw.Draw(canvas)
        for i, raw in enumerate(images):
            x = pad + i % cols * (tile + pad)
            y = pad + i // cols * (tile + banner + pad)
            title = " · ".join(filter(None, (ids[i], " ".join(str(labels[i]).split()))))
            meta = dict(id=ids[i], label=title, box=[x, y, x + tile, y + tile], upscaled=False)
            tiles.append(meta)
            try:
                with Image.open(io.BytesIO(raw)) as source:
                    ImageOps.exif_transpose(source, in_place=True)
                    meta.update(source_size=list(source.size), upscaled=max(source.size) < tile)
                    with source.convert("RGBA") as rgba, ImageOps.contain(
                        rgba, (tile, tile), method=Image.Resampling.LANCZOS
                    ) as fitted:
                        canvas.paste(fitted, (x + (tile - fitted.width) // 2, y + (tile - fitted.height) // 2), fitted)
            except (OSError, ValueError, Image.DecompressionBombError) as exc:
                meta["decode_error"] = type(exc).__name__
            draw.rectangle((x, y + tile, x + tile - 1, y + tile + banner - 1), fill="#222630")
            text = title[:100]
            while text and draw.textlength(text, font=font) > tile - 18:
                text = text[:-2] + "…" if len(text) > 1 else ""
            draw.text((x + tile // 2, y + tile + banner // 2), text, fill="white", font=font, anchor="mm")
        out = io.BytesIO()
        canvas.save(out, "JPEG", quality=95, subsampling=0)
    return out.getvalue(), {"width": width, "height": height, "tiles": tiles, "mime": "image/jpeg"}


def reference_board(images, labels=None, *, ids=None, layout="row", tile_px=0):
    n = len(images)
    if layout == "grid2x3":
        if not 4 <= n <= 6:
            raise ValueError("reference_board: grid2x3 requires 4..6 images")
        cols, tile = 3, int(tile_px or 640)
    elif layout == "row":
        if n not in (2, 3):
            raise ValueError("reference_board: row of 2 or 3 images")
        cols, tile = n, int(tile_px or (896 if n == 2 else 640))
    else:
        raise ValueError("reference_board: unsupported layout")
    if tile <= 0 or cols * (tile + 16) + 16 > 2048:
        raise ValueError("invalid board dimensions")
    return _render(images, labels if labels is not None else [""] * n,
                   ids or [f"A{i+1:02d}" for i in range(n)], cols, tile)


def contact_sheet(images, labels=None, *, ids=None):
    n = len(images)
    if not 2 <= n <= 24:
        raise ValueError("contact_sheet: 2..24 images")
    return _render(images, labels if labels is not None else [""] * n,
                   ids or [f"A{i+1:02d}" for i in range(n)], math.ceil(math.sqrt(n)), 320)


def build_edit_box_mask(base_image_bytes: bytes, edit_box: Sequence[float], *, feather_px: int = 12) -> bytes:
    with Image.open(io.BytesIO(base_image_bytes)) as base:
        w, h = base.size
    box = tuple(map(float, edit_box))
    if len(box) != 4 or not all(map(math.isfinite, box)):
        raise ValueError("invalid edit_box")
    if max(box) <= 1:
        box = tuple(v * d for v, d in zip(box, (w, h, w, h)))
    x1, y1, x2, y2 = map(round, box)
    if not (0 <= x1 < x2 <= w and 0 <= y1 < y2 <= h):
        raise ValueError("edit_box outside base image")
    # Feather inward only. The entire exterior stays byte-exact opaque.
    with Image.new("RGBA", (w, h), (0, 0, 0, 255)) as mask:
        fw = min(int(feather_px), (min(x2 - x1, y2 - y1) - 1) // 4)
        mask.paste((0, 0, 0, 0), (x1, y1, x2, y2))
        if fw > 0:
            with Image.new("L", (x2 - x1, y2 - y1), 255) as alpha:
                alpha.paste(0, (fw, fw, alpha.width - fw, alpha.height - fw))
                with alpha.filter(ImageFilter.GaussianBlur(fw / 3)) as soft, mask.getchannel("A") as layer:
                    layer.paste(soft, (x1, y1))
                    mask.putalpha(layer)
        buf = io.BytesIO()
        mask.save(buf, "PNG")
        return buf.getvalue()


def validate_mask(mask_bytes, base_bytes):
    with Image.open(io.BytesIO(mask_bytes)) as mask, Image.open(io.BytesIO(base_bytes)) as base:
        if mask.format != "PNG" or "A" not in mask.getbands() or mask.size != base.size:
            raise ValueError("mask: expected PNG with alpha matching base size")
        mask.verify()


def aligned_edit_mask(base, normalized, edit_box, mask):
    """Map coordinates on the displayed original to the actual multipart image size."""
    with Image.open(io.BytesIO(base)) as image, Image.open(io.BytesIO(normalized)) as target:
        w, h = image.size
        if image.getexif().get(274) in (5, 6, 7, 8):
            w, h = h, w
        dest = target.size
    if edit_box is not None:
        box = tuple(map(float, edit_box))
        if len(box) != 4:
            raise ValueError("invalid edit_box")
        if max(box) > 1:
            box = [v / dim for v, dim in zip(box, (w, h, w, h))]
            if max(box) > 1:
                raise ValueError("edit_box outside base image")
        return build_edit_box_mask(normalized, box)
    with Image.open(io.BytesIO(mask)) as src:
        if src.size != dest and src.size == (w, h) and src.format == "PNG" and "A" in src.getbands():
            buf = io.BytesIO()
            with src.resize(dest, Image.Resampling.NEAREST) as resized:
                resized.save(buf, "PNG")
            mask = buf.getvalue()
    validate_mask(mask, normalized)
    return mask
