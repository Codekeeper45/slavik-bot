"""Edit measurements in display coordinates: exact pixel counts for the journal, and the zones where the picture really changed."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from io import BytesIO

import numpy as np
from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat


@dataclass
class ImageDiff:
    comparable: bool = False
    comparison_reason: str = ""
    exact_pixel_match: bool | None = None
    global_changed_pct: float | None = None
    global_mean_diff: float | None = None
    peak_tile_diff: float | None = None
    diff_bbox: list[float] | None = None
    inside_changed_pct: float | None = None
    outside_changed_pct: float | None = None
    outside_mean_diff: float | None = None

    def to_dict(self):
        return asdict(self)


def _decode(data):
    with Image.open(BytesIO(data)) as im:
        return ImageOps.exif_transpose(im).convert("RGBA")


def _region(size, target_box, mask_bytes):
    if mask_bytes is not None:
        with Image.open(BytesIO(mask_bytes)) as mask:
            mask = ImageOps.exif_transpose(mask)
            if mask.size != size:
                raise ValueError("mask_size_mismatch")
            # Multipart edit masks mark editable pixels with transparency.
            band = ImageOps.invert(mask.getchannel("A")) if "A" in mask.getbands() else mask.convert("L")
            return band.point([0] + [255] * 255)
    w, h = size
    box = list(map(float, target_box))
    if len(box) != 4:
        raise ValueError("invalid_target_box")
    if max(box) <= 1:
        box = [x * dim for x, dim in zip(box, (w, h, w, h))]
    l, t, r, b = map(round, box)
    if not (0 <= l < r <= w and 0 <= t < b <= h):
        raise ValueError("invalid_target_box")
    region = Image.new("L", size)
    region.paste(255, (l, t, r, b))
    return region


def compute_image_diff(after_bytes, before_bytes, *, target_box=None, mask_bytes=None) -> ImageDiff:
    """Percentages count any changed pixel. Means use max absolute channel delta (0..255)."""
    try:
        after, before = _decode(after_bytes), _decode(before_bytes)
    except Exception as exc:
        return ImageDiff(comparison_reason=f"decode_error:{type(exc).__name__}")
    if after.size != before.size:
        return ImageDiff(comparison_reason=f"size_mismatch:{before.size}:{after.size}")
    w, h = after.size
    delta = Image.new("L", after.size)
    for channel in "RGBA":
        delta = ImageChops.lighter(delta, ImageChops.difference(after.getchannel(channel), before.getchannel(channel)))
    bbox = delta.getbbox()
    metrics = ImageDiff(
        comparable=True, exact_pixel_match=bbox is None,
        global_changed_pct=100 * (w * h - delta.histogram()[0]) / (w * h),
        global_mean_diff=ImageStat.Stat(delta).mean[0],
        diff_bbox=[v / dim for v, dim in zip(bbox, (w, h, w, h))] if bbox else None,
        peak_tile_diff=0.0,
    )
    if bbox:
        xs = sorted({i * w // 8 for i in range(9)})
        ys = sorted({i * h // 8 for i in range(9)})
        metrics.peak_tile_diff = max(
            ImageStat.Stat(delta.crop((l, t, r, b))).mean[0]
            for l, r in zip(xs, xs[1:]) for t, b in zip(ys, ys[1:])
        )
    if target_box is not None or mask_bytes is not None:
        try:
            inside = _region(after.size, target_box, mask_bytes)
        except Exception as exc:
            metrics.comparison_reason = f"region_unavailable:{exc}"
            return metrics
        for name, mask in (("inside", inside), ("outside", ImageOps.invert(inside))):
            hist = delta.histogram(mask)
            count = sum(hist)
            if count:
                setattr(metrics, name + "_changed_pct", 100 * (count - hist[0]) / count)
                if name == "outside":
                    metrics.outside_mean_diff = sum(i * n for i, n in enumerate(hist)) / count
    return metrics


def edit_zones(after: bytes, before: bytes, *, side=512, grid=32, floor=14.0, k=2.5, max_zones=3, repaint_at=40.0) -> dict:
    """Where a redrawn picture really differs. The painter redraws every pixel, so "any changed pixel" is always about 100%: `shift` is the
    median tile change (0..255), the noise of redrawing the same frame, and a zone is a group of tiles well above it."""
    try:
        with Image.open(BytesIO(after)) as a, Image.open(BytesIO(before)) as b:
            a, b = (ImageOps.exif_transpose(im).convert("RGB") for im in (a, b))
    except Exception as exc:
        return dict(comparable=False, reason=f"decode_error:{type(exc).__name__}")
    if abs(a.width / a.height - b.width / b.height) > 0.02:
        return dict(comparable=False, reason="aspect_ratio")
    scale = side / max(b.size)
    size = tuple(max(32, round(v * scale)) for v in b.size)
    small = [np.asarray(im.resize(size, Image.Resampling.BOX).filter(ImageFilter.GaussianBlur(1)), np.int16) for im in (a, b)]
    delta = np.abs(small[0] - small[1]).max(axis=2)
    h, w = delta.shape
    gy, gx = (max(8, round(grid * v / max(h, w))) for v in (h, w))
    ys, xs = np.linspace(0, h, gy + 1).astype(int), np.linspace(0, w, gx + 1).astype(int)
    tiles = np.array([[delta[ys[j]:ys[j + 1], xs[i]:xs[i + 1]].mean() for i in range(gx)] for j in range(gy)])
    shift = float(np.median(tiles))
    if shift >= repaint_at:
        return dict(comparable=True, shift=round(shift, 1), full_repaint=True, zones=[], zones_total=0)
    hot, zones = {(int(j), int(i)) for j, i in zip(*np.nonzero(tiles > max(floor, k * shift)))}, []
    while hot:
        stack, cells = [hot.pop()], []
        while stack:
            y, x = stack.pop()
            cells.append((y, x))
            near = {(yy, xx) for yy in range(y - 1, y + 2) for xx in range(x - 1, x + 2)} & hot
            hot -= near
            stack += near
        yy, xx = zip(*cells)
        box = [min(xx) / gx, min(yy) / gy, (max(xx) + 1) / gx, (max(yy) + 1) / gy]
        zones.append((float(sum(tiles[c] - shift for c in cells)), [round(v, 3) for v in box]))
    zones.sort(reverse=True)
    total = sum(e for e, _ in zones) or 1.0
    return dict(comparable=True, shift=round(shift, 1), full_repaint=False, zones_total=len(zones),
                zones=[dict(id="ABC"[i], box=b, share=round(e / total, 2)) for i, (e, b) in enumerate(zones[:max_zones])])


def measure_edit(after: bytes, before: bytes, *, target_box=None, mask_bytes=None) -> dict:
    """Both measurements of one edit. The exact numbers go to the journal, `zones` is what the checker and Slavik are told."""
    return dict(compute_image_diff(after, before, target_box=target_box, mask_bytes=mask_bytes).to_dict(),
                zones=edit_zones(after, before))


def describe_zones(zones) -> str:
    """One neutral sentence. Boxes are fractions of the frame: left, top, right, bottom."""
    if not isinstance(zones, dict) or not zones.get("comparable"):
        return "пропорции кадра разные, по зонам не сравнить." if isinstance(zones, dict) and zones.get("reason") == "aspect_ratio" else ""
    shift = f"{zones['shift']:g} из 255"
    if zones["full_repaint"]:
        return f"кадр перерисован целиком, средний сдвиг {shift}."
    if not zones["zones"]:
        return f"выделяющихся зон нет, весь кадр сдвинут в среднем на {shift}."
    more = f" (всего зон {zones['zones_total']}, показаны самые заметные)" if zones["zones_total"] > len(zones["zones"]) else ""
    return (
        "заметно изменились зоны " + ", ".join(f"{z['id']} {z['box']}" for z in zones["zones"]) + more
        + f"; числа — доли кадра: слева, сверху, справа, снизу. Остальной кадр сдвинут в среднем на {shift}."
    )
