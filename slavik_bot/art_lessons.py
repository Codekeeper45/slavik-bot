"""Art experience (v15.2): what people liked and what they scolded in Slavik's pictures.

Once a night, when Embro has switched it on (`art_lessons_enabled`=1), a model looks at yesterday's pictures next to
the person's own words, the reactions and what people wrote after them, and keeps short lessons for the art director:
what worked and what missed, as a general principle. The art director gets the 4 lessons closest to a new order.

The code only gathers the facts and keeps the store tidy; what counts as «landed» and what the lesson is, decides the
model. Lessons carry no names of people or chats; lessons from 18+ chats never reach other chats; a lesson about the
taste of one chat stays in that chat. `scripts/art_lessons_trial.py` writes a trial to a file first, for Embro.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import weakref
from typing import Any, Awaitable, Callable, Optional, Sequence

log = logging.getLogger(__name__)

REVIEW_MODEL_FALLBACK = "opencode-go/glm-5.3-flash"
MAX_LESSONS = 400
BATCH = 8

_DDL = """
CREATE TABLE IF NOT EXISTS art_lessons (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL NOT NULL,
    src       TEXT NOT NULL DEFAULT '',
    chat_id   INTEGER NOT NULL DEFAULT 0,
    nsfw      INTEGER NOT NULL DEFAULT 0,
    verdict   TEXT NOT NULL DEFAULT '',
    situation TEXT NOT NULL,
    lesson    TEXT NOT NULL,
    status    TEXT NOT NULL DEFAULT 'live',
    emb       TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_art_lessons_src ON art_lessons(src);
"""
_READY: weakref.WeakSet = weakref.WeakSet()

REVIEW_PROMPT = """Ты разбираешь картинки, которые бот Славик нарисовал по просьбам в Telegram-чатах, и то, как их приняли люди.
Для каждой картинки дано: слова человека, который просил, заказ Славика художнику, начало итогового промпта (там видны идея и манера), замечание самопроверки, реакции и сообщения людей после.

Решай по тому, как приняли люди, а не по своему вкусу:
- «зашло»: хвалят, смеются, ставят тёплые реакции, забирают на аву, просят ещё в том же духе;
- «мимо»: ругают, просят переделать, пишут «не то», «не похоже», «не изменил», замечают ошибки (лишние руки, не тот персонаж, лишние или пропавшие люди, не тот стиль, вялый перевод);
- «неясно»: реакции нет, она ни о чём или просто идёт дальше разговор.

Для «зашло» и «мимо» сформулируй урок для арт-директора: что в подходе сработало или подвело, как общий принцип для похожего заказа (понимание просьбы, идея и шутка, манера, атмосфера, композиция, работа с рефами, текст и перевод, анатомия). 1–2 предложения, конкретно и применимо. Без имён людей, ников и названий чатов.
«область»: «чат», если урок про вкус именно этого чата (местные мемы, любимая манера, свои персонажи), иначе «все».
«сила»: 0–3, насколько уверенно реакция людей это показывает.

Ответь СТРОГО JSON-массивом:
[{"n": 1, "итог": "зашло|мимо|неясно", "сила": 0, "ситуация": "какой был заказ, обобщённо, одна фраза", "урок": "...", "область": "все|чат"}]"""


async def ensure_tables(db: Any) -> None:
    if db is None or getattr(db, "conn", None) is None or db.conn in _READY:
        return
    lock = getattr(db, "_write_lock", None)
    if lock is not None:
        async with lock:
            await db.conn.executescript(_DDL)
            await db.conn.commit()
    else:
        await db.conn.executescript(_DDL)
        await db.conn.commit()
    _READY.add(db.conn)


def _clip(t: Any, n: int) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip()[:n]


Fetch = Callable[[str, Sequence[Any]], Awaitable[list[dict[str, Any]]]]


def db_fetch(db: Any) -> Fetch:
    """Read rows through the bot's own Database (its read connection when there is one)."""
    conn = getattr(db, "ro_conn", None) or db.conn

    async def _q(sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        cur = await conn.execute(sql, tuple(params))
        cols = [c[0] for c in cur.description or ()]
        return [dict(zip(cols, r)) for r in await cur.fetchall()]

    return _q


def sqlite_fetch(con: Any) -> Fetch:
    """Read rows from a plain sqlite3 connection (the trial opens the base read-only)."""

    async def _q(sql: str, params: Sequence[Any]) -> list[dict[str, Any]]:
        cur = con.execute(sql, tuple(params))
        cols = [c[0] for c in cur.description or ()]
        return [dict(zip(cols, r)) for r in cur.fetchall()]

    return _q


async def collect_art_batch(q: Fetch, *, since_ts: float, until_ts: float, limit: int = 120) -> list[dict[str, Any]]:
    """Pictures of the period with what was asked and how people took them (facts only)."""
    arts = await q(
        "SELECT * FROM art_generations WHERE created_at >= ? AND created_at < ? ORDER BY created_at LIMIT ?",
        (float(since_ts), float(until_ts), int(limit)),
    )
    chats = {int(r["chat_id"]): r for r in await q("SELECT chat_id, allow_nsfw FROM chats", ())}
    out: list[dict[str, Any]] = []
    for a in arts:
        cid, mid, at = int(a["chat_id"]), int(a["msg_id"]), float(a["created_at"] or 0)
        try:
            plan = json.loads(a.get("plan_json") or "{}")
        except (TypeError, ValueError):
            plan = {}
        plan = plan if isinstance(plan, dict) else {}
        ask_text, ask_author, asker_id = _clip(plan.get("ask"), 600), _clip(plan.get("ask_author"), 40), 0
        ask_mid = int(str(plan.get("ask_msg_id") or "0") or 0) if str(plan.get("ask_msg_id") or "0").isdigit() else 0
        if not ask_mid and a.get("job_id"):
            # older pictures have no plan: the turn that started this job knows the order message
            tr = await q(
                "SELECT trigger_msg_id FROM turn_traces WHERE chat_id = ? AND ts BETWEEN ? AND ? AND steps_json LIKE ? "
                "ORDER BY ts DESC LIMIT 1",
                (cid, at - 1200, at + 5, f"%{a['job_id']}%"),
            )
            ask_mid = int((tr[0].get("trigger_msg_id") if tr else 0) or 0)
        if ask_mid:
            m = await q("SELECT sender_id, sender_name, text FROM messages WHERE chat_id = ? AND msg_id = ?", (cid, ask_mid))
            if m:
                asker_id = int(m[0].get("sender_id") or 0)
                ask_author = ask_author or _clip(m[0].get("sender_name"), 40)
                ask_text = ask_text or _clip(m[0].get("text"), 600)
        rx = await q(
            "SELECT emoji, COUNT(*) AS n FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 0 GROUP BY emoji",
            (cid, mid),
        )
        after = await q(
            # replies to the picture, and what the person who asked wrote without replying to something else
            "SELECT sender_name, text, reply_to_msg_id FROM messages WHERE chat_id = ? AND ts > ? AND ts <= ? AND is_bot = 0 "
            "AND (reply_to_msg_id = ? OR (sender_id = ? AND COALESCE(reply_to_msg_id, 0) = 0)) ORDER BY ts LIMIT 6",
            (cid, at, at + 900, mid, asker_id or -1),
        )
        out.append({
            "src": f"{cid}:{mid}", "chat_id": cid, "nsfw": int((chats.get(cid) or {}).get("allow_nsfw") or 0),
            "edit": int(a.get("edit_mode") or 0), "ask": ask_text, "ask_author": ask_author,
            "order": _clip(a.get("raw_request"), 500), "prompt": _clip(a.get("scene_prompt"), 650),
            "style": _clip(plan.get("style"), 120), "qa": _clip(a.get("qa_verdict"), 160),
            "reactions": " ".join(f"{r['emoji']}×{r['n']}" for r in rx),
            "after": [
                f"{_clip(r.get('sender_name'), 24)}{' (ответ на арт)' if int(r.get('reply_to_msg_id') or 0) == mid else ''}: "
                f"{_clip(r.get('text'), 200)}"
                for r in after if _clip(r.get("text"), 200)
            ],
        })
    return out


def _case_text(n: int, c: dict[str, Any]) -> str:
    return (
        f"#{n}{' (правка готовой картинки)' if c.get('edit') else ''}\n"
        f"Просил: {c.get('ask_author') or '?'}: {c.get('ask') or '(слов не сохранилось)'}\n"
        f"Заказ Славика: {c.get('order')}\n"
        f"Промпт: {c.get('prompt')}\n"
        + (f"Манера: {c['style']}\n" if c.get("style") else "")
        + (f"Самопроверка: {c['qa']}\n" if c.get("qa") else "")
        + f"Реакции: {c.get('reactions') or 'нет'}\n"
        + "После: " + (" | ".join(c.get("after") or []) or "ничего")
    )


async def _review_model(db: Any) -> str:
    try:
        return str(await db.get_setting("aux_model", "") or "") or REVIEW_MODEL_FALLBACK
    except Exception:
        return REVIEW_MODEL_FALLBACK


async def review_arts(llm: Any, batch: Sequence[dict[str, Any]], *, model: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i in range(0, len(batch), BATCH):
        part = list(batch[i:i + BATCH])
        body = "\n\n".join(_case_text(n + 1, c) for n, c in enumerate(part))
        try:
            from .llm import ihkdev_safety_scope
            ids = {int(item.get("chat_id") or 0) for item in part}
            adult = any(item.get("nsfw") or item.get("allow_nsfw") for item in part)
            with ihkdev_safety_scope(allow_nsfw=adult, chat_id=next(iter(ids)) if len(ids) == 1 else 0):
                res = await llm.chat_complete(
                    [{"role": "system", "content": REVIEW_PROMPT}, {"role": "user", "content": body}],
                    model=model, temperature=0.2, reasoning_effort="low", max_tokens=2600, session_key="art_lessons",
                )
            m = re.search(r"\[.*\]", str((res or {}).get("content") or ""), re.S)
            verdicts = json.loads(m.group(0)) if m else []
        except Exception as e:
            log.debug("art lessons batch skipped: %s", e)
            continue
        for v in verdicts if isinstance(verdicts, list) else []:
            try:
                c = part[int(v.get("n")) - 1]
                strength = max(0, min(3, int(v.get("сила") or 0)))
            except (TypeError, ValueError, IndexError, AttributeError):
                continue
            out.append({
                **c, "verdict": _clip(v.get("итог"), 12), "strength": strength,
                "situation": _clip(v.get("ситуация"), 220), "lesson": _clip(v.get("урок"), 360),
                "scope": "chat" if _clip(v.get("область"), 8).lower().startswith("чат") else "all",
            })
    return out


def keepable(reviewed: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Clear verdicts only, and nothing that names a person who took part (every word of a display name counts)."""
    names: set[str] = set()
    for r in reviewed:
        for nm in [r.get("ask_author") or ""] + [str(a).split(":", 1)[0] for a in r.get("after") or ()]:
            names.update(w.lower() for w in re.findall(r"\w{3,}", str(nm).replace("(ответ на арт)", "")))
    kept = []
    for r in reviewed:
        if r.get("verdict") not in ("зашло", "мимо") or int(r.get("strength") or 0) < 2:
            continue
        if not r.get("situation") or not r.get("lesson"):
            continue
        words = set(re.findall(r"\w{3,}", f"{r['situation']} {r['lesson']}".lower()))
        if words & names:
            continue
        kept.append(r)
    return kept


async def store_lessons(db: Any, llm: Any, reviewed: Sequence[dict[str, Any]], *, status: str = "live") -> int:
    await ensure_tables(db)
    kept = keepable(reviewed)
    if not kept:
        return 0
    vecs: list[Any]
    try:
        vecs = list(await llm.embed_texts([r["situation"] for r in kept], dimensions=768))
    except Exception:
        vecs = [None] * len(kept)
    n = 0
    async with db._write_lock:
        for r, v in zip(kept, vecs):
            cur = await db.conn.execute(
                "INSERT OR IGNORE INTO art_lessons(ts, src, chat_id, nsfw, verdict, situation, lesson, status, emb) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (time.time(), r["src"], int(r["chat_id"]) if r.get("scope") == "chat" else 0, int(r.get("nsfw") or 0),
                 r["verdict"], r["situation"], r["lesson"], status,
                 json.dumps([round(float(x), 5) for x in v]) if v else ""),
            )
            n += int(cur.rowcount or 0)
        await db.conn.execute(
            "DELETE FROM art_lessons WHERE id NOT IN (SELECT id FROM art_lessons ORDER BY id DESC LIMIT ?)", (MAX_LESSONS,)
        )
        await db.conn.commit()
    return n


def _cos(a: Sequence[float], b: Sequence[float]) -> float:
    num = sum(x * y for x, y in zip(a, b))
    da = sum(x * x for x in a) ** 0.5
    dbb = sum(y * y for y in b) ** 0.5
    return num / (da * dbb) if da > 1e-9 and dbb > 1e-9 else 0.0


async def lessons_for_order(
    db: Any, llm: Any, *, chat_id: int, nsfw: bool, order_text: str, k: int = 4, status: str = "live",
) -> list[str]:
    """The lessons closest to this order: common ones plus this chat's own. Empty while the switch is off."""
    try:
        if str(await db.get_setting("art_lessons_enabled", "0") or "0") != "1":
            return []
    except Exception:
        return []
    await ensure_tables(db)
    sql = "SELECT verdict, situation, lesson, emb FROM art_lessons WHERE status = ? AND emb <> '' AND chat_id IN (0, ?)"
    if not nsfw:
        sql += " AND nsfw = 0"
    cur = await db.conn.execute(sql + " ORDER BY id DESC LIMIT ?", (status, int(chat_id), MAX_LESSONS))
    rows = await cur.fetchall()
    if not rows or not order_text.strip() or llm is None or not hasattr(llm, "embed_texts"):
        return []
    try:
        qv = (await asyncio.wait_for(llm.embed_texts([order_text[:1500]], dimensions=768), timeout=4.0))[0]
    except Exception:
        return []
    scored = []
    for r in rows:
        try:
            scored.append((_cos(qv, json.loads(r[3])), r))
        except (TypeError, ValueError):
            continue
    scored.sort(key=lambda x: -x[0])
    return [f"[{r[0]}] {r[1]} → {r[2]}" for s, r in scored[:k] if s >= 0.5]


async def nightly_art_review(db: Any, llm: Any, *, now: Optional[float] = None) -> dict[str, Any]:
    """Once a day, when Embro has switched it on: yesterday's pictures → art_lessons."""
    if str(await db.get_setting("art_lessons_enabled", "0") or "0") != "1":
        return {"ok": False, "skipped": "off"}
    ts = float(now or time.time())
    day = time.strftime("%Y-%m-%d", time.gmtime(ts + 5 * 3600))
    if str(await db.get_setting("art_lessons_day", "") or "") == day:
        return {"ok": False, "skipped": "done_today"}
    await db.set_setting("art_lessons_day", day)
    # the last 15 minutes stay for the next night: people are still reacting to them
    batch = await collect_art_batch(db_fetch(db), since_ts=ts - 86400.0 - 900.0, until_ts=ts - 900.0)
    reviewed = await review_arts(llm, batch, model=await _review_model(db))
    added = await store_lessons(db, llm, reviewed, status="live")
    return {"ok": True, "arts": len(batch), "reviewed": len(reviewed), "added": added}
