"""Shared bounded LRU cache + single-flight lock for Telegram attachment/media downloads.

Prevents repeated 150s+ Telegram RPC timeouts when multiple tools (`chat_inspect_image`,
`inspect_attachment`, `python_repl`, `media_vault`) inspect the same `(chat_id, msg_id)`.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from typing import Any, Optional

log = logging.getLogger("slavik.media_cache")

_MAX_ITEMS = 64
_MAX_BYTES = 48 * 1024 * 1024
_TTL_SEC = 900.0

_CACHE: OrderedDict[tuple[int, int], tuple[float, bytes]] = OrderedDict()
_LOCKS: dict[tuple[int, int], asyncio.Lock] = {}
_TOTAL_BYTES = 0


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


def get_cached_media(chat_id: int, msg_id: int) -> Optional[bytes]:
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
    if not raw or len(raw) > 16 * 1024 * 1024:
        return
    key = (int(chat_id), int(msg_id))
    if key in _CACHE:
        _, old = _CACHE.pop(key)
        _TOTAL_BYTES -= len(old)
    _CACHE[key] = (time.monotonic(), raw)
    _TOTAL_BYTES += len(raw)
    _evict_if_needed()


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
    if cid and mid:
        cached = get_cached_media(cid, mid)
        if cached is not None:
            return cached
        lock = _LOCKS.setdefault((cid, mid), asyncio.Lock())
        async with lock:
            cached = get_cached_media(cid, mid)
            if cached is not None:
                return cached
            try:
                raw = await asyncio.wait_for(client.download_media(msg, file=bytes), timeout=max(5.0, float(timeout)))
            except asyncio.TimeoutError:
                log.warning("download_media_cached timeout after %.1fs chat=%s msg=%s", timeout, cid, mid)
                return b""
            if isinstance(raw, (bytearray, memoryview)):
                raw = bytes(raw)
            if isinstance(raw, bytes) and raw:
                put_cached_media(cid, mid, raw)
                return raw
            return b""
    try:
        raw = await asyncio.wait_for(client.download_media(msg, file=bytes), timeout=max(5.0, float(timeout)))
    except asyncio.TimeoutError:
        return b""
    if isinstance(raw, (bytearray, memoryview)):
        raw = bytes(raw)
    return raw if isinstance(raw, bytes) else b""
