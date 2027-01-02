"""Native fast JSON / oEmbed resolvers & searchers for major art platforms (v43).

Replaces slow SPA scraping and 60s gallery-dl subprocess timeouts on ArtStation, DeviantArt,
Zerochan, Pixiv, and Konachan with direct structured API calls (<400ms) returning verified
`{url, source_url, author, author_url, title, width, height, site}` metadata.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional
from urllib.parse import quote, quote_plus, urlsplit

import httpx

from .netguard import check_url_static
from .llm_base import is_hard_banned_web_query_or_url, is_unsafe_web_query_or_url

log = logging.getLogger("slavik.art_platforms")

_ZEROCHAN_UA = "SlavikBot/1.0 (art-reference; +https://t.me/slavik_sweet)"
_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Per-event-loop per-host concurrency semaphores to prevent Zerochan / Pixiv / CDN TCP resets during batch fetches
_HOST_SEMS: dict[tuple[int, str], asyncio.Semaphore] = {}
_HOST_CONCURRENCY_LIMITS = {
    "zerochan.net": 2,
    "pximg.net": 3,
    "pixiv.net": 2,
    "artstation.com": 4,
    "wixmp.com": 4,
    "deviantart.com": 4,
    "ngfiles.com": 4,
}


def host_download_semaphore(url: str) -> Optional[asyncio.Semaphore]:
    """Return a per-host asyncio.Semaphore for rate-sensitive art CDNs, or None if unbounded."""
    host = (urlsplit(url or "").hostname or "").lower().rstrip(".")
    if not host:
        return None
    matched = next((suf for suf in _HOST_CONCURRENCY_LIMITS if host == suf or host.endswith("." + suf)), "")
    if not matched:
        return None
    try:
        loop_id = id(asyncio.get_running_loop())
    except RuntimeError:
        return None
    key = (loop_id, matched)
    sem = _HOST_SEMS.get(key)
    if sem is None:
        if len(_HOST_SEMS) > 64:
            _HOST_SEMS.clear()
        sem = asyncio.Semaphore(_HOST_CONCURRENCY_LIMITS[matched])
        _HOST_SEMS[key] = sem
    return sem


def _safe_art_item(url: str, extra: str, allow_nsfw: bool) -> bool:
    if not url or not check_url_static(url)[0]:
        return False
    if is_hard_banned_web_query_or_url(f"{url} {extra}")[0]:
        return False
    if allow_nsfw:
        return True
    if is_unsafe_web_query_or_url(extra)[0]:
        return False
    return True


def _upgrade_artstation_cover(url: str) -> str:
    """ArtStation search returns smaller_square_cover_url; upgrade to high-res `large` when pattern matches."""
    u = str(url or "").strip()
    if not u:
        return ""
    if "/smaller_square/" in u:
        return u.replace("/smaller_square/", "/large/", 1)
    if "/small/" in u:
        return u.replace("/small/", "/large/", 1)
    return u


async def _fetch_json_resilient(
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    params: Optional[dict[str, Any]] = None,
    timeout: float = 12.0,
    try_cffi: bool = False,
) -> tuple[int, Any]:
    """Fetch JSON via httpx with optional curl_cffi Chrome TLS impersonation fallback for Cloudflare-fronted JSON APIs."""
    hdrs = dict(headers or {})
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=hdrs) as client:
        r = await client.get(url, params=params)
        if r.status_code == 200:
            try:
                return 200, r.json()
            except Exception:
                return 200, None
        status = r.status_code
    if try_cffi and status in (403, 429, 503):
        try:
            from curl_cffi import requests as c_req  # type: ignore[import-not-found]

            def _cffi_get() -> tuple[int, Any]:
                rc = c_req.get(url, params=params, headers=hdrs, impersonate="chrome", timeout=timeout)
                if rc.status_code == 200:
                    try:
                        return 200, rc.json()
                    except Exception:
                        return 200, None
                return int(rc.status_code), None

            return await asyncio.to_thread(_cffi_get)
        except Exception:
            pass
    return status, None


async def artstation_image_search(
    query: str,
    *,
    max_results: int = 12,
    allow_nsfw: bool = False,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Search ArtStation v2 JSON API returning artwork URLs with verified author name & artwork page link."""
    raw_q = re.sub(r"\bsite:\S+", " ", str(query or ""), flags=re.I).strip()
    raw_q = re.sub(r"\b(?:artstation|artwork|projects?)\b", " ", raw_q, flags=re.I).strip()
    raw_q = re.sub(r"\s+", " ", raw_q).strip()
    if not raw_q:
        return {"images": [], "status": "empty", "errors": []}
    lim = max(1, min(25, int(max_results or 12)))
    try:
        st, data = await _fetch_json_resilient(
            "https://www.artstation.com/api/v2/search/projects.json",
            params={"query": raw_q, "page": 1, "per_page": min(30, lim * 2), "sorting": "relevance"},
            headers={"User-Agent": _BROWSER_UA, "Accept": "application/json", "Referer": "https://www.artstation.com/"},
            timeout=timeout,
            try_cffi=True,
        )
    except Exception as exc:
        return {"images": [], "status": f"error:{type(exc).__name__}", "errors": [str(exc)[:140]]}
    if st != 200 or not isinstance(data, dict):
        return {"images": [], "status": f"http_{st}", "errors": [f"artstation http_{st}"]}
    rows = data.get("data") or []
    images: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        if (not allow_nsfw) and bool(item.get("hide_as_adult")):
            continue
        title = str(item.get("title") or "").strip()[:140]
        work_url = str(item.get("url") or "").strip()
        if not work_url and item.get("hash_id"):
            work_url = f"https://www.artstation.com/artwork/{item['hash_id']}"
        user = item.get("user") if isinstance(item.get("user"), dict) else {}
        author = str(user.get("full_name") or user.get("username") or "").strip()[:80]
        author_url = str(user.get("permalink") or "").strip()
        if not author_url and user.get("username"):
            author_url = f"https://www.artstation.com/{user['username']}"
        cover_raw = str(item.get("smaller_square_cover_url") or (item.get("cover") or {}).get("medium_image_url") or "").strip()
        img_url = _upgrade_artstation_cover(cover_raw)
        if not img_url or not _safe_art_item(img_url, f"{title} {author} {work_url}", allow_nsfw):
            continue
        desc_bits = [b for b in (f"автор: {author}" if author else "", f"страница: {work_url}" if work_url else "") if b]
        images.append({
            "url": img_url,
            "thumbnail_url": cover_raw,
            "source_url": work_url or img_url,
            "post_url": work_url or img_url,
            "title": title or (f"ArtStation by {author}" if author else "ArtStation artwork"),
            "description": " | ".join(desc_bits),
            "author": author,
            "author_url": author_url,
            "provider": "artstation",
            "detected_via": "art_api",
        })
        if len(images) >= lim:
            break
    return {"images": images, "status": "ok" if images else "empty", "errors": [], "queries": [raw_q]}


async def zerochan_image_search(
    query: str,
    *,
    max_results: int = 12,
    allow_nsfw: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Search Zerochan JSON endpoint with polite User-Agent and per-host throttle."""
    raw_q = re.sub(r"\bsite:\S+", " ", str(query or ""), flags=re.I).strip()
    stop = frozenset({"art", "fanart", "illustration", "image", "picture", "zerochan", "wallpaper", "beautiful", "artwork", "арт", "картинка"})
    toks = [t.strip("\"'") for t in re.split(r"[\s,]+", raw_q) if t.strip("\"'") and t.strip("\"'").lower() not in stop]
    if not toks:
        return {"images": [], "status": "empty", "errors": []}
    tag_slug = quote(" ".join(toks[:3]))
    lim = max(1, min(20, int(max_results or 12)))
    url = f"https://www.zerochan.net/{tag_slug}"
    sem = host_download_semaphore(url)
    try:
        if sem is not None:
            async with sem:
                st, data = await _fetch_json_resilient(
                    url,
                    params={"json": "1", "l": str(lim)},
                    headers={"User-Agent": _ZEROCHAN_UA, "Accept": "application/json"},
                    timeout=timeout,
                )
        else:
            st, data = await _fetch_json_resilient(
                url,
                params={"json": "1", "l": str(lim)},
                headers={"User-Agent": _ZEROCHAN_UA, "Accept": "application/json"},
                timeout=timeout,
            )
    except Exception as exc:
        return {"images": [], "status": f"error:{type(exc).__name__}", "errors": [str(exc)[:140]]}
    if st != 200 or not isinstance(data, dict):
        return {"images": [], "status": f"http_{st}", "errors": [] if st in (404, 410) else [f"zerochan http_{st}"]}
    items = data.get("items") or []
    images: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        zid = int(it.get("id") or 0)
        thumb = str(it.get("thumbnail") or "").strip()
        # Derive high-res static.zerochan.net URL from thumbnail or id
        img_url = str(it.get("full") or it.get("large") or "").strip()
        if not img_url and thumb:
            img_url = thumb.replace("s3.zerochan.net/", "static.zerochan.net/").replace(".240.", ".1024.").replace(".600.", ".1024.")
        if not img_url:
            continue
        primary = str(it.get("tag") or "").strip()
        tags = [str(t) for t in (it.get("tags") or [])[:12]]
        work_url = f"https://www.zerochan.net/{zid}" if zid else img_url
        if not _safe_art_item(img_url, f"{primary} {' '.join(tags)}", allow_nsfw):
            continue
        images.append({
            "url": img_url,
            "thumbnail_url": thumb,
            "source_url": work_url,
            "post_url": work_url,
            "title": f"{primary} (Zerochan #{zid})" if primary and zid else f"Zerochan #{zid}",
            "description": f"теги: {', '.join(tags[:6])}" if tags else primary,
            "author": "",
            "width": int(it.get("width") or 0),
            "height": int(it.get("height") or 0),
            "provider": "zerochan",
            "detected_via": "art_api",
        })
        if len(images) >= lim:
            break
    return {"images": images, "status": "ok" if images else "empty", "errors": [], "queries": [" ".join(toks[:3])]}


async def konachan_image_search(
    query: str,
    *,
    max_results: int = 10,
    allow_nsfw: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Search Konachan Moebooru JSON API (no 2-tag limit, returns artist/source links)."""
    raw_q = re.sub(r"\bsite:\S+", " ", str(query or ""), flags=re.I).strip()
    stop = frozenset({"art", "fanart", "illustration", "image", "picture", "meme", "pixiv", "twitter", "konachan", "арт", "картинка"})
    toks = [
        re.sub(r"[^a-z0-9_()-]+", "_", t.lower()).strip("_")
        for t in re.split(r"[\s,]+", raw_q)
        if t.strip() and t.lower() not in stop and re.search(r"[a-zA-Z0-9]", t)
    ]
    toks = [t for t in toks if len(t) >= 2][:4]
    if not toks:
        return {"images": [], "status": "empty", "errors": []}
    base_host = "konachan.com" if allow_nsfw else "konachan.net"
    tag_q = " ".join(toks)
    lim = max(1, min(20, int(max_results or 10)))
    try:
        st, posts = await _fetch_json_resilient(
            f"https://{base_host}/post.json",
            params={"tags": tag_q, "limit": min(25, lim * 2)},
            headers={"User-Agent": _ZEROCHAN_UA},
            timeout=timeout,
        )
    except Exception as exc:
        return {"images": [], "status": f"error:{type(exc).__name__}", "errors": [str(exc)[:140]]}
    if st != 200 or not isinstance(posts, list):
        return {"images": [], "status": f"http_{st}" if st != 200 else "empty", "errors": []}
    images: list[dict[str, Any]] = []
    for p in posts:
        if not isinstance(p, dict):
            continue
        rating = str(p.get("rating") or "s").lower()
        if not allow_nsfw and rating != "s":
            continue
        file_u = str(p.get("sample_url") or p.get("file_url") or "").strip()
        if not file_u:
            continue
        pid = int(p.get("id") or 0)
        post_u = f"https://{base_host}/post/show/{pid}" if pid else file_u
        orig_src = str(p.get("source") or "").strip()
        tags_s = str(p.get("tags") or "")[:180]
        if not _safe_art_item(file_u, f"{tags_s} {orig_src}", allow_nsfw):
            continue
        images.append({
            "url": file_u,
            "thumbnail_url": str(p.get("preview_url") or ""),
            "source_url": orig_src if orig_src.startswith(("http://", "https://")) else post_u,
            "post_url": post_u,
            "title": f"Konachan #{pid}",
            "description": f"теги: {tags_s[:120]}" + (f" | источник: {orig_src}" if orig_src.startswith("http") else ""),
            "author": str(p.get("author") or ""),
            "width": int(p.get("width") or 0),
            "height": int(p.get("height") or 0),
            "provider": "konachan",
            "detected_via": "booru_api",
        })
        if len(images) >= lim:
            break
    return {"images": images, "status": "ok" if images else "empty", "errors": [], "queries": [tag_q]}


async def resolve_art_platform_url(url: str, *, timeout: float = 12.0) -> Optional[dict[str, Any]]:
    """Resolve an artwork webpage URL (DeviantArt, ArtStation, Pixiv, Zerochan) into direct image URLs + verified author.
    Returns None if URL does not match a known fast JSON/oEmbed art platform."""
    raw = str(url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return None
    sp = urlsplit(raw)
    host = (sp.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    path = sp.path or ""

    # 1. DeviantArt oEmbed (<250ms, direct full-res + exact author_name + author_url)
    if (host == "deviantart.com" and "/art/" in path) or host == "fav.me":
        try:
            st, data = await _fetch_json_resilient(
                "https://backend.deviantart.com/oembed",
                params={"url": raw},
                headers={"User-Agent": _BROWSER_UA},
                timeout=timeout,
            )
            if st == 200 and isinstance(data, dict) and data.get("url"):
                img_u = str(data["url"]).strip()
                return {
                    "ok": True,
                    "site": "deviantart",
                    "work_url": raw,
                    "images": [img_u],
                    "author": str(data.get("author_name") or "").strip(),
                    "author_url": str(data.get("author_url") or "").strip(),
                    "title": str(data.get("title") or "").strip(),
                    "width": int(data.get("width") or 0),
                    "height": int(data.get("height") or 0),
                }
        except Exception as exc:
            log.debug("DeviantArt oEmbed failed for %s: %s", raw, exc)
        return None

    # 2. ArtStation project/artwork JSON
    if host == "artstation.com" or host.endswith(".artstation.com"):
        m = re.search(r"/(?:projects|artwork)/([A-Za-z0-9]+)", path)
        if m:
            slug = m.group(1)
            try:
                st, data = await _fetch_json_resilient(
                    f"https://www.artstation.com/projects/{slug}.json",
                    headers={"User-Agent": _BROWSER_UA, "Accept": "application/json", "Referer": "https://www.artstation.com/"},
                    timeout=timeout,
                    try_cffi=True,
                )
                if st == 200 and isinstance(data, dict):
                    imgs = [
                        str(a.get("image_url") or "").strip()
                        for a in (data.get("assets") or [])
                        if isinstance(a, dict) and a.get("has_image") and str(a.get("image_url") or "").startswith("http")
                    ]
                    if not imgs and data.get("cover_url"):
                        imgs = [_upgrade_artstation_cover(str(data["cover_url"]))]
                    user = data.get("user") if isinstance(data.get("user"), dict) else {}
                    if imgs:
                        return {
                            "ok": True,
                            "site": "artstation",
                            "work_url": str(data.get("permalink") or raw),
                            "images": imgs[:8],
                            "author": str(user.get("full_name") or user.get("username") or "").strip(),
                            "author_url": str(user.get("permalink") or "").strip(),
                            "title": str(data.get("title") or "").strip(),
                        }
            except Exception as exc:
                log.debug("ArtStation JSON failed for %s: %s", raw, exc)
        return None

    # 3. Pixiv artwork AJAX JSON
    if host == "pixiv.net":
        m = re.search(r"/artworks/(\d+)", path) or re.search(r"illust_id=(\d+)", sp.query or "")
        if m:
            iid = m.group(1)
            try:
                st, data = await _fetch_json_resilient(
                    f"https://www.pixiv.net/ajax/illust/{iid}",
                    headers={"User-Agent": _BROWSER_UA, "Referer": "https://www.pixiv.net/"},
                    timeout=timeout,
                )
                if st == 200 and isinstance(data, dict) and not data.get("error"):
                    body = data.get("body") or {}
                    urls_d = body.get("urls") if isinstance(body.get("urls"), dict) else {}
                    img_u = str(urls_d.get("regular") or urls_d.get("original") or "").strip()
                    uid = str(body.get("userId") or "").strip()
                    if img_u:
                        return {
                            "ok": True,
                            "site": "pixiv",
                            "work_url": f"https://www.pixiv.net/artworks/{iid}",
                            "images": [img_u],
                            "author": str(body.get("userName") or "").strip(),
                            "author_url": f"https://www.pixiv.net/users/{uid}" if uid else "",
                            "title": str(body.get("illustTitle") or body.get("title") or "").strip(),
                            "width": int(body.get("width") or 0),
                            "height": int(body.get("height") or 0),
                            "referer": "https://www.pixiv.net/",
                        }
            except Exception as exc:
                log.debug("Pixiv AJAX failed for %s: %s", raw, exc)
        return None

    # 4. Zerochan single item JSON
    if host == "zerochan.net":
        m = re.fullmatch(r"/(\d+)/?", path)
        if m:
            zid = m.group(1)
            sem = host_download_semaphore(raw)
            try:
                if sem is not None:
                    async with sem:
                        st, data = await _fetch_json_resilient(
                            f"https://www.zerochan.net/{zid}",
                            params={"json": "1"},
                            headers={"User-Agent": _ZEROCHAN_UA, "Accept": "application/json"},
                            timeout=timeout,
                        )
                else:
                    st, data = await _fetch_json_resilient(
                        f"https://www.zerochan.net/{zid}",
                        params={"json": "1"},
                        headers={"User-Agent": _ZEROCHAN_UA, "Accept": "application/json"},
                        timeout=timeout,
                    )
                if st == 200 and isinstance(data, dict):
                    img_u = str(data.get("full") or data.get("large") or "").strip()
                    if img_u:
                        return {
                            "ok": True,
                            "site": "zerochan",
                            "work_url": f"https://www.zerochan.net/{zid}",
                            "images": [img_u],
                            "author": str(data.get("source") or "").strip(),
                            "author_url": "",
                            "title": str(data.get("primary") or f"Zerochan #{zid}").strip(),
                            "width": int(data.get("width") or 0),
                            "height": int(data.get("height") or 0),
                        }
            except Exception as exc:
                log.debug("Zerochan JSON failed for %s: %s", raw, exc)
        return None

    return None
