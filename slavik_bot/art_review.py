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

    available: bool = True
    error: str = ""
    redo: bool = False
    original: bool = False
    repair_mode: str = "in_place"  # "in_place" | "redraw" | "crop"
    crop_box: Optional[tuple[float, float, float, float]] = None  # normalized [x1, y1, x2, y2] in 0..1
    fix: str = ""   # what to change when redrawing
    refs: tuple[int, ...] = ()  # references a local repair needs, by their numbers in the order
    say: str = ""   # his caption, may be empty
    local_composite: bool = False  # explicit model opt-in for feathered pixel preservation outside edit_box/mask
    repose_targets: tuple[str, ...] = ()  # explicit limbs/poses being reposed (replaces regex heuristics)
    preserve_ids: tuple[str, ...] = ()  # explicit invariant targets to preserve


def _ref_numbers(raw: Any) -> tuple[int, ...]:
    """Reference numbers from his JSON: `[2, "#5"]`, `3` or nothing."""
    found = (re.fullmatch(r"\s*#?(\d+)\s*", str(x)) for x in (raw if isinstance(raw, (list, tuple)) else [raw]))
    return tuple(dict.fromkeys(int(m[1]) for m in found if m))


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
    full_order: str = "",
    image_part: Optional[dict[str, Any]],
    can_redo: bool,
    original_part: Optional[dict[str, Any]] = None,
    ref_parts: Optional[list[tuple[str, dict[str, Any]]]] = None,
    can_say: bool = True,
    redone: bool = False,
    edit_mode: bool = False,
    thread_id: int = 0,
    chain_spec: Optional[list[str]] = None,
    repair: Optional[dict[str, Any]] = None,
    no_avatar: Optional[dict[str, str]] = None,
    diff_metrics: Optional[dict[str, Any]] = None,
    variant_comparison: Optional[dict[str, Any]] = None,
    elapsed_sec: Optional[float] = None,
    soft_budget_sec: int = 300,
    timeout: float = 95.0,
) -> ArtCall:
    """Show Slavik the picture (plus ref thumbnails) with the self-check remark and take his decision. Failure is distinct from an explicit send decision."""
    from .art_pipeline import _extract_json_obj
    from .llm import build_vision_fallback_chain, resolve_vision_model
    from .persona import DEFAULT_PERSONAS

    try:
        persona = await db.get_persona(chat.get("persona_id") or "slavik") or DEFAULT_PERSONAS[0]
        # The model that writes his replies decides; the vision helper only steps in when it is cooling down.
        # On 22.12 a helper answered for him and sent a comic with a stray logo and a lost character (turn 6580).
        model = chat.get("model_override") or await db.get_setting("chat_model", settings.default_chat_model)
        review_chain = build_vision_fallback_chain(
            model,
            aux_model=await resolve_vision_model(db, chat, settings),
            allow_nsfw=bool(chat.get("allow_nsfw", 0)),
            settings=settings,
            llm=llm,
        ) or [model]
        chat_id = int(chat.get("chat_id") or 0)
        tail = await _chat_tail(db, chat_id, thread_id)
        prob, _, fix_hint = (p.strip() for p in str(remark or "").partition("|| FIX:"))
        lines = [
            "[СЛУЖЕБНОЕ: этого сообщения в чате нет]",
            f"Твоя картинка готова (она ниже), в чат ещё не ушла. Заказ от {author}: «{order}»",
        ]
        if str(full_order or "").strip() and str(full_order).strip() != str(order).strip():
            lines.append(f"Что ты заказал художнику: «{str(full_order).strip()}»")
        if chain_spec:
            lines.append("Накопленные требования текущей серии правок:\n" + "\n".join(f"- {s}" for s in chain_spec))
        if no_avatar:
            lines.append("Факт среды: эти люди нарисованы без их аватарки: " + ", ".join(f"{who} ({why})" for who, why in no_avatar.items()) + ".")
        from .art_diff import describe_zones
        if isinstance(diff_metrics, dict):
            if zones_said := describe_zones(diff_metrics.get("zones")):
                lines.append(f"Сравнение {'переделки с первым вариантом' if original_part else 'с исходником правки'} (измерение): {zones_said}")
            if diff_metrics.get("mask_rejected_by_provider"):
                lines.append("Маску правки сервис не принял, художник перерисовывал весь кадр.")
        if isinstance(variant_comparison, dict) and variant_comparison:
            vc_bits = []
            for k in ("first_status", "repaired_status", "local_composite_applied"):
                if variant_comparison.get(k) is not None:
                    vc_bits.append(f"{k}={variant_comparison[k]}")
            if vc_bits:
                lines.append("Сравнение вариантов: " + ", ".join(vc_bits) + ".")
        lines.append(
            ("Visual QA о двух вариантах" if original_part else "Visual QA сравнил картинку с заказом и указал, ЧТО и ГДЕ сломано")
            + f" (бывает неправ, проверь глазами): «{prob[:950]}»"
        )
        if fix_hint:
            lines.append(f"Точечная подсказка ремонта от Visual QA: «{fix_hint[:600]}»")
        if redone:
            lines.append("Один раз ты её уже переделывал" + (
                f" (`{repair['mode']}`): «{str(repair.get('fix') or '')[:500]}»." if repair else "."))
        if can_redo and elapsed_sec is not None:
            lines.append(
                f"Факт времени: прошло {int(round(max(0.0, float(elapsed_sec))))} из {int(soft_budget_sec)} с "
                "(ремонт с проверкой обычно занимает 65–150 с; уже готовая картинка никуда не пропадёт)."
            )
        if tail:
            lines.append("Последнее в чате:\n" + tail)
        if can_redo:
            lines.append(
                "Подпись `say` (если выбираешь send) — это публичный текст к картинке для участников чата, НЕ команда художнику. "
                "Если оспариваешь замечание проверки, проверь видимую деталь глазами: намерение из заказа не доказывает, что деталь есть на рисунке. "
                "Если проверка нашла реальный видимый артефакт (лишние/пропавшие пальцы, 3-лапое животное, оторванную/лишнюю конечность, "
                "поплывшее лицо/глаза, битый текст, проходящий сквозь пальцы предмет, карликовый масштаб, неверную сетку доски 8×8) или прямое противоречие с главным требованием из «Что ты заказал художнику» — "
                "НЕ отправляй брак, выбирай redo.\n"
                "Посмотри сам на картинку (и на референсы ниже, если приложены) и реши.\n"
                + (
                    "• send: отправить в чат (если картинка реально чистая или проверка ошиблась). "
                    "В `say` — короткая живая подпись от тебя для чата (или пустое `\"\"`, чтобы отправить без слов; "
                    "НИКОГДА не пиши в `say` инструкции художнику или текст правок)."
                    if can_say else "• send: отправить стикер как есть."
                )
                + (
                    "\n• redo: отремонтировать до отправки (один раз). Выбирай режим по сути задачи:\n"
                    "  — `\"in_place\"`: локальная правка одной кисти/пальцев, лица, текста в облаке или мелкой детали БЕЗ смены кадрирования и геометрии сцены. "
                    "Художник получит готовую картинку и твой `fix`, остальное сохраняет как есть; если для починки нужен оригинал лица или вещи, дай номера референсов в `refs`;\n"
                    "  — `\"redraw\"`: перестроение композиции/сетки/масштаба/хиральности или когда предыдущая правка почти не изменила кадр;\n"
                    "  — `\"crop\"`: чистая геометрическая обрезка лишней полосы/рамки/плашки с краёв без перерисовки содержимого (передай `\"crop_box\": [x1, y1, x2, y2]` в долях кадра `0.0..1.0`, где `[0,0]` — левый верх, `[1,1]` — правый низ).\n"
                    "Для `in_place`/`redraw` в `fix` коротко уточни по-английски позитивным визуальным описанием, как должно выглядеть исправленное место "
                    "(если в 18+ чате правишь комедийный захват/позу — описывай её чистым спортивно-комедийным английским, чтобы фильтр провайдера не отклонил рендер). "
                    "Если для локального `in_place` ремонта в зоне `edit_box`/маски нужно математически сохранить нетронутые пиксели снаружи — добавь `\"local_composite\": true`. "
                    "Если перестраиваешь позу конкретной руки/ноги — перечисли её в `\"repose_targets\": [...]`."
                )
            )
        else:
            lines.append(
                "Попытка переделки уже использована — повторный `redo` недоступен, выбранная картинка сейчас уйдёт прямо в чат.\n"
                + (
                    "Посмотри на оба варианта (до и после правки): починилось ли то, что ты просил, и не пропало ли при этом что-то ещё. Выбери более удачный."
                    if original_part else
                    "Посмотри на итоговую картинку перед отправкой."
                )
                + "\n"
                + (
                    "• send: отправить выбранный вариант в чат. "
                    "Поле `say` пойдёт ПУБЛИЧНОЙ подписью к фото прямо участнику чата — оставь его пустым `\"\"` или напиши короткую живую реплику от себя. "
                    + (
                        "Так как это правка по просьбе пользователя (edit_mode=true): если запрошенная правка всё равно не удалась, честно и коротко по-человечески отметь это в `say` без QA-жаргона. "
                        if edit_mode
                        else "Так как это НОВЫЙ рисунок (зритель не видел первый черновик и не знает про внутреннюю самопроверку): НИКОГДА не выноси в `say` мелкие фоновые замечания QA вроде «рамка/фон всё ещё выглядит как фото» — оставляй `say: \"\"`, упоминай косяк только если сломано само главное требование заказа. "
                    )
                    + "НЕ пиши в `say` команды художнику или технические замечания QA."
                    if can_say else "• send: отправить стикер в чат."
                )
            )
        lines.append(
            'Ответь одной строкой JSON: '
            + ('{"do":"send","say":""}' if can_say else '{"do":"send"}')
            + (' или {"do":"redo","mode":"in_place|redraw|crop","fix":"…","refs":[],"crop_box":[0,0,1,0.94]}' if can_redo else "")
            + (' или с первым вариантом: {"do":"send","original":true' + (',"say":""}' if can_say else "}") if original_part else "")
        )
        content: list[dict[str, Any]] = [{"type": "text", "text": "\n\n".join(lines)}]
        if ref_parts:
            content.append({"type": "text", "text": "Исходные референсы заказа (для сравнения сходства):"})
            for r_lbl, r_part in ref_parts:
                if r_lbl:
                    content.append({"type": "text", "text": str(r_lbl)})
                if r_part:
                    content.append(r_part)
        if original_part:
            content.extend([{"type": "text", "text": "Первый вариант до правки"}, original_part,
                            {"type": "text", "text": 'Далее переделанный. Сравни с заказом. Если первый точнее, добавь в JSON "original":true. Поле "say" — только публичная подпись в чат (или "").'}])
        if image_part:
            content.append({"type": "text", "text": "Текущий результат:"})
            content.append(image_part)
        res: Any = None
        got_response = False
        last_exc: Optional[Exception] = None
        from .persona import compose_persona_core
        _art_sys = compose_persona_core(persona, allow_nsfw=bool(chat.get("allow_nsfw", 0)), worker_mode=True)
        for idx, cand_model in enumerate(review_chain):
            try:
                res = await asyncio.wait_for(
                    llm.chat_complete(
                        [{"role": "system", "content": _art_sys}, {"role": "user", "content": content}],
                        model=cand_model, temperature=0.35, reasoning_effort="low",
                        max_tokens=1100, session_key=f"art_call_{chat_id}",
                        allow_fallback=(idx == len(review_chain) - 1),
                    ),
                    timeout=timeout,
                )
                got_response = True
                break
            except Exception as exc:
                last_exc = exc
                if idx < len(review_chain) - 1:
                    log.warning("Art review model %s failed (%s), trying next fallback", cand_model, exc)
        if not got_response:
            assert last_exc is not None
            raise last_exc
        data = _extract_json_obj(str(res.get("content") or ""))
        action = str(data.get("do") or "").strip().lower() if isinstance(data, dict) else ""
        if action not in ("send", "redo"):
            return ArtCall(available=False, error="invalid_decision")
        if can_redo and action == "redo":
            raw_mode = str(data.get("mode") or "").strip().lower()
            raw_crop = data.get("crop_box")
            parsed_crop: Optional[tuple[float, float, float, float]] = None
            if isinstance(raw_crop, (list, tuple)) and len(raw_crop) == 4:
                try:
                    cvals = [float(v) for v in raw_crop]
                    if max(cvals) > 1.0 and max(cvals) <= 1000.0:
                        cvals = [v / 1000.0 for v in cvals]
                    x1, y1, x2, y2 = cvals
                    if 0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0 and (x2 - x1) * (y2 - y1) >= 0.25:
                        parsed_crop = (x1, y1, x2, y2)
                except (TypeError, ValueError):
                    parsed_crop = None
            if raw_mode == "crop" and parsed_crop is not None:
                return ArtCall(redo=True, repair_mode="crop", crop_box=parsed_crop, fix=str(data.get("fix") or "")[:300])
            rmode = "in_place" if raw_mode in ("in_place", "inplace", "edit", "local", "patch") else "redraw"
            slavik_fix = re.sub(r"\s+", " ", str(data.get("fix") or "")).strip()[:500]
            override_qa = bool(data.get("override_qa_fix") is True)
            local_comp = bool(data.get("local_composite") is True)
            repose_t = tuple(str(x).strip()[:80] for x in (data.get("repose_targets") or []) if str(x).strip()) if isinstance(data.get("repose_targets"), list) else ()
            preserve_t = tuple(str(x).strip()[:80] for x in (data.get("preserve_ids") or []) if str(x).strip()) if isinstance(data.get("preserve_ids"), list) else ()
            # Constitutional rule: zero keyword/regex censorship of Slavik's repair direction.
            # Keep both Visual QA's technical fix_hint and Slavik's own direction unless Slavik explicitly sets override_qa_fix=true.
            if override_qa and slavik_fix:
                merged_fix = slavik_fix
            elif fix_hint and slavik_fix and slavik_fix.lower() not in fix_hint.lower():
                merged_fix = f"{fix_hint} | Additional direction: {slavik_fix}"
            else:
                merged_fix = fix_hint or slavik_fix or prob
            return ArtCall(
                redo=True,
                repair_mode=rmode,
                fix=merged_fix[:1200],
                refs=_ref_numbers(data.get("refs")),
                crop_box=parsed_crop,
                local_composite=local_comp,
                repose_targets=repose_t,
                preserve_ids=preserve_t,
            )
        raw_say = str(data.get("say") or "").strip()
        raw_fix = str(data.get("fix") or "").strip()
        if (not can_redo) and raw_fix and raw_say and raw_say.lower() == raw_fix.lower():
            raw_say = ""
        return ArtCall(original=bool(original_part and data.get("original") is True), say=clean_caption(raw_say) if can_say else "")
    except Exception as e:
        log.warning("Slavik's word on an art was not received: %s", e)
        return ArtCall(available=False, error=type(e).__name__)


@dataclass(frozen=True)
class ModerationCall:
    """Slavik's explicit decision when the image provider refuses a prompt on moderation."""

    available: bool = True
    replan: bool = False
    direction: str = ""
    say: str = ""
    error: str = ""


async def ask_slavik_about_moderation(
    *,
    db: Any,
    llm: Any,
    settings: Any,
    chat: dict[str, Any],
    author: str,
    order: str,
    refusal_reason: str,
    prompt_used: str = "",
    elapsed_sec: Optional[float] = None,
    soft_budget_sec: int = 300,
    timeout: float = 60.0,
) -> ModerationCall:
    """Report a verbatim provider moderation refusal to Slavik so he decides: 1 revised plan or an honest chat reply."""
    from .art_pipeline import _extract_json_obj
    from .llm import build_vision_fallback_chain, resolve_vision_model
    from .persona import DEFAULT_PERSONAS, compose_persona_core

    try:
        persona = await db.get_persona(chat.get("persona_id") or "slavik") or DEFAULT_PERSONAS[0]
        model = chat.get("model_override") or await db.get_setting("chat_model", settings.default_chat_model)
        chain = build_vision_fallback_chain(
            model,
            aux_model=await resolve_vision_model(db, chat, settings),
            allow_nsfw=bool(chat.get("allow_nsfw", 0)),
            settings=settings,
            llm=llm,
        ) or [model]
        chat_id = int(chat.get("chat_id") or 0)
        lines = [
            "[СЛУЖЕБНОЕ: этого сообщения в чате нет]",
            f"Провайдер генерации изображений отклонил рендер по фильтру безопасности. Заказ от {author}: «{order}».",
            f"Дословный ответ провайдера: «{str(refusal_reason or '').strip()}».",
        ]
        if elapsed_sec is not None:
            lines.append(f"Факт времени: прошло {int(round(max(0.0, float(elapsed_sec))))} из {int(soft_budget_sec)} с.")
        if prompt_used:
            lines.append(f"Промпт, который отклонили:\n{str(prompt_used).strip()[:2000]}")
        lines.append(
            "Реши сам (код слова в промпте за тебя не подменяет):\n"
            "• replan — попросить арт-директора один раз пересобрать план того же заказа с твоей поправкой в `direction` (например, убрать триггерные формулировки без потери сути);\n"
            "• abort — не переделывать и честно ответить в чат в поле `say` (или оставить `say` пустым для стандартного сообщения).\n"
            'Ответь одной строкой JSON: {"do":"replan","direction":"..."} или {"do":"abort","say":"..."}'
        )
        sys_p = compose_persona_core(persona, allow_nsfw=bool(chat.get("allow_nsfw", 0)), worker_mode=True)
        res = None
        last_exc: Optional[Exception] = None
        for idx, cand in enumerate(chain):
            try:
                res = await asyncio.wait_for(
                    llm.chat_complete(
                        [{"role": "system", "content": sys_p}, {"role": "user", "content": "\n\n".join(lines)}],
                        model=cand, temperature=0.3, reasoning_effort="low",
                        max_tokens=500, session_key=f"art_mod_{chat_id}",
                        allow_fallback=(idx == len(chain) - 1),
                    ),
                    timeout=timeout,
                )
                break
            except Exception as exc:
                last_exc = exc
        if res is None:
            assert last_exc is not None
            raise last_exc
        data = _extract_json_obj(str(res.get("content") or ""))
        if not isinstance(data, dict):
            return ModerationCall(available=False, error="invalid_decision")
        action = str(data.get("do") or "").strip().lower()
        if action == "replan":
            return ModerationCall(replan=True, direction=str(data.get("direction") or "").strip()[:800])
        if action == "abort":
            return ModerationCall(replan=False, say=clean_caption(data.get("say") or "", limit=400))
        return ModerationCall(available=False, error="invalid_decision")
    except Exception as exc:
        log.warning("Slavik's moderation call was not received: %s", exc)
        return ModerationCall(available=False, error=type(exc).__name__)
