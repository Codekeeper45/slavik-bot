"""Pure geometric crops, before/after ROI sheets, local compositing, and post-slice WebP sticker inspection."""
from __future__ import annotations

import hashlib
import io
from typing import Any, Optional, Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps


def normalize_box(raw_box: Any) -> Optional[tuple[float, float, float, float]]:
    """Parse [x1, y1, x2, y2] in either 0..1 or 0..1000 normalized coordinates."""
    if not isinstance(raw_box, (list, tuple)) or len(raw_box) != 4:
        return None
    try:
        vals = [float(v) for v in raw_box]
    except (TypeError, ValueError):
        return None
    if max(vals) > 1.0:
        if max(vals) <= 1000.0:
            vals = [v / 1000.0 for v in vals]
        else:
            return None
    x1, y1, x2, y2 = (max(0.0, min(1.0, v)) for v in vals)
    if x2 <= x1 or y2 <= y1:
        return None
    if (x2 - x1) < 0.02 or (y2 - y1) < 0.02:
        return None
    return (x1, y1, x2, y2)


def crop_fullres_regions(
    img_bytes: bytes,
    regions: Sequence[dict[str, Any]],
    *,
    max_regions: int = 4,
    margin_ratio: float = 0.05,
    max_side: int = 896,
    quality: int = 90,
) -> list[tuple[str, bytes, str]]:
    """Extract crisp full-resolution crops directly from native `img_bytes` for QA Phase B."""
    if not regions:
        return []
    try:
        with Image.open(io.BytesIO(img_bytes)) as raw_im:
            im = ImageOps.exif_transpose(raw_im).convert("RGB")
            w, h = im.size
            if min(w, h) < 256:
                return []
            out: list[tuple[str, bytes, str]] = []
            for idx, reg in enumerate(regions[:max_regions], 1):
                if not isinstance(reg, dict):
                    continue
                box = normalize_box(reg.get("box"))
                if box is None:
                    continue
                x1, y1, x2, y2 = box
                bw, bh = x2 - x1, y2 - y1
                px1 = max(0, int(round((x1 - bw * margin_ratio) * w)))
                py1 = max(0, int(round((y1 - bh * margin_ratio) * h)))
                px2 = min(w, int(round((x2 + bw * margin_ratio) * w)))
                py2 = min(h, int(round((y2 + bh * margin_ratio) * h)))
                if (px2 - px1) < 48 or (py2 - py1) < 48:
                    continue
                crop = im.crop((px1, py1, px2, py2))
                if max(crop.size) > max_side:
                    crop.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                crop.save(buf, format="JPEG", quality=quality)
                label = str(reg.get("label") or reg.get("panel_id") or reg.get("reason") or f"zone {idx}").strip()[:120]
                out.append((
                    f"FULL-RES ZOOM #{idx} [{label}] (box={[round(v, 3) for v in box]}):",
                    buf.getvalue(),
                    "image/jpeg",
                ))
            return out
    except Exception:
        return []


def build_before_after_roi_crop(
    after_bytes: bytes,
    before_bytes: bytes,
    raw_box: Any,
    *,
    label: str = "ROI",
    margin_ratio: float = 0.12,
    cell_max: int = 560,
) -> Optional[tuple[str, bytes, str]]:
    """Build a side-by-side full-res BEFORE | AFTER comparison strip around a localized edit box."""
    box = normalize_box(raw_box)
    if box is None:
        return None
    try:
        with Image.open(io.BytesIO(after_bytes)) as a_raw, Image.open(io.BytesIO(before_bytes)) as b_raw:
            after = ImageOps.exif_transpose(a_raw).convert("RGB")
            before = ImageOps.exif_transpose(b_raw).convert("RGB")
            if min(after.size) < 256 or abs(after.width / after.height - before.width / before.height) > 0.02:
                return None
            if before.size != after.size:
                before = before.resize(after.size, Image.Resampling.LANCZOS)
            w, h = after.size
            x1, y1, x2, y2 = box
            cx, cy = (x1 + x2) * 0.5 * w, (y1 + y2) * 0.5 * h
            half_w = max(48.0, (x2 - x1) * w * (0.5 + margin_ratio))
            half_h = max(48.0, (y2 - y1) * h * (0.5 + margin_ratio))
            px1 = max(0, int(round(cx - half_w)))
            py1 = max(0, int(round(cy - half_h)))
            px2 = min(w, int(round(cx + half_w)))
            py2 = min(h, int(round(cy + half_h)))
            if (px2 - px1) < 40 or (py2 - py1) < 40:
                return None
            cb = before.crop((px1, py1, px2, py2))
            ca = after.crop((px1, py1, px2, py2))
            scale = min(1.0, float(cell_max) / float(max(cb.size)))
            if scale < 1.0:
                ns = (max(32, int(round(cb.width * scale))), max(32, int(round(cb.height * scale))))
                cb = cb.resize(ns, Image.Resampling.LANCZOS)
                ca = ca.resize(ns, Image.Resampling.LANCZOS)
            hdr = 22
            gap = 6
            canvas = Image.new("RGB", (cb.width * 2 + gap, cb.height + hdr), (28, 28, 32))
            draw = ImageDraw.Draw(canvas)
            draw.text((6, 4), "BEFORE (Image 1)", fill=(235, 235, 240))
            draw.text((cb.width + gap + 6, 4), "AFTER (Result)", fill=(150, 240, 175))
            canvas.paste(cb, (0, hdr))
            canvas.paste(ca, (cb.width + gap, hdr))
            buf = io.BytesIO()
            canvas.save(buf, format="JPEG", quality=92)
            return (
                f"УВЕЛИЧЕННОЕ СРАВНЕНИЕ ДО/ПОСЛЕ ({label}, box={[round(v, 3) for v in box]}): слева исходник, справа результат.",
                buf.getvalue(),
                "image/jpeg",
            )
    except Exception:
        return None


def composite_local_edit(
    base_bytes: bytes,
    edited_bytes: bytes,
    *,
    edit_box: Any = None,
    mask_bytes: Optional[bytes] = None,
    feather_px: int = 6,
) -> tuple[bytes, str, dict[str, Any]]:
    """Composite `edited_bytes` onto `base_bytes` strictly inside `edit_box` or `mask_bytes` with soft feathering.
    Pixels strictly outside the edit region remain mathematically identical to `base_bytes`."""
    if edit_box is None and mask_bytes is None:
        raise ValueError("composite_local_edit requires edit_box or mask_bytes")
    with Image.open(io.BytesIO(base_bytes)) as b_raw, Image.open(io.BytesIO(edited_bytes)) as e_raw:
        base = ImageOps.exif_transpose(b_raw).convert("RGBA")
        edited = ImageOps.exif_transpose(e_raw).convert("RGBA")
        if edited.size != base.size:
            edited = edited.resize(base.size, Image.Resampling.LANCZOS)
        w, h = base.size
        region_meta: dict[str, Any] = {"feather_px": max(0, int(feather_px))}
        if mask_bytes is not None:
            with Image.open(io.BytesIO(mask_bytes)) as m_raw:
                m = ImageOps.exif_transpose(m_raw)
                if m.size != (w, h):
                    m = m.resize((w, h), Image.Resampling.BILINEAR)
                # Transparent pixels in edit masks indicate editable area; opaque grayscale uses luminance.
                alpha = ImageOps.invert(m.getchannel("A")) if "A" in m.getbands() else m.convert("L")
                region_meta["kind"] = "mask"
        else:
            box = normalize_box(edit_box)
            if box is None:
                raise ValueError("invalid_edit_box")
            x1, y1, x2, y2 = box
            l, t, r, b = int(round(x1 * w)), int(round(y1 * h)), int(round(x2 * w)), int(round(y2 * h))
            alpha = Image.new("L", (w, h), 0)
            alpha.paste(255, (l, t, r, b))
            region_meta.update(kind="edit_box", box=[round(v, 4) for v in box])
        if feather_px > 0:
            # Erode slightly before blur so zero feather leaks past the outer mask/box boundary.
            hard_clip = alpha.point(lambda p: 255 if p > 0 else 0)
            blurred = alpha.filter(ImageFilter.GaussianBlur(radius=float(feather_px)))
            alpha = Image.fromarray(np.minimum(np.asarray(blurred), np.asarray(hard_clip)), mode="L")
        out_im = Image.composite(edited, base, alpha)
        out_buf = io.BytesIO()
        out_im.save(out_buf, format="PNG")
        region_meta["composited"] = True
        return out_buf.getvalue(), "image/png", region_meta


def take_zones(
    first: bytes,
    repair: bytes,
    zones: Sequence[dict[str, Any]],
    chosen: Sequence[str],
    *,
    pad: float = 0.02,
    feather_px: int = 12,
) -> tuple[bytes, str, list[str]]:
    """Return `first` with only the chosen edit zones spliced from `repair` (outside shift == 0.0)."""
    wanted = {str(z).strip().upper() for z in (chosen or ()) if str(z).strip()}
    out, mime, used = first, "image/png", []
    if not wanted:
        return out, mime, used
    for zone in zones or ():
        if not isinstance(zone, dict):
            continue
        zid = str(zone.get("id") or "").strip().upper()
        raw_box = zone.get("box")
        if zid in wanted and isinstance(raw_box, (list, tuple)) and len(raw_box) == 4:
            x1, y1, x2, y2 = (float(v) for v in raw_box)
            box = [max(0.0, x1 - pad), max(0.0, y1 - pad), min(1.0, x2 + pad), min(1.0, y2 + pad)]
            out, mime, _ = composite_local_edit(out, repair, edit_box=box, feather_px=feather_px)
            used.append(zid)
    return out, mime, used


def inspect_sliced_stickers(
    sliced_webps: Sequence[bytes],
    *,
    border_px: int = 2,
    alpha_thresh: int = 16,
) -> tuple[list[dict[str, Any]], Optional[bytes]]:
    """Inspect every sliced 512x512 WebP sticker and build one neutral contact sheet for visual verification.
    Returns `(receipts, contact_sheet_png_bytes)`."""
    receipts: list[dict[str, Any]] = []
    thumbs: list[tuple[int, Image.Image]] = []
    for idx, wb in enumerate(sliced_webps, 1):
        rec: dict[str, Any] = {
            "index": idx,
            "byte_size": len(wb or b""),
            "content_digest": hashlib.sha256(wb or b"").hexdigest()[:16],
            "ok_decode": False,
        }
        try:
            with Image.open(io.BytesIO(wb)) as raw_im:
                im = raw_im.convert("RGBA")
                w, h = im.size
                alpha = np.asarray(im.getchannel("A"), dtype=np.uint8)
                opaque = alpha > alpha_thresh
                total = max(1, w * h)
                opaque_cnt = int(opaque.sum())
                alpha_cov = round(100.0 * (total - opaque_cnt) / total, 1)
                ys, xs = np.nonzero(opaque)
                edge_contacts: list[str] = []
                bbox: Optional[list[float]] = None
                if opaque_cnt > 0:
                    x1, x2 = int(xs.min()), int(xs.max())
                    y1, y2 = int(ys.min()), int(ys.max())
                    bbox = [round(x1 / w, 3), round(y1 / h, 3), round((x2 + 1) / w, 3), round((y2 + 1) / h, 3)]
                    if y1 <= border_px:
                        edge_contacts.append("top")
                    if y2 >= h - 1 - border_px:
                        edge_contacts.append("bottom")
                    if x1 <= border_px:
                        edge_contacts.append("left")
                    if x2 >= w - 1 - border_px:
                        edge_contacts.append("right")
                rec.update(
                    ok_decode=True,
                    width=w,
                    height=h,
                    has_alpha=bool("A" in raw_im.getbands() and alpha_cov >= 3.0),
                    alpha_coverage_pct=alpha_cov,
                    content_bbox=bbox,
                    edge_contacts=edge_contacts,
                    empty=(opaque_cnt == 0),
                )
                thumbs.append((idx, im.copy()))
        except Exception as exc:
            rec["error"] = type(exc).__name__
        receipts.append(rec)

    if not thumbs:
        return receipts, None
    cols = 3 if len(thumbs) > 4 else 2
    rows = (len(thumbs) + cols - 1) // cols
    cell = 320
    pad = 12
    hdr = 24
    sheet = Image.new("RGB", (cols * (cell + pad) + pad, rows * (cell + hdr + pad) + pad), (188, 192, 198))
    draw = ImageDraw.Draw(sheet)
    for pos, (idx, im) in enumerate(thumbs):
        r, c = divmod(pos, cols)
        ox = pad + c * (cell + pad)
        oy = pad + r * (cell + hdr + pad)
        rec = receipts[idx - 1]
        tag = f"#{idx}" + (f" EDGE:{','.join(rec['edge_contacts'])}" if rec.get("edge_contacts") else " OK-PAD")
        draw.rectangle((ox, oy, ox + cell, oy + hdr), fill=(40, 44, 52))
        draw.text((ox + 6, oy + 5), tag, fill=(255, 220, 120) if rec.get("edge_contacts") else (190, 245, 200))
        # Subtle light/mid checkerboard tile so transparent alpha edges and stray bleed dots stand out clearly.
        tile = Image.new("RGB", (cell, cell), (210, 214, 220))
        td = ImageDraw.Draw(tile)
        step = 16
        for y in range(0, cell, step):
            for x in range(0, cell, step):
                if ((x // step) + (y // step)) % 2:
                    td.rectangle((x, y, x + step - 1, y + step - 1), fill=(192, 196, 204))
        thumb = im.copy()
        thumb.thumbnail((cell, cell), Image.Resampling.LANCZOS)
        tx = (cell - thumb.width) // 2
        ty = (cell - thumb.height) // 2
        tile.paste(thumb, (tx, ty), thumb.getchannel("A"))
        sheet.paste(tile, (ox, oy + hdr))
        draw.rectangle((ox, oy + hdr, ox + cell, oy + hdr + cell), outline=(90, 96, 108), width=1)
    buf = io.BytesIO()
    sheet.save(buf, format="PNG")
    return receipts, buf.getvalue()
