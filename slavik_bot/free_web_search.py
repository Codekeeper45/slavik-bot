"""Hermes-style free, keyless web search, image search & page extraction for Slavik.

Combines two zero-key tiers modeled directly on Hermes Agent (`plugins/web/keyless_mcp.py` + `plugins/web/ddgs/provider.py`):
1. Keyless public MCP/API ring (`exa` -> `parallel` -> `keenable`) over async `httpx` with round-robin + automatic failover
   on rate-limit / HTTP 401/402/403/5xx / timeout (~0.7-1.3s typical latency, supports both search and markdown extract).
2. Isolated subprocess `ddgs` (`DDGS().text()` / `DDGS().news()` / `DDGS().images()`) with hard wall-clock termination
   so native `primp`/GIL stalls can NEVER freeze Slavik's asyncio event loop.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
import threading
import time
import uuid
from typing import Any, Optional, Sequence
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from .web_evidence import (
    DomainScope, ProviderResult, _path_matches, annotate_provider_rows as _annotate_provider_rows,
    canonicalize_url as _canonicalize_url_for_dedup, extract_site_constraints as _extract_site_constraints,
    rrf_fuse_batches, without_sites,
)

log = logging.getLogger("slavik.free_web")

EXA_MCP_URL = "https://mcp.exa.ai/mcp"
PARALLEL_MCP_URL = "https://search.parallel.ai/mcp"
KEENABLE_API_URL = "https://api.keenable.ai"

_SESSION_ID = uuid.uuid4().hex
_USER_AGENT = "slavik-agent/1.0"
_KEENABLE_TITLE = "slavik-agent"

_SEARCH_RING: tuple[str, ...] = ("parallel", "keenable", "exa")
_EXTRACT_RING: tuple[str, ...] = ("parallel", "exa", "keenable")
_ALL_SEARCH_PROVIDERS: frozenset[str] = frozenset({"parallel", "keenable", "exa", "ddgs"})
_ring_lock = threading.Lock()
_search_cursor = int(_SESSION_ID, 16) % len(_SEARCH_RING)
_extract_cursor = int(_SESSION_ID, 16) % len(_EXTRACT_RING)

_EXA_LABELS = ("Title:", "URL:", "Highlights:", "Published:", "Author:", "Text:")
_TIME_RANGE_TO_DDGS = {"day": "d", "week": "w", "month": "m", "year": "y"}

_RATE_LIMIT_MARKERS = (
    "rate limit",
    "rate-limit",
    "ratelimit",
    "too many requests",
    "429",
    "quota exceeded",
    "slow down",
)
_VENDOR_REFUSAL_RE = re.compile(
    r"(?:http(?:\s+status)?|status(?:\s+code)?)\s*[:=']*\s*(?:40[123]|429|5\d\d)\b",
    re.I,
)


class FreeWebError(RuntimeError):
    """Raised when a free keyless vendor fails on transport, rate-limit, or protocol."""


class NoSearchResults(FreeWebError):
    """Legacy callers expect an exception. The orchestrator also needs the individual statuses."""

    def __init__(self, data):
        self.data = data
        detail = ", ".join(f"{name}: {status}" for name, status in data["provider_status"].items())
        super().__init__(detail or "empty")


def _next_order(ring: tuple[str, ...], *, for_extract: bool = False) -> list[str]:
    global _search_cursor, _extract_cursor
    with _ring_lock:
        if for_extract:
            start = _extract_cursor
            _extract_cursor = (_extract_cursor + 1) % len(ring)
        else:
            start = _search_cursor
            _search_cursor = (_search_cursor + 1) % len(ring)
    return list(ring[start:] + ring[:start])


def _is_failover_error(msg: str) -> bool:
    low = (msg or "").lower()
    if any(m in low for m in _RATE_LIMIT_MARKERS):
        return True
    if _VENDOR_REFUSAL_RE.search(msg or ""):
        return True
    if any(t in low for t in ("timeout", "timed out", "connect", "eof", "reset", "network", "unrecognized")):
        return True
    return False


def _filter_results_by_domains(
    rows: list[dict[str, Any]],
    include_domains: Optional[list[str]] = None,
    exclude_domains: Optional[list[str]] = None,
    path_prefixes: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    scope = DomainScope.build("", include_domains, exclude_domains)
    return [r for r in rows if scope.allows(r.get("url"))
            and (not path_prefixes or any(_path_matches(urlsplit(r["url"]).path, p) for p in path_prefixes))]


def _apply_domain_scope_to_query(query: str, include_domains: Optional[list[str]]) -> str:
    inc = [str(d).strip().lower() for d in (include_domains or []) if str(d).strip()]
    if not inc:
        return query
    if "site:" in query.lower():
        return query
    if len(inc) == 1:
        return f"site:{inc[0]} {query}"
    scoped = " OR ".join(f"site:{d}" for d in inc[:3])
    return f"({scoped}) {query}"


def _parse_mcp_body(body: str) -> str:
    """Extract first text item from plain-JSON (Parallel) or SSE `data: {...}` (Exa) MCP response."""

    def _from_payload(payload: str) -> Optional[str]:
        payload = payload.strip()
        if not payload.startswith("{"):
            return None
        data = json.loads(payload)
        err = data.get("error")
        if err:
            raise FreeWebError(str(err.get("message") if isinstance(err, dict) else err))
        result = data.get("result") or {}
        texts = [str(c.get("text") or "") for c in (result.get("content") or []) if isinstance(c, dict)]
        if result.get("isError"):
            raise FreeWebError(" ".join(t for t in texts if t) or "MCP tool call failed")
        return next((t for t in texts if t), "")

    stripped = (body or "").strip()
    candidates: list[str] = [stripped] if stripped.startswith("{") else []
    candidates += [line[len("data: "):] for line in re.split(r"\r\n|\r|\n", body or "") if line.startswith("data: ")]
    envelope_seen = False
    for cand in candidates:
        try:
            text = _from_payload(cand)
        except json.JSONDecodeError:
            continue
        if text:
            return text
        if text == "":
            envelope_seen = True
    raise FreeWebError("MCP response contained no text content" if envelope_seen else "Unrecognized MCP response shape")


def _parse_exa_search_text(text: str, limit: int) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for block in (text or "").split("\n---\n"):
        title = url = pub = ""
        body_lines: list[str] = []
        in_body = False
        for raw_ln in block.splitlines():
            s = raw_ln.strip()
            if s.startswith("Title:"):
                title = s[len("Title:"):].strip()
                in_body = False
            elif s.startswith("URL:"):
                url = s[len("URL:"):].strip()
                in_body = False
            elif s.startswith("Published:"):
                pub = s[len("Published:"):].strip()
                in_body = False
            elif s.startswith(("Highlights:", "Text:")):
                rest = s.split(":", 1)[1].strip()
                if rest:
                    body_lines.append(rest)
                in_body = True
            elif s.startswith(_EXA_LABELS):
                in_body = False
            elif in_body and s:
                body_lines.append(s)
        if url.startswith(("http://", "https://")):
            results.append({
                "title": title or url,
                "url": url,
                "published_date": pub,
                "score": round(max(0.1, 1.0 - 0.05 * len(results)), 4),
                "content": " ".join(body_lines).strip(),
            })
        if limit and len(results) >= limit:
            break
    return results


async def _mcp_call(url: str, tool: str, arguments: dict[str, Any], *, timeout: float = 20.0) -> str:
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": _USER_AGENT,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as hc:
            resp = await hc.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        raise FreeWebError(f"transport failed: {exc}") from exc
    text = resp.content.decode("utf-8", errors="replace")
    if resp.status_code >= 400:
        raise FreeWebError(f"HTTP {resp.status_code}: {text[:240]}")
    return _parse_mcp_body(text)


async def _exa_search(query: str, limit: int, *, timeout: float = 18.0) -> list[dict[str, Any]]:
    raw = await _mcp_call(
        EXA_MCP_URL,
        "web_search_exa",
        {"query": query, "numResults": max(1, min(15, int(limit)))},
        timeout=timeout,
    )
    return _parse_exa_search_text(raw, limit)


async def _parallel_search(query: str, limit: int, *, timeout: float = 18.0) -> list[dict[str, Any]]:
    raw = await _mcp_call(
        PARALLEL_MCP_URL,
        "web_search",
        {"objective": query, "search_queries": [query], "session_id": _SESSION_ID},
        timeout=timeout,
    )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise FreeWebError(f"Parallel invalid JSON: {exc}") from exc
    out: list[dict[str, Any]] = []
    for i, r in enumerate((parsed.get("results") or [])[: max(1, int(limit))]):
        if not isinstance(r, dict):
            continue
        u = str(r.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        excerpts = r.get("excerpts") or []
        content = " ".join(str(x) for x in excerpts if x) if isinstance(excerpts, list) else str(excerpts or "")
        out.append({
            "title": str(r.get("title") or u).strip(),
            "url": u,
            "published_date": str(r.get("publish_date") or r.get("published_date") or "").strip(),
            "score": round(max(0.1, 1.0 - 0.05 * i), 4),
            "content": content.strip(),
        })
    return out


async def _keenable_search(query: str, limit: int, *, timeout: float = 18.0) -> list[dict[str, Any]]:
    headers = {"X-Keenable-Title": _KEENABLE_TITLE, "Content-Type": "application/json", "User-Agent": _USER_AGENT}
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as hc:
            resp = await hc.post(
                f"{KEENABLE_API_URL}/v1/search/public",
                headers=headers,
                json={"query": query, "max_results": max(1, min(15, int(limit)))},
            )
    except httpx.HTTPError as exc:
        raise FreeWebError(f"Keenable transport failed: {exc}") from exc
    if resp.status_code >= 400:
        raise FreeWebError(f"HTTP {resp.status_code}: {resp.text[:240]}")
    try:
        data = resp.json()
    except Exception as exc:
        raise FreeWebError(f"Keenable invalid JSON: {exc}") from exc
    out: list[dict[str, Any]] = []
    for i, r in enumerate((data.get("results") or [])[: max(1, int(limit))]):
        if not isinstance(r, dict):
            continue
        u = str(r.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        out.append({
            "title": str(r.get("title") or u).strip(),
            "url": u,
            "published_date": str(r.get("published_date") or r.get("date") or "").strip(),
            "score": round(max(0.1, 1.0 - 0.05 * i), 4),
            "content": str(r.get("snippet") or r.get("description") or r.get("content") or "").strip(),
        })
    return out


_rrf_fuse_results = rrf_fuse_batches  # legacy imports


_DDGS_WORKER_CODE = r"""
import json, sys
req = json.loads(sys.stdin.read())
mode = req.get("mode", "text")
query = req.get("query", "")
limit = int(req.get("limit", 6))
timelimit = req.get("timelimit") or None
safesearch = req.get("safesearch", "moderate")
region = req.get("region") or None
size = req.get("size") or None
type_image = req.get("type_image") or None
from ddgs import DDGS
with DDGS(timeout=10) as client:
    if mode == "images":
        kw = {"max_results": limit, "safesearch": safesearch, "timelimit": timelimit}
        if region:
            kw["region"] = region
        if size:
            kw["size"] = size
        if type_image:
            kw["type_image"] = type_image
        try:
            rows = list(client.images(query, **kw) or [])
        except TypeError:
            rows = list(client.images(query, max_results=limit, safesearch=safesearch, timelimit=timelimit) or [])
    elif mode == "news":
        kw = {"max_results": limit, "safesearch": safesearch, "timelimit": timelimit}
        if region:
            kw["region"] = region
        try:
            rows = list(client.news(query, **kw) or [])
        except TypeError:
            rows = list(client.news(query, max_results=limit, safesearch=safesearch, timelimit=timelimit) or [])
    else:
        kw = {"max_results": limit, "safesearch": safesearch, "timelimit": timelimit}
        if region:
            kw["region"] = region
        try:
            rows = list(client.text(query, **kw) or [])
        except TypeError:
            rows = list(client.text(query, max_results=limit, safesearch=safesearch, timelimit=timelimit) or [])
sys.stdout.write(json.dumps({"ok": True, "rows": rows[:limit]}, ensure_ascii=False))
"""


_DDGS_LOOP_SEMS: dict[int, asyncio.Semaphore] = {}


def _ddgs_sem() -> asyncio.Semaphore:
    lid = id(asyncio.get_running_loop())
    sem = _DDGS_LOOP_SEMS.get(lid)
    if sem is None:
        if len(_DDGS_LOOP_SEMS) > 16:
            _DDGS_LOOP_SEMS.clear()
        sem = asyncio.Semaphore(2)
        _DDGS_LOOP_SEMS[lid] = sem
    return sem


async def _run_ddgs_subprocess(
    mode: str,
    query: str,
    limit: int,
    *,
    timelimit: str = "",
    safesearch: str = "moderate",
    region: str = "",
    size: str = "",
    type_image: str = "",
    timeout: float = 18.0,
) -> list[dict[str, Any]]:
    """Run `ddgs` inside a disposable subprocess with hard kill timeout and concurrency cap."""
    payload = json.dumps(
        {
            "mode": mode,
            "query": query,
            "limit": max(1, min(24, int(limit))),
            "timelimit": timelimit or None,
            "safesearch": safesearch,
            "region": (region or "").strip() or None,
            "size": (size or "").strip() or None,
            "type_image": (type_image or "").strip() or None,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    async with _ddgs_sem():
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            _DDGS_WORKER_CODE,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(payload), timeout=timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            try:
                proc.terminate()
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                    await proc.wait()
                except Exception:
                    pass
            if isinstance(sys.exc_info()[1], asyncio.CancelledError):
                raise
            raise FreeWebError(f"ddgs {mode} timed out after {timeout:.0f}s")
    if proc.returncode != 0:
        raw_err = stderr_b.decode("utf-8", errors="replace").strip()
        # Capture the tail (actual exception class & message), not the boilerplate "Traceback (most recent call last):" header!
        err_lines = [ln.strip() for ln in raw_err.splitlines() if ln.strip()]
        err_s = (err_lines[-1] if err_lines else raw_err)[-240:]
        raise FreeWebError(f"ddgs {mode} exited {proc.returncode}: {err_s}")
    try:
        parsed = json.loads(stdout_b.decode("utf-8", errors="replace"))
    except Exception as exc:
        raise FreeWebError(f"ddgs {mode} bad JSON: {exc}") from exc
    return list(parsed.get("rows") or [])


async def ddgs_text_search(
    query: str,
    limit: int = 5,
    *,
    topic: str = "general",
    time_range: str = "",
    region: str = "",
    allow_nsfw: bool = False,
    timeout: float = 18.0,
) -> list[dict[str, Any]]:
    mode = "news" if topic == "news" else "text"
    tl = _TIME_RANGE_TO_DDGS.get((time_range or "").strip().lower(), "")
    raw_rows = await _run_ddgs_subprocess(
        mode,
        query,
        limit,
        timelimit=tl,
        safesearch=("off" if allow_nsfw else "moderate"),
        region=region,
        timeout=timeout,
    )
    out: list[dict[str, Any]] = []
    for i, r in enumerate(raw_rows[: max(1, int(limit))]):
        if not isinstance(r, dict):
            continue
        u = str(r.get("href") or r.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        out.append({
            "title": str(r.get("title") or u).strip(),
            "url": u,
            "published_date": str(r.get("date") or r.get("published_date") or "").strip(),
            "score": round(max(0.1, 1.0 - 0.05 * i), 4),
            "content": str(r.get("body") or r.get("snippet") or "").strip(),
        })
    return out


_DDGS_SIZE_MAP = {
    "small": "Small",
    "medium": "Medium",
    "large": "Large",
    "wallpaper": "Wallpaper",
}
_DDGS_IMAGE_TYPE_MAP = {
    "photo": "photo",
    "clipart": "clipart",
    "gif": "gif",
    "transparent": "transparent",
    "line": "line",
}


def error_status(exc: BaseException) -> str:
    message = str(exc).lower()
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)) or "timeout" in message or "timed out" in message:
        return "timeout"
    if any(marker in message for marker in _RATE_LIMIT_MARKERS):
        return "rate_limited"
    return "provider_error"


class _BingImages(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []

    def handle_starttag(self, tag, attrs):
        data = dict(attrs).get("m")
        if not data:
            return
        try:
            item = json.loads(data)
        except (ValueError, RecursionError):
            return
        if isinstance(item, dict) and item.get("murl"):
            self.rows.append({
                "url": item["murl"], "thumbnail_url": item.get("turl") or "",
                "source_url": item.get("purl") or "", "title": item.get("t") or "",
                "width": item.get("w"), "height": item.get("h"),
            })


def _image_batch(provider, rows, scope, limit, applied):
    images = []
    seen = set()
    for row in rows:
        url = str(row.get("url") or "")
        key = _canonicalize_url_for_dedup(url)
        if not key or key in seen or not scope.allows(url, row.get("source_url")):
            continue
        seen.add(key)
        for field in ("width", "height"):
            try:
                row[field] = int(row.get(field) or 0)
            except (TypeError, ValueError, OverflowError):
                row[field] = 0
        images.append(dict(row, provider=provider, detected_via="image_index"))
        if len(images) >= limit:
            break
    return {"provider": provider, "images": images, "applied_filters": applied, "error": "",
            "status": "ok" if images else ("filtered" if rows else "empty")}


def _image_failure(provider, exc, applied):
    return {"provider": provider, "images": [], "applied_filters": applied,
            "status": error_status(exc), "error": str(exc)[:200] or type(exc).__name__}


async def bing_image_search(query: str, max_results: int = 8, *, allow_nsfw: bool = False,
                            include_domains=None, exclude_domains=None, timeout: float = 18.0) -> dict[str, Any]:
    scope = DomainScope.build(query, include_domains, exclude_domains)
    applied = {"adlt": "off" if allow_nsfw else "moderate"}
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept-Language": "en-US,en;q=0.9,ru;q=0.8",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, headers=headers, follow_redirects=True) as client:
            response = await client.get("https://www.bing.com/images/async", params={
                "q": query, "first": 1, "count": max_results, **applied,
            })
            response.raise_for_status()
        parser = _BingImages()
        parser.feed(response.text)
        parser.close()
        return _image_batch("bing_images", parser.rows, scope, max_results, applied)
    except Exception as exc:
        return _image_failure("bing_images", exc, applied)


async def commons_image_search(query: str, max_results: int = 8, *, include_domains=None,
                               exclude_domains=None, timeout: float = 18.0) -> dict[str, Any]:
    scope = DomainScope.build(query, include_domains, exclude_domains)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                "https://commons.wikimedia.org/w/api.php",
                headers={"User-Agent": "SlavikBot/1.0 (+https://github.com/slavik-bot; contact@slavik-bot.local)"},
                params={"action": "query", "generator": "search", "gsrnamespace": 6,
                        "gsrsearch": without_sites(query), "gsrlimit": max_results, "prop": "imageinfo",
                        "iiprop": "url|size|mime|timestamp", "format": "json", "formatversion": 2},
            )
            response.raise_for_status()
        data = response.json()
        if data.get("error"):
            raise FreeWebError(str(data["error"].get("code") or "API error"))
        pages = (data.get("query") or {}).get("pages") or []
        rows = []
        for page in sorted(pages, key=lambda p: p.get("index", 0)):
            info = (page.get("imageinfo") or [{}])[0]
            if not str(info.get("mime") or "").startswith("image/") or not info.get("url"):
                continue
            rows.append({
                "url": info["url"], "source_url": info.get("descriptionurl") or "",
                "title": page.get("title") or "", "width": info.get("width"), "height": info.get("height"),
                "mime": info["mime"], "timestamp": info.get("timestamp"), "date_source": "upload",
            })
        return _image_batch("commons", rows, scope, max_results, {})
    except Exception as exc:
        return _image_failure("commons", exc, {})


async def free_image_search_ex(
    query: str,
    max_results: int = 8,
    *,
    allow_nsfw: bool = False,
    time_range: str = "",
    region: str = "",
    size: str = "",
    image_type: str = "",
    include_domains: Optional[list[str]] = None,
    exclude_domains: Optional[list[str]] = None,
    timeout: float = 18.0,
) -> dict[str, Any]:
    """Structured free image search via DDGS().images() with explicit status and zero HTML-URL confusion."""
    scope = DomainScope.build(query, include_domains, exclude_domains)
    q = without_sites(query)
    if not q:
        return {"images": [], "status": "empty", "error": "", "provider": "ddgs_images", "applied_filters": {}}
    tl = _TIME_RANGE_TO_DDGS.get((time_range or "").strip().lower(), "")
    sz = _DDGS_SIZE_MAP.get((size or "").strip().lower(), "")
    itp = _DDGS_IMAGE_TYPE_MAP.get((image_type or "").strip().lower(), "")
    reg = (region or "").strip()
    fetch_cap = min(24, max(1, max_results) + (6 if scope.include or scope.exclude or scope.sites else 0))
    applied = {
        "time_range": time_range if tl else "",
        "region": reg,
        "size": sz.lower() if sz else "",
        "image_type": itp,
    }
    try:
        raw_rows = await _run_ddgs_subprocess(
            "images",
            q,
            fetch_cap,
            timelimit=tl,
            safesearch=("off" if allow_nsfw else "moderate"),
            region=reg,
            size=sz,
            type_image=itp,
            timeout=timeout,
        )
    except Exception as exc_err:
        err_s = str(exc_err)[:200]
        st = error_status(exc_err)
        log.warning("free_image_search (ddgs) failed (%s) q=%r: %s", st, q[:80], err_s)
        return {"images": [], "status": st, "error": err_s, "provider": "ddgs_images", "applied_filters": applied}

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    filtered_out = 0
    for r in raw_rows:
        if not isinstance(r, dict):
            continue
        # Strictly require an explicit direct image URL — never substitute webpage `url` as image URL!
        u = str(r.get("image") or "").strip()
        if not u.startswith(("http://", "https://")) or u in seen:
            continue
        src_page = str(r.get("url") or r.get("source") or "").strip()
        thumb_u = str(r.get("thumbnail") or "").strip()
        if not scope.allows(u, src_page):
            filtered_out += 1
            continue
        seen.add(u)
        title = str(r.get("title") or "").strip()
        w = r.get("width")
        h = r.get("height")
        try:
            wi = int(w) if w else 0
            hi = int(h) if h else 0
        except (TypeError, ValueError):
            wi, hi = 0, 0
        dim_s = f" ({wi}x{hi})" if (wi and hi) else ""
        desc = f"{title}{dim_s}" + (f" | {src_page}" if src_page and src_page != u else "")
        row: dict[str, Any] = {
            "url": u,
            "title": title[:140],
            "description": desc[:260],
            "source_url": src_page,
            "width": wi,
            "height": hi,
            "provider": "ddgs_images",
            "discovered_via": "image_index",
            "detected_via": "image_index",
        }
        if thumb_u.startswith(("http://", "https://")):
            row["thumbnail_url"] = thumb_u
        out.append(row)
        if len(out) >= max(1, int(max_results or 8)):
            break

    status = "ok" if out else ("filtered" if filtered_out > 0 else "empty")
    return {"images": out, "status": status, "error": "", "provider": "ddgs_images", "applied_filters": applied}


async def free_image_search(
    query: str,
    max_results: int = 8,
    *,
    allow_nsfw: bool = False,
    time_range: str = "",
    region: str = "",
    size: str = "",
    image_type: str = "",
    include_domains: Optional[list[str]] = None,
    exclude_domains: Optional[list[str]] = None,
    timeout: float = 18.0,
) -> list[dict[str, Any]]:
    """Free keyless image search via isolated DDGS().images() subprocess (list-compatible wrapper)."""
    res = await free_image_search_ex(
        query,
        max_results=max_results,
        allow_nsfw=allow_nsfw,
        time_range=time_range,
        region=region,
        size=size,
        image_type=image_type,
        include_domains=include_domains,
        exclude_domains=exclude_domains,
        timeout=timeout,
    )
    return list(res.get("images") or [])


async def _run_one_search_provider(
    prov: str,
    scoped_q: str,
    fetch_lim: int,
    *,
    topic: str,
    time_range: str,
    region: str,
    allow_nsfw: bool,
    timeout: float,
) -> list[dict[str, Any]]:
    if prov == "exa":
        return await _exa_search(scoped_q, fetch_lim, timeout=min(timeout, 16.0))
    if prov == "parallel":
        return await _parallel_search(scoped_q, fetch_lim, timeout=min(timeout, 16.0))
    if prov == "keenable":
        return await _keenable_search(scoped_q, fetch_lim, timeout=min(timeout, 16.0))
    return await ddgs_text_search(
        scoped_q,
        fetch_lim,
        topic=topic,
        time_range=time_range,
        region=region,
        allow_nsfw=allow_nsfw,
        timeout=min(timeout, 18.0),
    )


async def fetch_free_search_batches(
    query: str,
    *,
    topic: str = "general",
    time_range: str = "",
    max_results: int = 5,
    include_images: bool = False,
    include_domains: Optional[list[str]] = None,
    exclude_domains: Optional[list[str]] = None,
    allow_nsfw: bool = False,
    mode: str = "fast",
    providers: Optional[Sequence[str]] = None,
    region: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Return filtered batches with pre-filter ranks. No ranking fusion here."""
    started = time.monotonic()
    q = query.strip()
    n = max(1, min(12, int(max_results or 5)))
    tr = time_range if time_range in _TIME_RANGE_TO_DDGS else ""
    scope = DomainScope.build(q, include_domains, exclude_domains)
    normalized, sites, _ = _extract_site_constraints(q)
    scoped = _apply_domain_scope_to_query(normalized, include_domains)
    fetch_limit = min(15, n + (4 if sites or include_domains or exclude_domains else 0))
    multi = mode.strip().lower() == "multi"
    if providers is not None:
        order = list(dict.fromkeys(str(p).strip().lower() for p in providers))
    else:
        order = _next_order(_SEARCH_RING)
        if sites or include_domains:
            order.sort(key=lambda p: p == "exa")
        # The standalone multi route retains its existing three-index fanout.
        order = (order[:2] if multi else order) + ["ddgs"]
    if topic == "news" or tr in ("day", "week") or region:
        order.sort(key=lambda p: p != "ddgs")

    async def run(provider: str) -> ProviderResult:
        t0 = time.monotonic()
        result = ProviderResult(provider=provider, results=[], errors=[], applied_filters={},
                                requested_filters={"topic": topic, "time_range": tr})
        if provider not in _ALL_SEARCH_PROVIDERS:
            result.update(status="unsupported_provider", errors=["unsupported_provider"])
        else:
            try:
                raw = await _run_one_search_provider(
                    provider, scoped, fetch_limit, topic=topic, time_range=tr, region=region,
                    allow_nsfw=allow_nsfw, timeout=min(timeout, 16.0) if multi else timeout,
                )
                rows = [r for r in _annotate_provider_rows(raw, provider) if scope.allows(r["url"])]
                result.update(results=rows, status="ok" if rows else ("filtered" if raw else "empty"))
                if provider == "ddgs":
                    result["applied_filters"] = {"time_range": tr, "news": topic == "news", "region": region}
            except Exception as exc:
                result.update(status=error_status(exc), errors=[str(exc)[:180] or type(exc).__name__])
        result["elapsed_ms"] = round(1000 * (time.monotonic() - t0))
        return result

    async def collect():
        if multi:
            return await asyncio.gather(*(run(p) for p in order))
        attempts = []
        for name in order:
            attempts.append(await run(name))
            if attempts[-1]["results"]:
                break
        return attempts

    images = []
    if include_images and (providers is None or "ddgs" in order):
        attempts, media = await asyncio.gather(
            collect(), free_image_search(q, max_results=max(8, n), allow_nsfw=allow_nsfw,
                                         include_domains=include_domains, exclude_domains=exclude_domains,
                                         time_range=tr, region=region, timeout=min(timeout, 18.0)),
            return_exceptions=True,
        )
        if isinstance(attempts, BaseException):
            raise attempts
        if isinstance(media, list):
            images = media
    else:
        attempts = await collect()
    batches = [(a["provider"], a["results"]) for a in attempts if a["results"]]
    succeeded = [name for name, _ in batches]
    backend = "+".join(succeeded)
    if len(succeeded) > 1:
        backend = "multi:" + backend
    tf = "none" if not tr else "unsupported"
    if tr and "ddgs" in succeeded:
        tf = "native" if len(succeeded) == 1 else "partial_native"
    return {
        "query": q, "answer": "", "batches": batches, "images": images,
        "backend": backend or ("ddgs_images" if images else "none"),
        "mode": "multi" if multi else "fast", "providers_tried": [a["provider"] for a in attempts],
        "provider_status": {a["provider"]: a["status"] for a in attempts},
        "provider_details": [{k: v for k, v in a.items() if k != "results"} for a in attempts],
        "provider_errors": [f"{a['provider']}: {e}" for a in attempts for e in a["errors"]],
        "requested_time_range": tr, "time_filter": tf, "response_time": round(time.monotonic() - started, 2),
    }


async def free_web_search(
    query: str,
    *,
    topic: str = "general",
    time_range: str = "",
    max_results: int = 5,
    include_images: bool = False,
    include_domains: Optional[list[str]] = None,
    exclude_domains: Optional[list[str]] = None,
    allow_nsfw: bool = False,
    mode: str = "fast",
    providers: Optional[Sequence[str]] = None,
    region: str = "",
    timeout: float = 20.0,
) -> dict[str, Any]:
    if not (query or "").strip():
        return {"query": "", "answer": "", "results": [], "images": [], "backend": "none",
                "requested_time_range": "", "time_filter": "none"}
    data = await fetch_free_search_batches(
        query, topic=topic, time_range=time_range, max_results=max_results, include_images=include_images,
        include_domains=include_domains, exclude_domains=exclude_domains, allow_nsfw=allow_nsfw,
        mode=mode, providers=providers, region=region, timeout=timeout,
    )
    batches = data.pop("batches")
    if not batches and not data["images"]:
        raise NoSearchResults(data)
    limit = max(1, min(12, int(max_results or 5)))
    if data["mode"] == "multi":
        data["results"] = rrf_fuse_batches(batches, limit=limit)
    else:
        data["results"] = batches[0][1][:limit] if batches else []
    return data


async def _parallel_extract(urls: list[str], *, timeout: float = 25.0) -> list[dict[str, Any]]:
    raw = await _mcp_call(
        PARALLEL_MCP_URL,
        "web_fetch",
        {"urls": list(urls), "objective": "Full page content", "session_id": _SESSION_ID},
        timeout=timeout,
    )
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise FreeWebError(f"Parallel extract invalid JSON: {exc}") from exc
    pages: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in (parsed.get("results") or []):
        if not isinstance(item, dict):
            continue
        u = str(item.get("url") or "").strip()
        if u:
            seen.add(u)
        body = str(item.get("full_content") or "").strip()
        if not body:
            ex = item.get("excerpts") or []
            body = "\n".join(str(x) for x in ex if x).strip() if isinstance(ex, list) else str(ex or "").strip()
        if body:
            pages.append({"url": u, "title": str(item.get("title") or "").strip(), "content": body})
        elif u:
            failed.append({"url": u, "error": str(item.get("error") or "empty content")})
    for u in urls:
        if u not in seen:
            failed.append({"url": u, "error": "no content returned"})
    return [{"pages": pages, "failed": failed}]


async def _exa_extract(urls: list[str], *, timeout: float = 25.0) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    sem = asyncio.Semaphore(4)

    async def _one(u: str) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
        async with sem:
            try:
                text = await _mcp_call(EXA_MCP_URL, "web_fetch_exa", {"urls": [u]}, timeout=timeout)
                title = ""
                for ln in text.splitlines()[:12]:
                    s = ln.strip()
                    if s.startswith("# "):
                        title = s[2:].strip()
                        break
                    if s.startswith("Title:"):
                        title = s[len("Title:"):].strip()
                        break
                if text.strip():
                    return {"url": u, "title": title, "content": text.strip()}, None
                return None, {"url": u, "error": "empty content"}
            except Exception as exc:
                return None, {"url": u, "error": str(exc)[:200]}

    pairs = await asyncio.gather(*(_one(u) for u in urls))
    pages = [p for p, _ in pairs if p is not None]
    failed = [f for _, f in pairs if f is not None]
    return pages, failed


async def _keenable_extract(urls: list[str], *, timeout: float = 25.0) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    headers = {"X-Keenable-Title": _KEENABLE_TITLE, "User-Agent": _USER_AGENT}
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as hc:
        async def _one(u: str) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
            async with sem:
                try:
                    resp = await hc.get(f"{KEENABLE_API_URL}/v1/fetch/public", headers=headers, params={"url": u})
                    if resp.status_code >= 400:
                        return None, {"url": u, "error": f"HTTP {resp.status_code}: {resp.text[:180]}"}
                    data = resp.json()
                    body = str(data.get("content") or "").strip()
                    if body:
                        return {"url": str(data.get("url") or u), "requested_url": u, "title": str(data.get("title") or "").strip(), "content": body}, None
                    return None, {"url": u, "error": "empty content"}
                except Exception as exc:
                    return None, {"url": u, "error": str(exc)[:200]}

        pairs = await asyncio.gather(*(_one(u) for u in urls))
    pages = [p for p, _ in pairs if p is not None]
    failed = [f for _, f in pairs if f is not None]
    return pages, failed


async def free_web_extract(
    urls: list[str],
    *,
    max_chars: int = 12000,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Hermes-style free keyless page extraction ring carrying over ONLY failed URLs to subsequent providers."""
    clean = list(dict.fromkeys(str(u).strip() for u in (urls or []) if str(u).strip()))
    if not clean:
        return {"pages": [], "failed": [], "backend": "none"}

    succeeded_by_url: dict[str, dict[str, Any]] = {}
    last_error_by_url: dict[str, str] = {}
    pending = list(clean)
    used_backends: list[str] = []

    for prov in _next_order(_EXTRACT_RING, for_extract=True):
        if not pending:
            break
        try:
            if prov == "parallel":
                res0 = (await _parallel_extract(pending, timeout=timeout))[0]
                pages, failed = res0["pages"], res0["failed"]
            elif prov == "exa":
                pages, failed = await _exa_extract(pending, timeout=timeout)
            else:
                pages, failed = await _keenable_extract(pending, timeout=timeout)
            got_any = False
            for p in pages:
                body = str(p.get("content") or "").strip()
                if not body:
                    continue
                req_u = str(p.get("requested_url") or p.get("url") or "").strip()
                final_u = str(p.get("url") or req_u).strip()
                key_u = req_u if req_u in pending else (final_u if final_u in pending else req_u)
                if not key_u:
                    continue
                succeeded_by_url[key_u] = {
                    "url": final_u or key_u,
                    "requested_url": key_u,
                    "title": str(p.get("title") or "").strip(),
                    "content": body[:max_chars],
                    "total_chars": len(body),
                    "truncated": len(body) > max_chars,
                    "provider": prov,
                }
                last_error_by_url.pop(key_u, None)
                got_any = True
            if got_any and prov not in used_backends:
                used_backends.append(prov)
            for f_ in failed:
                fu = str(f_.get("url") or "").strip()
                if fu and fu not in succeeded_by_url:
                    last_error_by_url[fu] = str(f_.get("error") or "failed")
            pending = [u for u in pending if u not in succeeded_by_url]
        except Exception as exc:
            err_s = str(exc)[:200]
            for u in pending:
                last_error_by_url[u] = err_s
            log.debug("free_web_extract provider=%s failed: %s", prov, exc)

    ordered_pages = [succeeded_by_url[u] for u in clean if u in succeeded_by_url]
    final_failed = [{"url": u, "error": last_error_by_url.get(u, "failed")} for u in clean if u not in succeeded_by_url]
    backend_str = used_backends[0] if len(used_backends) == 1 else ("+".join(used_backends) if used_backends else "none")
    return {"pages": ordered_pages, "failed": final_failed, "backend": backend_str}
