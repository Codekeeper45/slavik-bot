"""Marinara-Engine-inspired living craft modules for Slavik (`v35.4`).

Modular, zero-monolith home for:
1. Two-layer Day -> Week Memory (`key_details` with auto-drop of resolved promises +
   terse atmospheric `summary` arc + 4:00 AM logical day rollover).
2. Proactive Intent Engine (`8 intents` with per-intent cooldowns, `1x->2x->4x` un-needy
   exponential backoff, `dnd`/`offline` respect, and `0.34x` lone-reaction gate).
3. Sticky + Cooldown Lore Timing Tracker (`self_lore` and `chat_lore` anti-repetition
   while keeping active topics sticky across follow-up turns).
4. Temporal Cross-Chat Awareness (strictly privacy-scoped: owner DM -> enabled group chats
   only; NEVER leaks private DMs into groups or unrelated chats).
5. Catalog-based Knowledge Router (cheap XML catalog -> exact verbatim `slug` IDs).
6. Card Evolution Auditor (proposes verified `self_lore` updates for Embro's 1-click
   approval via Web Panel or `/слэволюция`; NEVER mutates canon lore silently).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

log = logging.getLogger("slavik.marinara")
TZ_LOCAL = timezone(timedelta(hours=5))
DEFAULT_ROLLOVER_HOUR = 4


# ---------------------------------------------------------------------------
# 1. Two-Layer Day -> Week Memory (4:00 AM Rollover + key_details / felt arc)
# ---------------------------------------------------------------------------


def logical_day_key(ts: Optional[float] = None, *, rollover_hour: int = DEFAULT_ROLLOVER_HOUR) -> str:
    """Logical local YYYY-MM-DD shifted back by `rollover_hour` (default 4 AM)
    so late-night chats (00:00-03:59) stay attached to the same evening."""
    rh = max(0, min(11, int(rollover_hour)))
    now_dt = datetime.fromtimestamp(float(ts if ts is not None else time.time()), TZ_LOCAL)
    shifted = now_dt - timedelta(hours=rh)
    return shifted.strftime("%Y-%m-%d")


def logical_week_key(day_key: str) -> str:
    """Monday ISO date `YYYY-MM-DD` for the week containing `day_key`."""
    d = datetime.fromisoformat(day_key).date()
    monday = d - timedelta(days=d.weekday())
    return monday.isoformat()


def _parse_json_object(raw: str) -> Optional[dict[str, Any]]:
    s = (raw or "").strip()
    if not s:
        return None
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.S | re.I).strip()
    dec = json.JSONDecoder()
    i = s.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(s[i:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        i = s.find("{", i + 1)
    return None


def _clean_details_list(raw: Any, *, cap: int = 10) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        txt = re.sub(r"\s+", " ", str(item or "")).strip()[:180]
        key = txt.lower()
        if len(txt) >= 4 and key not in seen:
            seen.add(key)
            out.append(txt)
            if len(out) >= cap:
                break
    return out


_DAY_ARC_SYS = """Ты модуль памяти Telegram-чата. Получишь переписку за один логический день.
Верни СТРОГО JSON с двумя полями в этом порядке:
1. "key_details" — массив до 8 коротких конкретных пунктов, которые важно помнить дальше:
   - обещания и договорённости («Embro обещал скинуть сборку завтра», «Слава вызвался глянуть репо»)
   - планы/дедлайны («у Айзека пересдача в пятницу»)
   - зависшие вопросы/темы, которые обещали продолжить позже
   - важные новые факты о людях или эмоциональные события, влияющие на дальнейшее общение
   Если ничего важного на будущее нет — верни [].
2. "summary" — 1–3 сухие полевые заметки (от 3-го лица, НЕ литературная проза, без пафоса и воды) про атмосферу и сдвиг тона за день:
   - когда и как общались, какое было настроение, где тон сменился (например: «Вечерний разговор. Начали со стёба про дедлайны, к ночи ушли в спокойный разговор по душам.»).
   - НЕ дублируй пункты из key_details — здесь только живая атмосфера вокруг фактов.
Ответ — СТРОГО валидный JSON без пояснений."""


_WEEK_ARC_SYS = """Ты модуль недельной консолидации памяти Telegram-чата. Получишь дневные записи за прошедшую неделю.
Верни СТРОГО JSON с двумя полями:
1. "key_details" — массив до 10 актуальных пунктов на будущее:
   - ОСТАВЬ то, что ещё актуально (планы, незакрытые обещания, важные факты)
   - ОБЪЕДИНИ дубли и обновлённые статусы в последнюю версию
   - УДАЛИ обещания и мелкие дела, которые уже закрылись по ходу недели!
2. "summary" — 2–4 короткие сухие заметки о ДУГЕ НЕДЕЛИ (от 3-го лица, без канцелярита и не «в понедельник X, во вторник Y»):
   - как менялся тон и отношения за неделю, какие повторялись ритмы/темы, какие были поворотные точки.
   - НЕ дублируй пункты из key_details.
Ответ — СТРОГО валидный JSON без пояснений."""


async def load_chat_day_week_arcs(db: Any, chat_id: int) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load persisted daily and weekly arc maps for `chat_id`."""
    cid = int(chat_id)
    raw_d = await db.get_setting(f"chat_day_arcs_{cid}", "{}")
    raw_w = await db.get_setting(f"chat_week_arcs_{cid}", "{}")
    try:
        days = json.loads(raw_d or "{}")
        if not isinstance(days, dict):
            days = {}
    except Exception:
        days = {}
    try:
        weeks = json.loads(raw_w or "{}")
        if not isinstance(weeks, dict):
            weeks = {}
    except Exception:
        weeks = {}
    return days, weeks


async def update_chat_day_week_arcs(
    db: Any,
    llm: Any,
    chat_id: int,
    *,
    aux_model: str,
    now: Optional[float] = None,
    rollover_hour: int = DEFAULT_ROLLOVER_HOUR,
    min_messages_per_day: int = 4,
    max_days_back: int = 3,
) -> dict[str, Any]:
    """Summarize completed recent logical days into `{key_details, summary}` and fold finished
    weeks (older than current week) into weekly arcs dropping resolved promises."""
    cid = int(chat_id)
    cur_ts = float(now if now is not None else time.time())
    today_key = logical_day_key(cur_ts, rollover_hour=rollover_hour)
    cur_week = logical_week_key(today_key)
    days, weeks = await load_chat_day_week_arcs(db, cid)

    since_ts = cur_ts - (max_days_back + 2) * 86400.0
    async with db.ro_conn.execute(
        """SELECT msg_id, sender_name, is_bot, text, media_type, media_desc, ts
           FROM messages WHERE chat_id = ? AND ts >= ? ORDER BY ts ASC LIMIT 1200""",
        (cid, since_ts),
    ) as cur:
        rows = [dict(r) for r in await cur.fetchall()]

    buckets: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        dk = logical_day_key(float(r.get("ts") or 0.0), rollover_hour=rollover_hour)
        if dk >= today_key:
            continue  # only summarize completed logical days
        txt = re.sub(r"\s+", " ", str(r.get("text") or r.get("media_desc") or "")).strip()
        if not txt:
            continue
        buckets.setdefault(dk, []).append(r)

    new_days = 0
    for dk in sorted(buckets.keys())[-max_days_back:]:
        if dk in days:
            continue
        b_msgs = buckets[dk]
        if len(b_msgs) < min_messages_per_day:
            continue
        lines: list[str] = []
        used = 0
        for m in b_msgs[-140:]:
            who = "Славик" if m.get("is_bot") else str(m.get("sender_name") or "Участник")[:24]
            body = re.sub(r"\s+", " ", str(m.get("text") or m.get("media_desc") or "")).strip()[:220]
            ln = f"{who}: {body}"
            if used + len(ln) > 14000:
                break
            lines.append(ln)
            used += len(ln) + 1
        try:
            res = await llm.chat_complete(
                [
                    {"role": "system", "content": _DAY_ARC_SYS},
                    {"role": "user", "content": f"Логический день: {dk}\n\n" + "\n".join(lines)},
                ],
                model=aux_model,
                temperature=0.25,
                reasoning_effort="none",
                max_tokens=900,
                session_key=f"day_arc_{cid}",
                timeout=35.0,
            )
            obj = _parse_json_object(res.get("content") or "")
            if obj:
                summ = re.sub(r"\s+", " ", str(obj.get("summary") or "")).strip()[:420]
                kd = _clean_details_list(obj.get("key_details") or obj.get("keyDetails"), cap=8)
                if summ or kd:
                    days[dk] = {"date": dk, "summary": summ, "key_details": kd, "msg_count": len(b_msgs)}
                    new_days += 1
        except Exception as exc:
            log.debug("Day arc skipped chat=%s day=%s: %s", cid, dk, type(exc).__name__)

    # Consolidate finished weeks (< current week) that have >= 2 daily entries
    by_week: dict[str, list[dict[str, Any]]] = {}
    for dk, entry in days.items():
        wk = logical_week_key(dk)
        if wk < cur_week and wk not in weeks:
            by_week.setdefault(wk, []).append(entry)

    new_weeks = 0
    for wk in sorted(by_week.keys()):
        w_days = sorted(by_week[wk], key=lambda x: str(x.get("date") or ""))
        if len(w_days) < 2:
            continue
        payload_lines = []
        for de in w_days:
            kd_s = "; ".join(de.get("key_details") or [])
            payload_lines.append(
                f"[{de.get('date')}] Атмосфера: {de.get('summary') or '-'}"
                + (f" | Хвосты/факты: {kd_s}" if kd_s else "")
            )
        try:
            res = await llm.chat_complete(
                [
                    {"role": "system", "content": _WEEK_ARC_SYS},
                    {"role": "user", "content": f"Неделя с {wk}:\n" + "\n".join(payload_lines)},
                ],
                model=aux_model,
                temperature=0.25,
                reasoning_effort="none",
                max_tokens=1000,
                session_key=f"week_arc_{cid}",
                timeout=35.0,
            )
            obj = _parse_json_object(res.get("content") or "")
            if obj:
                summ = re.sub(r"\s+", " ", str(obj.get("summary") or "")).strip()[:520]
                kd = _clean_details_list(obj.get("key_details") or obj.get("keyDetails"), cap=10)
                if summ or kd:
                    weeks[wk] = {"week": wk, "summary": summ, "key_details": kd, "days": len(w_days)}
                    new_weeks += 1
        except Exception as exc:
            log.debug("Week arc skipped chat=%s week=%s: %s", cid, wk, type(exc).__name__)

    if new_days or new_weeks:
        # Prune cleanly: keep last 14 days and last 6 weeks
        kept_days = {k: days[k] for k in sorted(days.keys())[-14:]}
        kept_weeks = {k: weeks[k] for k in sorted(weeks.keys())[-6:]}
        await db.set_setting(f"chat_day_arcs_{cid}", json.dumps(kept_days, ensure_ascii=False))
        await db.set_setting(f"chat_week_arcs_{cid}", json.dumps(kept_weeks, ensure_ascii=False))
    return {"ok": True, "new_days": new_days, "new_weeks": new_weeks, "total_days": len(days), "total_weeks": len(weeks)}


async def format_day_week_memory_block(
    db: Any,
    chat_id: int,
    *,
    max_chars: int = 680,
    now: Optional[float] = None,
) -> str:
    """Compact volatile_tail block with weekly relational arc + active week days + open key_details."""
    days, weeks = await load_chat_day_week_arcs(db, chat_id)
    if not days and not weeks:
        return ""
    today_k = logical_day_key(now)
    cur_week = logical_week_key(today_k)

    lines: list[str] = []
    # 1. Recent weekly arcs (up to 2)
    for wk in sorted(weeks.keys())[-2:]:
        we = weeks[wk]
        s = str(we.get("summary") or "").strip()
        if s:
            lines.append(f"• Неделя {wk}: {s[:200]}")
    # 2. Current week's daily notes (not yet folded into a week)
    cur_days = [days[k] for k in sorted(days.keys()) if logical_week_key(k) >= cur_week][-3:]
    for de in cur_days:
        s = str(de.get("summary") or "").strip()
        if s:
            lines.append(f"• День {de.get('date')}: {s[:160]}")
    # 3. Consolidated active key_details (newest first, deduplicated)
    details: list[str] = []
    seen_d: set[str] = set()
    for src in [*reversed(cur_days), *[weeks[k] for k in sorted(weeks.keys(), reverse=True)[:2]]]:
        for d in src.get("key_details") or ():
            dl = str(d).strip()
            if dl and dl.lower() not in seen_d:
                seen_d.add(dl.lower())
                details.append(dl)
            if len(details) >= 6:
                break
        if len(details) >= 6:
            break
    if details:
        lines.append("• Зависшие хвосты/обещания: " + "; ".join(details))
    if not lines:
        return ""
    body = "\n".join(lines)
    if len(body) > max_chars:
        body = body[: max_chars - 1].rstrip() + "…"
    return f"### ДУГА ДНЕЙ И НЕДЕЛИ (хвосты и ритм общения)\n{body}"


# ---------------------------------------------------------------------------
# 2. Smart Autonomous Initiative (8 Intents + 1x->2x->4x Backoff + 0.34x Reaction Gate)
# ---------------------------------------------------------------------------

PROACTIVE_INTENT_HINTS: dict[str, str] = {
    "check_in": "Выдалась свободная минута, в чате тихо — можно закинуть короткую живую мысль.",
    "long_absence_check_in": "Давно не пересекались — ненавязчиво проверь, как дела, без упрёков.",
    "came_back_online": "Только освободился/вернулся после оффлайна — ответь или продолжи мысль.",
    "after_busy": "Только разгрёб дела/учёбу и выдохнул — живой момент написать.",
    "good_morning": "Только раскачиваешься с утра — спокойное живое начало дня без банального «доброе утро всем».",
    "good_night": "День подходит к концу, скоро оффлайн — короткое тёплое или смешное прощание.",
    "meal_break": "Короткая пауза на кофе/перекус — лёгкий живой заход.",
    "transition_ping": "Переключился с одного дела на другое и вспомнил про чат/собеседника.",
}

PROACTIVE_INTENT_COOLDOWNS_SEC: dict[str, float] = {
    "check_in": 0.0,
    "long_absence_check_in": 36 * 3600.0,
    "came_back_online": 4 * 3600.0,
    "after_busy": 3 * 3600.0,
    "good_morning": 20 * 3600.0,
    "good_night": 20 * 3600.0,
    "meal_break": 3 * 3600.0,
    "transition_ping": 2 * 3600.0,
}

_MEAL_WORDS_RU = ("обед", "завтрак", "ужин", "кофе", "чай", "перекус", "еда", "поесть", "кухн", "meal", "lunch", "coffee")
_OFFLINE_WORDS_RU = ("сплю", "сон", "вырубился", "оффлайн", "ночь", "sleep", "offline")
_DND_WORDS_RU = ("учёб", "учеб", "работ", "заказ", "код", "скрипт", "дедлайн", "пар", "лекц", "монтаж", "dnd", "work", "study")
_IDLE_WORDS_RU = ("дорог", "иду", "еду", "прогул", "душ", "готов", "чайник", "раскач", "кофе", "перерыв", "idle", "break")

REACTION_GATE_FRACTION = 0.34
REACTION_MIN_GATE_SEC = 30.0
MAX_UNNEEDY_FOLLOWUPS = 3


def infer_block_status(block: dict[str, Any]) -> str:
    """Infer Marinara-style availability (`online` / `idle` / `dnd` / `offline`) for a LivingEngine block."""
    explicit = str(block.get("status") or "").strip().lower()
    if explicit in ("online", "idle", "dnd", "offline"):
        return explicit
    act = f"{block.get('activity', '')} {block.get('mood', '')}".lower()
    fh = int(block.get("from_hour", 12))
    th = int(block.get("to_hour", 18))
    if any(w in act for w in _OFFLINE_WORDS_RU) or (fh == 0 and th <= 8):
        return "offline"
    if any(w in act for w in _DND_WORDS_RU):
        return "dnd"
    if any(w in act for w in _IDLE_WORDS_RU):
        return "idle"
    return "online"


def adjacent_living_blocks(plan: dict[str, Any], hour: int) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    """Return `(previous, current, next)` blocks around local `hour` (0..23)."""
    blocks = sorted(list(plan.get("blocks") or ()), key=lambda b: int(b.get("from_hour", 0)))
    if not blocks:
        return None, None, None
    idx = -1
    for i, b in enumerate(blocks):
        if int(b.get("from_hour", 0)) <= hour < int(b.get("to_hour", 24)):
            idx = i
            break
    if idx < 0:
        return None, None, None
    prev_b = blocks[idx - 1] if idx > 0 else blocks[-1]
    next_b = blocks[idx + 1] if idx + 1 < len(blocks) else blocks[0]
    return prev_b, blocks[idx], next_b


def resolve_proactive_intent(
    plan: dict[str, Any],
    *,
    hour: int,
    quiet_sec: float,
    had_unanswered_user_msg: bool = False,
) -> str:
    """Resolve one of Marinara's 8 contextual check-in intents from LivingEngine schedule blocks."""
    prev_b, cur_b, next_b = adjacent_living_blocks(plan, hour)
    prev_st = infer_block_status(prev_b) if prev_b else "online"
    cur_st = infer_block_status(cur_b) if cur_b else "online"
    next_st = infer_block_status(next_b) if next_b else "online"

    if not had_unanswered_user_msg and quiet_sec >= 18 * 3600.0:
        return "long_absence_check_in"
    if had_unanswered_user_msg and prev_st == "offline" and cur_st != "offline":
        return "came_back_online"
    if prev_st == "offline" and cur_st != "offline" and 6 <= hour <= 11:
        return "good_morning"
    if next_b and next_st == "offline":
        dur_next = (int(next_b.get("to_hour", 24)) - int(next_b.get("from_hour", 0))) % 24 or 24
        hrs_until = (int(next_b.get("from_hour", 0)) - hour) % 24
        if dur_next >= 6 and hrs_until <= 2:
            return "good_night"
    if prev_st == "dnd" and cur_st in ("online", "idle"):
        return "after_busy"
    if cur_b and cur_st == "idle":
        act_low = str(cur_b.get("activity") or "").lower()
        dur_cur = max(1, int(cur_b.get("to_hour", 24)) - int(cur_b.get("from_hour", 0)))
        if any(w in act_low for w in _MEAL_WORDS_RU) and dur_cur <= 2:
            return "meal_break"
    if prev_b and cur_b and prev_st != cur_st:
        return "transition_ping"
    return "check_in"


@dataclass
class ProactiveChatPacingState:
    last_user_msg_ts: float = 0.0
    last_user_reaction_ts: float = 0.0
    proactive_streak: int = 0
    last_proactive_ts: float = 0.0
    intent_last_fired: dict[str, float] = field(default_factory=dict)


class ProactivePacingTracker:
    """In-memory Marinara-style un-needy pacing tracker (`1x -> 2x -> 4x` backoff + 0.34x lone reaction gate)."""

    def __init__(self) -> None:
        self._chats: dict[int, ProactiveChatPacingState] = {}

    def _state(self, chat_id: int) -> ProactiveChatPacingState:
        cid = int(chat_id)
        st = self._chats.get(cid)
        if st is None:
            st = ProactiveChatPacingState()
            self._chats[cid] = st
        return st

    def record_user_message(self, chat_id: int, ts: Optional[float] = None) -> None:
        st = self._state(chat_id)
        st.last_user_msg_ts = float(ts if ts is not None else time.time())
        st.proactive_streak = 0  # user spoke -> reset un-needy counter!

    def record_user_reaction(self, chat_id: int, ts: Optional[float] = None) -> None:
        """Lone user emoji reaction on Slavik's message: accelerates ONLY the first check-in,
        NEVER resets `proactive_streak` (keeps Slavik un-needy)."""
        st = self._state(chat_id)
        st.last_user_reaction_ts = float(ts if ts is not None else time.time())

    def record_proactive_sent(self, chat_id: int, intent: str, ts: Optional[float] = None) -> None:
        st = self._state(chat_id)
        now_t = float(ts if ts is not None else time.time())
        st.proactive_streak += 1
        st.last_proactive_ts = now_t
        st.intent_last_fired[intent] = now_t

    def is_intent_on_cooldown(self, chat_id: int, intent: str, now: Optional[float] = None) -> bool:
        cd = PROACTIVE_INTENT_COOLDOWNS_SEC.get(intent, 0.0)
        if cd <= 0:
            return False
        st = self._state(chat_id)
        last = st.intent_last_fired.get(intent, 0.0)
        if not last:
            return False
        return (float(now if now is not None else time.time()) - last) < cd

    def evaluate_gate(
        self,
        chat_id: int,
        *,
        block_status: str,
        base_quiet_sec: float,
        last_msg_ts: float,
        now: Optional[float] = None,
        max_followups: int = MAX_UNNEEDY_FOLLOWUPS,
    ) -> tuple[bool, str]:
        """Return `(allowed, reason)` enforcing offline silence, 3x dnd delay,
        `1x->2x->4x` un-needy backoff, and `0.34x` lone reaction gate."""
        st = self._state(chat_id)
        now_t = float(now if now is not None else time.time())
        if block_status == "offline":
            return False, "status_offline"
        eff_base = float(base_quiet_sec) * (3.0 if block_status == "dnd" else 1.0)
        if st.proactive_streak >= max(1, int(max_followups)):
            return False, f"max_followups({st.proactive_streak})"
        ref_user_ts = max(st.last_user_msg_ts, float(last_msg_ts or 0.0))
        if st.proactive_streak == 0:
            quiet_s = now_t - ref_user_ts if ref_user_ts > 0 else 0.0
            has_lone_react = st.last_user_reaction_ts > ref_user_ts
            react_gate = min(eff_base, max(REACTION_MIN_GATE_SEC, eff_base * REACTION_GATE_FRACTION))
            if has_lone_react and (now_t - st.last_user_reaction_ts) >= react_gate:
                return True, "user_reaction"
            if quiet_s >= eff_base:
                return True, "user_inactivity"
            return False, f"quiet<{int(eff_base)}s"
        # Follow-up 1 -> 2x base, follow-up 2 -> 4x base (lone reaction does NOT speed this up!)
        mult = float(2 ** st.proactive_streak)
        need = eff_base * mult
        since_last_p = now_t - st.last_proactive_ts
        if since_last_p >= need:
            return True, f"backoff_{int(mult)}x_ready"
        return False, f"backoff_{int(mult)}x_wait"


# ---------------------------------------------------------------------------
# 3. Sticky + Cooldown Lore Timing State (for `self_lore` and `chat_lore`)
# ---------------------------------------------------------------------------


@dataclass
class _LoreSlotState:
    sticky_left: int = 0
    cooldown_left: int = 0
    cached_row: dict[str, Any] = field(default_factory=dict)


class LoreTimingTracker:
    """Marinara-inspired sticky/cooldown tracker per `(chat_id, slug)`:
    - Once activated, stays sticky for `sticky_turns` follow-up turns even if the exact
      keyword isn't repeated (keeps thread continuity).
    - After sticky expires, cools down for `cooldown_turns` turns so Slavik doesn't
      repeat the same lore detail like a broken record (unless user explicitly names it).
    """

    def __init__(self, *, sticky_turns: int = 2, cooldown_turns: int = 5, max_chats: int = 200) -> None:
        self.sticky_turns = max(0, int(sticky_turns))
        self.cooldown_turns = max(0, int(cooldown_turns))
        self.max_chats = max(10, int(max_chats))
        self._state: dict[int, dict[str, _LoreSlotState]] = {}

    def _explicitly_named(self, row: dict[str, Any], trigger_text: str) -> bool:
        low = (trigger_text or "").lower()
        if len(low) < 3:
            return False
        tokens = [str(row.get("title") or "").strip().lower()]
        for a in re.split(r"[,;/|]+", str(row.get("aliases") or "")):
            a_s = a.strip().lower()
            if len(a_s) >= 3:
                tokens.append(a_s)
        return any(tok and len(tok) >= 3 and tok in low for tok in tokens)

    def apply(
        self,
        chat_id: int,
        hits: Sequence[dict[str, Any]],
        *,
        trigger_text: str = "",
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        cid = int(chat_id)
        if cid not in self._state and len(self._state) >= self.max_chats:
            oldest = next(iter(self._state))
            self._state.pop(oldest, None)
        slots = self._state.setdefault(cid, {})

        # 1. Tick down cooldowns on idle slots from previous turns
        to_prune: list[str] = []
        for slug, st in slots.items():
            if st.sticky_left == 0 and st.cooldown_left > 0:
                st.cooldown_left -= 1
                if st.cooldown_left == 0:
                    to_prune.append(slug)
        for slug in to_prune:
            slots.pop(slug, None)

        out: list[dict[str, Any]] = []
        selected_slugs: set[str] = set()

        # 2. Evaluate fresh retrieval hits
        for row in hits:
            slug = str(row.get("slug") or row.get("id") or "").strip()
            if not slug or slug in selected_slugs:
                continue
            st = slots.get(slug)
            explicit = self._explicitly_named(row, trigger_text)
            if st and st.sticky_left == 0 and st.cooldown_left > 0 and not explicit:
                # Respect cooldown so lore doesn't spam every turn!
                continue
            out.append(dict(row))
            selected_slugs.add(slug)
            if st is None:
                slots[slug] = _LoreSlotState(
                    sticky_left=self.sticky_turns,
                    cooldown_left=self.cooldown_turns,
                    cached_row=dict(row),
                )
            else:
                st.cached_row = dict(row)
                if explicit:
                    st.sticky_left = self.sticky_turns
                    st.cooldown_left = self.cooldown_turns
                elif st.sticky_left > 0:
                    st.sticky_left -= 1
            if len(out) >= limit:
                break

        # 3. Carry forward still-sticky slots that weren't in fresh hits (up to `limit`)
        for slug, st in list(slots.items()):
            if slug in selected_slugs:
                continue
            if st.sticky_left > 0:
                st.sticky_left -= 1
                if len(out) < limit and st.cached_row:
                    r_copy = dict(st.cached_row)
                    r_copy["_sticky"] = True
                    out.append(r_copy)
                    selected_slugs.add(slug)
        return out


# ---------------------------------------------------------------------------
# 4. Temporal Cross-Chat Awareness (Strictly Privacy-Scoped: Owner DM -> Groups Only)
# ---------------------------------------------------------------------------

_RU_TEMPORAL_PATTERNS: tuple[tuple[re.Pattern[str], int, int], ...] = (
    # (regex, start_days_offset, end_is_now_flag: 0=day_end, 1=now)
    (re.compile(r"\b(?:вчера|прошлой\s+ночью|вчерашн\w*)\b", re.I), -1, 0),
    (re.compile(r"\b(?:сегодня\s+(?:утром|днём|днем|вечером)|сегодня|утром|днём)\b", re.I), 0, 1),
    (re.compile(r"\b(?:на\s+прошлой\s+неделе|за\s+неделю|на\s+этой\s+неделе)\b", re.I), -7, 1),
    (re.compile(r"\b(?:на\s+днях|недавно|пару\s+дней\s+назад)\b", re.I), -3, 1),
)
_RU_CROSS_CHAT_HINT_RE = re.compile(
    r"\b(?:в\s+чатах?|в\s+групп\w*|в\s+тостер\w*|в\s+бубр\w*|в\s+шарис\w*|что\s+там\s+в\s+чат|как\s+там\s+в\s+чат|происходит\s+в\s+чат)\b",
    re.I,
)


def detect_russian_time_windows(
    text: str,
    *,
    now: Optional[float] = None,
    rollover_hour: int = DEFAULT_ROLLOVER_HOUR,
) -> list[tuple[float, float]]:
    """Detect Russian temporal markers and return merged `(start_ts, end_ts)` windows (always incl. last 1h)."""
    now_t = float(now if now is not None else time.time())
    now_dt = datetime.fromtimestamp(now_t, TZ_LOCAL)
    day_start = now_dt.replace(hour=rollover_hour, minute=0, second=0, microsecond=0)
    if now_dt.hour < rollover_hour:
        day_start -= timedelta(days=1)

    windows: list[tuple[float, float]] = [(now_t - 3600.0, now_t)]
    s = str(text or "")
    for pat, off_days, end_now in _RU_TEMPORAL_PATTERNS:
        if pat.search(s):
            w_start = (day_start + timedelta(days=off_days)).timestamp()
            w_end = now_t if end_now else (day_start + timedelta(days=off_days + 1)).timestamp()
            windows.append((w_start, min(w_end, now_t)))

    # Merge overlapping intervals
    windows.sort(key=lambda w: w[0])
    merged: list[tuple[float, float]] = [windows[0]]
    for st, en in windows[1:]:
        p_st, p_en = merged[-1]
        if st <= p_en:
            merged[-1] = (p_st, max(p_en, en))
        else:
            merged.append((st, en))
    return merged


async def build_safe_cross_chat_awareness(
    db: Any,
    current_chat_id: int,
    trigger_text: str,
    *,
    is_owner_dm: bool = False,
    max_chars: int = 900,
    now: Optional[float] = None,
) -> str:
    """Privacy-first cross-chat temporal awareness:
    - NEVER leaks private DMs (`chat_id > 0`) into groups or other DMs.
    - Activates ONLY in Embro's private DM (`is_owner_dm=True`) when temporal or cross-chat
      markers are present, summarizing 30-min bursts from enabled GROUP chats (`chat_id < 0`).
    """
    if not is_owner_dm or int(current_chat_id) <= 0:
        return ""
    txt = str(trigger_text or "")
    has_temporal = any(p.search(txt) for p, _, _ in _RU_TEMPORAL_PATTERNS)
    has_chat_ref = bool(_RU_CROSS_CHAT_HINT_RE.search(txt))
    if not (has_temporal or has_chat_ref):
        return ""

    windows = detect_russian_time_windows(txt, now=now)
    min_ts = min(w[0] for w in windows)
    max_ts = max(w[1] for w in windows)

    all_chats = await db.list_chats()
    # STRICTLY enabled group chats (`chat_id < 0`) — never private DMs!
    group_chats = [
        c for c in all_chats
        if int(c.get("chat_id") or 0) < 0 and int(c.get("enabled") or 0) == 1 and int(c["chat_id"]) != int(current_chat_id)
    ]
    if not group_chats:
        return ""

    blocks: list[str] = []
    used = 0
    for ch in group_chats[:6]:
        gcid = int(ch["chat_id"])
        title = str(ch.get("title") or gcid)[:36]
        async with db.ro_conn.execute(
            """SELECT sender_name, is_bot, text, media_desc, ts FROM messages
               WHERE chat_id = ? AND ts >= ? AND ts <= ? ORDER BY ts DESC LIMIT 18""",
            (gcid, min_ts, max_ts),
        ) as cur:
            rows = list(reversed([dict(r) for r in await cur.fetchall()]))
        matched = [
            r for r in rows
            if any(ws <= float(r.get("ts") or 0.0) <= we for ws, we in windows)
            and (str(r.get("text") or r.get("media_desc") or "").strip())
        ]
        if not matched:
            continue
        # Group into 30-minute bursts and take the latest vivid burst (up to 4 lines)
        bursts: list[list[dict[str, Any]]] = [[matched[0]]]
        for r in matched[1:]:
            if (float(r.get("ts") or 0.0) - float(bursts[-1][-1].get("ts") or 0.0)) > 1800.0:
                bursts.append([r])
            else:
                bursts[-1].append(r)
        latest_burst = bursts[-1][-4:]
        t_lbl = datetime.fromtimestamp(float(latest_burst[-1].get("ts") or 0.0), TZ_LOCAL).strftime("%d.%m %H:%M")
        lines = []
        for m in latest_burst:
            who = "Славик" if m.get("is_bot") else str(m.get("sender_name") or "Участник")[:18]
            body = re.sub(r"\s+", " ", str(m.get("text") or m.get("media_desc") or "")).strip()[:95]
            lines.append(f"  {who}: {body}")
        block = f"• [{title}, {t_lbl}]\n" + "\n".join(lines)
        if used + len(block) > max_chars and blocks:
            break
        blocks.append(block)
        used += len(block) + 1

    if not blocks:
        return ""
    return (
        "### ЧТО ПРОИСХОДИЛО В ГРУППОВЫХ ЧАТАХ (твоя живая память, без слива личек)\n"
        + "\n".join(blocks)
    )


# ---------------------------------------------------------------------------
# 5. Catalog-Based Knowledge Router (XML Catalog -> Exact Verbatim Slug IDs)
# ---------------------------------------------------------------------------


def build_lore_catalog_xml(entries: Sequence[dict[str, Any]], *, max_entries: int = 80) -> str:
    """Build Marinara-style compact `<entry id="..." name="..." keys="...">snippet</entry>` catalog."""
    def _esc_attr(v: str) -> str:
        return v.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")

    def _esc_txt(v: str) -> str:
        return v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    parts: list[str] = []
    for e in list(entries)[:max_entries]:
        slug = str(e.get("slug") or "").strip()
        if not slug:
            continue
        title = str(e.get("title") or slug).strip()[:64]
        keys = ", ".join(
            k.strip() for k in re.split(r"[,;/|]+", str(e.get("aliases") or "")) if k.strip()
        )[:90]
        snip = re.sub(r"\s+", " ", str(e.get("content") or "")).strip()[:150]
        k_attr = f' keys="{_esc_attr(keys)}"' if keys else ""
        parts.append(f'<entry id="{_esc_attr(slug)}" name="{_esc_attr(title)}"{k_attr}>{_esc_txt(snip)}</entry>')
    return "\n".join(parts)


def parse_router_slug_ids(raw: str, valid_slugs: set[str], *, limit: int = 4) -> list[str]:
    """Parse JSON array or `{entry_ids: [...]}` tolerating code fences and extra prose."""
    txt = (raw or "").strip()
    if not txt:
        return []
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt, flags=re.S | re.I).strip()
    first_obj, first_arr = txt.find("{"), txt.find("[")
    if first_arr != -1 and (first_obj == -1 or first_arr < first_obj):
        sl = txt[first_arr : txt.rfind("]") + 1]
    elif first_obj != -1:
        sl = txt[first_obj : txt.rfind("}") + 1]
    else:
        return []
    try:
        parsed = json.loads(sl)
    except Exception:
        return []
    cands: list[Any] = []
    if isinstance(parsed, list):
        cands = parsed
    elif isinstance(parsed, dict):
        for k in ("entry_ids", "entryIds", "ids", "slugs", "selected"):
            v = parsed.get(k)
            if isinstance(v, list):
                cands.extend(v)
    out: list[str] = []
    for item in cands:
        slug = str(item.get("id") if isinstance(item, dict) else item or "").strip()
        if slug in valid_slugs and slug not in out:
            out.append(slug)
            if len(out) >= limit:
                break
    return out


async def route_lore_catalog(
    llm: Any,
    entries: Sequence[dict[str, Any]],
    *,
    query: str,
    recent_lines: str = "",
    aux_model: str,
    limit: int = 3,
    timeout: float = 1.9,
) -> list[dict[str, Any]]:
    """Cheap catalog-based Knowledge Router: selects exact verbatim lore entries by `slug`."""
    pool = [dict(e) for e in entries if str(e.get("slug") or "").strip()]
    if not pool or not (query or "").strip():
        return []
    by_slug = {str(e["slug"]): e for e in pool}
    catalog = build_lore_catalog_xml(pool, max_entries=60)
    prompt = (
        "Выбери ТОЛЬКО реально нужные для текущего ответа записи из каталога лора (0–3 шт). "
        "Если ничего не подходит — верни {\"entry_ids\": []}. "
        "НЕ выдумывай ID. Верни СТРОГО JSON {\"entry_ids\": [\"slug1\", ...]}.\n\n"
        f"<entry_catalog>\n{catalog}\n</entry_catalog>\n\n"
        + (f"Контекст:\n{recent_lines[:450]}\n\n" if recent_lines else "")
        + f"Текущий запрос: {query[:360]}"
    )
    try:
        res = await asyncio.wait_for(
            llm.chat_complete(
                [{"role": "user", "content": prompt}],
                model=aux_model,
                temperature=0.0,
                reasoning_effort="none",
                max_tokens=160,
                session_key="lore_router",
                allow_fallback=False,
                timeout=timeout,
            ),
            timeout=timeout + 0.3,
        )
        slugs = parse_router_slug_ids(res.get("content") or "", set(by_slug.keys()), limit=limit)
        return [by_slug[s] for s in slugs]
    except Exception as exc:
        log.debug("Knowledge router skipped: %s", type(exc).__name__)
        return []


# ---------------------------------------------------------------------------
# 6. Card Evolution Auditor (Pending Proposals -> Embro's 1-Click Approval)
# ---------------------------------------------------------------------------

_EVOLUTION_PROPOSALS_KEY = "card_evolution_proposals_v1"
_MAX_PENDING_PROPOSALS = 20

_AUDITOR_SYS = """Ты Card Evolution Auditor для Славика.
Получишь свежие подтверждённые сдвиги опыта (`self_evolution` / сны) и текущий список карточек `self_lore`.
Предложи 0–2 ТОЧЕЧНЫХ обновления или новые карточки (вкус, привычка, взгляд, внутричатовый опыт), которые действительно созрели и обогатят живой образ Славика — БЕЗ воды, БЕЗ выдумок и БЕЗ ломки его базового характера.
Если ничего стоящего нет — верни {"proposals": []}.
Верни СТРОГО JSON:
{
  "proposals": [
    {
      "slug": "self_short_latin_slug",
      "title": "Короткий заголовок",
      "aliases": "ключ1, ключ2, ключ3",
      "content": "1–3 живых коротких фразы в тоне self_lore Славика (без канцелярита).",
      "reason": "Почему созрело (ссылка на опыт/чат)."
    }
  ]
}"""


async def list_evolution_proposals(db: Any, *, status: str = "") -> list[dict[str, Any]]:
    raw = await db.get_setting(_EVOLUTION_PROPOSALS_KEY, "[]")
    try:
        items = json.loads(raw or "[]")
        if not isinstance(items, list):
            items = []
    except Exception:
        items = []
    if status:
        items = [it for it in items if str(it.get("status") or "") == status]
    return items


async def _save_evolution_proposals(db: Any, items: list[dict[str, Any]]) -> None:
    # Keep up to 20 pending + 15 recent decided for audit trail
    pending = [i for i in items if i.get("status") == "pending"][-_MAX_PENDING_PROPOSALS:]
    decided = [i for i in items if i.get("status") != "pending"][-15:]
    await db.set_setting(_EVOLUTION_PROPOSALS_KEY, json.dumps(pending + decided, ensure_ascii=False))


async def run_card_evolution_auditor(
    db: Any,
    llm: Any,
    *,
    aux_model: str,
    chat_id: int = 0,
) -> dict[str, Any]:
    """Scan verified `self_evolution` entries and queue 0-2 card update proposals for Embro's review.
    NEVER mutates `lore` automatically!"""
    # Gather recent verified self_evolution entries from DB if table exists
    evol_rows: list[dict[str, Any]] = []
    try:
        async with db.ro_conn.execute(
            """SELECT id, scope_chat_id, category, topic, statement, evidence_ref, salience, updated_at
               FROM slavik_self_evolution
               WHERE status = 'active'
               ORDER BY updated_at DESC LIMIT 20"""
        ) as cur:
            evol_rows = [dict(r) for r in await cur.fetchall()]
    except Exception:
        evol_rows = []
    if chat_id:
        scoped = [r for r in evol_rows if int(r.get("scope_chat_id") or 0) in (0, int(chat_id))]
        if scoped:
            evol_rows = scoped
    if not evol_rows:
        return {"ok": True, "added": 0, "skipped": "no_evolution_rows"}

    all_lore = await db.list_lore(raw=True)
    self_lore = [r for r in all_lore if str(r.get("scope") or "") == "self"]
    existing = await list_evolution_proposals(db)
    existing_pending_slugs = {str(p.get("slug") or "").lower() for p in existing if p.get("status") == "pending"}
    existing_pending_titles = {str(p.get("title") or "").lower() for p in existing if p.get("status") == "pending"}

    evol_txt = "\n".join(
        f"- [{r.get('category')}] {r.get('topic')}: {r.get('statement')} (ref={r.get('evidence_ref')})"
        for r in evol_rows[:12]
    )
    lore_txt = "\n".join(
        f"- {r.get('slug')} ({r.get('title')}): {str(r.get('content') or '')[:120]}"
        for r in self_lore[:20]
    )
    try:
        res = await llm.chat_complete(
            [
                {"role": "system", "content": _AUDITOR_SYS},
                {"role": "user", "content": f"ТЕКУЩИЙ SELF_LORE:\n{lore_txt or '(пусто)'}\n\nСВЕЖИЙ ОПЫТ:\n{evol_txt}"},
            ],
            model=aux_model,
            temperature=0.3,
            reasoning_effort="none",
            max_tokens=800,
            session_key="card_evolution_auditor",
            timeout=30.0,
        )
        obj = _parse_json_object(res.get("content") or "") or {}
    except Exception as exc:
        log.debug("Card evolution auditor skipped: %s", type(exc).__name__)
        return {"ok": False, "added": 0, "error": type(exc).__name__}

    added = 0
    now_t = time.time()
    for p in (obj.get("proposals") or [])[:2]:
        if not isinstance(p, dict):
            continue
        raw_slug = re.sub(r"[^a-z0-9_]+", "_", str(p.get("slug") or "").strip().lower()).strip("_")
        if not raw_slug:
            continue
        slug = raw_slug if raw_slug.startswith("self_") else f"self_{raw_slug}"
        slug = slug[:48]
        title = re.sub(r"\s+", " ", str(p.get("title") or "")).strip()[:64]
        aliases = re.sub(r"\s+", " ", str(p.get("aliases") or "")).strip()[:160]
        content = re.sub(r"\s+", " ", str(p.get("content") or "")).strip()[:480]
        reason = re.sub(r"\s+", " ", str(p.get("reason") or "")).strip()[:200]
        if not title or len(content) < 16:
            continue
        if slug in existing_pending_slugs or title.lower() in existing_pending_titles:
            continue
        existing.append({
            "id": uuid.uuid4().hex[:8],
            "status": "pending",
            "slug": slug,
            "title": title,
            "aliases": aliases,
            "content": content,
            "reason": reason,
            "created_at": now_t,
            "decided_at": 0.0,
        })
        existing_pending_slugs.add(slug)
        existing_pending_titles.add(title.lower())
        added += 1

    if added:
        await _save_evolution_proposals(db, existing)
    return {"ok": True, "added": added, "pending_total": sum(1 for i in existing if i.get("status") == "pending")}


async def resolve_evolution_proposal(db: Any, proposal_id: str, *, approve: bool) -> dict[str, Any]:
    """Approve (writes to `lore` with `scope='self'`) or reject a pending evolution proposal."""
    pid = str(proposal_id or "").strip()
    items = await list_evolution_proposals(db)
    target = next((i for i in items if str(i.get("id") or "") == pid), None)
    if not target:
        return {"ok": False, "error": "not_found"}
    if target.get("status") != "pending":
        return {"ok": False, "error": f"already_{target.get('status')}"}
    target["status"] = "approved" if approve else "rejected"
    target["decided_at"] = time.time()
    if approve:
        await db.upsert_lore(
            str(target["slug"]),
            str(target["title"]),
            str(target.get("aliases") or ""),
            str(target["content"]),
            "",
            "self",
        )
    await _save_evolution_proposals(db, items)
    return {"ok": True, "proposal": target}
