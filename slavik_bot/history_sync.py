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

# A cached period counts as covered when the oldest local message is within this slack of the
# requested start (chats are not active every second; quiet nights must not trigger refetches).
COVERAGE_SLACK_SEC = 3 * 3600.0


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
    return f"[переслано от {src.replace(chr(10), ' ')[:60]}] {raw_text}".strip()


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
    cur = await db.conn.execute(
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
    cur = await db.conn.execute(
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
    max_keep: int = 25000,
    wait_time: float = 0.25,
) -> dict[str, Any]:
    """Walk real Telegram history newest→oldest from `until_ts` down to `since_ts` and store every message
    that is missing locally. Returns what was scanned/saved and whether the whole range was reached."""
    from .tg_client import SlavikUserbot

    res: dict[str, Any] = {
        "saved": 0,
        "scanned": 0,
        "reached_since": False,
        "oldest_seen_ts": 0.0,
        "stopped": "",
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
        cur = await db.conn.execute(f"SELECT msg_id FROM messages WHERE {' AND '.join(clauses)}", params)
        have = {int(r[0]) for r in await cur.fetchall()}
        ignored_ids: set[int] = set()
        if hasattr(db, "list_ignored_users"):
            try:
                ignored_ids = {int(r.get("user_id") or 0) for r in await db.list_ignored_users()} - {0}
            except Exception:
                ignored_ids = set()
        manual_ids: set[int] = set()
        if hasattr(db, "get_owner_manual_ids"):
            try:
                manual_ids = await db.get_owner_manual_ids(int(chat_id))
            except Exception:
                manual_ids = set()
        iter_kw: dict[str, Any] = {"limit": None, "wait_time": wait_time}
        if until_ts is not None:
            iter_kw["offset_date"] = datetime.fromtimestamp(float(until_ts), timezone.utc)
        pending = 0
        try:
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
                raw = getattr(m, "raw_text", "") or ""
                if getattr(m, "action", None) is not None and not raw.strip() and not getattr(m, "media", None):
                    continue
                mt, md = SlavikUserbot._media_label(m) if getattr(m, "media", None) else ("", "")
                s_name, s_user = _sender_fields(m)
                s_id = int(getattr(m, "sender_id", 0) or 0)
                if s_id in ignored_ids:
                    # Owner's ignore list means "never store", same as the live handler.
                    continue
                from_me = bool(me_id and s_id == int(me_id))
                if from_me and int(m.id) in manual_ids:
                    # Owner typed it by hand from Slavik's account
                    from_me, s_name, s_user = False, "Owner (с аккаунта Славика)", ""
                rt = getattr(m, "reply_to", None)
                await db.save_message(
                    chat_id=int(chat_id),
                    msg_id=int(m.id),
                    sender_id=s_id,
                    sender_name=s_name,
                    sender_username=s_user,
                    reply_to_msg_id=(getattr(rt, "reply_to_msg_id", None) if rt else None),
                    text=_forward_label(m, raw),
                    media_type=mt,
                    media_desc=md,
                    is_bot=from_me,
                    ts=m_ts,
                    max_keep=max_keep,
                    commit=False,
                    thread_id=SlavikUserbot._extract_thread_id(m),
                )
                res["saved"] += 1
                pending += 1
                if pending >= 300:
                    await db.conn.commit()
                    pending = 0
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
            res["stopped"] = f"error: {type(e).__name__}: {str(e)[:160]}"
            log.warning("sync_history_range chat=%s failed: %s", chat_id, e)
        finally:
            if pending:
                try:
                    await db.conn.commit()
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
    max_msgs: int = 20000,
    time_budget_sec: float = 60.0,
    max_keep: int = 25000,
) -> dict[str, Any]:
    """Make sure local `messages` covers [start_ts, end_ts). Pulls the uncovered part from Telegram.

    Returns a `coverage` dict that tools put into their answer: what was requested, what the local
    cache held, how many messages were fetched now and whether gaps remain."""
    now = time.time()
    span_before = await local_span(db, chat_id)
    cov: dict[str, Any] = {
        "source": "local_cache",
        "requested_from": _fmt_ts(start_ts) if start_ts else "начало чата",
        "requested_to": _fmt_ts(end_ts) if end_ts else "сейчас",
        "local_from_before": _fmt_ts(span_before["min_ts"]),
        "fetched_from_telegram": 0,
        "complete": True,
    }
    if start_ts is None:
        # "all" periods: the archive cannot be guaranteed to start at #1; say so instead of guessing.
        cov["complete"] = bool(span_before["min_msg_id"] and span_before["min_msg_id"] <= 5)
        if not cov["complete"]:
            cov["note"] = (
                f"Локальный кэш начинается с {cov['local_from_before']}; более раннюю историю читай из Telegram "
                "через chat_read_history / chat_search или задай date_from — недостающий период дозагрузится."
            )
        return cov
    need_until = min(end_ts or now, now)
    has_gap = (not span_before["count"]) or (span_before["min_ts"] > float(start_ts) + COVERAGE_SLACK_SEC)
    if has_gap and client is not None:
        until_ts = span_before["min_ts"] if span_before["count"] else need_until
        sync = await sync_history_range(
            client, db, chat_id,
            since_ts=float(start_ts), until_ts=until_ts,
            max_msgs=max_msgs, time_budget_sec=time_budget_sec, me_id=me_id, max_keep=max_keep,
        )
        cov["source"] = "local_cache+telegram"
        cov["fetched_from_telegram"] = int(sync["saved"])
        cov["telegram_scanned"] = int(sync["scanned"])
        if not sync["reached_since"]:
            cov["complete"] = False
            cov["covered_from"] = _fmt_ts(sync["oldest_seen_ts"])
            cov["note"] = (
                f"Дозагрузка остановлена ({sync['stopped'] or 'лимит'}) на {cov['covered_from']}: "
                "статистика посчитана с этого момента, раннюю часть периода назови как неохваченную или повтори вызов."
            )
    elif has_gap:
        cov["complete"] = False
        cov["note"] = "Telegram-клиент недоступен: посчитано только по локальному кэшу."
    # Interior holes (e.g. after a reset + partial restore). In supergroups message ids are sequential
    # per chat, so a jump of hundreds of ids between neighbouring local rows means missing history.
    if client is not None and str(int(chat_id)).startswith("-100"):
        holes = await interior_holes(db, chat_id, since_ts=start_ts, until_ts=end_ts)
        for h in holes[:3]:
            sync_h = await sync_history_range(
                client, db, chat_id,
                since_ts=h["from_ts"], until_ts=h["to_ts"],
                max_msgs=max_msgs, time_budget_sec=time_budget_sec, me_id=me_id, max_keep=max_keep,
            )
            cov["source"] = "local_cache+telegram"
            cov["fetched_from_telegram"] = int(cov.get("fetched_from_telegram") or 0) + int(sync_h["saved"])
            if not sync_h["reached_since"]:
                cov["complete"] = False
                cov["note"] = (
                    f"Внутри периода остался пропуск {_fmt_ts(h['from_ts'])} .. {_fmt_ts(sync_h['oldest_seen_ts'])} "
                    f"({sync_h['stopped'] or 'лимит'}); повтори вызов, чтобы дозагрузить"
                )
    span_after = await local_span(db, chat_id, since_ts=start_ts, until_ts=end_ts)
    cov["messages_in_period"] = span_after["count"]
    cov["period_span"] = f"{_fmt_ts(span_after['min_ts'])} .. {_fmt_ts(span_after['max_ts'])}" if span_after["count"] else ""
    return cov
