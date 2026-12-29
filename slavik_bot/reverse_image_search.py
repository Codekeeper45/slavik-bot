"""Host-level image crop utility and sanctioned reverse visual search backends.

Supports:
- High-resolution PIL cropping (`[x, y, w, h]` in normalized 0..1 ratios or pixels) with optional
  Lanczos 2x upscaling for crisp OCR/Vision inspection of small regions.
- Concurrent reverse visual search across:
  1. Yandex Images CBIR (exact pages `cbirSites`, higher-res copies `cbirOtherSizes`,
     visually similar direct image URLs `cbirSimilar`, visual tags `cbirTags`, and `cbirOcr`).
     Strictly reports `captcha_gated` if Yandex serves SmartCaptcha (never bypasses CAPTCHAs).
  2. Trace.moe official anime frame API (keeps only >= 0.85 similarity matches).
  3. SauceNAO API (enabled automatically when `SAUCENAO_API_KEY` is configured).
"""
from __future__ import annotations

import asyncio
import datetime
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
import html as _html
import io
import json
import logging
import os
import re
import time
from typing import Any, Optional, Sequence
from urllib.parse import parse_qs, urlsplit
import weakref

import httpx
from PIL import Image, ImageFilter

from .llm import is_hard_banned_web_query_or_url, is_unsafe_web_query_or_url
from .netguard import check_url_static

log = logging.getLogger("slavik.reverse_image_search")

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
}

_DATA_STATE_RE = re.compile(r'data-state="(\{[^"]{24,})"', re.DOTALL)
_DIRECT_IMG_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|avif|bmp)(?:$|[?#])", re.I)


@dataclass
class EngineHealth:
    cooldown_until_monotonic: float = 0.0
    last_status: str = ""
    retry_after: float = 0.0
    in_flight: int = 0


_ENGINE_HEALTH: dict[str, EngineHealth] = {}
_PUBLIC_SAUCENAO_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def get_engine_health(engine_key: str) -> EngineHealth:
    h = _ENGINE_HEALTH.get(engine_key)
    if h is None:
        h = EngineHealth()
        _ENGINE_HEALTH[engine_key] = h
    return h


def reset_engine_health() -> None:
    """Clear per-engine cooldown state (used by unit tests)."""
    _ENGINE_HEALTH.clear()


def _get_public_saucenao_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lk = _PUBLIC_SAUCENAO_LOCKS.get(loop)
    if lk is None:
        lk = asyncio.Lock()
        _PUBLIC_SAUCENAO_LOCKS[loop] = lk
    return lk


def parse_retry_after(header_value: Optional[str], *, default: float = 60.0) -> float:
    """Parse RFC 9110 Retry-After (delay-seconds or HTTP-date), clamped to [1s, 3600s]."""
    raw = str(header_value or "").strip()
    if not raw:
        return float(default)
    try:
        secs = float(raw)
        if secs > 0:
            return max(1.0, min(3600.0, secs))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        now = datetime.datetime.now(datetime.timezone.utc)
        delta = (dt - now).total_seconds()
        if delta > 0:
            return max(1.0, min(3600.0, delta))
        return 1.0
    except Exception:
        return float(default)


def _cooldown_remaining(engine_key: str) -> float:
    h = _ENGINE_HEALTH.get(engine_key)
    if not h:
        return 0.0
    rem = h.cooldown_until_monotonic - time.monotonic()
    return rem if rem > 0 else 0.0


def _record_rate_limit(engine_key: str, retry_after_header: Optional[str], *, default: float = 60.0) -> float:
    secs = parse_retry_after(retry_after_header, default=default)
    h = get_engine_health(engine_key)
    h.cooldown_until_monotonic = time.monotonic() + secs
    h.retry_after = round(secs, 1)
    h.last_status = "rate_limited"
    return h.retry_after


def probe_image_size(raw: bytes) -> Optional[tuple[int, int]]:
    """Return (width, height) from image bytes without full decode when possible."""
    if not raw:
        return None
    try:
        with Image.open(io.BytesIO(raw)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None


def apply_image_crop(
    raw: bytes,
    crop: Optional[Sequence[Any]],
    *,
    upscale_small: bool = True,
    max_upscaled_side: int = 1280,
) -> tuple[bytes, str, dict[str, Any]]:
    """Crop full-resolution image bytes by `[x, y, w, h]` (normalized 0..1 ratios OR pixels).

    Returns `(cropped_bytes, mime_type, meta)` where `meta` contains `orig_size`, `crop_px`, `out_size`.
    """
    if not raw:
        raise ValueError("Пустые байты изображения.")
    with Image.open(io.BytesIO(raw)) as im:
        orig_w, orig_h = int(im.width), int(im.height)
        if crop is None:
            return raw, (f"image/{(im.format or 'JPEG').lower()}"), {
                "orig_size": [orig_w, orig_h],
                "out_size": [orig_w, orig_h],
            }
        if (
            not isinstance(crop, (list, tuple))
            or len(crop) != 4
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in crop)
        ):
            raise ValueError("crop должен быть массивом из 4 чисел [x, y, w, h] (доли 0..1 или пиксели).")
        fx, fy, fw, fh = (float(v) for v in crop)
        if fw <= 0 or fh <= 0 or fx < 0 or fy < 0:
            raise ValueError("Некорректные значения crop: x,y >= 0 и w,h > 0.")
        # Auto-detect normalized 0..1 ratios vs pixel coordinates
        is_norm = max(fx, fy, fw, fh) <= 1.05
        if is_norm:
            x0 = int(round(fx * orig_w))
            y0 = int(round(fy * orig_h))
            cw = int(round(fw * orig_w))
            ch = int(round(fh * orig_h))
        else:
            x0 = int(round(fx))
            y0 = int(round(fy))
            cw = int(round(fw))
            ch = int(round(fh))
        x0 = max(0, min(orig_w - 1, x0))
        y0 = max(0, min(orig_h - 1, y0))
        x1 = max(x0 + 1, min(orig_w, x0 + cw))
        y1 = max(y0 + 1, min(orig_h, y0 + ch))
        cw, ch = x1 - x0, y1 - y0
        if cw < 16 or ch < 16:
            raise ValueError(f"Слишком мелкий кроп ({cw}×{ch} px; минимум 16×16 px из {orig_w}×{orig_h}).")

        region = im.convert("RGB").crop((x0, y0, x1, y1))
        out_w, out_h = region.width, region.height
        upscaled = False
        if upscale_small and max(out_w, out_h) < 640:
            scale = min(2.0, float(max_upscaled_side) / float(max(out_w, out_h)))
            if scale > 1.1:
                out_w = max(16, int(round(out_w * scale)))
                out_h = max(16, int(round(out_h * scale)))
                region = region.resize((out_w, out_h), Image.Resampling.LANCZOS)
                region = region.filter(ImageFilter.UnsharpMask(radius=1.0, percent=70, threshold=3))
                upscaled = True

        buf = io.BytesIO()
        region.save(buf, format="PNG", optimize=True)
        out_bytes = buf.getvalue()
        return out_bytes, "image/png", {
            "orig_size": [orig_w, orig_h],
            "crop_px": [x0, y0, cw, ch],
            "out_size": [out_w, out_h],
            "upscaled": upscaled,
        }


def auto_trim_letterbox(
    raw: bytes,
    *,
    dark_thr: int = 24,
    row_dark_ratio: float = 0.88,
    min_bar_ratio: float = 0.06,
    min_removed_area_ratio: float = 0.08,
) -> tuple[bytes, str, dict[str, Any]]:
    """Trim solid dark phone-screenshot letterbox/pillarbox bars (tolerating tiny UI icons like `×` or clock).

    Returns `(bytes, mime, meta)`. When no unambiguous letterbox bars exist, returns the original bytes untouched
    with `auto_trimmed_letterbox: False`.
    """
    if not raw:
        raise ValueError("Пустые байты изображения.")
    with Image.open(io.BytesIO(raw)) as im:
        orig_w, orig_h = int(im.width), int(im.height)
        orig_mime = f"image/{(im.format or 'JPEG').lower()}"
        unchanged_meta = {
            "orig_size": [orig_w, orig_h],
            "out_size": [orig_w, orig_h],
            "auto_trimmed_letterbox": False,
        }
        if orig_w < 200 or orig_h < 200:
            return raw, orig_mime, unchanged_meta
        rgb = im.convert("RGB")
        px = rgb.load()
        step_x = max(1, orig_w // 180)
        step_y = max(1, orig_h // 180)
        xs = range(0, orig_w, step_x)
        ys = range(0, orig_h, step_y)
        nx = max(1, len(xs))
        ny = max(1, len(ys))

        def _row_is_dark(y: int) -> bool:
            dark = 0
            for x in xs:
                r, g, b = px[x, y]
                if r <= dark_thr and g <= dark_thr and b <= dark_thr:
                    dark += 1
            return (dark / nx) >= row_dark_ratio

        def _col_is_dark(x: int, y_lo: int, y_hi: int) -> bool:
            c_ys = range(y_lo, y_hi, step_y)
            cnt = max(1, len(c_ys))
            dark = 0
            for y in c_ys:
                r, g, b = px[x, y]
                if r <= dark_thr and g <= dark_thr and b <= dark_thr:
                    dark += 1
            return (dark / cnt) >= row_dark_ratio

        top = 0
        while top < orig_h and _row_is_dark(top):
            top += 1
        bot = orig_h - 1
        while bot > top and _row_is_dark(bot):
            bot -= 1
        y0 = top if top >= max(24, int(orig_h * min_bar_ratio)) else 0
        y1 = (bot + 1) if (orig_h - 1 - bot) >= max(24, int(orig_h * min_bar_ratio)) else orig_h

        left = 0
        while left < orig_w and _col_is_dark(left, y0, y1):
            left += 1
        right = orig_w - 1
        while right > left and _col_is_dark(right, y0, y1):
            right -= 1
        x0 = left if left >= max(24, int(orig_w * min_bar_ratio)) else 0
        x1 = (right + 1) if (orig_w - 1 - right) >= max(24, int(orig_w * min_bar_ratio)) else orig_w

        cw, ch = x1 - x0, y1 - y0
        if (x0 == 0 and y0 == 0 and x1 == orig_w and y1 == orig_h) or cw < 140 or ch < 140:
            return raw, orig_mime, unchanged_meta
        kept_area = (cw * ch) / float(orig_w * orig_h)
        if kept_area < 0.35 or (1.0 - kept_area) < min_removed_area_ratio:
            return raw, orig_mime, unchanged_meta

        # Verify interior is not itself mostly pitch-black (avoid cropping night-sky / dark scenes)
        in_xs = range(x0, x1, max(1, cw // 32))
        in_ys = range(y0, y1, max(1, ch // 32))
        lum_sum = 0
        lum_n = 0
        for y in in_ys:
            for x in in_xs:
                r, g, b = px[x, y]
                lum_sum += (r + g + b)
                lum_n += 3
        if lum_n <= 0 or (lum_sum / lum_n) < 32.0:
            return raw, orig_mime, unchanged_meta

        trimmed = rgb.crop((x0, y0, x1, y1))
        buf = io.BytesIO()
        trimmed.save(buf, format="JPEG", quality=93, optimize=True)
        return buf.getvalue(), "image/jpeg", {
            "orig_size": [orig_w, orig_h],
            "crop_px": [x0, y0, cw, ch],
            "out_size": [cw, ch],
            "auto_trimmed_letterbox": True,
        }


def _prepare_upload_jpeg(raw: bytes, *, max_side: int = 1600) -> bytes:
    """Normalize arbitrary image bytes to clean RGB JPEG <= max_side for reverse-search upload."""
    with Image.open(io.BytesIO(raw)) as im:
        rgb = im.convert("RGB")
        if max(rgb.width, rgb.height) > max_side:
            rgb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=88, optimize=True)
        return buf.getvalue()


def _abs_url(raw_u: str) -> str:
    u = str(raw_u or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        u = "https:" + u
    if not u.startswith(("http://", "https://")):
        return ""
    if not check_url_static(u)[0]:
        return ""
    return u


def _safe_url_ok(url: str, extra_text: str, allow_nsfw: bool) -> bool:
    if not url or not check_url_static(url)[0]:
        return False
    bad, _ = (
        is_hard_banned_web_query_or_url(f"{url} {extra_text}")
        if allow_nsfw
        else is_unsafe_web_query_or_url(f"{url} {extra_text}")
    )
    return not bad


def _is_captcha_response(url: str, body: str) -> bool:
    u_low = str(url or "").lower()
    if any(k in u_low for k in ("showcaptcha", "captcha", "/checkcaptcha")):
        return True
    b_head = (body or "")[:12000].lower()
    return any(
        k in b_head
        for k in ("smartcaptcha", "captcha-wrapper", "вы не робот", "are you not a robot", "cf-turnstile")
    )


def parse_yandex_cbir_html(html_text: str, *, allow_nsfw: bool = False, max_results: int = 8) -> dict[str, Any]:
    """Extract structured matches (`images`, `pages`, `visual_tags`, `ocr_text`) from Yandex CBIR HTML."""
    out_images: list[dict[str, Any]] = []
    out_pages: list[dict[str, Any]] = []
    tags: list[str] = []
    ocr_text = ""
    seen_img: set[str] = set()
    seen_pg: set[str] = set()

    st: Optional[dict[str, Any]] = None
    for m in _DATA_STATE_RE.finditer(html_text or ""):
        raw_json = _html.unescape(m.group(1))
        if not any(tok in raw_json for tok in ("cbirSites", "cbirSimilar", "cbirTags", "cbirOcr", "cbirOtherSizes")):
            continue
        try:
            obj = json.loads(raw_json)
        except Exception:
            continue
        cand = obj.get("initialState") if isinstance(obj, dict) else None
        if isinstance(cand, dict) and any(k.startswith("cbir") for k in cand):
            st = cand
            break
    if not isinstance(st, dict):
        return {"schema_recognized": False, "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}

    def _as_items(val: Any) -> list[Any]:
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            return list(val.values())
        return []

    # 1. Visual tags (best guess labels)
    for t in _as_items((st.get("cbirTags") or {}).get("tags"))[:10]:
        txt = str((t or {}).get("text") or "").strip() if isinstance(t, dict) else str(t or "").strip()
        if txt and txt not in tags:
            tags.append(txt[:80])

    # 2. OCR plainText (free high-accuracy text recognition on the image/crop!)
    ocr_raw = (st.get("cbirOcr") or {}).get("plainText")
    if isinstance(ocr_raw, str) and ocr_raw.strip():
        ocr_text = re.sub(r"\s+", " ", ocr_raw).strip()[:600]

    # 3. Other sizes / higher-res copies (NEVER treat webpage item['url'] as an image URL!)
    os_blk = st.get("cbirOtherSizes") or {}
    other_sizes = _as_items(os_blk.get("sites") or os_blk.get("items"))
    other_size_pages: list[dict[str, Any]] = []
    for item in other_sizes[:max_results]:
        if not isinstance(item, dict):
            continue
        oi = item.get("originalImage") if isinstance(item.get("originalImage"), dict) else {}
        orig_u = _abs_url(oi.get("url") or item.get("imageUrl") or "")
        pg_u = _abs_url(item.get("url") or item.get("pageUrl") or "")
        if not orig_u and pg_u and _DIRECT_IMG_EXT_RE.search(urlsplit(pg_u).path):
            orig_u = pg_u
            pg_u = _abs_url(item.get("pageUrl") or "")
        title = str(item.get("title") or "").strip()[:140]
        if orig_u and orig_u not in seen_img and _safe_url_ok(orig_u, title, allow_nsfw):
            seen_img.add(orig_u)
            row: dict[str, Any] = {
                "url": orig_u,
                "title": title,
                "description": "Другой размер (Yandex CBIR)",
                "backend": "yandex_cbir",
                "match_kind": "other_size",
            }
            if pg_u and pg_u != orig_u:
                row["source_url"] = pg_u
            if oi.get("width") and oi.get("height"):
                row["width"] = int(oi["width"])
                row["height"] = int(oi["height"])
            out_images.append(row)
        elif not orig_u and pg_u and pg_u not in seen_pg and _safe_url_ok(pg_u, title, allow_nsfw):
            seen_pg.add(pg_u)
            other_size_pages.append({
                "title": title or str(item.get("domain") or "Страница"),
                "url": pg_u,
                "snippet": "Страница из cbirOtherSizes (Yandex CBIR)",
                "backend": "yandex_cbir",
            })

    # 4. Exact pages containing this image (`cbirSites`)
    sites = _as_items((st.get("cbirSites") or {}).get("sites"))
    for site in sites[: max(max_results, 8)]:
        if not isinstance(site, dict):
            continue
        pg_u = _abs_url(site.get("url") or "")
        title = str(site.get("title") or "").strip()[:160]
        desc = str(site.get("description") or "").strip()[:240]
        if pg_u and pg_u not in seen_pg and _safe_url_ok(pg_u, f"{title} {desc}", allow_nsfw):
            seen_pg.add(pg_u)
            pg_row: dict[str, Any] = {
                "title": title or str(site.get("domain") or "Страница"),
                "url": pg_u,
                "snippet": desc,
                "backend": "yandex_cbir",
            }
            orig_i = site.get("originalImage") or {}
            orig_img_u = _abs_url(orig_i.get("url") or "") if isinstance(orig_i, dict) else ""
            if orig_img_u and orig_img_u not in seen_img and _safe_url_ok(orig_img_u, title, allow_nsfw):
                seen_img.add(orig_img_u)
                img_row: dict[str, Any] = {
                    "url": orig_img_u,
                    "source_url": pg_u,
                    "title": title,
                    "description": desc or f"Совпадение на {site.get('domain') or 'сайте'} (Yandex CBIR)",
                    "backend": "yandex_cbir",
                    "match_kind": "site_match",
                }
                if orig_i.get("width") and orig_i.get("height"):
                    img_row["width"] = int(orig_i["width"])
                    img_row["height"] = int(orig_i["height"])
                out_images.append(img_row)
                pg_row["image_url"] = orig_img_u
            out_pages.append(pg_row)
    out_pages.extend(other_size_pages)

    # 5. Visually similar images (`cbirSimilar.thumbs` — unwrap direct `img_url` from `linkUrl`!)
    thumbs = _as_items((st.get("cbirSimilar") or {}).get("thumbs"))
    for th in thumbs[: max(max_results * 2, 16)]:
        if not isinstance(th, dict):
            continue
        link_u = str(th.get("linkUrl") or "")
        direct_u = ""
        if link_u:
            try:
                qs = parse_qs(urlsplit(link_u).query)
                cand_direct = (qs.get("img_url") or [""])[0]
                direct_u = _abs_url(cand_direct)
            except Exception:
                direct_u = ""
        if not direct_u:
            direct_u = _abs_url(th.get("imageUrl") or "")
        title = str(th.get("title") or "").strip()[:140]
        if not direct_u or direct_u in seen_img or not _safe_url_ok(direct_u, title, allow_nsfw):
            continue
        seen_img.add(direct_u)
        sim_row: dict[str, Any] = {
            "url": direct_u,
            "title": title,
            "description": "Визуально похожее изображение (Yandex CBIR)",
            "backend": "yandex_cbir",
            "match_kind": "visual_similar",
        }
        if th.get("width") and th.get("height"):
            sim_row["width"] = int(th["width"])
            sim_row["height"] = int(th["height"])
        out_images.append(sim_row)
        if len(out_images) >= max_results * 2:
            break

    return {
        "schema_recognized": True,
        "images": out_images[: max(max_results, 10)],
        "pages": out_pages[: max(max_results, 8)],
        "visual_tags": tags[:10],
        "ocr_text": ocr_text,
    }


async def _search_yandex_cbir(
    client: httpx.AsyncClient,
    jpg_bytes: bytes,
    *,
    allow_nsfw: bool = False,
    max_results: int = 8,
) -> dict[str, Any]:
    rem = _cooldown_remaining("yandex_cbir")
    if rem > 0:
        return {"status": "cooldown", "retry_after": round(rem, 1), "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
    health = get_engine_health("yandex_cbir")
    health.in_flight += 1
    try:
        r_up = await client.post(
            "https://yandex.com/images/search",
            params={
                "rpt": "imageview",
                "format": "json",
                "request": '{"blocks":[{"block":"b-page_type_search-by-image__link"}]}',
            },
            files={"upfile": ("query.jpg", jpg_bytes, "image/jpeg")},
        )
        if r_up.status_code == 429:
            ra = _record_rate_limit("yandex_cbir", r_up.headers.get("Retry-After"))
            return {"status": "rate_limited", "retry_after": ra, "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        if _is_captcha_response(str(r_up.url), r_up.text):
            health.last_status = "captcha_gated"
            return {"status": "captcha_gated", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        if r_up.status_code != 200:
            health.last_status = f"http_{r_up.status_code}"
            return {"status": f"http_{r_up.status_code}", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        data_up = r_up.json()
        blocks = data_up.get("blocks") or []
        params_up = (blocks[0].get("params") if blocks and isinstance(blocks[0], dict) else None) or {}
        cbir_id = str(params_up.get("cbirId") or "").strip()
        orig_url = str(params_up.get("originalImageUrl") or "").strip()
        if not cbir_id or not orig_url:
            health.last_status = "upload_no_cbir_id"
            return {"status": "upload_no_cbir_id", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}

        r_pg = await client.get(
            "https://yandex.com/images/search",
            params={"rpt": "imageview", "cbir_id": cbir_id, "url": orig_url},
        )
        if r_pg.status_code == 429:
            ra = _record_rate_limit("yandex_cbir", r_pg.headers.get("Retry-After"))
            return {"status": "rate_limited", "retry_after": ra, "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        if _is_captcha_response(str(r_pg.url), r_pg.text):
            health.last_status = "captcha_gated"
            return {"status": "captcha_gated", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        if r_pg.status_code != 200:
            health.last_status = f"http_{r_pg.status_code}"
            return {"status": f"http_{r_pg.status_code}", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        parsed = parse_yandex_cbir_html(r_pg.text, allow_nsfw=allow_nsfw, max_results=max_results)
        if not parsed.get("schema_recognized"):
            health.last_status = "schema_unrecognized"
            return {"status": "schema_unrecognized", **parsed}
        hits_n = len(parsed["images"]) + len(parsed["pages"])
        st_lbl = (
            f"ok ({len(parsed['images'])} imgs, {len(parsed['pages'])} pages)"
            if (hits_n or parsed["ocr_text"] or parsed["visual_tags"])
            else "no_matches"
        )
        health.last_status = st_lbl
        return {"status": st_lbl, **parsed}
    except (httpx.TimeoutException, asyncio.TimeoutError):
        health.last_status = "timeout"
        return {"status": "timeout", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
    except Exception as exc:
        log.debug("yandex_cbir failed: %s", exc)
        health.last_status = f"error:{type(exc).__name__}"
        return {"status": f"error:{type(exc).__name__}", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
    finally:
        health.in_flight = max(0, health.in_flight - 1)


async def _search_tracemoe(
    client: httpx.AsyncClient,
    jpg_bytes: bytes,
    *,
    allow_nsfw: bool = False,
) -> dict[str, Any]:
    rem = _cooldown_remaining("tracemoe")
    if rem > 0:
        return {"status": "cooldown", "retry_after": round(rem, 1), "anime_matches": []}
    health = get_engine_health("tracemoe")
    health.in_flight += 1
    try:
        r = await client.post(
            "https://api.trace.moe/search",
            params={"anilistInfo": ""},
            files={"image": ("query.jpg", jpg_bytes, "image/jpeg")},
        )
        if r.status_code == 429:
            ra = _record_rate_limit("tracemoe", r.headers.get("Retry-After"))
            return {"status": "rate_limited", "retry_after": ra, "anime_matches": []}
        if r.status_code != 200:
            health.last_status = f"http_{r.status_code}"
            return {"status": f"http_{r.status_code}", "anime_matches": []}
        data = r.json()
        matches: list[dict[str, Any]] = []
        for item in (data.get("result") or [])[:5]:
            sim = float(item.get("similarity") or 0.0)
            if sim < 0.85:
                continue
            ani = item.get("anilist") if isinstance(item.get("anilist"), dict) else {}
            if not allow_nsfw and ani.get("isAdult"):
                continue
            titles = ani.get("title") if isinstance(ani.get("title"), dict) else {}
            title = str(titles.get("english") or titles.get("romaji") or titles.get("native") or item.get("filename") or "").strip()
            ep = item.get("episode")
            at_sec = float(item.get("from") or 0.0)
            mm, ss = divmod(int(at_sec), 60)
            matches.append({
                "backend": "tracemoe",
                "match_kind": "frame_match",
                "similarity": round(sim * 100.0, 1),
                "title": title[:140],
                "episode": ep,
                "timestamp": f"{mm:02d}:{ss:02d}",
                "preview_url": _abs_url(item.get("image") or ""),
                "anilist_id": ani.get("id") if isinstance(ani, dict) else item.get("anilist"),
            })
        st = f"ok ({len(matches)} high-conf)" if matches else "no_matches"
        health.last_status = st
        return {"status": st, "anime_matches": matches}
    except (httpx.TimeoutException, asyncio.TimeoutError):
        health.last_status = "timeout"
        return {"status": "timeout", "anime_matches": []}
    except Exception as exc:
        log.debug("tracemoe failed: %s", exc)
        health.last_status = f"error:{type(exc).__name__}"
        return {"status": f"error:{type(exc).__name__}", "anime_matches": []}
    finally:
        health.in_flight = max(0, health.in_flight - 1)


def parse_iqdb_html(html_text: str, *, allow_nsfw: bool = False, max_results: int = 6) -> dict[str, Any]:
    """Parse IQDB reverse-search HTML into structured booru/anime-art matches (>= 70% similarity)."""
    if not html_text or "iqdb" not in html_text.lower():
        return {"schema_recognized": False, "images": [], "pages": []}
    pages: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    seen_p: set[str] = set()
    seen_i: set[str] = set()
    tables = re.findall(r"<table[^>]*>.*?</table>", html_text, flags=re.I | re.S)
    recognized = bool(re.search(r"Best match|Additional match|Possible match|No relevant matches", html_text, re.I))
    for tb in tables:
        if "Your image" in tb or "No relevant matches" in tb:
            continue
        m_sim = re.search(r"(\d{1,3})%\s*similarity", tb, re.I)
        if not m_sim:
            continue
        sim = int(m_sim.group(1))
        if sim < 70:
            continue
        m_href = re.search(r'href="((?:https?:)?//[^"]+)"', tb, re.I)
        if not m_href:
            continue
        pg_u = _abs_url(m_href.group(1))
        if not pg_u or pg_u in seen_p:
            continue
        is_explicit = bool(re.search(r"\[Explicit\]|\[Ero\]", tb, re.I))
        if is_explicit and not allow_nsfw:
            continue
        m_dim = re.search(r"(\d{2,5})\s*[×x]\s*(\d{2,5})", tb)
        w = int(m_dim.group(1)) if m_dim else 0
        h = int(m_dim.group(2)) if m_dim else 0
        host = (urlsplit(pg_u).hostname or "booru").removeprefix("www.")
        desc = f"sim={sim}%" + (f" | {w}x{h}" if (w and h) else "")
        if not _safe_url_ok(pg_u, f"{host} {desc}", allow_nsfw):
            continue
        seen_p.add(pg_u)
        pg_row: dict[str, Any] = {
            "title": f"IQDB ({host})",
            "url": pg_u,
            "snippet": desc,
            "backend": "iqdb",
            "similarity": float(sim),
        }
        m_img = re.search(r'<img[^>]+src="([^"]+)"', tb, re.I)
        thumb = ""
        if m_img:
            raw_t = m_img.group(1).strip()
            if raw_t.startswith("/"):
                raw_t = "https://iqdb.org" + raw_t
            thumb = _abs_url(raw_t)
        if thumb and thumb not in seen_i and _safe_url_ok(thumb, f"{host} {desc}", allow_nsfw):
            seen_i.add(thumb)
            pg_row["image_url"] = thumb
            images.append({
                "url": thumb,
                "source_url": pg_u,
                "title": f"IQDB ({host})",
                "description": f"IQDB ({desc})",
                "backend": "iqdb",
                "match_kind": "booru_match",
                "width": w,
                "height": h,
            })
        pages.append(pg_row)
        if len(pages) >= max_results:
            break
    return {"schema_recognized": recognized, "images": images[:max_results], "pages": pages[:max_results]}


async def _search_iqdb(
    client: httpx.AsyncClient,
    jpg_bytes: bytes,
    *,
    allow_nsfw: bool = False,
    max_results: int = 6,
) -> dict[str, Any]:
    rem = _cooldown_remaining("iqdb")
    if rem > 0:
        return {"status": "cooldown", "retry_after": round(rem, 1), "images": [], "pages": []}
    health = get_engine_health("iqdb")
    health.in_flight += 1
    try:
        r = await client.post(
            "https://iqdb.org/",
            files={"file": ("query.jpg", jpg_bytes, "image/jpeg")},
        )
        if r.status_code == 429:
            ra = _record_rate_limit("iqdb", r.headers.get("Retry-After"))
            return {"status": "rate_limited", "retry_after": ra, "images": [], "pages": []}
        if r.status_code != 200:
            health.last_status = f"http_{r.status_code}"
            return {"status": f"http_{r.status_code}", "images": [], "pages": []}
        parsed = parse_iqdb_html(r.text, allow_nsfw=allow_nsfw, max_results=max_results)
        if not parsed.get("schema_recognized"):
            health.last_status = "schema_unrecognized"
            return {"status": "schema_unrecognized", "images": [], "pages": []}
        pages = parsed["pages"]
        st = f"ok ({len(pages)} pages)" if pages else "no_matches"
        health.last_status = st
        return {"status": st, "images": parsed["images"], "pages": pages}
    except (httpx.TimeoutException, asyncio.TimeoutError):
        health.last_status = "timeout"
        return {"status": "timeout", "images": [], "pages": []}
    except Exception as exc:
        log.debug("iqdb failed: %s", exc)
        health.last_status = f"error:{type(exc).__name__}"
        return {"status": f"error:{type(exc).__name__}", "images": [], "pages": []}
    finally:
        health.in_flight = max(0, health.in_flight - 1)


def parse_saucenao_html(html_text: str, *, allow_nsfw: bool = False, max_results: int = 6) -> dict[str, Any]:
    """Parse public SauceNAO HTML search output when no API key is configured (strict >= 60% similarity)."""
    if not html_text or "resulttable" not in html_text.lower():
        return {"schema_recognized": False, "images": [], "pages": []}
    pages: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    seen_p: set[str] = set()
    seen_i: set[str] = set()
    blocks = re.split(r'<div\s+class="result">', html_text, flags=re.I)[1:]
    for blk in blocks:
        m_sim = re.search(r'class="resultsimilarityinfo">\s*([0-9]+(?:\.[0-9]+)?)%', blk, re.I)
        if not m_sim:
            continue
        sim = float(m_sim.group(1))
        if sim < 60.0:
            continue
        m_title = re.search(r'class="resulttitle"[^>]*>(.*?)</div>', blk, re.I | re.S)
        title = re.sub(r"<[^>]+>", " ", _html.unescape(m_title.group(1))).strip() if m_title else "SauceNAO"
        title = re.sub(r"\s+", " ", title)[:140]
        ext_urls: list[str] = []
        for raw_u in re.findall(r'href="(https?://[^"]+)"', blk, re.I):
            u = _abs_url(_html.unescape(raw_u))
            if not u or "saucenao.com" in u.lower() or "twitter.com/#!/saucenao" in u.lower():
                continue
            if u not in ext_urls:
                ext_urls.append(u)
        desc = f"sim={sim:.1f}%"
        for eu in ext_urls[:2]:
            if eu not in seen_p and _safe_url_ok(eu, f"{title} {desc}", allow_nsfw):
                seen_p.add(eu)
                pages.append({"title": title or "SauceNAO", "url": eu, "snippet": desc, "backend": "saucenao", "similarity": sim})
        thumb = ""
        m_img_tag = re.search(r'class="resultimage"[^>]*>.*?<img([^>]+)>', blk, re.I | re.S)
        if m_img_tag:
            img_attrs = m_img_tag.group(1)
            for attr_name in ("data-src2", "data-src", "src"):
                m_a = re.search(rf'\b{attr_name}="([^"]+)"', img_attrs, re.I)
                if m_a:
                    cand_t = _abs_url(_html.unescape(m_a.group(1)))
                    if cand_t:
                        thumb = cand_t
                        break
        if thumb and thumb not in seen_i and _safe_url_ok(thumb, f"{title} {desc}", allow_nsfw):
            seen_i.add(thumb)
            images.append({
                "url": thumb,
                "source_url": ext_urls[0] if ext_urls else "",
                "title": title,
                "description": f"SauceNAO ({desc})",
                "backend": "saucenao",
                "match_kind": "art_source",
            })
        if len(pages) >= max_results:
            break
    return {"schema_recognized": True, "images": images[:max_results], "pages": pages[:max_results]}


async def _search_saucenao(
    client: httpx.AsyncClient,
    jpg_bytes: bytes,
    *,
    api_key: str,
    allow_nsfw: bool = False,
    max_results: int = 6,
) -> dict[str, Any]:
    key = str(api_key or "").strip()
    if not key:
        # Keyless fallback: SauceNAO public web form — serialize concurrent calls + re-check cooldown inside lock!
        engine_key = "saucenao_public"
        rem = _cooldown_remaining(engine_key)
        if rem > 0:
            return {"status": "cooldown", "retry_after": round(rem, 1), "images": [], "pages": []}
        async with _get_public_saucenao_lock():
            rem2 = _cooldown_remaining(engine_key)
            if rem2 > 0:
                return {"status": "cooldown", "retry_after": round(rem2, 1), "images": [], "pages": []}
            health = get_engine_health(engine_key)
            health.in_flight += 1
            try:
                r_pub = await client.post(
                    "https://saucenao.com/search.php",
                    files={"file": ("query.jpg", jpg_bytes, "image/jpeg")},
                )
                if r_pub.status_code == 429:
                    ra = _record_rate_limit(engine_key, r_pub.headers.get("Retry-After"))
                    return {"status": "rate_limited", "retry_after": ra, "images": [], "pages": []}
                if r_pub.status_code != 200:
                    health.last_status = f"http_{r_pub.status_code}"
                    return {"status": f"http_{r_pub.status_code}", "images": [], "pages": []}
                if _is_captcha_response(str(r_pub.url), r_pub.text):
                    health.last_status = "captcha_gated"
                    return {"status": "captcha_gated", "images": [], "pages": []}
                parsed_sn = parse_saucenao_html(r_pub.text, allow_nsfw=allow_nsfw, max_results=max_results)
                if not parsed_sn.get("schema_recognized"):
                    health.last_status = "schema_unrecognized"
                    return {"status": "schema_unrecognized", "images": [], "pages": []}
                pgs = parsed_sn["pages"]
                st = f"ok_public ({len(pgs)} pages)" if pgs else "no_matches"
                health.last_status = st
                return {"status": st, "images": parsed_sn["images"], "pages": pgs}
            except (httpx.TimeoutException, asyncio.TimeoutError):
                health.last_status = "timeout"
                return {"status": "timeout", "images": [], "pages": []}
            except Exception as exc:
                log.debug("saucenao public failed: %s", exc)
                health.last_status = f"error:{type(exc).__name__}"
                return {"status": f"error:{type(exc).__name__}", "images": [], "pages": []}
            finally:
                health.in_flight = max(0, health.in_flight - 1)

    engine_key = "saucenao_api"
    rem_api = _cooldown_remaining(engine_key)
    if rem_api > 0:
        return {"status": "cooldown", "retry_after": round(rem_api, 1), "images": [], "pages": []}
    async with _get_public_saucenao_lock():
        rem_api2 = _cooldown_remaining(engine_key)
        if rem_api2 > 0:
            return {"status": "cooldown", "retry_after": round(rem_api2, 1), "images": [], "pages": []}
        health = get_engine_health(engine_key)
        health.in_flight += 1
        try:
            r = await client.post(
                "https://saucenao.com/search.php",
                params={"output_type": 2, "numres": max(4, min(10, int(max_results))), "api_key": key},
                files={"file": ("query.jpg", jpg_bytes, "image/jpeg")},
            )
            if r.status_code == 429:
                ra = _record_rate_limit(engine_key, r.headers.get("Retry-After"), default=32.0)
                return {"status": "rate_limited", "retry_after": ra, "images": [], "pages": []}
            if r.status_code != 200:
                health.last_status = f"http_{r.status_code}"
                return {"status": f"http_{r.status_code}", "images": [], "pages": []}
            data = r.json()
            hdr_top = data.get("header") if isinstance(data, dict) else {}
            if isinstance(hdr_top, dict):
                try:
                    short_rem = int(hdr_top.get("short_remaining")) if hdr_top.get("short_remaining") is not None else 99
                    long_rem = int(hdr_top.get("long_remaining")) if hdr_top.get("long_remaining") is not None else 99
                    if long_rem <= 0:
                        _record_rate_limit(engine_key, None, default=3600.0)
                    elif short_rem <= 0:
                        # Basic SauceNAO API allows 4 req / 30s; soft cooldown prevents 429 storms on multi-region batches!
                        _record_rate_limit(engine_key, None, default=31.0)
                except (TypeError, ValueError):
                    pass
            pages: list[dict[str, Any]] = []
            images: list[dict[str, Any]] = []
            for res in (data.get("results") or []):
                hdr = res.get("header") or {}
                dat = res.get("data") or {}
                try:
                    sim = float(hdr.get("similarity") or 0.0)
                except (TypeError, ValueError):
                    sim = 0.0
                if sim < 55.0:
                    continue
                ext_urls = [u for u in (dat.get("ext_urls") or []) if _abs_url(u)]
                title = str(dat.get("title") or dat.get("source") or dat.get("material") or hdr.get("index_name") or "").strip()[:140]
                author = str(dat.get("member_name") or dat.get("creator") or dat.get("author_name") or "").strip()[:80]
                chars = str(dat.get("characters") or "").strip()[:120]
                desc = " | ".join(x for x in (f"sim={sim:.1f}%", f"автор: {author}" if author else "", f"перс: {chars}" if chars else "") if x)
                for eu in ext_urls[:2]:
                    if _safe_url_ok(eu, f"{title} {desc}", allow_nsfw):
                        pages.append({"title": title or "SauceNAO", "url": eu, "snippet": desc, "backend": "saucenao", "similarity": sim})
                thumb = _abs_url(hdr.get("thumbnail") or "")
                if thumb and _safe_url_ok(thumb, f"{title} {desc}", allow_nsfw):
                    images.append({
                        "url": thumb,
                        "source_url": ext_urls[0] if ext_urls else "",
                        "title": title,
                        "description": f"SauceNAO ({desc})",
                        "backend": "saucenao",
                        "match_kind": "art_source",
                    })
            st = f"ok ({len(pages)} pages)" if pages else "no_matches"
            health.last_status = st
            return {"status": st, "images": images, "pages": pages}
        except (httpx.TimeoutException, asyncio.TimeoutError):
            health.last_status = "timeout"
            return {"status": "timeout", "images": [], "pages": []}
        except Exception as exc:
            log.debug("saucenao failed: %s", exc)
            health.last_status = f"error:{type(exc).__name__}"
            return {"status": f"error:{type(exc).__name__}", "images": [], "pages": []}
        finally:
            health.in_flight = max(0, health.in_flight - 1)


def parse_ascii2d_html(
    html_text: str,
    *,
    mode: str = "color",
    allow_nsfw: bool = False,
    max_results: int = 6,
) -> dict[str, Any]:
    """Parse Ascii2D color/bovw HTML result boxes into structured Pixiv/X/Twitter/Booru matches."""
    if not html_text or "item-box" not in html_text:
        return {"schema_recognized": False, "images": [], "pages": []}
    boxes = re.split(r'<div\s+class="row\s+item-box">', html_text, flags=re.I)[1:]
    pages: list[dict[str, Any]] = []
    images: list[dict[str, Any]] = []
    seen_p: set[str] = set()
    seen_i: set[str] = set()
    # Skip box 0 (the uploaded query preview box)
    for blk in boxes[1:]:
        ext_links: list[tuple[str, str]] = []
        for m_a in re.finditer(r'<a[^>]+href="(https?://[^"]+)"[^>]*>(.*?)</a>', blk, flags=re.I | re.S):
            u = _abs_url(_html.unescape(m_a.group(1)))
            lbl = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", _html.unescape(m_a.group(2)))).strip()[:120]
            if not u or "ascii2d.net" in u.lower():
                continue
            if not any(x[0] == u for x in ext_links):
                ext_links.append((u, lbl))
        if not ext_links:
            continue
        m_dim = re.search(r"(\d{2,5})x(\d{2,5})", blk)
        w = int(m_dim.group(1)) if m_dim else 0
        h = int(m_dim.group(2)) if m_dim else 0
        dims_s = f"{w}x{h}" if (w and h) else ""
        title_lbl = ext_links[0][1] or "Ascii2D"
        author_lbl = ext_links[1][1] if len(ext_links) > 1 else ""
        desc = " | ".join(x for x in (f"ascii2d:{mode}", dims_s, f"автор: {author_lbl}" if author_lbl else "") if x)
        m_img = re.search(r'<img[^>]+src="([^"]+)"', blk, flags=re.I)
        thumb = ""
        if m_img:
            raw_t = _html.unescape(m_img.group(1)).strip()
            if raw_t.startswith("/"):
                raw_t = "https://ascii2d.net" + raw_t
            thumb = _abs_url(raw_t)
        primary_u = ext_links[0][0]
        if primary_u not in seen_p and _safe_url_ok(primary_u, f"{title_lbl} {desc}", allow_nsfw):
            seen_p.add(primary_u)
            pg_row: dict[str, Any] = {
                "title": title_lbl,
                "url": primary_u,
                "snippet": desc,
                "backend": f"ascii2d_{mode}",
            }
            if thumb and _safe_url_ok(thumb, f"{title_lbl} {desc}", allow_nsfw):
                pg_row["image_url"] = thumb
            pages.append(pg_row)
        if thumb and thumb not in seen_i and _safe_url_ok(thumb, f"{title_lbl} {desc}", allow_nsfw):
            seen_i.add(thumb)
            images.append({
                "url": thumb,
                "source_url": primary_u,
                "title": title_lbl,
                "description": desc,
                "backend": f"ascii2d_{mode}",
                "match_kind": "bovw_match" if mode == "bovw" else "color_match",
                "width": w,
                "height": h,
            })
        if len(pages) >= max_results:
            break
    return {"schema_recognized": True, "images": images[:max_results], "pages": pages[:max_results]}


async def _search_ascii2d(
    client: httpx.AsyncClient,
    jpg_bytes: bytes,
    *,
    allow_nsfw: bool = False,
    max_results: int = 6,
) -> dict[str, Any]:
    """Run sanctioned Ascii2D Color + BoVW (feature/crop/translated-comic) reverse search.
    Strictly reports `captcha_gated` if Cloudflare/CAPTCHA intervenes (never bypasses)."""
    engine_key = "ascii2d"
    rem = _cooldown_remaining(engine_key)
    if rem > 0:
        return {"status": "cooldown", "retry_after": round(rem, 1), "images": [], "pages": []}
    health = get_engine_health(engine_key)
    health.in_flight += 1
    try:
        r0 = await client.get("https://ascii2d.net/")
        if r0.status_code == 429:
            ra = _record_rate_limit(engine_key, r0.headers.get("Retry-After"))
            return {"status": "rate_limited", "retry_after": ra, "images": [], "pages": []}
        if _is_captcha_response(str(r0.url), r0.text) or r0.status_code == 403:
            health.last_status = "captcha_gated"
            return {"status": "captcha_gated", "images": [], "pages": []}
        if r0.status_code != 200:
            health.last_status = f"http_{r0.status_code}"
            return {"status": f"http_{r0.status_code}", "images": [], "pages": []}
        m_tok = (
            re.search(r'name="authenticity_token"\s+value="([^"]+)"', r0.text)
            or re.search(r'<meta\s+name="csrf-token"\s+content="([^"]+)"', r0.text)
        )
        form_data = {"authenticity_token": m_tok.group(1)} if m_tok else {}
        r_col = await client.post(
            "https://ascii2d.net/search/file",
            data=form_data,
            files={"file": ("query.jpg", jpg_bytes, "image/jpeg")},
        )
        if r_col.status_code == 429:
            ra = _record_rate_limit(engine_key, r_col.headers.get("Retry-After"))
            return {"status": "rate_limited", "retry_after": ra, "images": [], "pages": []}
        if _is_captcha_response(str(r_col.url), r_col.text) or r_col.status_code == 403:
            health.last_status = "captcha_gated"
            return {"status": "captcha_gated", "images": [], "pages": []}
        if r_col.status_code != 200:
            health.last_status = f"http_{r_col.status_code}"
            return {"status": f"http_{r_col.status_code}", "images": [], "pages": []}

        col_parsed = parse_ascii2d_html(r_col.text, mode="color", allow_nsfw=allow_nsfw, max_results=max_results)
        # Follow up with BoVW feature search (`/search/bovw/<hash>`) — handles crops & translated comics!
        bovw_parsed: dict[str, Any] = {"schema_recognized": False, "images": [], "pages": []}
        col_url = str(r_col.url)
        if "/search/color/" in col_url:
            bovw_url = col_url.replace("/search/color/", "/search/bovw/")
            try:
                r_bovw = await client.get(bovw_url)
                if r_bovw.status_code == 200 and not _is_captcha_response(str(r_bovw.url), r_bovw.text):
                    bovw_parsed = parse_ascii2d_html(r_bovw.text, mode="bovw", allow_nsfw=allow_nsfw, max_results=max_results)
            except Exception:
                pass
        if not col_parsed.get("schema_recognized") and not bovw_parsed.get("schema_recognized"):
            health.last_status = "schema_unrecognized"
            return {"status": "schema_unrecognized", "images": [], "pages": []}

        # Interleave BoVW feature matches and Color matches (deduped by URL)
        pages: list[dict[str, Any]] = []
        images: list[dict[str, Any]] = []
        seen_p: set[str] = set()
        seen_i: set[str] = set()
        for p in (*(bovw_parsed.get("pages") or [])[:3], *(col_parsed.get("pages") or [])[:4], *(bovw_parsed.get("pages") or [])[3:]):
            if p["url"] not in seen_p:
                seen_p.add(p["url"])
                pages.append(p)
        for im in (*(bovw_parsed.get("images") or [])[:3], *(col_parsed.get("images") or [])[:4], *(bovw_parsed.get("images") or [])[3:]):
            if im["url"] not in seen_i:
                seen_i.add(im["url"])
                images.append(im)
        st = f"ok ({len(pages)} pages)" if pages else "no_matches"
        health.last_status = st
        return {"status": st, "images": images[:max_results], "pages": pages[:max_results]}
    except (httpx.TimeoutException, asyncio.TimeoutError):
        health.last_status = "timeout"
        return {"status": "timeout", "images": [], "pages": []}
    except Exception as exc:
        log.debug("ascii2d failed: %s", exc)
        health.last_status = f"error:{type(exc).__name__}"
        return {"status": f"error:{type(exc).__name__}", "images": [], "pages": []}
    finally:
        health.in_flight = max(0, health.in_flight - 1)


_REV_PROVIDER_ALIASES = {
    "yandex": "yandex_cbir",
    "yandex_cbir": "yandex_cbir",
    "cbir": "yandex_cbir",
    "tracemoe": "tracemoe",
    "trace.moe": "tracemoe",
    "saucenao": "saucenao",
    "iqdb": "iqdb",
    "ascii2d": "ascii2d",
    "bovw": "ascii2d",
}


async def reverse_search_image(
    image_bytes: bytes,
    *,
    allow_nsfw: bool = False,
    max_results: int = 8,
    saucenao_api_key: str = "",
    providers: Optional[Sequence[str]] = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Run concurrent reverse visual search on image bytes across sanctioned backends."""
    jpg_bytes = await asyncio.to_thread(_prepare_upload_jpeg, image_bytes)
    sn_key = str(saucenao_api_key or os.getenv("SAUCENAO_API_KEY", "") or "").strip()

    wanted: set[str] = set()
    if providers:
        for p in providers:
            norm = _REV_PROVIDER_ALIASES.get(str(p or "").strip().lower())
            if norm:
                wanted.add(norm)
    if not wanted:
        wanted = {"yandex_cbir", "tracemoe", "saucenao", "iqdb", "ascii2d"}

    async def _skip(empty: dict[str, Any]) -> dict[str, Any]:
        return {"status": "skipped", **empty}

    async with httpx.AsyncClient(
        timeout=float(timeout),
        follow_redirects=True,
        headers=_BROWSER_HEADERS,
    ) as client:
        y_res, t_res, s_res, i_res, a_res = await asyncio.gather(
            (
                _search_yandex_cbir(client, jpg_bytes, allow_nsfw=allow_nsfw, max_results=max_results)
                if "yandex_cbir" in wanted
                else _skip({"images": [], "pages": [], "visual_tags": [], "ocr_text": ""})
            ),
            (
                _search_tracemoe(client, jpg_bytes, allow_nsfw=allow_nsfw)
                if "tracemoe" in wanted
                else _skip({"anime_matches": []})
            ),
            (
                _search_saucenao(client, jpg_bytes, api_key=sn_key, allow_nsfw=allow_nsfw, max_results=max_results)
                if "saucenao" in wanted
                else _skip({"images": [], "pages": []})
            ),
            (
                _search_iqdb(client, jpg_bytes, allow_nsfw=allow_nsfw, max_results=max_results)
                if "iqdb" in wanted
                else _skip({"images": [], "pages": []})
            ),
            (
                _search_ascii2d(client, jpg_bytes, allow_nsfw=allow_nsfw, max_results=max_results)
                if "ascii2d" in wanted
                else _skip({"images": [], "pages": []})
            ),
        )

    cap_img = max(max_results, 10)
    cap_pg = max(max_results, 10)
    images: list[dict[str, Any]] = []
    pages: list[dict[str, Any]] = []
    seen_i: set[str] = set()
    seen_p: set[str] = set()

    # Balanced merge: exact art/comic sources (SauceNAO + Ascii2D BoVW/Color + IQDB) interleaved with Yandex CBIR
    s_pages = list(s_res.get("pages") or [])
    a_pages = list(a_res.get("pages") or [])
    i_pages = list(i_res.get("pages") or [])
    y_pages = list(y_res.get("pages") or [])
    for p in (*s_pages[:3], *a_pages[:3], *i_pages[:2], *y_pages, *s_pages[3:], *a_pages[3:], *i_pages[2:]):
        u = str(p.get("url") or "")
        if u and u not in seen_p:
            seen_p.add(u)
            pages.append(p)

    s_imgs = list(s_res.get("images") or [])
    a_imgs = list(a_res.get("images") or [])
    i_imgs = list(i_res.get("images") or [])
    y_imgs = list(y_res.get("images") or [])
    sn_img_quota = max(2, cap_img // 3)
    for im in (
        *y_imgs[: max(4, cap_img - sn_img_quota)],
        *s_imgs[: max(1, sn_img_quota - 1)],
        *a_imgs[:2],
        *i_imgs[:2],
        *y_imgs[max(4, cap_img - sn_img_quota) :],
        *s_imgs[max(1, sn_img_quota - 1) :],
        *a_imgs[2:],
        *i_imgs[2:],
    ):
        u = str(im.get("url") or "")
        if u and u not in seen_i:
            seen_i.add(u)
            images.append(im)

    anime_matches = list(t_res.get("anime_matches") or [])
    visual_tags = list(y_res.get("visual_tags") or [])
    ocr_text = str(y_res.get("ocr_text") or "")

    def _fmt_st(res_d: dict[str, Any], default: str = "unknown") -> str:
        st_s = str(res_d.get("status") or default)
        ra = res_d.get("retry_after")
        if ra and st_s in ("cooldown", "rate_limited"):
            return f"{st_s} ({ra}s)"
        return st_s

    backend_status = {
        "yandex_cbir": _fmt_st(y_res),
        "tracemoe": _fmt_st(t_res),
        "saucenao": _fmt_st(s_res, "not_configured"),
        "iqdb": _fmt_st(i_res),
        "ascii2d": _fmt_st(a_res),
    }
    by_provider = {
        "yandex_cbir": {
            "status": backend_status["yandex_cbir"],
            **({"retry_after": y_res["retry_after"]} if y_res.get("retry_after") else {}),
            "images": y_imgs[:cap_img],
            "pages": y_pages[:cap_pg],
            "visual_tags": visual_tags[:10],
            "ocr_text": ocr_text,
        },
        "saucenao": {
            "status": backend_status["saucenao"],
            **({"retry_after": s_res["retry_after"]} if s_res.get("retry_after") else {}),
            "images": s_imgs[:cap_img],
            "pages": s_pages[:cap_pg],
        },
        "ascii2d": {
            "status": backend_status["ascii2d"],
            **({"retry_after": a_res["retry_after"]} if a_res.get("retry_after") else {}),
            "images": a_imgs[:cap_img],
            "pages": a_pages[:cap_pg],
        },
        "iqdb": {
            "status": backend_status["iqdb"],
            **({"retry_after": i_res["retry_after"]} if i_res.get("retry_after") else {}),
            "images": i_imgs[:cap_img],
            "pages": i_pages[:cap_pg],
        },
        "tracemoe": {
            "status": backend_status["tracemoe"],
            **({"retry_after": t_res["retry_after"]} if t_res.get("retry_after") else {}),
            "anime_matches": anime_matches[:4],
        },
    }
    return {
        "ok": bool(images or pages or anime_matches or visual_tags or ocr_text),
        "images": images[:cap_img],
        "pages": pages[:cap_pg],
        "anime_matches": anime_matches[:4],
        "visual_tags": visual_tags[:10],
        "ocr_text": ocr_text,
        "backend_status": backend_status,
        "by_provider": by_provider,
    }
