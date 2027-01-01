"""Full-resolution edit measurements in display coordinates, without resampling."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from io import BytesIO

from PIL import Image, ImageChops, ImageOps, ImageStat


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
