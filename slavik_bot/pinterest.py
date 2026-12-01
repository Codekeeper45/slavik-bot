"""Public Pinterest Search, Pin & Board Extractor for Slavik (zero OAuth/API keys).

Supports:
- Public pin search via Pinterest's public BaseSearchResource (session-cookie primed, cached 15 min)
- Public board reading via RSS (`/<user>/<board>.rss`) with HTML fallback
- Public pin extraction (`pin.it/...` and `pinterest.com/pin/<id>/`) with strict host-pinned SSRF checks
- Layer-1 NSFW/shock/extremism query & title filtering (actual image bytes are additionally verified
  by MediaEgressGate fail-closed before ever being sent or used as art references).
"""
from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any, Optional

import httpx

from .llm import is_unsafe_web_query_or_url
from .netguard import SSRFError, safe_get

log = logging.getLogger("slavik.pinterest")

_PINTEREST_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_PINTEREST_VALID_TLDS = (
    "com", "co.uk", "de", "fr", "es", "it", "jp", "ru", "ca", "com.au", "com.mx",
    "pt", "nl", "pl", "se", "ch", "at", "kr", "nz", "ie", "cl", "co", "dk", "ph", "be",
)
_PINTEREST_HOST_RE = re.compile(
    rf"^(?:[a-z0-9-]+\.)?pinterest\.(?:{'|'.join(re.escape(t) for t in _PINTEREST_VALID_TLDS)})$|^pin\.it$",
    re.I,
)
_BOARD_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,80}$")
_RESERVED_PATHS = frozenset({
    "pin", "search", "ideas", "today", "explore", "resource", "settings",
    "login", "signup", "business", "about", "categories", "topics", "_",
})
_PINIMG_URL_RE = re.compile(
    r"https://i\.pinimg\.com/(?:originals|736x|564x|474x|236x)/[A-Za-z0-9/_-]+\.(?:jpg|jpeg|png|webp)",
    re.I,
)


def is_pinterest_url(url: str) -> bool:
    try:
        u = urllib.parse.urlparse((url or "").strip())
        if u.scheme not in ("http", "https"):
            return False
        host = (u.hostname or "").lower()
        return bool(_PINTEREST_HOST_RE.match(host))
    except Exception:
        return False


def is_pinimg_url(url: str) -> bool:
    try:
        u = urllib.parse.urlparse((url or "").strip())
        return u.scheme in ("http", "https") and (u.hostname or "").lower() == "i.pinimg.com"
    except Exception:
        return False


def parse_board_ref(raw: str) -> Optional[tuple[str, str]]:
    """Parse 'https://www.pinterest.com/user/board/' or 'user/board' into (user, board)."""
    s = (raw or "").strip()
    if not s:
        return None
    if s.startswith(("http://", "https://")):
        if not is_pinterest_url(s):
            return None
        path = urllib.parse.urlparse(s).path
    else:
        path = s
    segs = [urllib.parse.unquote(p).strip() for p in path.strip("/").split("/") if p.strip()]
    if len(segs) < 2:
        return None
    user, board = segs[0], segs[1].removesuffix(".rss")
    if user.lower() in _RESERVED_PATHS or board.lower() in _RESERVED_PATHS:
        return None
    if not (_BOARD_SEG_RE.match(user) and _BOARD_SEG_RE.match(board)):
        return None
    return user, board


def _upgrade_pinimg_url(url: str, target: str = "736x") -> str:
    if not is_pinimg_url(url):
        return url
    return re.sub(r"https://i\.pinimg\.com/(?:236x|474x|564x)/", f"https://i.pinimg.com/{target}/", url, count=1)


def _extract_meta(page_html: str, prop: str) -> str:
    m = re.search(
        rf'<meta[^>]+(?:property|name)=["\']{re.escape(prop)}["\'][^>]+content=["\']([^"\']+)["\']',
        page_html,
        re.I,
    )
    if not m:
        m = re.search(
            rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']{re.escape(prop)}["\']',
            page_html,
            re.I,
        )
    return html.unescape(m.group(1)).strip() if m else ""


class PinterestClient:
    """Async public Pinterest client (session cookies cached 15 min, zero API keys)."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._csrf: str = ""
        self._session_ts: float = 0.0
        self._lock = asyncio.Lock()

    async def _ensure_client(self, force_refresh: bool = False) -> tuple[httpx.AsyncClient, str]:
        async with self._lock:
            now = time.monotonic()
            if self._client is None or self._client.is_closed:
                self._client = httpx.AsyncClient(
                    headers={
                        "User-Agent": _PINTEREST_UA,
                        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
                    },
                    follow_redirects=True,
                    timeout=14.0,
                )
                self._csrf = ""
                self._session_ts = 0.0
            if force_refresh or not self._csrf or (now - self._session_ts) > 900.0:
                try:
                    await self._client.get("https://www.pinterest.com/search/pins/?q=art")
                    self._csrf = str(self._client.cookies.get("csrftoken") or "")
                    self._session_ts = time.monotonic()
                except Exception as e:
                    log.debug("Pinterest cookie prime failed: %s", e)
            return self._client, self._csrf

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def search_pins(self, query: str, max_results: int = 8) -> dict[str, Any]:
        q = (query or "").strip()[:140]
        if not q:
            return {"error": "Пустой запрос для поиска в Pinterest.", "pins": []}
        bad, reason = is_unsafe_web_query_or_url(q)
        if bad:
            return {"error": f"ОТКАЗ_ФИЛЬТРА: запрос заблокирован фильтром безопасности ({reason}).", "pins": []}

        lim = max(1, min(12, int(max_results or 8)))
        q_enc = urllib.parse.quote(q)
        src_url = f"/search/pins/?q={q_enc}"
        params = {
            "source_url": src_url,
            "data": json.dumps(
                {"options": {"query": q, "scope": "pins", "page_size": min(25, lim * 2 + 4)}, "context": {}}
            ),
        }

        raw_results: list[dict[str, Any]] = []
        last_err = ""
        for attempt in range(2):
            hc, csrf = await self._ensure_client(force_refresh=(attempt > 0))
            hdrs = {
                "X-Requested-With": "XMLHttpRequest",
                "X-Pinterest-AppState": "active",
                "X-Pinterest-Source-Url": src_url,
                "X-Pinterest-PWS-Handler": "www/search/[scope].js",
                "X-CSRFToken": csrf,
                "Referer": "https://www.pinterest.com" + src_url,
                "Accept": "application/json, text/javascript, */*, q=0.01",
            }
            try:
                r = await hc.get(
                    "https://www.pinterest.com/resource/BaseSearchResource/get/",
                    params=params,
                    headers=hdrs,
                )
                if r.status_code in (401, 403) and attempt == 0:
                    continue
                r.raise_for_status()
                j = r.json()
                raw_results = list((((j.get("resource_response") or {}).get("data") or {}).get("results") or []))
                break
            except Exception as e:
                last_err = str(e)
                if attempt == 0:
                    continue

        pins: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            if item.get("is_promoted") or item.get("is_video"):
                continue
            imgs = item.get("images") or {}
            if not isinstance(imgs, dict):
                continue
            best = imgs.get("orig") or imgs.get("736x") or imgs.get("564x") or imgs.get("474x") or {}
            thumb = imgs.get("474x") or imgs.get("236x") or best
            img_url = str((best or {}).get("url") or "").strip()
            if not img_url or not is_pinimg_url(img_url) or img_url in seen:
                continue
            w = int((best or {}).get("width") or 0)
            h = int((best or {}).get("height") or 0)
            if (w and w < 150) or (h and h < 150):
                continue
            title = str(item.get("grid_title") or item.get("title") or "").strip()[:140]
            desc = str(item.get("auto_alt_text") or item.get("description") or "").strip()[:200]
            bad_item, _ = is_unsafe_web_query_or_url(f"{title} {desc} {item.get('domain') or ''}")
            if bad_item:
                continue
            seen.add(img_url)
            pid = str(item.get("id") or "").strip()
            pin_url = f"https://www.pinterest.com/pin/{pid}/" if pid.isdigit() else ""
            pins.append({
                "pin_id": pid,
                "pin_url": pin_url,
                "image_url": img_url,
                "thumb_url": str((thumb or {}).get("url") or img_url),
                "width": w,
                "height": h,
                "title": title or desc[:90],
                "description": desc,
            })
            if len(pins) >= lim:
                break

        if not pins and last_err:
            return {"query": q, "error": f"Pinterest временно недоступен: {last_err[:160]}", "pins": []}
        return {"query": q, "pins": pins}

    async def fetch_board(self, board_ref: str, max_results: int = 12) -> dict[str, Any]:
        parsed = parse_board_ref(board_ref)
        if not parsed:
            return {
                "error": "Укажи ссылку на публичную доску вида https://www.pinterest.com/user/board/ или user/board.",
                "pins": [],
            }
        user, board = parsed
        lim = max(1, min(20, int(max_results or 12)))
        rss_url = f"https://www.pinterest.com/{urllib.parse.quote(user)}/{urllib.parse.quote(board)}.rss"
        board_url = f"https://www.pinterest.com/{urllib.parse.quote(user)}/{urllib.parse.quote(board)}/"

        hc, _ = await self._ensure_client()
        pins: list[dict[str, Any]] = []
        board_title = f"{user}/{board}"
        try:
            r = await hc.get(rss_url, headers={"Accept": "application/rss+xml, application/xml, text/xml"})
            if r.status_code == 200 and "<rss" in r.text[:600].lower():
                root = ET.fromstring(r.text)
                ch = root.find("channel")
                if ch is not None:
                    bt = (ch.findtext("title") or "").strip()
                    if bt:
                        board_title = bt[:120]
                    for it in ch.findall("item"):
                        title = (it.findtext("title") or "").strip()[:140]
                        link = (it.findtext("link") or "").strip()
                        desc_raw = (it.findtext("description") or "").strip()
                        m_img = _PINIMG_URL_RE.search(desc_raw)
                        if not m_img:
                            continue
                        img_url = _upgrade_pinimg_url(m_img.group(0), "736x")
                        desc_clean = re.sub(r"<[^>]+>", " ", html.unescape(desc_raw))
                        desc_clean = re.sub(r"\s+", " ", desc_clean).strip()[:180]
                        bad_item, _ = is_unsafe_web_query_or_url(f"{title} {desc_clean}")
                        if bad_item:
                            continue
                        pins.append({
                            "pin_url": link if is_pinterest_url(link) else "",
                            "image_url": img_url,
                            "title": title or desc_clean[:90],
                            "description": desc_clean,
                        })
                        if len(pins) >= lim:
                            break
        except Exception as e:
            log.debug("Pinterest board RSS failed (%s/%s): %s", user, board, e)

        if not pins:
            # Fallback: fetch public board HTML and extract pinimg URLs
            try:
                r2 = await hc.get(board_url)
                if r2.status_code == 200:
                    bt = _extract_meta(r2.text, "og:title")
                    if bt:
                        board_title = bt[:120]
                    seen: set[str] = set()
                    for m in _PINIMG_URL_RE.finditer(r2.text):
                        u = _upgrade_pinimg_url(m.group(0), "736x")
                        if u in seen:
                            continue
                        seen.add(u)
                        pins.append({"pin_url": board_url, "image_url": u, "title": board_title, "description": ""})
                        if len(pins) >= lim:
                            break
            except Exception as e:
                return {"error": f"Не удалось прочитать доску {user}/{board}: {e}", "pins": []}

        return {"board": f"{user}/{board}", "board_title": board_title, "board_url": board_url, "pins": pins}

    async def fetch_pin(self, url: str) -> dict[str, Any]:
        u = (url or "").strip()
        if not is_pinterest_url(u):
            return {"error": "Это не ссылка Pinterest (нужен pinterest.com/pin/... или pin.it/...)."}

        # Manual host-pinned redirect follow via safe_get (SSRF + DNS-pinning + Pinterest domain allowlist)
        cur = u
        page_html = ""
        hdrs_pin = {"User-Agent": _PINTEREST_UA, "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8"}
        for _ in range(5):
            if not is_pinterest_url(cur):
                return {"error": "Редирект ведёт за пределы Pinterest — заблокировано."}
            try:
                r = await safe_get(cur, max_bytes=1_500_000, timeout=12.0, max_redirects=0, return_redirect=True, headers=hdrs_pin)
            except SSRFError as e:
                return {"error": f"URL заблокирован защитой SSRF: {e}"}
            except Exception as e:
                return {"error": f"Не удалось загрузить пин Pinterest: {e}"}
            if r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("location", "")
                if not loc:
                    break
                cur = urllib.parse.urljoin(cur, loc)
                continue
            if not r.is_success:
                return {"error": f"Pinterest вернул HTTP {r.status_code} для этого пина."}
            page_html = r.text()[:1_500_000]
            break

        if not page_html:
            return {"error": "Не удалось загрузить страницу пина Pinterest."}

        title = _extract_meta(page_html, "og:title")[:160]
        desc = _extract_meta(page_html, "og:description")[:300]
        og_img = _extract_meta(page_html, "og:image")
        if og_img and is_pinimg_url(og_img):
            img_url = _upgrade_pinimg_url(og_img, "736x")
        else:
            m_any = _PINIMG_URL_RE.search(page_html)
            img_url = _upgrade_pinimg_url(m_any.group(0), "736x") if m_any else ""

        bad, reason = is_unsafe_web_query_or_url(f"{title} {desc} {cur}")
        if bad:
            return {"error": f"ОТКАЗ_ФИЛЬТРА: пин заблокирован фильтром безопасности ({reason})."}
        if not img_url:
            return {"error": "Не нашёл картинку на этой странице Pinterest.", "url": cur, "title": title, "description": desc}

        return {
            "url": cur,
            "image_url": img_url,
            "title": title,
            "description": desc,
        }


_DEFAULT_CLIENT: Optional[PinterestClient] = None


def get_pinterest_client() -> PinterestClient:
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = PinterestClient()
    return _DEFAULT_CLIENT
