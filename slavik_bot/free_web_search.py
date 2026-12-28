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
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

log = logging.getLogger("slavik.free_web")

EXA_MCP_URL = "https://mcp.exa.ai/mcp"
PARALLEL_MCP_URL = "https://search.parallel.ai/mcp"
KEENABLE_API_URL = "https://api.keenable.ai"

_SESSION_ID = uuid.uuid4().hex
_USER_AGENT = "slavik-agent/1.0"
_KEENABLE_TITLE = "slavik-agent"

_SEARCH_RING: tuple[str, ...] = ("parallel", "keenable", "exa")
_EXTRACT_RING: tuple[str, ...] = ("parallel", "exa", "keenable")
_SITE_OP_RE = re.compile(r"(?:^|\s)site:([A-Za-z0-9._-]+(?:/[^\s]*)?)", re.I)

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


def _host_matches(url: str, domains: list[str]) -> bool:
    if not domains:
        return True
    try:
        host = (urlparse(url).hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    for d in domains:
        dl = d.lower().lstrip(".")
        if host == dl or host.endswith("." + dl):
            return True
    return False


def _extract_site_constraints(query: str) -> tuple[str, list[str], list[str]]:
    """Extract `site:host[/path]` from query into (normalized_query, domains, path_prefixes).

    Prevents providers like Exa that ignore `site:` from returning unrelated domains (e.g. NCBI
    gene pages for `FRA3A site:youtube.com/@`), and strips `/path` from `site:host/path` so
    `parallel` / `ddgs` don't fail on path suffixes while enforcing the prefix after retrieval.
    """
    domains: list[str] = []
    prefixes: list[str] = []

    def _repl(m: re.Match) -> str:
        lead = m.group(0)[: len(m.group(0)) - len(m.group(0).lstrip())]
        tok = m.group(1).strip().rstrip(".,;:")
        if "/" in tok:
            host, rest = tok.split("/", 1)
            host_c = host.lower().removeprefix("www.")
            if host_c and host_c not in domains:
                domains.append(host_c)
            pref = "/" + rest.lstrip("/")
            if pref != "/" and pref.lower() not in prefixes:
                prefixes.append(pref.lower())
            return f"{lead}site:{host_c}" if host_c else lead
        host_c = tok.lower().removeprefix("www.")
        if host_c and host_c not in domains:
            domains.append(host_c)
        return m.group(0)

    norm_q = _SITE_OP_RE.sub(_repl, query or "").strip()
    return norm_q, domains, prefixes


def _filter_results_by_domains(
    rows: list[dict[str, Any]],
    include_domains: Optional[list[str]] = None,
    exclude_domains: Optional[list[str]] = None,
    path_prefixes: Optional[list[str]] = None,
) -> list[dict[str, Any]]:
    inc = [str(d).strip().lower().removeprefix("www.") for d in (include_domains or []) if str(d).strip()]
    exc = [str(d).strip().lower().removeprefix("www.") for d in (exclude_domains or []) if str(d).strip()]
    prefs = [str(p).strip().lower() for p in (path_prefixes or []) if str(p).strip()]
    out: list[dict[str, Any]] = []
    for r in rows:
        u = str(r.get("url") or "").strip()
        if not u.startswith(("http://", "https://")):
            continue
        if exc and _host_matches(u, exc):
            continue
        if inc and not _host_matches(u, inc):
            continue
        if prefs:
            try:
                p_low = (urlparse(u).path or "").lower()
            except Exception:
                p_low = ""
            if not any(p_low.startswith(pf) for pf in prefs):
                continue
        out.append(r)
    return out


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


_DDGS_WORKER_CODE = r"""
import json, sys
req = json.loads(sys.stdin.read())
mode = req.get("mode", "text")
query = req.get("query", "")
limit = int(req.get("limit", 6))
timelimit = req.get("timelimit") or None
safesearch = req.get("safesearch", "moderate")
from ddgs import DDGS
with DDGS(timeout=10) as client:
    if mode == "images":
        rows = list(client.images(query, max_results=limit, safesearch=safesearch, timelimit=timelimit) or [])
    elif mode == "news":
        rows = list(client.news(query, max_results=limit, safesearch=safesearch, timelimit=timelimit) or [])
    else:
        rows = list(client.text(query, max_results=limit, safesearch=safesearch, timelimit=timelimit) or [])
sys.stdout.write(json.dumps({"ok": True, "rows": rows[:limit]}, ensure_ascii=False))
"""


async def _run_ddgs_subprocess(
    mode: str,
    query: str,
    limit: int,
    *,
    timelimit: str = "",
    safesearch: str = "moderate",
    timeout: float = 18.0,
) -> list[dict[str, Any]]:
    """Run `ddgs` inside a disposable subprocess with hard kill timeout (mirrors Hermes #68096)."""
    payload = json.dumps(
        {
            "mode": mode,
            "query": query,
            "limit": max(1, min(20, int(limit))),
            "timelimit": timelimit or None,
            "safesearch": safesearch,
        },
        ensure_ascii=False,
    ).encode("utf-8")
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
    except asyncio.TimeoutError:
        try:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), timeout=1.5)
        except Exception:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
        raise FreeWebError(f"ddgs {mode} timed out after {timeout:.0f}s")
    if proc.returncode != 0:
        err_s = stderr_b.decode("utf-8", errors="replace").strip()[:240]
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


async def free_image_search(
    query: str,
    max_results: int = 8,
    *,
    allow_nsfw: bool = False,
    time_range: str = "",
    timeout: float = 18.0,
) -> list[dict[str, Any]]:
    """Free keyless image search via isolated DDGS().images() subprocess."""
    q = (query or "").strip()
    if not q:
        return []
    tl = _TIME_RANGE_TO_DDGS.get((time_range or "").strip().lower(), "")
    try:
        raw_rows = await _run_ddgs_subprocess(
            "images",
            q,
            max(1, min(15, int(max_results or 8))),
            timelimit=tl,
            safesearch=("off" if allow_nsfw else "moderate"),
            timeout=timeout,
        )
    except Exception as exc:
        log.warning("free_image_search (ddgs) failed q=%r: %s", q[:80], exc)
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for r in raw_rows:
        if not isinstance(r, dict):
            continue
        u = str(r.get("image") or r.get("url") or "").strip()
        if not u.startswith(("http://", "https://")) or u in seen:
            continue
        seen.add(u)
        src_page = str(r.get("url") or r.get("source") or "").strip()
        title = str(r.get("title") or "").strip()
        w = r.get("width")
        h = r.get("height")
        dim_s = f" ({w}x{h})" if (w and h) else ""
        desc = f"{title}{dim_s}" + (f" | {src_page}" if src_page and src_page != u else "")
        out.append({
            "url": u,
            "title": title[:140],
            "description": desc[:260],
            "source_url": src_page,
            "width": int(w) if isinstance(w, int) else 0,
            "height": int(h) if isinstance(h, int) else 0,
        })
        if len(out) >= max_results:
            break
    return out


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
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Hermes-style free web search: Keyless MCP ring (exa/parallel/keenable) + isolated ddgs fallback (+ ddgs images)."""
    q_raw = (query or "").strip()
    if not q_raw:
        return {"query": "", "answer": "", "results": [], "images": [], "backend": "none"}

    t0 = time.monotonic()
    n_res = max(1, min(10, int(max_results or 5)))
    norm_q, site_domains, site_prefixes = _extract_site_constraints(q_raw)
    eff_include = list(dict.fromkeys([*(include_domains or []), *site_domains])) or None
    fetch_lim = min(15, n_res + (4 if (eff_include or exclude_domains or site_prefixes) else 0))
    scoped_q = _apply_domain_scope_to_query(norm_q or q_raw, eff_include)

    # Start free image search concurrently if requested so total wall latency stays low
    img_task: Optional[asyncio.Task[list[dict[str, Any]]]] = None
    if include_images:
        img_task = asyncio.create_task(
            free_image_search(scoped_q, max_results=max(8, n_res), allow_nsfw=allow_nsfw, time_range=time_range, timeout=min(timeout, 18.0))
        )

    prefer_ddgs_first = (topic == "news") or bool(time_range in ("day", "week"))
    ring_order = _next_order(_SEARCH_RING, for_extract=False)
    if eff_include:
        # Exa ignores `site:` operators in queries; try strict domain-aware providers first.
        ring_order = [p for p in ring_order if p != "exa"] + ([p for p in ring_order if p == "exa"])
    providers: list[str] = (["ddgs"] + ring_order) if prefer_ddgs_first else (ring_order + ["ddgs"])

    errors: list[str] = []
    results: list[dict[str, Any]] = []
    served_by = ""

    for prov in providers:
        try:
            if prov == "exa":
                raw_rows = await _exa_search(scoped_q, fetch_lim, timeout=min(timeout, 16.0))
            elif prov == "parallel":
                raw_rows = await _parallel_search(scoped_q, fetch_lim, timeout=min(timeout, 16.0))
            elif prov == "keenable":
                raw_rows = await _keenable_search(scoped_q, fetch_lim, timeout=min(timeout, 16.0))
            else:
                raw_rows = await ddgs_text_search(
                    scoped_q,
                    fetch_lim,
                    topic=topic,
                    time_range=time_range,
                    allow_nsfw=allow_nsfw,
                    timeout=min(timeout, 18.0),
                )
            filtered = _filter_results_by_domains(
                raw_rows,
                include_domains=eff_include,
                exclude_domains=exclude_domains,
                path_prefixes=site_prefixes or None,
            )
            if filtered:
                results = filtered[:n_res]
                served_by = prov
                break
            # If site:/include_domains was set and returned 0 strict matches, keep trying next provider
            if raw_rows and not eff_include and not site_prefixes and not exclude_domains:
                results = raw_rows[:n_res]
                served_by = prov
                break
            errors.append(f"{prov}: empty")
        except Exception as exc:
            err_s = str(exc)[:180]
            errors.append(f"{prov}: {err_s}")
            log.debug("free_web_search provider=%s failed q=%r: %s", prov, q_raw[:70], err_s)

    images: list[dict[str, Any]] = []
    if img_task is not None:
        try:
            images = await img_task
        except Exception:
            images = []

    if not results and not images and errors:
        raise FreeWebError(f"Бесплатный веб-поиск не смог получить результаты ({'; '.join(errors[:4])})")

    return {
        "query": q_raw,
        "answer": "",
        "results": results,
        "images": images,
        "backend": served_by or ("ddgs_images" if images else "none"),
        "response_time": round(time.monotonic() - t0, 2),
    }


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
    pages: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    for u in urls:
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
                pages.append({"url": u, "title": title, "content": text.strip()})
            else:
                failed.append({"url": u, "error": "empty content"})
        except Exception as exc:
            failed.append({"url": u, "error": str(exc)[:200]})
    return pages, failed


async def _keenable_extract(urls: list[str], *, timeout: float = 25.0) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    headers = {"X-Keenable-Title": _KEENABLE_TITLE, "User-Agent": _USER_AGENT}
    pages: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as hc:
        for u in urls:
            try:
                resp = await hc.get(f"{KEENABLE_API_URL}/v1/fetch/public", headers=headers, params={"url": u})
                if resp.status_code >= 400:
                    failed.append({"url": u, "error": f"HTTP {resp.status_code}: {resp.text[:180]}"})
                    continue
                data = resp.json()
                body = str(data.get("content") or "").strip()
                if body:
                    pages.append({"url": str(data.get("url") or u), "title": str(data.get("title") or "").strip(), "content": body})
                else:
                    failed.append({"url": u, "error": "empty content"})
            except Exception as exc:
                failed.append({"url": u, "error": str(exc)[:200]})
    return pages, failed


async def free_web_extract(
    urls: list[str],
    *,
    max_chars: int = 12000,
    timeout: float = 25.0,
) -> dict[str, Any]:
    """Hermes-style free keyless page extraction ring (`parallel` -> `exa` -> `keenable`)."""
    clean = [str(u).strip() for u in (urls or []) if str(u).strip()]
    if not clean:
        return {"pages": [], "failed": [], "backend": "none"}

    last_failed: list[dict[str, Any]] = []
    for prov in _next_order(_EXTRACT_RING, for_extract=True):
        try:
            if prov == "parallel":
                res0 = (await _parallel_extract(clean, timeout=timeout))[0]
                pages, failed = res0["pages"], res0["failed"]
            elif prov == "exa":
                pages, failed = await _exa_extract(clean, timeout=timeout)
            else:
                pages, failed = await _keenable_extract(clean, timeout=timeout)
            if pages:
                norm_pages = []
                for p in pages:
                    body = str(p.get("content") or "").strip()
                    norm_pages.append({
                        "url": str(p.get("url") or ""),
                        "title": str(p.get("title") or ""),
                        "content": body[:max_chars],
                        "truncated": len(body) > max_chars,
                    })
                return {"pages": norm_pages, "failed": failed, "backend": prov}
            last_failed = failed
            if not any(_is_failover_error(str(f.get("error") or "")) for f in failed):
                # Origin error on the target page itself — still try one more vendor if empty
                continue
        except Exception as exc:
            last_failed = [{"url": u, "error": str(exc)[:200]} for u in clean]
            log.debug("free_web_extract provider=%s failed: %s", prov, exc)
    return {"pages": [], "failed": last_failed, "backend": "none"}
