from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone, timedelta
from typing import Any

from .db import Database
from .llm import LLMClient

log = logging.getLogger("slavik.memory")
TZ_LOCAL = timezone(timedelta(hours=5))


def format_history_lines(messages: list[dict[str, Any]], char_budget: int = 28000) -> list[str]:
    """Render recent messages into compact readable chat log within char_budget."""
    lines: list[str] = []
    total = 0
    for m in reversed(messages):
        dt = datetime.fromtimestamp(m["ts"], TZ_LOCAL).strftime("%H:%M")
        who = "Славик (ты)" if m["is_bot"] else (
            f"{m['sender_name']}" + (f" (@{m['sender_username']})" if m.get("sender_username") else "")
        )
        re_part = f" [ответ на #{m['reply_to_msg_id']}]" if m.get("reply_to_msg_id") else ""
        media_part = ""
        if m.get("media_desc"):
            media_part = f" [{m.get('media_type') or 'медиа'}: {m['media_desc']}]"
        elif m.get("media_type"):
            media_part = f" [{m['media_type']}]"
        txt = (m.get("text") or "").replace("\n", " ").strip()
        line = f"[#{m['msg_id']} {dt}] {who}{re_part}:{media_part} {txt}".strip()
        if total + len(line) + 1 > char_budget and lines:
            break
        lines.append(line)
        total += len(line) + 1
    lines.reverse()
    return lines


class MemoryManager:
    def __init__(self, db: Database, llm: LLMClient):
        self.db = db
        self.llm = llm

    async def get_aux_model(self) -> str:
        return await self.db.get_setting("aux_model", "opencode-go/deepseek-v4.1-flash")

    async def maybe_compress_history(self, chat_id: int) -> bool:
        summary = await self.db.get_summary(chat_id)
        since_id = int(summary["last_summarized_msg_id"] or 0)
        pending = await self.db.get_messages_since(chat_id, since_id, limit=250)
        # Keep the last 35 messages raw in live context; summarize older chunks once >= 55 pending
        if len(pending) < 55:
            return False
        to_fold = pending[:-35]
        if not to_fold:
            return False
        chunk_text = "\n".join(format_history_lines(to_fold, char_budget=16000))
        prev = summary.get("rolling_summary") or ""
        prompt = (
            "Сожми историю Telegram-чата в компактную фактическую выжимку на русском (до 1200 символов).\n"
            "Сохрани: главные темы, локальные шутки/мемы, кто с кем спорил или что делал, важные события. "
            "Не выдумывай фактов и не добавляй воды.\n\n"
            f"ПРЕДЫДУЩАЯ ВЫЖИМКА:\n{prev or '(пусто)'}\n\n"
            f"НОВЫЕ СООБЩЕНИЯ:\n{chunk_text}"
        )
        try:
            mdl = await self.get_aux_model()
            res = await self.llm.chat_complete(
                [{"role": "user", "content": prompt}],
                model=mdl,
                temperature=0.2,
                reasoning_effort="none",
                max_tokens=500,
            )
            new_sum = (res.get("content") or "").strip()
            if new_sum:
                last_id = int(to_fold[-1]["msg_id"])
                await self.db.save_summary(chat_id, rolling_summary=new_sum[:2500], last_summarized_msg_id=last_id)
                await self.db.log_audit(
                    "compress_summary", chat_id=chat_id, model=mdl,
                    prompt_tokens=res["prompt_tokens"], completion_tokens=res["completion_tokens"],
                    latency_ms=res["latency_ms"], summary=f"Folded {len(to_fold)} msgs up to #{last_id}",
                )
                return True
        except Exception as e:
            log.warning("compress_history chat=%s failed: %s", chat_id, e)
        return False

    async def build_daily_pulse(self, chat_id: int) -> str:
        now = datetime.now(TZ_LOCAL)
        start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        day_s = now.strftime("%Y-%m-%d")
        msgs = await self.db.get_messages_today(chat_id, start_of_day, limit=500)
        if not msgs:
            return "За сегодня в этом чате сообщений пока нет."
        chunk_text = "\n".join(format_history_lines(msgs, char_budget=22000))
        prompt = (
            f"Сделай «пульс дня» за {day_s} по последним {len(msgs)} сообщениям этого Telegram-чата.\n"
            "Формат: 5–8 коротких буллетов на русском — чем жил чат сегодня, главные события, мемы, споры и действующие лица. "
            "Только реальные факты из лога, без выдумок."
        )
        mdl = await self.get_aux_model()
        res = await self.llm.chat_complete(
            [{"role": "user", "content": f"{prompt}\n\nЛОГ ЧАТА:\n{chunk_text}"}],
            model=mdl,
            temperature=0.2,
            reasoning_effort="none",
            max_tokens=600,
        )
        pulse = (res.get("content") or "").strip()
        if pulse:
            await self.db.save_summary(chat_id, daily_pulse=pulse[:2500], pulse_date=day_s)
            await self.db.log_audit(
                "daily_pulse", chat_id=chat_id, model=mdl,
                prompt_tokens=res["prompt_tokens"], completion_tokens=res["completion_tokens"],
                latency_ms=res["latency_ms"], summary=f"Pulse from {len(msgs)} msgs",
            )
        return pulse

    async def maybe_update_user_dossier(
        self, chat_id: int, user_id: int, display_name: str, username: str, force: bool = False
    ) -> bool:
        d = await self.db.get_dossier(user_id)
        if not force and d and int(d.get("msg_count_since_update") or 0) < 14:
            return False
        user_msgs = await self.db.get_user_recent_messages(chat_id, user_id, limit=35)
        if len(user_msgs) < 4 and not force:
            return False
        existing = (d.get("facts") if d else []) or []
        samples = "\n".join(
            f"- {(m.get('text') or '').replace(chr(10), ' ')[:220]}"
            for m in user_msgs if (m.get("text") or "").strip()
        )
        if not samples.strip():
            return False
        prompt = (
            "Обнови короткое фактическое досье участника чата. Верни СТРОГО JSON-массив строк (до 10 коротких фактов).\n"
            "ПРАВИЛА:\n"
            "- Сохраняй ТОЛЬКО проверяемые нейтральные факты (интересы, игры, любимые модели ИИ, локальные мемы, хобби, стиль).\n"
            "- НЕ сохраняй оценки, ярлыки, диагнозы, сплетни, интимные/чувствительные темы или выдумки.\n"
            "- Если новых устойчивых фактов нет — верни существующий список без изменений.\n\n"
            f"Участник: {display_name} (@{username or 'нет'})\n"
            f"Текущие факты: {json.dumps(existing, ensure_ascii=False)}\n"
            f"Последние реплики участника:\n{samples}"
        )
        try:
            mdl = await self.get_aux_model()
            res = await self.llm.chat_complete(
                [{"role": "user", "content": prompt}],
                model=mdl,
                temperature=0.1,
                reasoning_effort="none",
                max_tokens=450,
            )
            raw = (res.get("content") or "").strip()
            m = re.search(r"\[.*\]", raw, flags=re.S)
            if not m:
                return False
            facts = json.loads(m.group(0))
            if isinstance(facts, list):
                await self.db.save_dossier_facts(user_id, [str(x) for x in facts], display_name, username)
                await self.db.log_audit(
                    "update_dossier", chat_id=chat_id, user_id=user_id, model=mdl,
                    prompt_tokens=res["prompt_tokens"], completion_tokens=res["completion_tokens"],
                    latency_ms=res["latency_ms"], summary=f"Updated {display_name} ({len(facts)} facts)",
                )
                return True
        except Exception as e:
            log.warning("update_dossier user=%s failed: %s", user_id, e)
        return False
