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
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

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
_ALL_SEARCH_PROVIDERS: frozenset[str] = frozenset({"parallel", "keenable", "exa", "ddgs"})
_SITE_OP_RE = re.compile(r"(?:^|\s)site:([A-Za-z0-9._-]+(?:/[^\s]*)?)", re.I)
_TRACKING_QUERY_KEYS: frozenset[str] = frozenset({
    "fbclid", "gclid", "yclid", "dclid", "msclkid", "mc_cid", "mc_eid",
    "igshid", "si", "spm", "_hsenc", "_hsmi", "ref_src", "ref_url",
})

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


def _canonicalize_url_for_dedup(url: str) -> str:
    """Normalize URL for cross-provider dedup while preserving signed CDN tokens and functional query params."""
    u = str(url or "").strip()
    if not u:
        return ""
    try:
        sp = urlsplit(u)
        scheme = (sp.scheme or "https").lower()
        host = (sp.hostname or "").lower().removeprefix("www.")
        if not host:
            return u
        port = f":{sp.port}" if sp.port and not ((scheme == "http" and sp.port == 80) or (scheme == "https" and sp.port == 443)) else ""
        path = sp.path or "/"
        if len(path) > 1 and path.endswith("/"):
            path = path.rstrip("/")
        kept_q: list[tuple[str, str]] = []
        if sp.query:
            for k, v in parse_qsl(sp.query, keep_blank_values=True):
                kl = k.lower()
                if kl.startswith("utm_") or kl in _TRACKING_QUERY_KEYS:
                    continue
                kept_q.append((k, v))
            kept_q.sort(key=lambda kv: (kv[0], kv[1]))
        query_s = urlencode(kept_q, doseq=True) if kept_q else ""
        return urlunsplit((scheme, f"{host}{port}", path, query_s, ""))
    except Exception:
        return u


def _annotate_provider_rows(rows: list[dict[str, Any]], provider: str) -> list[dict[str, Any]]:
    """Ensure every search result carries factual provider/rank/discovery provenance."""
    out: list[dict[str, Any]] = []
    for idx, r in enumerate(rows, 1):
        if not isinstance(r, dict):
            continue
        row = dict(r)
        content = str(row.get("content") or row.get("snippet") or "").strip()
        row.setdefault("provider", provider)
        row.setdefault("providers", [row["provider"]])
        row.setdefault("provider_rank", idx)
        row.setdefault("discovery", "search_index")
        snip_kind = row.get("snippet_kind") or row.get("content_kind") or ("search_snippet" if content else "url_only")
        row["snippet_kind"] = snip_kind
        row.setdefault("content_kind", snip_kind)
        pub = str(row.get("published_date") or "").strip()
        row["published_date"] = pub
        row.setdefault("published_at", pub or None)
        row.setdefault("date_source", ("provider_metadata" if pub else None))
        out.append(row)
    return out


def _rrf_fuse_results(
    provider_batches: list[tuple[str, list[dict[str, Any]]]],
    *,
    limit: int = 10,
    k: int = 60,
) -> list[dict[str, Any]]:
    """Fuse multi-provider rankings via Reciprocal Rank Fusion while preserving original URLs & provenance."""
    merged: dict[str, dict[str, Any]] = {}
    rrf_scores: dict[str, float] = {}
    for prov, rows in provider_batches:
        for rank, raw in enumerate(rows, 1):
            u = str(raw.get("url") or "").strip()
            if not u.startswith(("http://", "https://")):
                continue
            key = _canonicalize_url_for_dedup(u)
            rrf_scores[key] = rrf_scores.get(key, 0.0) + (1.0 / float(k + rank))
            content = str(raw.get("content") or raw.get("snippet") or "").strip()
            pub = str(raw.get("published_date") or "").strip()
            prov_name = str(raw.get("provider") or prov)
            disc = str(raw.get("discovery") or "search_index")
            snip_kind = str(raw.get("snippet_kind") or raw.get("content_kind") or ("search_snippet" if content else "url_only"))
            if key not in merged:
                merged[key] = {
                    "title": str(raw.get("title") or u).strip(),
                    "url": u,
                    "provider": prov_name,
                    "providers": [prov_name],
                    "provider_rank": rank,
                    "provider_ranks": {prov_name: rank},
                    "discovery": disc,
                    "published_date": pub,
                    "published_at": raw.get("published_at") or (pub or None),
                    "date_source": raw.get("date_source") or ("provider_metadata" if pub else None),
                    "content": content,
                    "snippet_kind": snip_kind,
                    "content_kind": snip_kind,
                }
            else:
                cur = merged[key]
                if prov_name not in cur["providers"]:
                    cur["providers"].append(prov_name)
                prev_r = cur["provider_ranks"].get(prov_name)
                if prev_r is None or rank < prev_r:
                    cur["provider_ranks"][prov_name] = rank
                if rank < int(cur.get("provider_rank") or 999):
                    cur["provider_rank"] = rank
                # Prefer real index/grounding discovery over generated_text
                if cur.get("discovery") == "generated_text" and disc != "generated_text":
                    cur["discovery"] = disc
                # Prefer direct search snippet over empty or generative-only summary when richer
                if content and (not cur.get("content") or (cur.get("snippet_kind") != "search_snippet" and snip_kind == "search_snippet") or len(content) > len(cur.get("content") or "") + 60):
                    cur["content"] = content
                    cur["snippet_kind"] = snip_kind
                    cur["content_kind"] = snip_kind
                if pub and not cur.get("published_date"):
                    cur["published_date"] = pub
                    cur["published_at"] = raw.get("published_at") or pub
                    cur["date_source"] = raw.get("date_source") or "provider_metadata"
                if len(str(raw.get("title") or "")) > len(str(cur.get("title") or "")) and str(cur.get("title") or "").startswith("http"):
                    cur["title"] = str(raw.get("title") or "").strip()

    ordered_keys = sorted(
        merged.keys(),
        key=lambda ky: (-rrf_scores[ky], -len(merged[ky]["providers"]), int(merged[ky]["provider_rank"])),
    )
    out: list[dict[str, Any]] = []
    for ky in ordered_keys[: max(1, int(limit))]:
        item = merged[ky]
        item["score"] = round(rrf_scores[ky], 5)
        out.append(item)
    return out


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
    """Run `ddgs` inside a disposable subprocess with hard kill timeout (mirrors Hermes #68096)."""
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
    q = (query or "").strip()
    if not q:
        return {"images": [], "status": "empty", "error": "", "provider": "ddgs_images", "applied_filters": {}}
    tl = _TIME_RANGE_TO_DDGS.get((time_range or "").strip().lower(), "")
    sz = _DDGS_SIZE_MAP.get((size or "").strip().lower(), "")
    itp = _DDGS_IMAGE_TYPE_MAP.get((image_type or "").strip().lower(), "")
    reg = (region or "").strip()
    inc = [str(d).strip().lower().removeprefix("www.") for d in (include_domains or []) if str(d).strip()]
    exc = [str(d).strip().lower().removeprefix("www.") for d in (exclude_domains or []) if str(d).strip()]
    fetch_cap = max(1, min(24, int(max_results or 8) + (6 if (inc or exc) else 0)))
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
        low_e = err_s.lower()
        st = "timeout" if "timed out" in low_e else ("rate_limited" if any(m in low_e for m in _RATE_LIMIT_MARKERS) else "provider_error")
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
        if exc and (_host_matches(u, exc) or (src_page.startswith(("http://", "https://")) and _host_matches(src_page, exc))):
            filtered_out += 1
            continue
        if inc and not (_host_matches(u, inc) or (src_page.startswith(("http://", "https://")) and _host_matches(src_page, inc))):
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
    """Hermes-style free web search: fast failover (`mode='fast'`) or parallel RRF metasearch (`mode='multi'`)."""
    q_raw = (query or "").strip()
    if not q_raw:
        return {"query": "", "answer": "", "results": [], "images": [], "backend": "none", "requested_time_range": "", "time_filter": "none"}

    t0 = time.monotonic()
    n_res = max(1, min(12, int(max_results or 5)))
    mode_norm = "multi" if str(mode or "").strip().lower() == "multi" else "fast"
    req_tr = time_range if time_range in ("day", "week", "month", "year") else ""
    norm_q, site_domains, site_prefixes = _extract_site_constraints(q_raw)
    eff_include = list(dict.fromkeys([*(include_domains or []), *site_domains])) or None
    fetch_lim = min(15, n_res + (4 if (eff_include or exclude_domains or site_prefixes) else 0))
    scoped_q = _apply_domain_scope_to_query(norm_q or q_raw, eff_include)

    # Start free image search concurrently if requested so total wall latency stays low
    img_task: Optional[asyncio.Task[list[dict[str, Any]]]] = None
    if include_images:
        img_task = asyncio.create_task(
            free_image_search(
                scoped_q,
                max_results=max(8, n_res),
                allow_nsfw=allow_nsfw,
                time_range=req_tr,
                region=region,
                timeout=min(timeout, 18.0),
            )
        )

    explicit_provs: list[str] = []
    if providers:
        for p in providers:
            pn = str(p or "").strip().lower()
            if pn in _ALL_SEARCH_PROVIDERS and pn not in explicit_provs:
                explicit_provs.append(pn)

    if explicit_provs:
        prov_order = explicit_provs
    else:
        prefer_ddgs_first = (topic == "news") or bool(req_tr in ("day", "week")) or bool(region)
        ring_order = _next_order(_SEARCH_RING, for_extract=False)
        if eff_include:
            # Exa ignores `site:` operators in queries; try strict domain-aware providers first.
            ring_order = [p for p in ring_order if p != "exa"] + [p for p in ring_order if p == "exa"]
        prov_order = (["ddgs"] + ring_order) if prefer_ddgs_first else (ring_order + ["ddgs"])

    errors: list[str] = []
    results: list[dict[str, Any]] = []
    served_by = ""
    succeeded_provs: list[str] = []
    providers_tried: list[str] = []

    if mode_norm == "multi":
        selected = prov_order[:3]
        if not explicit_provs and "ddgs" not in selected and len(selected) >= 3:
            # Include DDGS alongside 2 keyless MCP providers for genuine multi-index diversity
            selected = [selected[0], selected[1], "ddgs"]
        providers_tried = list(selected)
        raw_batches = await asyncio.gather(
            *(
                _run_one_search_provider(
                    prov,
                    scoped_q,
                    fetch_lim,
                    topic=topic,
                    time_range=req_tr,
                    region=region,
                    allow_nsfw=allow_nsfw,
                    timeout=min(timeout, 16.0),
                )
                for prov in selected
            ),
            return_exceptions=True,
        )
        valid_batches: list[tuple[str, list[dict[str, Any]]]] = []
        for prov, batch in zip(selected, raw_batches):
            if isinstance(batch, BaseException):
                err_s = str(batch)[:180]
                errors.append(f"{prov}: {err_s}")
                log.debug("free_web_search(multi) provider=%s failed q=%r: %s", prov, q_raw[:70], err_s)
                continue
            filtered = _filter_results_by_domains(
                batch,
                include_domains=eff_include,
                exclude_domains=exclude_domains,
                path_prefixes=site_prefixes or None,
            )
            if filtered:
                valid_batches.append((prov, _annotate_provider_rows(filtered, prov)))
                succeeded_provs.append(prov)
            else:
                errors.append(f"{prov}: empty")
        if valid_batches:
            results = _rrf_fuse_results(valid_batches, limit=n_res)
            served_by = "multi:" + "+".join(succeeded_provs) if len(succeeded_provs) > 1 else succeeded_provs[0]
    else:
        for prov in prov_order:
            providers_tried.append(prov)
            try:
                raw_rows = await _run_one_search_provider(
                    prov,
                    scoped_q,
                    fetch_lim,
                    topic=topic,
                    time_range=req_tr,
                    region=region,
                    allow_nsfw=allow_nsfw,
                    timeout=timeout,
                )
                filtered = _filter_results_by_domains(
                    raw_rows,
                    include_domains=eff_include,
                    exclude_domains=exclude_domains,
                    path_prefixes=site_prefixes or None,
                )
                if filtered:
                    results = _annotate_provider_rows(filtered[:n_res], prov)
                    served_by = prov
                    succeeded_provs.append(prov)
                    break
                if raw_rows and not eff_include and not site_prefixes and not exclude_domains:
                    results = _annotate_provider_rows(raw_rows[:n_res], prov)
                    served_by = prov
                    succeeded_provs.append(prov)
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

    if not req_tr:
        time_filter = "none"
    elif "ddgs" in succeeded_provs and len(succeeded_provs) == 1:
        time_filter = "native"
    elif "ddgs" in succeeded_provs:
        time_filter = "partial_native"
    else:
        time_filter = "unsupported"

    return {
        "query": q_raw,
        "answer": "",
        "results": results,
        "images": images,
        "backend": served_by or ("ddgs_images" if images else "none"),
        "mode": mode_norm,
        "providers_tried": providers_tried,
        "provider_errors": errors,
        "requested_time_range": req_tr,
        "time_filter": time_filter,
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
