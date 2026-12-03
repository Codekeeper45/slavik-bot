"""Natural Russian/ISO Date, Time & Recurring Reminder Parser (UTC+5).

Extracted from `slavik_bot.diagnostics` so schedule parsing stays decoupled from
runtime health monitoring and turn tracing.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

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
