"""Slavik sees his own picture before the chat does.

The visual self-check only reports what it noticed. Sending the picture, redrawing it (once) or owning up in the caption
is Slavik's call: until 11.12 the code redrew every third art by itself (73 of 235 in a week, 45 of them still with the
same defect) and signed the caption «Самопроверка: не всё вышло» for him.
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any, Optional

log = logging.getLogger("slavik.art")

_TAG_RE = re.compile(r"\[(?:react|sticker|gif|quote|silent)\b[^\]]*\]", re.I)


@dataclass(frozen=True)
class ArtCall:
    """What Slavik decided about a picture the self-check has remarks on."""

    redo: bool = False
    original: bool = False
    fix: str = ""   # what to change when redrawing
    say: str = ""   # his caption, may be empty


def clean_caption(text: Any, limit: int = 280) -> str:
    """His words as a plain caption: no inline tags, no bubble separators, cut at a sentence or a word."""
    out = _TAG_RE.sub("", str(text or "")).replace("||", "\n")
    out = re.sub(r"[ \t]+", " ", out)
    out = re.sub(r"\s*\n\s*", "\n", out).strip().strip("`").strip()
    if len(out) > limit:
        out = out[:limit].rsplit(" ", 1)[0].rstrip(",;:—-") + "…"
    return out


async def _chat_tail(db: Any, chat_id: int, thread_id: int) -> str:
    try:
        rows = await db.get_recent_messages(int(chat_id), limit=8, thread_id=(int(thread_id) or None))
    except Exception:
        return ""
    lines = []
    for r in rows:
        body = re.sub(r"\s+", " ", str(r.get("text") or "")).strip()[:160]
        if not body and r.get("media_type"):
            body = f"[{r.get('media_type')}]"
        if body:
            lines.append(f"{'Славик' if r.get('is_bot') else (r.get('sender_name') or 'Участник')}: {body}")
    return "\n".join(lines)


async def ask_slavik_about_art(
    *,
    db: Any,
    llm: Any,
    settings: Any,
    chat: dict[str, Any],
    author: str,
    order: str,
    remark: str,
    image_part: Optional[dict[str, Any]],
    can_redo: bool,
    original_part: Optional[dict[str, Any]] = None,
    can_say: bool = True,
    redone: bool = False,
    thread_id: int = 0,
    timeout: float = 45.0,
) -> ArtCall:
    """Show Slavik the picture with the self-check remark and take his decision. Any failure means "send as is"."""
    from .art_pipeline import _extract_json_obj
    from .persona import DEFAULT_PERSONAS

    try:
        persona = await db.get_persona(chat.get("persona_id") or "slavik") or DEFAULT_PERSONAS[0]
        model = chat.get("model_override") or await db.get_setting("chat_model", settings.default_chat_model)
        chat_id = int(chat.get("chat_id") or 0)
        tail = await _chat_tail(db, chat_id, thread_id)
        prob, _, fix_hint = (p.strip() for p in str(remark or "").partition("|| FIX:"))
        lines = [
            "[СЛУЖЕБНОЕ: этого сообщения в чате нет]",
            f"Твоя картинка готова (она ниже), в чат ещё не ушла. Заказ от {author}: «{order[:700]}»",
            f"Проверка сравнила картинку с заказом и нашла (бывает неправа): «{prob[:700]}»",
        ]
        if redone:
            lines.append("Один раз ты её уже переделывал.")
        if tail:
            lines.append("Последнее в чате:\n" + tail)
        lines.append(
            "Посмотри сам и реши.\n"
            + (
                "• send: отправить. В say можно дать подпись своими словами: честно признать промах, если он бросается в глаза, "
                "или пошутить. Пустое say: картинка уйдёт без слов."
                if can_say else "• send: отправить стикер как есть."
            )
            + (
                "\n• redo: перерисовать, если промах портит картинку (около минуты, только один раз). В fix напиши, что исправить."
                if can_redo else ""
            )
        )
        lines.append(
            'Ответь одной строкой JSON: ' + ('{"do":"send","say":""}' if can_say else '{"do":"send"}') + (' или {"do":"redo","fix":"…"}' if can_redo else "")
        )
        content: list[dict[str, Any]] = [{"type": "text", "text": "\n\n".join(lines)}]
        if original_part:
            content.extend([{"type":"text","text":"Первый вариант до правки"},original_part,
                            {"type":"text","text":"Далее переделанный. Сравни с заказом. Если первый точнее, добавь в JSON original=true. Подпись к выбранному."}])
        if image_part:
            content.append(image_part)
        res = await asyncio.wait_for(
            llm.chat_complete(
                [{"role": "system", "content": str(persona.get("system_prompt") or "")}, {"role": "user", "content": content}],
                model=model, temperature=float(persona.get("temperature") or 0.85), reasoning_effort="low",
                max_tokens=700, session_key=f"art_call_{chat_id}",
            ),
            timeout=timeout,
        )
        data = _extract_json_obj(str(res.get("content") or ""))
        if not isinstance(data, dict):
            return ArtCall()
        if can_redo and str(data.get("do") or "").strip().lower() == "redo":
            return ArtCall(redo=True, fix=re.sub(r"\s+", " ", str(data.get("fix") or "")).strip()[:600] or fix_hint or prob)
        return ArtCall(original=bool(original_part and data.get("original") is True),say=clean_caption(data.get("say")) if can_say else "")
    except Exception as e:
        log.warning("Slavik's word on an art was not received: %s", e)
        return ArtCall()
