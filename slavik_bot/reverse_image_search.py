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
import html as _html
import io
import json
import logging
import os
import re
from typing import Any, Optional, Sequence
from urllib.parse import parse_qs, urlsplit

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
        if "cbirSites" not in raw_json and "cbirSimilar" not in raw_json and "cbirTags" not in raw_json:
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

    # 3. Other sizes / higher-res exact copies
    os_blk = st.get("cbirOtherSizes") or {}
    other_sizes = _as_items(os_blk.get("sites") or os_blk.get("items"))
    for item in other_sizes[:max_results]:
        if not isinstance(item, dict):
            continue
        orig_u = _abs_url(
            (item.get("originalImage") or {}).get("url")
            or item.get("imageUrl")
            or item.get("url")
            or ""
        )
        pg_u = _abs_url(item.get("url") or item.get("pageUrl") or "")
        title = str(item.get("title") or "").strip()[:140]
        if orig_u and orig_u not in seen_img and _safe_url_ok(orig_u, title, allow_nsfw):
            seen_img.add(orig_u)
            row: dict[str, Any] = {
                "url": orig_u,
                "title": title,
                "description": "Точное совпадение (другой размер, Yandex CBIR)",
                "backend": "yandex_cbir",
                "match_kind": "exact_other_size",
            }
            if pg_u and pg_u != orig_u:
                row["source_url"] = pg_u
            oi = item.get("originalImage") or {}
            if isinstance(oi, dict) and oi.get("width") and oi.get("height"):
                row["width"] = int(oi["width"])
                row["height"] = int(oi["height"])
            out_images.append(row)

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
        if _is_captcha_response(str(r_up.url), r_up.text):
            return {"status": "captcha_gated", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        if r_up.status_code != 200:
            return {"status": f"http_{r_up.status_code}", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        data_up = r_up.json()
        blocks = data_up.get("blocks") or []
        params_up = (blocks[0].get("params") if blocks and isinstance(blocks[0], dict) else None) or {}
        cbir_id = str(params_up.get("cbirId") or "").strip()
        orig_url = str(params_up.get("originalImageUrl") or "").strip()
        if not cbir_id or not orig_url:
            return {"status": "upload_no_cbir_id", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}

        r_pg = await client.get(
            "https://yandex.com/images/search",
            params={"rpt": "imageview", "cbir_id": cbir_id, "url": orig_url},
        )
        if _is_captcha_response(str(r_pg.url), r_pg.text):
            return {"status": "captcha_gated", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        if r_pg.status_code != 200:
            return {"status": f"http_{r_pg.status_code}", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
        parsed = parse_yandex_cbir_html(r_pg.text, allow_nsfw=allow_nsfw, max_results=max_results)
        if not parsed.get("schema_recognized"):
            return {"status": "schema_unrecognized", **parsed}
        hits_n = len(parsed["images"]) + len(parsed["pages"])
        st_lbl = (
            f"ok ({len(parsed['images'])} imgs, {len(parsed['pages'])} pages)"
            if (hits_n or parsed["ocr_text"] or parsed["visual_tags"])
            else "no_matches"
        )
        return {"status": st_lbl, **parsed}
    except Exception as exc:
        log.debug("yandex_cbir failed: %s", exc)
        return {"status": f"error:{type(exc).__name__}", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}


async def _search_tracemoe(
    client: httpx.AsyncClient,
    jpg_bytes: bytes,
    *,
    allow_nsfw: bool = False,
) -> dict[str, Any]:
    try:
        r = await client.post(
            "https://api.trace.moe/search",
            params={"anilistInfo": ""},
            files={"image": ("query.jpg", jpg_bytes, "image/jpeg")},
        )
        if r.status_code == 429:
            return {"status": "rate_limited", "anime_matches": []}
        if r.status_code != 200:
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
                "similarity": round(sim * 100.0, 1),
                "title": title[:140],
                "episode": ep,
                "timestamp": f"{mm:02d}:{ss:02d}",
                "preview_url": _abs_url(item.get("image") or ""),
                "anilist_id": ani.get("id") if isinstance(ani, dict) else item.get("anilist"),
            })
        return {
            "status": f"ok ({len(matches)} high-conf)" if matches else "no_high_conf_hits",
            "anime_matches": matches,
        }
    except Exception as exc:
        log.debug("tracemoe failed: %s", exc)
        return {"status": f"error:{type(exc).__name__}", "anime_matches": []}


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
        return {"status": "not_configured", "images": [], "pages": []}
    try:
        r = await client.post(
            "https://saucenao.com/search.php",
            params={"output_type": 2, "numres": max(4, min(10, int(max_results))), "api_key": key},
            files={"file": ("query.jpg", jpg_bytes, "image/jpeg")},
        )
        if r.status_code == 429:
            return {"status": "rate_limited", "images": [], "pages": []}
        if r.status_code != 200:
            return {"status": f"http_{r.status_code}", "images": [], "pages": []}
        data = r.json()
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
        return {
            "status": f"ok ({len(pages)} pages)" if pages else "no_hits",
            "images": images,
            "pages": pages,
        }
    except Exception as exc:
        log.debug("saucenao failed: %s", exc)
        return {"status": f"error:{type(exc).__name__}", "images": [], "pages": []}


_REV_PROVIDER_ALIASES = {
    "yandex": "yandex_cbir",
    "yandex_cbir": "yandex_cbir",
    "cbir": "yandex_cbir",
    "tracemoe": "tracemoe",
    "trace.moe": "tracemoe",
    "saucenao": "saucenao",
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
        wanted = {"yandex_cbir", "tracemoe", "saucenao"}

    async def _skip(empty: dict[str, Any]) -> dict[str, Any]:
        return {"status": "skipped", **empty}

    async with httpx.AsyncClient(
        timeout=float(timeout),
        follow_redirects=True,
        headers=_BROWSER_HEADERS,
    ) as client:
        y_res, t_res, s_res = await asyncio.gather(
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
        )

    cap_img = max(max_results, 10)
    cap_pg = max(max_results, 8)
    images: list[dict[str, Any]] = []
    pages: list[dict[str, Any]] = []
    seen_i: set[str] = set()
    seen_p: set[str] = set()

    # Balanced merge: SauceNAO art pages first, but cap SauceNAO thumbnails so Yandex high-res images are never crowded out
    s_pages = list(s_res.get("pages") or [])
    y_pages = list(y_res.get("pages") or [])
    for p in (*s_pages[: max(3, cap_pg // 2)], *y_pages, *s_pages[max(3, cap_pg // 2) :]):
        u = str(p.get("url") or "")
        if u and u not in seen_p:
            seen_p.add(u)
            pages.append(p)

    s_imgs = list(s_res.get("images") or [])
    y_imgs = list(y_res.get("images") or [])
    sn_img_quota = max(2, cap_img // 3)
    for im in (*y_imgs[: max(4, cap_img - sn_img_quota)], *s_imgs[:sn_img_quota], *y_imgs[max(4, cap_img - sn_img_quota) :], *s_imgs[sn_img_quota:]):
        u = str(im.get("url") or "")
        if u and u not in seen_i:
            seen_i.add(u)
            images.append(im)

    anime_matches = list(t_res.get("anime_matches") or [])
    visual_tags = list(y_res.get("visual_tags") or [])
    ocr_text = str(y_res.get("ocr_text") or "")

    backend_status = {
        "yandex_cbir": str(y_res.get("status") or "unknown"),
        "tracemoe": str(t_res.get("status") or "unknown"),
        "saucenao": str(s_res.get("status") or "not_configured"),
    }
    by_provider = {
        "yandex_cbir": {
            "status": backend_status["yandex_cbir"],
            "images": y_imgs[:cap_img],
            "pages": y_pages[:cap_pg],
            "visual_tags": visual_tags[:10],
            "ocr_text": ocr_text,
        },
        "saucenao": {
            "status": backend_status["saucenao"],
            "images": s_imgs[:cap_img],
            "pages": s_pages[:cap_pg],
        },
        "tracemoe": {
            "status": backend_status["tracemoe"],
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
