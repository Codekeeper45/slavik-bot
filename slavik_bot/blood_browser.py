"""Async client for the optional local Blood Browser renderer."""
from __future__ import annotations

import asyncio
import os
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import urlparse

import httpx

from .netguard import assert_public_url

BASE = os.getenv("SLAVIK_BLOOD_BROWSER_URL", "http://127.0.0.1:9382").rstrip("/")
TOKEN_FILE = Path(os.getenv("SLAVIK_BLOOD_BROWSER_TOKEN_FILE", str(Path.home() / ".config/slavik-blood-browser/token")))
_UNAVAILABLE_UNTIL: float = 0.0
_CHALLENGES = (
    "just a moment", "attention required", "cf-browser-verification", "enable cookies",
    "access denied", "verify you are human", "captcha", "ddos-guard", "robot check",
    "checking your browser", "enable javascript and cookies",
)


def _read_token() -> str:
    token = os.getenv("SLAVIK_BLOOD_BROWSER_TOKEN", "").strip()
    if token:
        return token
    try:
        with TOKEN_FILE.open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    return line.strip().removeprefix("BLOOD_BROWSER_TOKEN=").strip()
    except (OSError, UnicodeError):
        pass
    return ""


def available() -> bool:
    return (
        time.monotonic() >= _UNAVAILABLE_UNTIL
        and os.getenv("SLAVIK_BLOOD_BROWSER_ENABLED", "1").strip().lower() not in ("0", "false", "no")
        and bool(_read_token() or os.getenv("SLAVIK_BLOOD_BROWSER_URL", "").strip())
    )


def _headers() -> dict[str, str]:
    token = _read_token()
    return {"Authorization": f"Bearer {token}"} if token else {}


def _is_blocked_or_empty(status: int, content: str, title: str = "") -> Optional[str]:
    if not 200 <= status < 300:
        return f"http_{status}"
    if len(content) < 2500:
        text = (title + "\n" + content).lower()
        if any(marker in text for marker in _CHALLENGES):
            return "waf_challenge"
    return None if content.strip() else "empty_content"


def _transport_error(exc: Exception) -> str:
    global _UNAVAILABLE_UNTIL
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        _UNAVAILABLE_UNTIL = time.monotonic() + 60
    if isinstance(exc, httpx.HTTPStatusError):
        return f"api_http_{exc.response.status_code}"
    return type(exc).__name__


async def health(*, timeout: float = 3.0) -> dict[str, Any]:
    """Explicit probes also allow early recovery from connection backoff."""
    global _UNAVAILABLE_UNTIL
    result = {}
    async with httpx.AsyncClient(headers=_headers(), timeout=timeout, trust_env=False) as client:
        for name in ("health", "ready"):
            try:
                response = await client.get(f"{BASE}/{name}")
                response.raise_for_status()
                result[name] = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                return {**result, "ok": False, "error": _transport_error(exc)}
    _UNAVAILABLE_UNTIL = 0.0
    ready = result["ready"]
    result["ok"] = bool(ready.get("ready")) if isinstance(ready, dict) else bool(ready)
    return result


async def _job(
    endpoint: str, url: str, *, timeout_ms: int, block_assets: bool,
    client: Optional[httpx.AsyncClient] = None, **options: Any,
) -> dict[str, Any]:
    if time.monotonic() < _UNAVAILABLE_UNTIL:
        return {"error": "unavailable"}
    await assert_public_url(url)
    payload = {"url": url, "timeout_ms": int(timeout_ms), "json": True, **options}
    if block_assets:
        payload["block"] = ["image", "font", "media"]
    timeout = httpx.Timeout(timeout_ms / 1000 + 2, connect=3.0)
    try:
        async with (nullcontext(client) if client is not None else httpx.AsyncClient(trust_env=False)) as http:
            response = await http.post(f"{BASE}/v1/{endpoint}", headers=_headers(), json=payload, timeout=timeout)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return {"error": "invalid_envelope"}
        # HTTP success describes the job, not the document.
        status = int(data.get("status", 200))
        if not 200 <= status < 300:
            return {"status": status, "url": data.get("url"), "error": f"http_{status}"}
        if data.get("error"):
            return {"status": status, "error": "job_failed"}
        if endpoint == "markdown" and not isinstance(data.get("content", ""), (str, type(None))):
            return {"status": status, "error": "invalid_envelope"}
        data["status"] = status
        return data
    except (httpx.HTTPError, ValueError, TypeError) as exc:
        return {"error": _transport_error(exc)}


async def render_markdown(
    url: str, *, main_only: bool = True, block_assets: bool = True, timeout_ms: int = 12000,
    max_chars: int = 12000, client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    data = await _job("markdown", url, timeout_ms=timeout_ms, block_assets=block_assets,
                      main_only=bool(main_only), prefer_markdown=True, client=client)
    status = data.get("status", 0)
    content = data.get("content") or ""
    title = str(data.get("title") or "")
    result = {"url": data.get("url") or url, "requested_url": url, "status": status}
    reason = data.get("error") or _is_blocked_or_empty(status, content, title)
    if reason:
        return {**result, "ok": False, "error": reason,
                "needs_stealth_fallback": reason in ("http_403", "http_429", "http_503", "waf_challenge")}
    return {**result, "ok": True, "title": title, "content": content[:max_chars],
            "total_chars": len(content), "truncated": len(content) > max_chars, "provider": "blood_browser"}


async def render_markdown_batch(
    urls: Sequence[str], *, main_only: bool = True, block_assets: bool = True,
    timeout_ms: int = 12000, max_chars: int = 12000, max_concurrency: int = 10,
) -> dict[str, Any]:
    unique = list(dict.fromkeys(u.strip() for u in urls if u.strip()))
    semaphore = asyncio.Semaphore(max(1, min(10, int(max_concurrency))))
    async with httpx.AsyncClient(trust_env=False) as client:
        async def render(u):
            async with semaphore:
                return await render_markdown(u, main_only=main_only, block_assets=block_assets,
                                             timeout_ms=timeout_ms, max_chars=max_chars, client=client)

        results = await asyncio.gather(*(render(u) for u in unique), return_exceptions=True)
    pages, failed = [], []
    for url, result in zip(unique, results):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, BaseException):
            failed.append({"url": url, "error": type(result).__name__})
        elif result["ok"]:
            pages.append(result)
        else:
            entry = {"url": result.get("url") or url, "requested_url": url, "error": result["error"]}
            if result.get("needs_stealth_fallback"):
                entry["needs_stealth_fallback"] = True
            failed.append(entry)
    return {"pages": pages, "failed": failed, "backend": "blood_browser"}


async def extract_links(
    url: str, *, timeout_ms: int = 12000, same_host_only: bool = True, limit: int = 40,
) -> dict[str, Any]:
    from urllib.parse import urljoin
    data = await _job("links", url, timeout_ms=timeout_ms, block_assets=True)
    if data.get("error"):
        return {"ok": False, "urls": [], "links": [], "error": data["error"]}
    rows = data.get("data", data.get("links", data.get("content", [])))
    if isinstance(rows, dict):
        rows = rows.get("links", [])
    if not isinstance(rows, list):
        return {"ok": False, "urls": [], "links": [], "error": "invalid_envelope"}
    final_url = str(data.get("url") or url)
    req_host = (urlparse(url).hostname or "").lower()
    final_host = (urlparse(final_url).hostname or "").lower()
    allowed_hosts = {h for h in (req_host, final_host) if h}
    base_bare = {h.removeprefix("www.") for h in allowed_hosts}
    links = {}
    for row in rows:
        if len(links) >= limit:
            break
        item = row if isinstance(row, dict) else {"href": row}
        raw_target = str(item.get("href") or item.get("url") or "").strip()
        if not raw_target or raw_target.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue
        try:
            target = urljoin(final_url, raw_target).split("#", 1)[0]
            parsed = urlparse(target)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            continue
        thost = parsed.hostname.lower()
        if same_host_only and thost not in allowed_hosts and thost.removeprefix("www.") not in base_bare:
            continue
        key = "href" if item.get("href") else "url"
        links.setdefault(target, {**item, key: target})
    return {"ok": True, "url": final_url, "urls": list(links), "links": list(links.values())}
