"""Read models of the admin panel: the attention queue, «Слава сейчас» and the facet compatibility map.

Everything here is for Embro's eyes only. Nothing from this module goes into prompts: the full day plan would
let Slavik and his coaches know the future.
"""
from __future__ import annotations

import copy
import time
from datetime import datetime
from typing import Any

from ..emotion_engine import CARDS, active_emotions
from ..marinara_craft import MAX_UNNEEDY_FOLLOWUPS, ProactivePacingTracker, list_evolution_proposals, logical_day_key
from ..personality_facets import EMOTIONS, MAX_ACTIVE_FACETS, SLAVIK_FACETS, list_facets_meta, validate_v35_pins

MODE_LABELS = {"off": "Обычный (v34.6)", "coach": "v35 · Коуч", "hybrid": "v35 · Гибрид"}
STATUS_LABELS = {"online": "на связи", "idle": "отвлёкся", "dnd": "занят", "offline": "офлайн"}
# Emotions that have no pinnable facet of the same name; the rest take the label Embro sees on the chips.
_EMOTION_LABELS = {"joy": "Радостный", "excited": "Увлечённый", "warm": "Тёплый", "tired_sad": "Уставший"}
_DAY = 86400.0


def card_label(card_id: str) -> str:
    return _EMOTION_LABELS.get(card_id) or str((SLAVIK_FACETS.get(card_id) or {}).get("label") or card_id)


def facets_meta(mode: str) -> dict[str, Any]:
    """Facets, today's limit and allowed pairs. Pairs are asked from `validate_v35_pins` itself, so the chips
    can never promise a combination that saving would refuse."""
    v35 = mode != "off"
    ids = list(SLAVIK_FACETS)

    def fits(a: str, b: str) -> bool:
        try:
            validate_v35_pins([a, b], 0)
        except ValueError:
            return False
        return True

    return {
        "mode": mode,
        "limit": 2 if v35 else MAX_ACTIVE_FACETS,
        "pairs_enforced": v35,
        "pairs": {a: [b for b in ids if b != a and (not v35 or fits(a, b))] for a in ids},
        "facets": [
            {**f, "kind": "emotion" if f["id"] in EMOTIONS or f["id"] == "tired_real" else "facet"}
            for f in list_facets_meta()
        ],
    }


async def _setting_rows(db: Any, keys: list[str]) -> dict[str, tuple[str, float]]:
    out: dict[str, tuple[str, float]] = {}
    for i in range(0, len(keys), 400):
        part = keys[i : i + 400]
        async with db.ro_conn.execute(
            f"SELECT key, value, updated_at FROM settings WHERE key IN ({','.join('?' * len(part))})", part
        ) as cur:
            out.update({r["key"]: (str(r["value"]), float(r["updated_at"] or 0.0)) for r in await cur.fetchall()})
    return out


async def _emotions(db: Any, titles: dict[int, str], owner_id: int) -> list[dict[str, Any]]:
    out = []
    for row in await active_emotions(db):
        cid, uid = int(row["chat_id"]), int(row["user_id"])
        name = "Embro" if owner_id and uid == owner_id else await db.resolve_known_user_name(cid, uid)
        out.append({
            **row,
            "chat_title": titles.get(cid) or ("Личный чат" if cid > 0 else "Чат без названия"),
            "user_name": name or "Имя ещё не встречалось",
            "cards": [
                {**c, "label": card_label(c["id"]), "level_label": CARDS[c["id"]].levels[int(c["level"]) - 1]}
                for c in row["cards"]
            ],
        })
    return out


async def _initiative(bot: Any, db: Any, chat: dict[str, Any], now: float, block_status: str) -> dict[str, Any]:
    """Why Slavik may or may not start a conversation in this chat right now. Mirrors the gates of
    `run_proactive_sweep_once` in their order, on a copy of the pacing state: looking changes nothing."""
    from ..proactive_scheduler import PROACTIVE_MIN_GAP_SEC, TZ_LOCAL, _in_active_hours, evaluate_proactive_candidate

    cid = int(chat["chat_id"])
    tracker = ProactivePacingTracker()
    live = getattr(getattr(bot, "proactive_pacing", None), "_chats", {}).get(cid)
    if live is not None:
        tracker._chats[cid] = copy.deepcopy(live)
    st = await tracker.sync_from_db(db, cid)
    base = float((evaluate_proactive_candidate.__kwdefaults__ or {}).get("min_quiet_sec") or 3 * 3600.0)
    quiet = base * (3.0 if block_status == "dnd" else 1.0)
    recent = await db.get_recent_messages(cid, limit=1)
    last_ts = float(recent[-1].get("ts") or 0.0) if recent else 0.0
    # The gap clock lives in memory; after a restart the delivered items in the database are what is left of it.
    last_out = float(getattr(bot, "_last_proactive", {}).get(cid, 0.0) or 0.0)
    gap = max(PROACTIVE_MIN_GAP_SEC, 6 * 3600.0)
    today = datetime.fromtimestamp(now, TZ_LOCAL).strftime("%Y-%m-%d")
    allowed, why = tracker.evaluate_gate(
        cid, block_status=block_status, base_quiet_sec=base, last_msg_ts=last_ts, now=now
    )
    state, label, ready_at = "waiting", "", 0.0
    if not int(chat.get("allow_proactive") or 0):
        state, label = "off", "Выключена в настройках чата"
    elif not int(chat.get("allow_context_ai") or 0):
        state, label = "blocked", "Нужен режим «Отвечать по контексту»"
    elif int(chat.get("strict_hard_limits") or 0):
        state, label = "blocked", "Не работает при жёстких лимитах чата"
    elif hasattr(bot, "_is_write_blocked") and bot._is_write_blocked(cid):
        state, label = "blocked", "Telegram не даёт писать в этот чат"
    elif not last_ts or now - last_ts > 7 * _DAY:
        state, label = "blocked", "В чате тихо больше недели"
    elif not _in_active_hours(chat.get("active_hours", "")):
        label = f"Вне активных часов ({chat.get('active_hours')})"
    elif await db.get_setting(f"initiative_done_{cid}", "") == today:
        label = "Сегодня уже выходил сам"
    elif now - last_out < gap:
        label, ready_at = "Пауза после прошлого выхода", last_out + gap
    elif allowed:
        state, label = "ready", "Может написать, если найдётся повод"
    elif why == "status_offline":
        label = "По плану дня сейчас офлайн"
    elif why.startswith("max_followups"):
        state, label = "blocked", "Ждёт, пока ему ответят"
    elif st.proactive_streak:
        label, ready_at = "Прошлый заход без ответа, пауза длиннее", st.last_proactive_ts + quiet * 2**st.proactive_streak
    else:
        label, ready_at = "Чат ещё не затих", max(st.last_user_msg_ts, last_ts) + quiet
    return {
        "state": state, "label": label, "ready_at": ready_at, "streak": st.proactive_streak,
        "max_streak": MAX_UNNEEDY_FOLLOWUPS, "last_sent_at": max(last_out, st.last_proactive_ts),
        "last_human_at": st.last_user_msg_ts,
    }


async def slavik_now(bot: Any, db: Any, settings: Any) -> dict[str, Any]:
    now = time.time()
    living = getattr(bot, "living", None)
    chats = await db.list_chats()
    titles = {int(c["chat_id"]): str(c.get("title") or "").strip() for c in chats}
    enabled = [c for c in chats if int(c.get("enabled") or 0)]
    block_status = living.get_current_block_status()[0] if hasattr(living, "get_current_block_status") else "online"

    names = ("dream_done", "day_week_done", "afterthought_cursor", "sleep_done")
    marks = await _setting_rows(
        db, ["evolution_audit_done", *(f"{n}_{int(c['chat_id'])}" for c in enabled for n in names)]
    )
    today = logical_day_key(rollover_hour=4)

    def mark(key: str) -> dict[str, Any]:
        value, at = marks.get(key, ("", 0.0))
        return {"done_today": value == today, "last_run_at": at}

    rows = []
    for c in enabled:
        cid = int(c["chat_id"])
        afterthought = mark(f"afterthought_cursor_{cid}")
        afterthought["done_today"] = bool(afterthought["last_run_at"]) and (
            logical_day_key(afterthought["last_run_at"], rollover_hour=4) == today
        )
        rows.append({
            "chat_id": cid,
            "title": titles[cid] or "Чат без названия",
            "is_dm": cid > 0,
            "initiative": await _initiative(bot, db, c, now, block_status),
            "night": {
                "dream": {"enabled": bool(int(c.get("dream_enabled") or 0)), **mark(f"dream_done_{cid}")},
                "afterthought": {"enabled": bool(int(c.get("afterthought_enabled") or 0)), **afterthought},
                "arcs": {"enabled": True, **mark(f"day_week_done_{cid}")},
                "consolidation": {"enabled": True, **mark(f"sleep_done_{cid}")},
            },
        })
    mode = str(getattr(db, "v35_mode", "off") or "off")
    pending = await list_evolution_proposals(db, status="pending")
    return {
        "ts": now,
        "mode": mode,
        "mode_label": MODE_LABELS.get(mode, mode),
        "status": block_status if mode != "off" else "",
        "status_label": STATUS_LABELS.get(block_status, "") if mode != "off" else "",
        "day": living.panel_day_plan() if hasattr(living, "panel_day_plan") else None,
        "emotions": await _emotions(db, titles, int(getattr(settings, "owner_id", 0) or 0)),
        "chats": rows,
        "auditor": {**mark("evolution_audit_done"), "pending": len(pending)},
    }


async def _count(db: Any, sql: str, *args: Any) -> int:
    async with db.ro_conn.execute(sql, args) as cur:
        return int((await cur.fetchone())[0] or 0)


async def self_evolution(db: Any, limit: int = 60) -> list[dict[str, Any]]:
    """What Slavik has noticed changing in himself: the shared scope and every enabled chat."""
    from ..memory_engine.evolution import list_evolution_entries

    chats = [c for c in await db.list_chats() if int(c.get("enabled") or 0)]
    rows = [{**r, "chat_title": "Везде"} for r in await list_evolution_entries(db, 0, limit=limit)]
    for c in chats:
        cid = int(c["chat_id"])
        rows += [
            {**r, "chat_title": str(c.get("title") or "") or "Чат без названия"}
            for r in await list_evolution_entries(db, cid, include_global=False, limit=20)
        ]
    return sorted(rows, key=lambda r: -float(r.get("updated_at") or 0.0))[:limit]


async def attention(bot: Any, db: Any) -> dict[str, Any]:
    """What waits for Embro. Cheap on purpose: it is part of the first paint."""
    now = time.time()
    proposals = await list_evolution_proposals(db, status="pending")
    drafts = await _count(db, "SELECT COUNT(*) FROM skill_drafts WHERE status = 'pending'")
    # `approved = 0` is Embro's own «выключить», so what is left unchecked is media nobody has described yet.
    stickers = await _count(db, "SELECT COUNT(*) FROM stickers WHERE approved = 1 AND vision_done = 0")
    queued_packs = await _count(db, "SELECT COUNT(*) FROM discovered_sticker_packs WHERE status = 'queued'")
    gifs = await _count(db, "SELECT COUNT(*) FROM saved_gifs WHERE approved = 1 AND vision_done = 0")
    overdue = await _count(
        db, "SELECT COUNT(*) FROM agenda_items WHERE status IN ('pending', 'sending') AND ping_at < ?", now - 3600.0
    )
    async with db.ro_conn.execute(
        """SELECT kind, model, error, COUNT(*) AS n, MAX(ts) AS last_ts FROM audit_log
           WHERE ts >= ? AND error != '' GROUP BY kind, model, substr(error, 1, 60) ORDER BY last_ts DESC LIMIT 6""",
        (now - _DAY,),
    ) as cur:
        alerts = [
            {"kind": r["kind"], "model": r["model"], "text": str(r["error"])[:220], "count": int(r["n"]), "ts": r["last_ts"]}
            for r in await cur.fetchall()
        ]
    async with db.ro_conn.execute(
        "SELECT COALESCE(SUM(cost_rub), 0) AS rub, COUNT(*) AS calls FROM model_usage_log WHERE ts >= ?", (now - _DAY,)
    ) as cur:
        spend = await cur.fetchone()
    items: list[dict[str, Any]] = []

    def add(kind: str, count: int, title: str, detail: str, target: str, level: str = "info") -> None:
        if count:
            items.append({"kind": kind, "count": count, "title": title, "detail": detail, "target": target, "level": level})

    if not getattr(bot, "authorized", False):
        add("telegram", 1, "Нет входа в Telegram", "Славик не получает и не отправляет сообщения", "auth", "danger")
    health = bot.diag.get_health_snapshot() if getattr(bot, "diag", None) else {"status": "ok"}
    if health.get("status") != "ok":
        add("llm", int(health.get("consecutive_llm_errors") or 1), "Модели отвечают с ошибками",
            "Несколько вызовов подряд не удались", "providers", "danger")
    add("evolution", len(proposals), "Карточки характера", "Предложения ночного аудитора ждут решения", "evolution", "action")
    add("skills", drafts, "Черновики навыков", "Славик написал рецепты и ждёт одобрения", "skills", "action")
    add("agenda", overdue, "Зависшие напоминания", "Срок прошёл больше часа назад", "dash", "warn")
    add("stickers", stickers, "Стикеры без описания", "Славик не знает, что на них, и выбирает вслепую", "stickers")
    add("sticker_packs", queued_packs, "Новые стикерпаки из чатов", "Ждут фоновой индексации в простое", "stickers")
    add("gifs", gifs, "GIF без описания", "Их тоже стоит проиндексировать", "stickers")
    return {
        "ts": now,
        "total": sum(i["count"] for i in items if i["level"] in ("action", "danger", "warn")),
        "items": items,
        "evolution": proposals[:5],
        "alerts": alerts,
        "health": health,
        "spend_24h": {"rub": round(float(spend["rub"]), 2), "calls": int(spend["calls"])},
        "badges": {"evolution": len(proposals), "skills": drafts},
    }
