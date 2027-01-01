"""Coverage-aware sync of real Telegram history into the local `messages` cache.

The local SQLite archive is a cache of Telegram, not the source of truth. Anything that computes over
the archive (chat_analytics, chat_sql, digest windows) must first make sure the requested period is
actually present locally. `ensure_history_coverage` checks that and pulls only the missing messages
straight from Telegram (no media download, no vision), reporting exactly what was covered.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

log = logging.getLogger("slavik.history_sync")

_CHAT_LOCKS: dict[int, asyncio.Lock] = {}
_CLIENT_RECONNECT_LOCKS: dict[int, asyncio.Lock] = {}
# Remember verified-empty deleted-message gaps so supergroup spam purges are not rescanned forever.
_EMPTY_HOLES_CACHE: dict[tuple[int, int, int], float] = {}
_EMPTY_HOLE_TTL_SEC = 6 * 3600.0


def is_tg_tl_or_disconnect_error(exc: BaseException) -> bool:
    """Detect Telegram unknown-TL-constructor errors or dropped MTProto sockets."""
    msg = f"{type(exc).__name__}: {exc}".lower()
    return any(
        tok in msg
        for tok in (
            "constructor id",
            "typenotfounderror",
            "while disconnected",
            "not connected",
            "connectionerror",
            "connection reset",
            "incomplete read",
        )
    )


async def ensure_tg_connected(client: Any, *, force_reconnect: bool = False) -> bool:
    """Idempotently ensure a Telethon client is connected (self-heals after unknown TL constructor drops)."""
    if client is None:
        return False
    is_conn_fn = getattr(client, "is_connected", None)
    connect_fn = getattr(client, "connect", None)
    if not callable(connect_fn):
        return True
    try:
        already = bool(is_conn_fn()) if callable(is_conn_fn) else True
        if already and not force_reconnect:
            return True
    except Exception:
        already = False
    cid_key = id(client)
    lk = _CLIENT_RECONNECT_LOCKS.get(cid_key)
    if lk is None:
        if len(_CLIENT_RECONNECT_LOCKS) > 32:
            _CLIENT_RECONNECT_LOCKS.clear()
        lk = asyncio.Lock()
        _CLIENT_RECONNECT_LOCKS[cid_key] = lk
    async with lk:
        try:
            if not force_reconnect and callable(is_conn_fn) and is_conn_fn():
                return True
            if force_reconnect and callable(is_conn_fn) and is_conn_fn():
                disc = getattr(client, "disconnect", None)
                if callable(disc):
                    try:
                        await asyncio.wait_for(disc(), timeout=4.0)
                    except Exception:
                        pass
            await asyncio.wait_for(connect_fn(), timeout=12.0)
            return bool(is_conn_fn()) if callable(is_conn_fn) else True
        except Exception as e:
            log.warning("ensure_tg_connected failed: %s", str(e)[:140])
            return False


async def safe_fetch_tg_batch(
    client: Any,
    chat_id: int,
    kwargs: dict[str, Any],
) -> tuple[list[Any], Optional[int], bool]:
    """Fetch one `get_messages` page safely; recovers from Telethon unknown-Constructor-ID / disconnects.

    Returns `(batch, skip_to_offset_id, fatal_stop)`.
    """
    await ensure_tg_connected(client)
    try:
        batch = list(await client.get_messages(chat_id, **kwargs) or [])
        return batch, None, False
    except Exception as e:
        if type(e).__name__ == "FloodWaitError":
            raise
        if not is_tg_tl_or_disconnect_error(e):
            log.warning("safe_fetch_tg_batch chat=%s error: %s", chat_id, str(e)[:160])
            return [], None, True
        log.warning("safe_fetch_tg_batch chat=%s hit TL/disconnect (%s) -> reconnecting & shrinking batch", chat_id, str(e)[:120])
        ok_rec = await ensure_tg_connected(client, force_reconnect=True)
        if not ok_rec:
            return [], None, True
        orig_lim = int(kwargs.get("limit") or 100)
        if orig_lim > 25:
            small_kw = dict(kwargs)
            small_kw["limit"] = 25
            try:
                batch = list(await client.get_messages(chat_id, **small_kw) or [])
                return batch, None, False
            except Exception as e2:
                if is_tg_tl_or_disconnect_error(e2):
                    await ensure_tg_connected(client, force_reconnect=True)
        # Skip past the poisoned message window by stepping offset_id down cleanly if available
        cur_oid = int(kwargs.get("offset_id") or 0)
        if cur_oid > 5:
            return [], max(1, cur_oid - 5), False
        return [], None, True

# A cached period counts as covered when the oldest local message is within this slack of the
# requested start (chats are not active every second; quiet nights must not trigger refetches).
COVERAGE_SLACK_SEC = 3 * 3600.0


def _is_known_empty_hole(chat_id: int, from_id: int, to_id: int) -> bool:
    key = (int(chat_id), int(from_id), int(to_id))
    ts = _EMPTY_HOLES_CACHE.get(key)
    if ts is None:
        return False
    if time.monotonic() - ts > _EMPTY_HOLE_TTL_SEC:
        _EMPTY_HOLES_CACHE.pop(key, None)
        return False
    return True


def _mark_empty_hole(chat_id: int, from_id: int, to_id: int) -> None:
    if len(_EMPTY_HOLES_CACHE) > 256:
        oldest = sorted(_EMPTY_HOLES_CACHE.items(), key=lambda kv: kv[1])[:64]
        for k, _ in oldest:
            _EMPTY_HOLES_CACHE.pop(k, None)
    _EMPTY_HOLES_CACHE[(int(chat_id), int(from_id), int(to_id))] = time.monotonic()


def _lock_for(chat_id: int) -> asyncio.Lock:
    lk = _CHAT_LOCKS.get(int(chat_id))
    if lk is None:
        lk = asyncio.Lock()
        _CHAT_LOCKS[int(chat_id)] = lk
    return lk


def _fmt_ts(ts: float) -> str:
    from .persona import TZ_LOCAL

    return datetime.fromtimestamp(float(ts), TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if ts else ""


def _sender_fields(m: Any) -> tuple[str, str]:
    snd = getattr(m, "sender", None)
    if snd is None:
        return (str(getattr(m, "sender_id", 0) or 0), "")
    name = (
        f"{getattr(snd, 'first_name', '') or ''} {getattr(snd, 'last_name', '') or ''}".strip()
        or getattr(snd, "title", "")
        or str(getattr(m, "sender_id", 0) or 0)
    )
    return (name, getattr(snd, "username", "") or "")


def _forward_label(m: Any, raw_text: str) -> str:
    fwd = getattr(m, "fwd_from", None)
    if not fwd:
        return raw_text
    src = (getattr(fwd, "from_name", None) or "").strip()
    if not src:
        fid = getattr(fwd, "from_id", None)
        cid = (getattr(fid, "channel_id", None) or getattr(fid, "user_id", None) or getattr(fid, "chat_id", None)) if fid else None
        src = f"источник #{cid}" if cid else "другого чата"
    return f"[переслано (цитата, оригинал от {src.replace(chr(10), ' ')[:60]})] {raw_text}".strip()


async def local_span(db: Any, chat_id: int, *, since_ts: Optional[float] = None, until_ts: Optional[float] = None) -> dict[str, Any]:
    """Oldest/newest local message and count, optionally inside [since_ts, until_ts)."""
    clauses = ["chat_id = ?"]
    params: list[Any] = [int(chat_id)]
    if since_ts is not None:
        clauses.append("ts >= ?")
        params.append(float(since_ts))
    if until_ts is not None:
        clauses.append("ts < ?")
        params.append(float(until_ts))
    cur = await db.ro_conn.execute(
        f"SELECT COUNT(*), MIN(ts), MAX(ts), MIN(msg_id) FROM messages WHERE {' AND '.join(clauses)}", params
    )
    n, mn, mx, min_mid = await cur.fetchone()
    return {"count": int(n or 0), "min_ts": float(mn or 0.0), "max_ts": float(mx or 0.0), "min_msg_id": int(min_mid or 0)}


async def interior_holes(
    db: Any, chat_id: int, *, since_ts: Optional[float] = None, until_ts: Optional[float] = None, min_id_jump: int = 150
) -> list[dict[str, Any]]:
    """Gaps between neighbouring local messages whose msg_id jumps by more than `min_id_jump` (largest first)."""
    clauses = ["chat_id = ?"]
    params: list[Any] = [int(chat_id)]
    if since_ts is not None:
        clauses.append("ts >= ?")
        params.append(float(since_ts))
    if until_ts is not None:
        clauses.append("ts < ?")
        params.append(float(until_ts))
    cur = await db.ro_conn.execute(
        f"""SELECT msg_id, ts, nxt_id, nxt_ts FROM (
                SELECT msg_id, ts, LEAD(msg_id) OVER (ORDER BY msg_id) AS nxt_id, LEAD(ts) OVER (ORDER BY msg_id) AS nxt_ts
                FROM messages WHERE {' AND '.join(clauses)}
            ) WHERE nxt_id IS NOT NULL AND nxt_id - msg_id > ?
            ORDER BY (nxt_id - msg_id) DESC LIMIT 10""",
        params + [int(min_id_jump)],
    )
    return [
        {"from_id": int(a), "from_ts": float(b), "to_id": int(c), "to_ts": float(d), "missing_ids": int(c) - int(a) - 1}
        for a, b, c, d in await cur.fetchall()
    ]


async def sync_history_range(
    client: Any,
    db: Any,
    chat_id: int,
    *,
    since_ts: float,
    until_ts: Optional[float] = None,
    max_msgs: int = 20000,
    time_budget_sec: float = 75.0,
    me_id: int = 0,
    owner_id: int = 0,
    max_keep: int = 25000,
    wait_time: float = 0.25,
) -> dict[str, Any]:
    """Walk real Telegram history newest→oldest from `until_ts` down to `since_ts` and store every message
    that is missing locally using atomic locked batches (no open transactions across network awaits, no pruning)."""
    from .tg_client import SlavikUserbot

    try:
        from telethon.errors import FloodWaitError
    except Exception:
        FloodWaitError = None  # type: ignore[assignment,misc]

    res: dict[str, Any] = {
        "saved": 0,
        "scanned": 0,
        "reached_since": False,
        "oldest_seen_ts": 0.0,
        "stopped": "",
        "flood_wait_sec": 0,
    }
    if client is None or db is None or getattr(db, "conn", None) is None:
        res["stopped"] = "no_client"
        return res
    lock = _lock_for(chat_id)
    async with lock:
        t0 = time.monotonic()
        clauses = ["chat_id = ?", "ts >= ?"]
        params: list[Any] = [int(chat_id), float(since_ts) - 60.0]
        if until_ts is not None:
            clauses.append("ts <= ?")
            params.append(float(until_ts) + 60.0)
        cur = await db.ro_conn.execute(f"SELECT msg_id FROM messages WHERE {' AND '.join(clauses)}", params)
        have = {int(r[0]) for r in await cur.fetchall()}
        manual_ids: set[int] = set()
        if hasattr(db, "get_owner_manual_ids"):
            try:
                manual_ids = await db.get_owner_manual_ids(int(chat_id))
            except Exception:
                manual_ids = set()
        iter_kw: dict[str, Any] = {"limit": None, "wait_time": wait_time}
        if until_ts is not None:
            iter_kw["offset_date"] = datetime.fromtimestamp(float(until_ts), timezone.utc)
        batch: list[tuple[int, int, int, str, str, Optional[int], str, str, str, int, float, int]] = []

        async def _flush_batch() -> None:
            if not batch:
                return
            to_write = list(batch)
            batch.clear()
            if hasattr(db, "save_messages_batch"):
                await db.save_messages_batch(to_write)
            else:
                for row in to_write:
                    await db.save_message(
                        chat_id=row[0], msg_id=row[1], sender_id=row[2], sender_name=row[3],
                        sender_username=row[4], reply_to_msg_id=row[5], text=row[6], media_type=row[7],
                        media_desc=row[8], is_bot=bool(row[9]), ts=row[10], max_keep=max_keep,
                        commit=True, thread_id=row[11], prune=False,
                    )

        try:
            await ensure_tg_connected(client)
            async for m in client.iter_messages(int(chat_id), **iter_kw):
                if m is None or getattr(m, "date", None) is None:
                    continue
                m_ts = m.date.timestamp()
                res["oldest_seen_ts"] = m_ts
                if m_ts < since_ts:
                    res["reached_since"] = True
                    break
                res["scanned"] += 1
                if int(m.id) in have:
                    continue
                from .burst_sender import extract_text_with_entity_urls
                raw = extract_text_with_entity_urls(m)
                if getattr(m, "action", None) is not None and not raw.strip() and not getattr(m, "media", None):
                    continue
                mt, md = SlavikUserbot._media_label(m) if getattr(m, "media", None) else ("", "")
                s_name, s_user = _sender_fields(m)
                s_id = int(getattr(m, "sender_id", 0) or 0)
                from_me = bool(me_id and s_id == int(me_id))
                if from_me and int(m.id) in manual_ids:
                    # Embro typed it by hand from Slavik's account (consistent with tg_client & chat_history).
                    from_me = False
                    if owner_id:
                        s_id = int(owner_id)
                    s_name = SlavikUserbot.OWNER_VIA_ACCOUNT_NAME
                    s_user = ""
                from .context_enrichment import real_reply_to_msg_id
                batch.append((
                    int(chat_id),
                    int(m.id),
                    s_id,
                    s_name or "",
                    s_user or "",
                    real_reply_to_msg_id(m),
                    _forward_label(m, raw) or "",
                    mt or "",
                    md or "",
                    1 if from_me else 0,
                    m_ts,
                    int(SlavikUserbot._extract_thread_id(m) or 0),
                ))
                have.add(int(m.id))
                res["saved"] += 1
                if len(batch) >= 300:
                    await _flush_batch()
                if res["scanned"] >= max_msgs:
                    res["stopped"] = f"max_msgs={max_msgs}"
                    break
                if time.monotonic() - t0 > time_budget_sec:
                    res["stopped"] = f"time_budget={int(time_budget_sec)}s"
                    break
            else:
                # Iterator exhausted: we reached the very first message of the chat.
                res["reached_since"] = True
        except Exception as e:
            if FloodWaitError is not None and isinstance(e, FloodWaitError):
                fw = int(getattr(e, "seconds", 0) or 0)
                res["flood_wait_sec"] = fw
                res["stopped"] = f"flood_wait={fw}s"
                log.warning("sync_history_range chat=%s hit FloodWaitError(%ss)", chat_id, fw)
            else:
                res["stopped"] = f"error: {type(e).__name__}: {str(e)[:160]}"
                log.warning("sync_history_range chat=%s failed: %s", chat_id, e)
                if is_tg_tl_or_disconnect_error(e):
                    await ensure_tg_connected(client, force_reconnect=True)
        finally:
            if batch:
                try:
                    await _flush_batch()
                except Exception:
                    pass
        res["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    log.info(
        "History sync chat=%s since=%s saved=%d scanned=%d reached=%s stopped=%s",
        chat_id, _fmt_ts(since_ts), res["saved"], res["scanned"], res["reached_since"], res["stopped"],
    )
    return res


async def ensure_history_coverage(
    client: Any,
    db: Any,
    chat_id: int,
    *,
    start_ts: Optional[float],
    end_ts: Optional[float] = None,
    me_id: int = 0,
    owner_id: int = 0,
    max_msgs: int = 20000,
    time_budget_sec: float = 60.0,
    max_keep: int = 25000,
) -> dict[str, Any]:
    """Make sure local `messages` covers [start_ts, end_ts). Pulls missing head, tail (downtime), and interior holes
    from Telegram under a single shared wall-clock deadline."""
    now = time.time()
    deadline = time.monotonic() + max(5.0, float(time_budget_sec))
    span_before = await local_span(db, chat_id)
    cov: dict[str, Any] = {
        "source": "local_cache",
        "requested_from": _fmt_ts(start_ts) if start_ts else "начало чата",
        "requested_to": _fmt_ts(end_ts) if end_ts else "сейчас",
        "local_from_before": _fmt_ts(span_before["min_ts"]),
        "fetched_from_telegram": 0,
        "complete": True,
        "flood_wait_sec": 0,
    }
    if start_ts is None:
        cov["complete"] = bool(span_before["min_msg_id"] and span_before["min_msg_id"] <= 5)
        if not cov["complete"]:
            cov["note"] = (
                f"Локальный кэш начинается с {cov['local_from_before']}; более раннюю историю читай из Telegram "
                "через chat_read_history / chat_search или задай date_from — недостающий период дозагрузится."
            )
        return cov

    def _rem_budget() -> float:
        return deadline - time.monotonic()

    need_until = min(end_ts or now, now)
    has_head_gap = (not span_before["count"]) or (span_before["min_ts"] > float(start_ts) + COVERAGE_SLACK_SEC)
    has_tail_gap = bool(
        span_before["count"]
        and need_until > float(start_ts)
        and span_before["max_ts"] < need_until - COVERAGE_SLACK_SEC
    )

    # 1. Head gap: pull [start_ts, min(min_ts, need_until)) — never scan past requested end_ts!
    if has_head_gap and client is not None and _rem_budget() > 2.0:
        until_ts = min(span_before["min_ts"], need_until) if span_before["count"] else need_until
        if until_ts > float(start_ts):
            sync = await sync_history_range(
                client, db, chat_id,
                since_ts=float(start_ts), until_ts=until_ts,
                max_msgs=max_msgs, time_budget_sec=max(2.0, _rem_budget()),
                me_id=me_id, owner_id=owner_id, max_keep=max_keep,
            )
            cov["source"] = "local_cache+telegram"
            cov["fetched_from_telegram"] = int(sync["saved"])
            cov["telegram_scanned"] = int(sync["scanned"])
            if sync.get("flood_wait_sec"):
                cov["flood_wait_sec"] = int(sync["flood_wait_sec"])
            if not sync["reached_since"]:
                cov["complete"] = False
                cov["covered_from"] = _fmt_ts(sync["oldest_seen_ts"])
                cov["note"] = (
                    f"Дозагрузка остановлена ({sync['stopped'] or 'лимит'}) на {cov['covered_from']}: "
                    "статистика посчитана с этого момента, раннюю часть периода назови как неохваченную или повтори вызов."
                )
    elif has_head_gap and client is None:
        cov["complete"] = False
        cov["note"] = "Telegram-клиент недоступен: посчитано только по локальному кэшу."

    # 2. Tail/downtime gap: local cache ended earlier than requested end_ts (e.g. bot was offline).
    if has_tail_gap and client is not None and not cov["flood_wait_sec"] and _rem_budget() > 2.0:
        tail_since = max(float(start_ts), float(span_before["max_ts"]))
        if need_until > tail_since:
            # Telethon's offset_date is strictly-less; for live tail ("up to now") pass until_ts=None so newest msg is included.
            tail_until = None if (end_ts is None or end_ts >= now - 5.0) else (need_until + 1.0)
            sync_t = await sync_history_range(
                client, db, chat_id,
                since_ts=tail_since, until_ts=tail_until,
                max_msgs=max_msgs, time_budget_sec=max(2.0, _rem_budget()),
                me_id=me_id, owner_id=owner_id, max_keep=max_keep,
            )
            cov["source"] = "local_cache+telegram"
            cov["fetched_from_telegram"] = int(cov.get("fetched_from_telegram") or 0) + int(sync_t["saved"])
            if sync_t.get("flood_wait_sec"):
                cov["flood_wait_sec"] = int(sync_t["flood_wait_sec"])
            if not sync_t["reached_since"]:
                cov["complete"] = False
                cov["note"] = (
                    f"Дозагрузка свежего хвоста остановлена ({sync_t['stopped'] or 'лимит'}) на "
                    f"{_fmt_ts(sync_t['oldest_seen_ts'])}; повтори вызов, чтобы добрать остаток."
                )
    elif has_tail_gap and client is None:
        cov["complete"] = False
        cov["note"] = "Telegram-клиент недоступен: посчитано только по локальному кэшу."

    # 3. Interior holes (e.g. after a reset + partial restore). Skip holes already confirmed empty (deleted spam).
    if client is not None and not cov["flood_wait_sec"] and str(int(chat_id)).startswith("-100") and _rem_budget() > 2.0:
        holes = await interior_holes(db, chat_id, since_ts=start_ts, until_ts=end_ts)
        for h in holes[:3]:
            if cov["flood_wait_sec"] or _rem_budget() <= 2.0:
                break
            if _is_known_empty_hole(chat_id, h["from_id"], h["to_id"]):
                continue
            sync_h = await sync_history_range(
                client, db, chat_id,
                since_ts=h["from_ts"], until_ts=h["to_ts"],
                max_msgs=max_msgs, time_budget_sec=max(2.0, _rem_budget()),
                me_id=me_id, owner_id=owner_id, max_keep=max_keep,
            )
            cov["source"] = "local_cache+telegram"
            cov["fetched_from_telegram"] = int(cov.get("fetched_from_telegram") or 0) + int(sync_h["saved"])
            if sync_h.get("flood_wait_sec"):
                cov["flood_wait_sec"] = int(sync_h["flood_wait_sec"])
            if sync_h["reached_since"] and int(sync_h["saved"]) == 0:
                _mark_empty_hole(chat_id, h["from_id"], h["to_id"])
            elif not sync_h["reached_since"]:
                cov["complete"] = False
                cov["note"] = (
                    f"Внутри периода остался пропуск {_fmt_ts(h['from_ts'])} .. {_fmt_ts(sync_h['oldest_seen_ts'])} "
                    f"({sync_h['stopped'] or 'лимит'}); повтори вызов, чтобы дозагрузить"
                )
    span_after = await local_span(db, chat_id, since_ts=start_ts, until_ts=end_ts)
    cov["messages_in_period"] = span_after["count"]
    cov["period_span"] = f"{_fmt_ts(span_after['min_ts'])} .. {_fmt_ts(span_after['max_ts'])}" if span_after["count"] else ""
    return cov
