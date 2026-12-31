"""Shared bounded LRU cache + single-flight lock for Telegram attachment/media downloads.

Prevents repeated 150s+ Telegram RPC timeouts when multiple tools (`chat_inspect_image`,
`inspect_attachment`, `python_repl`, `media_vault`) inspect the same `(chat_id, msg_id)`.
Also records structured DC/lifecycle diagnostics around slow, timed-out, or cancelled downloads.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Optional

from .telemetry import emit_event

log = logging.getLogger("slavik.media_cache")

_MAX_ITEMS = 64
_MAX_BYTES = 48 * 1024 * 1024
_TTL_SEC = 900.0

_CACHE: OrderedDict[tuple[int, int], tuple[float, bytes]] = OrderedDict()
_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}
_TOTAL_BYTES = 0
_shadow = ContextVar("shadow_media", default=False)


@contextmanager
def isolated_media_reads():
    """Shadow fixtures must neither read nor populate the live Telegram cache."""
    token = _shadow.set(True)
    try:
        yield
    finally:
        _shadow.reset(token)


def _evict_if_needed() -> None:
    global _TOTAL_BYTES
    now = time.monotonic()
    for k in list(_CACHE.keys()):
        ts, data = _CACHE[k]
        if now - ts > _TTL_SEC:
            _CACHE.pop(k, None)
            _TOTAL_BYTES -= len(data)
    while len(_CACHE) > _MAX_ITEMS or _TOTAL_BYTES > _MAX_BYTES:
        if not _CACHE:
            _TOTAL_BYTES = 0
            break
        _, (_, data) = _CACHE.popitem(last=False)
        _TOTAL_BYTES -= len(data)


def forget_media(origins):
    global _TOTAL_BYTES
    if _shadow.get():
        return
    for key in origins:
        old = _CACHE.pop(key, None)
        if old:
            _TOTAL_BYTES -= len(old[1])
        _LOCKS.pop(key, None)


def get_cached_media(chat_id: int, msg_id: int) -> Optional[bytes]:
    if _shadow.get():
        return None
    key = (int(chat_id), int(msg_id))
    item = _CACHE.get(key)
    if not item:
        return None
    ts, data = item
    if time.monotonic() - ts > _TTL_SEC:
        _evict_if_needed()
        return None
    _CACHE.move_to_end(key)
    return data


def put_cached_media(chat_id: int, msg_id: int, raw: bytes) -> None:
    global _TOTAL_BYTES
    if _shadow.get() or not raw or len(raw) > 16 * 1024 * 1024:
        return
    key = (int(chat_id), int(msg_id))
    if key in _CACHE:
        _, old = _CACHE.pop(key)
        _TOTAL_BYTES -= len(old)
    _CACHE[key] = (time.monotonic(), raw)
    _TOTAL_BYTES += len(raw)
    _evict_if_needed()


def _media_diag_meta(client: Any, msg: Any) -> dict[str, Any]:
    sess_dc = getattr(getattr(client, "session", None), "dc_id", None)
    media_obj = getattr(msg, "document", None) or getattr(msg, "photo", None) or getattr(msg, "media", None)
    media_dc = getattr(media_obj, "dc_id", None)
    file_size = getattr(getattr(msg, "file", None), "size", None) or getattr(media_obj, "size", None)
    return {
        "session_dc": int(sess_dc) if isinstance(sess_dc, int) else None,
        "media_dc": int(media_dc) if isinstance(media_dc, int) else None,
        "cross_dc": bool(isinstance(sess_dc, int) and isinstance(media_dc, int) and sess_dc != media_dc),
        "media_type": type(getattr(msg, "media", None)).__name__ if getattr(msg, "media", None) else "",
        "expected_bytes": int(file_size) if isinstance(file_size, int) else 0,
    }


async def _run_download(client: Any, msg: Any, *, cid: int, mid: int, timeout: float) -> bytes:
    t0 = time.monotonic()
    diag = _media_diag_meta(client, msg)
    eff_to = max(5.0, float(timeout))
    try:
        raw = await asyncio.wait_for(client.download_media(msg, file=bytes), timeout=eff_to)
    except asyncio.TimeoutError:
        ms = int((time.monotonic() - t0) * 1000)
        log.warning(
            "download_media_cached timeout after %.1fs chat=%s msg=%s session_dc=%s media_dc=%s cross_dc=%s size=%s",
            eff_to, cid, mid, diag["session_dc"], diag["media_dc"], diag["cross_dc"], diag["expected_bytes"],
        )
        emit_event(
            "telethon_media_download",
            chat_id=cid or None,
            msg_id=mid or None,
            ok=False,
            ms=ms,
            echo_info=True,
            data={**diag, "outcome": "timeout", "timeout_sec": eff_to},
        )
        return b""
    except asyncio.CancelledError:
        ms = int((time.monotonic() - t0) * 1000)
        log.warning(
            "download_media_cached cancelled after %dms chat=%s msg=%s session_dc=%s media_dc=%s cross_dc=%s",
            ms, cid, mid, diag["session_dc"], diag["media_dc"], diag["cross_dc"],
        )
        emit_event(
            "telethon_media_download",
            chat_id=cid or None,
            msg_id=mid or None,
            ok=False,
            ms=ms,
            echo_info=False,
            data={**diag, "outcome": "cancelled"},
        )
        raise
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        emit_event(
            "telethon_media_download",
            chat_id=cid or None,
            msg_id=mid or None,
            ok=False,
            ms=ms,
            echo_info=False,
            data={**diag, "outcome": "error", "error": f"{type(exc).__name__}: {str(exc)[:140]}"},
        )
        raise
    if isinstance(raw, (bytearray, memoryview)):
        raw = bytes(raw)
    out = raw if isinstance(raw, bytes) else b""
    ms = int((time.monotonic() - t0) * 1000)
    if ms >= 10_000:
        log.info(
            "download_media_cached slow (%dms) chat=%s msg=%s bytes=%d session_dc=%s media_dc=%s cross_dc=%s",
            ms, cid, mid, len(out), diag["session_dc"], diag["media_dc"], diag["cross_dc"],
        )
        emit_event(
            "telethon_media_download",
            chat_id=cid or None,
            msg_id=mid or None,
            ok=bool(out),
            ms=ms,
            echo_info=False,
            data={**diag, "outcome": "slow_ok" if out else "slow_empty", "bytes": len(out)},
        )
    return out


async def download_media_cached(
    client: Any,
    msg: Any,
    *,
    chat_id: int = 0,
    msg_id: int = 0,
    timeout: float = 30.0,
) -> bytes:
    """Download Telegram media once per `(chat_id, msg_id)` with bounded timeout and single-flight lock."""
    cid = int(chat_id or getattr(msg, "chat_id", 0) or 0)
    mid = int(msg_id or getattr(msg, "id", 0) or 0)
    if cid and mid and not _shadow.get():
        cached = get_cached_media(cid, mid)
        if cached is not None:
            return cached
        lock = _LOCKS.setdefault((cid, mid), asyncio.Lock())
        async with lock:
            cached = get_cached_media(cid, mid)
            if cached is not None:
                return cached
            raw = await _run_download(client, msg, cid=cid, mid=mid, timeout=timeout)
            if raw and _LOCKS.get((cid, mid)) is lock:
                put_cached_media(cid, mid, raw)
            return raw
    return await _run_download(client, msg, cid=cid, mid=mid, timeout=timeout)
