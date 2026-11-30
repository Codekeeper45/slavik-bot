"""
Living Agent Engine inspired by AnnenkovLabs/girl-agent, adapted 100% cleanly for Slavik:
1. Daily Life Simulation (grounded daily schedule + 5-day anti-repetition mini-events)
2. Memory Palace Halls (facts, events, preferences, promises, open_loops, memes) with salience & keyword recall
3. Per-user attitude tracking (rapport / banter / annoyance) + incoming emoji reaction awareness
4. Deleted-message awareness ("поздно, я уже видел ахаха")
5. Proactive Agenda follow-up scheduler (respecting quiet hours & per-chat allow_proactive)
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from .db import Database
from .llm import LLMClient

log = logging.getLogger("slavik.living")
TZ_LOCAL = timezone(timedelta(hours=5))

PALACE_HALLS = ("facts", "events", "preferences", "promises", "open_loops", "memes")

TOXIC_EMOJIS = {"👎", "🤡", "💩", "🤮", "🖕", "💀"}
POSITIVE_EMOJIS = {"❤", "❤️", "🔥", "👏", "🤝", "⚡", "🤩", "💯"}
FUNNY_EMOJIS = {"😂", "🤣", "😆", "😁"}

STOP_WORDS = {
    "это", "как", "что", "или", "если", "она", "они", "его", "ему", "тебя", "тебе", "меня", "мне",
    "для", "про", "над", "под", "при", "без", "еще", "ещё", "уже", "там", "тут", "тоже", "после",
    "сейчас", "щас", "когда", "почему", "потому", "очень", "просто", "вообще", "короче", "типа", "славик",
}


_PALACE_RU_SUFS = (
    "ами", "ями", "ого", "его", "ому", "ему", "ыми", "ими",
    "ов", "ев", "ей", "ом", "ем", "ой", "ым", "им", "ам", "ям", "ах", "ях",
    "ую", "юю", "а", "я", "у", "ю", "е", "и", "ы",
)


def _kw_stem(word: str) -> str:
    w = (word or "").lower().replace("ё", "е")
    if len(w) >= 5:
        for suf in _PALACE_RU_SUFS:
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                return w[: -len(suf)]
    return w


def extract_keywords(text: str, limit: int = 12) -> list[str]:
    words = re.findall(r"[a-zа-яё0-9]{3,}", (text or "").lower().replace("ё", "е"))
    out: list[str] = []
    for w in words:
        if w not in STOP_WORDS and w not in out:
            out.append(w)
            if len(out) >= limit:
                break
    return out


class LivingEngine:
    def __init__(self, db: Database, llm: LLMClient, data_dir: Path, aux_model_default: str):
        self.db = db
        self.llm = llm
        self.aux_model_default = aux_model_default
        self.daily_dir = Path(data_dir) / "daily_life"
        self.daily_dir.mkdir(parents=True, exist_ok=True)
        self._cached_day: str = ""
        self._cached_daily: Optional[dict[str, Any]] = None
        self._fallback_daily: Optional[dict[str, Any]] = None
        self._fallback_until: float = 0.0
        self._last_delete_react: dict[int, float] = {}
        self._daily_lock = asyncio.Lock()

    def get_cached_daily_life(self) -> dict[str, Any]:
        """Non-blocking snapshot of today's daily life (never calls LLM; safe for /api/status)."""
        day_str, _, weekday = self._today_local()
        if self._cached_day == day_str and self._cached_daily:
            return self._cached_daily
        fp = self.daily_dir / f"{day_str}.json"
        if fp.is_file():
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                self._cached_day = day_str
                self._cached_daily = data
                return data
            except Exception:
                pass
        return {
            "date": day_str,
            "weekday": weekday,
            "vibe": "ещё не сгенерирован (сгенерируется при первом сообщении)",
            "blocks": [],
            "events": [],
            "wants": [],
        }

    def _today_local(self) -> tuple[str, int, str]:
        now = datetime.now(TZ_LOCAL)
        weekdays = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
        return now.strftime("%Y-%m-%d"), now.hour, weekdays[now.weekday()]

    def _load_recent_events(self, today_str: str, days: int = 5) -> list[str]:
        files = sorted(self.daily_dir.glob("*.json"))
        prev = [f for f in files if f.stem < today_str][-days:]
        events: list[str] = []
        for fp in prev:
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                for ev in data.get("events") or []:
                    if isinstance(ev, str) and ev.strip():
                        events.append(ev.strip())
            except Exception:
                continue
        return events[-16:]

    async def get_or_generate_daily_life(self) -> dict[str, Any]:
        day_str, _, weekday = self._today_local()
        if self._cached_day == day_str and self._cached_daily:
            return self._cached_daily
        if self._fallback_daily and self._fallback_daily.get("date") == day_str and time.time() < self._fallback_until:
            return self._fallback_daily

        async with self._daily_lock:
            day_str, _, weekday = self._today_local()
            if self._cached_day == day_str and self._cached_daily:
                return self._cached_daily
            if self._fallback_daily and self._fallback_daily.get("date") == day_str and time.time() < self._fallback_until:
                return self._fallback_daily

            fp = self.daily_dir / f"{day_str}.json"
            if fp.is_file():
                try:
                    data = json.loads(fp.read_text(encoding="utf-8"))
                    self._cached_day = day_str
                    self._cached_daily = data
                    return data
                except Exception:
                    pass

            recent_events = self._load_recent_events(day_str, days=5)
            recent_block = (
                "\nНЕ ПОВТОРЯЙ события прошлых дней:\n- " + "\n- ".join(recent_events)
                if recent_events
                else ""
            )
            prompt = (
                f"Сгенерируй ОДИН приземлённый, реалистичный день из жизни Славика (парень ~20 лет, ироничный, любит игры, "
                f"технику, кино/сериалы, мангу, мемы, ковыряется в компе, ценит тишину и честные разговоры). "
                f"Сегодня: {weekday}, {day_str}. Никакого пафоса и НЕ придумывай конкретные реальные города, родственников или адреса.{recent_block}\n\n"
                "Верни СТРОГО JSON:\n"
                "{\n"
                '  "vibe": "1 короткая фраза общего настроя (напр. сонный но бодрый / ленивый чилл / залип в комп)",\n'
                '  "blocks": [\n'
                '    {"from_hour": 9, "to_hour": 12, "activity": "пью кофе, раскачиваюсь, листаю ленту", "mood": "сонный"},\n'
                '    ... (6-7 блоков, покрывая 09..01)\n'
                "  ],\n"
                '  "events": ["2-3 мелких жизненных события дня (сломался наушник / попался годный видос / перегрелся чайник)"],\n'
                '  "wants": ["2 коротких желания на сегодня (выспаться / досмотреть сериал / потестить новую модель)"]\n'
                "}"
            )
            dl: dict[str, Any] = {
                "date": day_str,
                "weekday": weekday,
                "vibe": "спокойный рабочий чилл",
                "blocks": [
                    {"from_hour": 9, "to_hour": 13, "activity": "пью кофе, раскачиваюсь и читаю чаты", "mood": "спокойный"},
                    {"from_hour": 13, "to_hour": 18, "activity": "ковыряюсь за компом, смотрю видосы и разбираю дела", "mood": "бодрый"},
                    {"from_hour": 18, "to_hour": 23, "activity": "вечерний чилл, игры/сериал и общение в телеге", "mood": "расслабленный"},
                    {"from_hour": 23, "to_hour": 24, "activity": "залипаю поздно вечером, скоро спать", "mood": "сонный"},
                ],
                "events": ["выпил лишнюю кружку кофе"],
                "wants": ["нормально выспаться", "посмотреть что-нибудь годное вечером"],
            }
            generated_ok = False
            try:
                aux = await self.db.get_setting("aux_model", self.aux_model_default)
                res = await self.llm.chat_complete(
                    [{"role": "user", "content": prompt}],
                    model=aux,
                    temperature=0.9,
                    reasoning_effort="none",
                    max_tokens=1400,
                    session_key="daily_life_gen",
                )
                m = re.search(r"\{.*\}", res.get("content") or "", flags=re.S)
                if m:
                    parsed = json.loads(m.group(0))
                    blocks = parsed.get("blocks") if isinstance(parsed, dict) else None
                    clean_blocks = []
                    for b in (blocks if isinstance(blocks, list) else [])[:9]:
                        if not isinstance(b, dict):
                            continue
                        try:
                            clean_blocks.append({
                                "from_hour": max(0, min(24, int(b.get("from_hour", 0)))),
                                "to_hour": max(0, min(24, int(b.get("to_hour", 24)))),
                                "activity": str(b.get("activity") or "")[:140],
                                "mood": str(b.get("mood") or "")[:40],
                            })
                        except (TypeError, ValueError):
                            continue
                    if clean_blocks:
                        dl = {
                            "date": day_str,
                            "weekday": weekday,
                            "vibe": str(parsed.get("vibe") or dl["vibe"])[:140],
                            "blocks": clean_blocks,
                            "events": [str(x)[:140] for x in (parsed.get("events") or [])[:3]],
                            "wants": [str(x)[:120] for x in (parsed.get("wants") or [])[:3]],
                        }
                        generated_ok = True
            except Exception as e:
                log.debug("Daily life generation fallback: %s", e)

            if generated_ok:
                try:
                    fp.write_text(json.dumps(dl, ensure_ascii=False, indent=2), encoding="utf-8")
                except Exception:
                    pass
                self._cached_day = day_str
                self._cached_daily = dl
                self._fallback_daily = None
                self._fallback_until = 0.0
            else:
                # Short in-memory backoff so concurrent callers don't hammer a failing LLM back-to-back
                self._fallback_daily = dl
                self._fallback_until = time.time() + 600.0
            return dl

    def format_daily_life_hint(self, dl: dict[str, Any]) -> str:
        _, hour, _ = self._today_local()
        blocks = dl.get("blocks") or []
        cur = None
        for b in blocks:
            try:  # cached day files from older versions may contain "9:00"-style hours
                fh = int(str(b.get("from_hour", 0)).split(":")[0])
                th = int(str(b.get("to_hour", 24)).split(":")[0])
            except (TypeError, ValueError, AttributeError):
                continue
            if fh <= hour < th or (fh > th and (hour >= fh or hour < th)):
                cur = b
                break
        lines = [f"- Настрой дня: {dl.get('vibe', 'ровный')}"]
        if cur:
            lines.append(f"- Чем занят сейчас ({cur.get('from_hour')}:00–{cur.get('to_hour')}:00): {cur.get('activity')} ({cur.get('mood', '')})")
        elif 1 <= hour < 8:
            lines.append("- Поздняя ночь: сонный, отвечаешь короче обычного.")
        if dl.get("events"):
            lines.append("- Мелочи дня (упоминай только если в тему, не вываливай списком): " + "; ".join(dl["events"][:2]))
        return "\n".join(lines)

    OPEN_LOOP_AUTO_TTL_SEC = 72 * 3600  # Only auto-surface open_loops newer than 72h without keyword match

    # ---- Memory Palace Retrieval ----
    async def recall_palace(self, chat_id: int, incoming_text: str, limit: int = 5, thread_id: int = 0) -> list[dict[str, Any]]:
        kws = extract_keywords(incoming_text, limit=10)
        rows = await self.db.list_palace_drawers(chat_id=chat_id, limit=250, thread_id=thread_id)
        if not rows:
            return []
        now_ts = time.time()
        scored: list[tuple[float, dict[str, Any]]] = []
        kw_pairs = [(k, _kw_stem(k)) for k in kws]
        for r in rows:
            hay = f"{r['hall']} {r['room']} {r['quote']} {r['keywords']}".lower().replace("ё", "е")
            overlap = sum(1 for k, st in kw_pairs if (k in hay or (len(st) >= 4 and st in hay)))
            sal = float(r.get("salience") or 5)
            is_open_loop = (r.get("hall") == "open_loops")
            created_at = float(r.get("created_at") or 0.0)
            fresh_loop = is_open_loop and (created_at <= 0.0 or (now_ts - created_at) <= self.OPEN_LOOP_AUTO_TTL_SEC)
            # Only fresh open_loops (<= 72h) get a gentle auto-surface boost; older ones surface only on keyword hit
            loop_bonus = 2.0 if fresh_loop else 0.0
            score = overlap * 3.5 + sal * 0.4 + loop_bonus
            if overlap > 0 or fresh_loop:
                scored.append((score, r))
        scored.sort(key=lambda x: x[0], reverse=True)
        out: list[dict[str, Any]] = []
        seen_quotes: set[str] = set()
        unrelated_loops = 0
        for _, r in scored:
            qkey = re.sub(r"\W+", " ", str(r.get("quote") or "").lower()).strip()
            if qkey in seen_quotes:
                continue  # legacy duplicates in the DB must not eat the context budget
            hay = f"{r['hall']} {r['room']} {r['quote']} {r['keywords']}".lower().replace("ё", "е")
            if not any((k in hay or (len(st) >= 4 and st in hay)) for k, st in kw_pairs):
                # Unrelated open loops are background only: cap them so they don't crowd out real recall
                if unrelated_loops >= 2:
                    continue
                unrelated_loops += 1
            seen_quotes.add(qkey)
            out.append(r)
            if len(out) >= limit:
                break
        return out

    # ---- Reaction Categorization ----
    def classify_reaction(self, emoji: str) -> tuple[str, int, int]:
        """Return (category, rapport_delta, annoyance_delta)."""
        em = (emoji or "").strip()
        if em in TOXIC_EMOJIS:
            return "toxic", -1, 3
        if em in POSITIVE_EMOJIS:
            return "positive", 2, -1
        if em in FUNNY_EMOJIS:
            return "funny", 2, -1
        return "neutral", 0, 0

    def can_react_to_deletion(self, chat_id: int, cooldown_sec: float = 600.0) -> bool:
        now = time.time()
        last = self._last_delete_react.get(chat_id, 0.0)
        if now - last < cooldown_sec:
            return False
        self._last_delete_react[chat_id] = now
        return True
