"""Self-Diagnostics, Turn Tracing, Owner DM Health Alerts (Our #10 + Claude #10)
AND Natural Russian Date/Time & Recurring Reminder Parser in UTC+5 (Our #8).
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from .db import Database

log = logging.getLogger("slavik.diag")
TZ_LOCAL = timezone(timedelta(hours=5))

_WEEKDAY_MAP = {
    "понедельник": 0, "пн": 0,
    "вторник": 1, "вт": 1,
    "среда": 2, "среду": 2, "ср": 2,
    "четверг": 3, "чт": 3,
    "пятница": 4, "пятницу": 4, "пт": 4,
    "суббота": 5, "субботу": 5, "сб": 5,
    "воскресенье": 6, "вс": 6,
}


def parse_natural_when(when: str, now_loc: Optional[datetime] = None) -> tuple[float, str, str]:
    """Parse Russian/ISO natural schedule expressions in UTC+5 -> (ping_ts, recurrence, human_label).
    Examples:
      - 'через 45 минут', 'через 2 часа', 'через 3 дня'
      - 'сегодня в 21:30', 'завтра в 10:00', 'послезавтра 14:15'
      - 'в пятницу в 19:00', 'каждый день в 09:00', 'каждый понедельник в 10:00', 'по будням в 09:30'
      - '2026-12-01 18:00', '01.12.2026 18:00'
    """
    raw = (when or "").strip()
    low = raw.lower()
    now = now_loc or datetime.now(TZ_LOCAL)

    # Detect recurrence
    recurrence = ""
    if any(k in low for k in ("каждый день", "ежедневно", "daily")):
        recurrence = "daily"
    elif any(k in low for k in ("по будням", "будни", "weekdays")):
        recurrence = "weekdays"
    elif any(k in low for k in ("каждую неделю", "еженедельно", "каждый ", "каждую ", "weekly")):
        if any(wd in low for wd in _WEEKDAY_MAP) or "недел" in low or "weekly" in low:
            recurrence = "weekly"

    # Extract explicit HH:MM if present (strictly validate BEFORE assigning!)
    hh, mm = 10, 0
    has_time = False
    m_hm = re.search(r"\b(\d{1,2}):(\d{2})\b", low)
    if m_hm:
        cand_h, cand_m = int(m_hm.group(1)), int(m_hm.group(2))
        if not (0 <= cand_h <= 23 and 0 <= cand_m <= 59):
            raise ValueError(f"Некорректное время '{m_hm.group(0)}' (часы 0..23, минуты 0..59).")
        hh, mm, has_time = cand_h, cand_m, True
    else:
        m_h_only = re.search(r"(?:в|на)\s+(\d{1,2})(?:\s*(?:час\w*|ч\b|утр\w*|дн\w*|вечер\w*|ноч\w*)|$)", low)
        if m_h_only:
            cand_h = int(m_h_only.group(1))
            if not (0 <= cand_h <= 23):
                raise ValueError(f"Некорректный час '{cand_h}' (0..23).")
            if re.search(r"вечер\w*", low) and 1 <= cand_h <= 11:
                cand_h += 12
            elif re.search(r"дн\w*", low) and 1 <= cand_h <= 6:
                cand_h += 12
            elif re.search(r"ноч\w*", low) and cand_h == 12:
                cand_h = 0
            hh, mm, has_time = cand_h, 0, True

    # 1. Relative: "через N минут/часов/дней"
    m_rel = re.search(r"через\s+(\d{1,4})\s*(мин|час|ч\b|дн|ден|сут|недел)", low)
    if m_rel:
        val = int(m_rel.group(1))
        unit = m_rel.group(2)
        if unit.startswith("мин"):
            dt = now + timedelta(minutes=max(1, min(43200, val)))
        elif unit.startswith(("час", "ч")):
            dt = now + timedelta(hours=max(1, min(720, val)))
        elif unit.startswith("недел"):
            dt = now + timedelta(days=max(1, min(12, val)) * 7)
        else:
            dt = now + timedelta(days=max(1, min(90, val)))
        return dt.timestamp(), recurrence, dt.strftime("%Y-%m-%d %H:%M")

    # 2. Explicit ISO or DD.MM.YYYY date (reject past dates explicitly!)
    for pat, fmt in (
        (r"(\d{4}-\d{2}-\d{2})", "%Y-%m-%d"),
        (r"(\d{2}\.\d{2}\.\d{4})", "%d.%m.%Y"),
    ):
        md = re.search(pat, low)
        if md:
            d0 = datetime.strptime(md.group(1), fmt).replace(tzinfo=TZ_LOCAL)
            dt = d0.replace(hour=hh, minute=mm, second=0, microsecond=0)
            if dt <= now:
                raise ValueError(f"Дата/время '{dt.strftime('%Y-%m-%d %H:%M')} UTC+5' уже в прошлом.")
            return dt.timestamp(), recurrence, dt.strftime("%Y-%m-%d %H:%M")

    # 3. Today / Tomorrow / Day after tomorrow (word-boundary safe)
    if re.search(r"(?<![а-яё])послезавтра(?![а-яё])", low):
        dt = (now + timedelta(days=2)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        return dt.timestamp(), recurrence, dt.strftime("%Y-%m-%d %H:%M")
    if re.search(r"(?<![а-яё])завтра(?![а-яё])", low):
        dt = (now + timedelta(days=1)).replace(hour=hh, minute=mm, second=0, microsecond=0)
        return dt.timestamp(), recurrence, dt.strftime("%Y-%m-%d %H:%M")
    if re.search(r"(?<![а-яё])сегодня(?![а-яё])", low) and has_time:
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return dt.timestamp(), recurrence, dt.strftime("%Y-%m-%d %H:%M")

    # 4. Weekday name ("в пятницу в 19:00", "каждый понедельник в 10:00")
    for wname, widx in _WEEKDAY_MAP.items():
        if re.search(rf"(?:^|\s){re.escape(wname)}(?:\s|$|[,.])", low):
            days_ahead = (widx - now.weekday()) % 7
            dt = (now + timedelta(days=days_ahead)).replace(hour=hh, minute=mm, second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=7)
            return dt.timestamp(), recurrence, dt.strftime("%Y-%m-%d %H:%M")

    # 5. Daily / weekdays / bare HH:MM
    if recurrence == "weekdays":
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        while dt.weekday() >= 5:
            dt += timedelta(days=1)
        return dt.timestamp(), recurrence, dt.strftime("%Y-%m-%d %H:%M")

    if has_time:
        dt = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return dt.timestamp(), recurrence, dt.strftime("%Y-%m-%d %H:%M")

    raise ValueError(
        f"Не понял дату/время '{raw}'. Примеры: 'через 30 минут', 'завтра в 10:00', 'в пятницу в 19:00', 'каждый день в 09:00', '2026-12-01 18:00'."
    )


def compute_next_recurrence(current_ping_ts: float, recurrence: str) -> Optional[float]:
    rec = (recurrence or "").strip().lower()
    if not rec:
        return None
    dt = datetime.fromtimestamp(float(current_ping_ts), TZ_LOCAL)
    now = datetime.now(TZ_LOCAL)
    if rec == "daily":
        nxt = dt + timedelta(days=1)
        while nxt <= now:
            nxt += timedelta(days=1)
        return nxt.timestamp()
    if rec == "weekly":
        nxt = dt + timedelta(days=7)
        while nxt <= now:
            nxt += timedelta(days=7)
        return nxt.timestamp()
    if rec == "weekdays":
        nxt = dt + timedelta(days=1)
        while nxt <= now or nxt.weekday() >= 5:
            nxt += timedelta(days=1)
        return nxt.timestamp()
    return None


class DiagnosticsMonitor:
    """Tracks runtime health, records step-by-step turn_traces, and sends throttled DM alerts to owner."""

    def __init__(self, db: Database, owner_id: int):
        self.db = db
        self.owner_id = int(owner_id)
        self._llm_errors_ts: deque[float] = deque(maxlen=500)
        self._sandbox_errors_ts: deque[float] = deque(maxlen=500)
        self._safety_blocks_ts: deque[float] = deque(maxlen=500)
        self._last_alert_ts: dict[str, float] = {}
        self._alert_locks: dict[str, asyncio.Lock] = {}
        self._consecutive_llm_errs = 0
        self._last_ok_ts = time.time()

    def record_ok(self) -> None:
        self._consecutive_llm_errs = 0
        self._last_ok_ts = time.time()

    async def record_llm_error(self, detail: str, alert_fn=None) -> None:
        now = time.time()
        self._llm_errors_ts.append(now)
        self._consecutive_llm_errs += 1
        if self._consecutive_llm_errs >= 3 and callable(alert_fn):
            await self._maybe_alert("llm_down", f"Провайдер LLM упал {self._consecutive_llm_errs} раза подряд: {detail[:180]}", alert_fn)

    async def record_sandbox_error(self, detail: str, alert_fn=None) -> None:
        now = time.time()
        self._sandbox_errors_ts.append(now)
        recent = sum(1 for t in self._sandbox_errors_ts if now - t < 900)
        if recent >= 3 and callable(alert_fn):
            await self._maybe_alert("sandbox_err", f"Docker-песочница дала {recent} ошибок за 15 мин: {detail[:180]}", alert_fn)

    def record_safety_block(self) -> None:
        self._safety_blocks_ts.append(time.time())

    async def _maybe_alert(self, key: str, msg: str, alert_fn) -> None:
        lock = self._alert_locks.setdefault(key, asyncio.Lock())
        async with lock:
            now = time.time()
            if now - self._last_alert_ts.get(key, 0.0) < 1800.0:
                return
            try:
                await alert_fn(f"⚠️ Самодиагностика Славика:\n{msg}")
                self._last_alert_ts[key] = time.time()
            except Exception as e:
                log.debug("Owner DM health alert failed: %s", e)

    async def record_turn_trace(
        self,
        *,
        chat_id: int,
        user_id: int,
        trigger_msg_id: int,
        model: str,
        steps: list[dict[str, Any]],
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        total_ms: int,
        error: str = "",
        turn_id: str = "",
        trigger_kind: str = "direct",
        trigger_text: str = "",
        final_text: str = "",
        sent_msg_ids: Optional[list[int]] = None,
        recall_summary: Optional[dict[str, Any]] = None,
        decision_score: Optional[float] = None,
        reasoning_preview: str = "",
        suppressed_reason: str = "",
        llm_rounds: int = 0,
        tool_calls_count: int = 0,
        tool_errors_count: int = 0,
        duplicate_tool_calls: int = 0,
        reasoning_tokens: int = 0,
        recall_ms: int = 0,
        llm_ms: int = 0,
        tools_ms: int = 0,
        cost_usd: float = 0.0,
        cost_rub: float = 0.0,
        bot_version: str = "",
        flags: Optional[list[str]] = None,
        anomaly_score: int = 0,
        efficiency: Optional[dict[str, Any]] = None,
    ) -> int:
        return await self.db.save_turn_trace(
            chat_id=chat_id,
            user_id=user_id,
            trigger_msg_id=trigger_msg_id,
            model=model,
            steps=steps,
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=completion_tokens,
            total_ms=total_ms,
            error=error,
            turn_id=turn_id,
            trigger_kind=trigger_kind,
            trigger_text=trigger_text,
            final_text=final_text,
            sent_msg_ids=sent_msg_ids,
            recall_summary=recall_summary,
            decision_score=decision_score,
            reasoning_preview=reasoning_preview,
            suppressed_reason=suppressed_reason,
            llm_rounds=llm_rounds,
            tool_calls_count=tool_calls_count,
            tool_errors_count=tool_errors_count,
            duplicate_tool_calls=duplicate_tool_calls,
            reasoning_tokens=reasoning_tokens,
            recall_ms=recall_ms,
            llm_ms=llm_ms,
            tools_ms=tools_ms,
            cost_usd=cost_usd,
            cost_rub=cost_rub,
            bot_version=bot_version,
            flags=flags,
            anomaly_score=anomaly_score,
            efficiency=efficiency,
        )

    def get_health_snapshot(self) -> dict[str, Any]:
        now = time.time()
        return {
            "status": "degraded" if self._consecutive_llm_errs >= 3 else "ok",
            "consecutive_llm_errors": self._consecutive_llm_errs,
            "llm_errors_1h": sum(1 for t in self._llm_errors_ts if now - t < 3600),
            "sandbox_errors_1h": sum(1 for t in self._sandbox_errors_ts if now - t < 3600),
            "safety_blocks_1h": sum(1 for t in self._safety_blocks_ts if now - t < 3600),
            "last_ok_ago_sec": int(now - self._last_ok_ts),
        }
