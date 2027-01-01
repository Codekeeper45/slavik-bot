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
    """What Slavik decided after seeing his finished picture (whether QA passed or raised remarks)."""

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
    fix_ids: tuple[str, ...] = ()  # numbered QA findings Slavik chose to repair (e.g. ("f1",))
    dismiss: tuple[str, ...] = ()  # numbered QA findings Slavik explicitly dismissed
    intent_change: str = ""  # explicit intent override by Slavik (takes precedence over prior director plan in QA #2)
    take_zones: tuple[str, ...] = ()  # edit zone letters ("A", "B") to splice from repair onto first (outside shift = 0.0)


def _str_tuple(raw: Any, *, upper: bool = False, lower: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[str] = []
    for item in raw:
        s = str(item or "").strip()
        if not s:
            continue
        if upper:
            s = s.upper()
        elif lower:
            s = s.lower()
        if s not in out:
            out.append(s)
    return tuple(out)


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
    director_intent: str = "",
    director_staging: Optional[list[str]] = None,
    findings: Optional[list[dict[str, Any]]] = None,
    repair_eval: Optional[list[dict[str, Any]]] = None,
    regressions: Optional[list[str]] = None,
    qa_passed: bool = False,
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
        if str(director_intent or "").strip():
            lines.append(f"Замысел режиссёра (intent): {str(director_intent).strip()}")
        if director_staging:
            st_rows = [str(s).strip() for s in director_staging if str(s).strip()]
            if st_rows:
                lines.append("Режиссёрская мизансцена (staging):\n" + "\n".join(f"- {s}" for s in st_rows))
        if chain_spec:
            lines.append("Накопленные требования текущей серии правок:\n" + "\n".join(f"- {s}" for s in chain_spec))
        if no_avatar:
            lines.append("Факт среды: эти люди нарисованы без их аватарки: " + ", ".join(f"{who} ({why})" for who, why in no_avatar.items()) + ".")
        from .art_diff import describe_zones
        zone_ids: list[str] = []
        if isinstance(diff_metrics, dict):
            zones_obj = diff_metrics.get("zones")
            if isinstance(zones_obj, dict):
                zone_ids = [str(z.get("id") or "").strip().upper() for z in (zones_obj.get("zones") or ()) if isinstance(z, dict) and z.get("id")]
            if zones_said := describe_zones(zones_obj):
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
        finding_list = [f for f in (findings or ()) if isinstance(f, dict) and f.get("id")]
        if finding_list:
            f_lines = []
            for f in finding_list:
                fid = str(f.get("id") or "")
                fsev = str(f.get("severity") or "critical")
                fwhere = str(f.get("where") or "")
                fwhat = str(f.get("what") or "")
                ffix = str(f.get("how_to_fix") or "")
                row = f"- {fid} [{fsev}]" + (f" ({fwhere})" if fwhere else "") + f": {fwhat}"
                if ffix:
                    row += f" | fix: {ffix}"
                f_lines.append(row)
            lines.append("Находки Visual QA (проверка может ошибаться — посмотри глазами):\n" + "\n".join(f_lines))
        elif qa_passed and not prob:
            lines.append("Visual QA не нашла критических проблем (проверка может ошибаться — посмотри сам перед отправкой).")
        else:
            lines.append(
                ("Visual QA о двух вариантах" if original_part else "Visual QA о картинке")
                + f" (проверка может ошибаться, посмотри сам): «{prob}»"
            )
            if fix_hint:
                lines.append(f"Точечная подсказка ремонта от Visual QA: «{fix_hint}»")
        if repair_eval:
            re_lines = [
                f"- {r.get('id') or '?'}: {r.get('status') or '?'}" + (f" ({r.get('note')})" if r.get("note") else "")
                for r in repair_eval if isinstance(r, dict)
            ]
            if re_lines:
                lines.append("Оценка ремонта по выбранным находкам:\n" + "\n".join(re_lines))
        if regressions:
            reg_lines = [str(x).strip() for x in regressions if str(x).strip()]
            if reg_lines:
                lines.append("Новые ухудшения на переделке (относительно первого варианта):\n" + "\n".join(f"- {r}" for r in reg_lines))
        if redone:
            lines.append("Один раз ты её уже переделывал" + (
                f" (`{repair['mode']}`): «{str(repair.get('fix') or '')}»." if repair else "."))
        if can_redo and elapsed_sec is not None:
            lines.append(
                f"Факт времени: прошло {int(round(max(0.0, float(elapsed_sec))))} из {int(soft_budget_sec)} с "
                "(ремонт с проверкой обычно занимает 65–150 с; уже готовая картинка никуда не пропадёт)."
            )
        if tail:
            lines.append("Последнее в чате:\n" + tail)
        if can_redo:
            lines.append(
                "Проверка может ошибаться — посмотри сам на картинку (и на референсы ниже, если приложены) и прими решение.\n"
                "Подпись `say` (если выбираешь send) — это публичный текст к картинке для участников чата, НЕ команда художнику.\n"
                + (
                    "• send: отправить в чат. "
                    "В `say` — короткая живая подпись от тебя для чата (или пустое `\"\"`, чтобы отправить без слов; "
                    "НИКОГДА не пиши в `say` инструкции художнику или текст правок)."
                    if can_say else "• send: отправить стикер как есть."
                )
                + (
                    "\n• redo: отремонтировать до отправки (один раз). Выбирай режим по сути задачи:\n"
                    "  — `\"in_place\"`: локальная правка одной зоны (кисти, лица, текста, закреплённой детали) БЕЗ смены кадрирования и геометрии сцены. "
                    "Художник получит готовую картинку и твой `fix`, остальное сохраняет как есть; если нужен оригинал лица или вещи, дай номера референсов в `refs`;\n"
                    "  — `\"redraw\"`: перестроение композиции/сетки/масштаба/хиральности или когда правка почти не изменила кадр;\n"
                    "  — `\"crop\"`: чистая геометрическая обрезка лишней полосы/рамки с краёв без перерисовки содержимого (`\"crop_box\": [x1, y1, x2, y2]` в `0.0..1.0`).\n"
                    "Если у находок выше есть номера `f1..fN`, явно перечисли в `\"fix_ids\": [...]` только те, что реально надо чинить, а ложные/ненужные — в `\"dismiss\": [...]`. "
                    "Если ты сам меняешь деталь замысла относительно старого плана (например, разрешаешь руку или новый предмет), запиши это в `\"intent_change\"` — для повторной проверки это решение главнее старого плана.\n"
                    "В `fix` опиши по-английски позитивным визуальным языком, как должно выглядеть исправленное место. "
                    "Если для локального `in_place` ремонта в зоне `crop_box`/`edit_box`/маски нужно математически сохранить нетронутые пиксели снаружи — добавь `\"local_composite\": true` (и при необходимости `\"crop_box\"`). "
                    "Если перестраиваешь позу конкретной руки/ноги — перечисли её в `\"repose_targets\": [...]`."
                )
            )
        else:
            take_zones_hint = (
                f"\n• Склейка по зонам: можно взять из переделки ТОЛЬКО нужные зоны ({', '.join(zone_ids)}), оставив остальной кадр попиксельно из первого варианта — "
                f'добавь `"take_zones": ["{zone_ids[0]}"]`.'
                if (original_part and zone_ids)
                else ""
            )
            lines.append(
                "Попытка переделки уже использована — повторный `redo` недоступен, выбранная картинка сейчас уйдёт прямо в чат.\n"
                + (
                    "Посмотри на оба варианта (до и после правки): починилось ли то, что ты просил, и не пропало ли при этом что-то ещё. Выбери лучший вариант или забери из переделки только нужные зоны."
                    if original_part else
                    "Посмотри на итоговую картинку перед отправкой."
                )
                + take_zones_hint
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
        tz_schema = f',"take_zones":["{zone_ids[0]}"]' if (original_part and zone_ids) else ""
        lines.append(
            'Ответь одной строкой JSON: '
            + ('{"do":"send","say":""}' if can_say else '{"do":"send"}')
            + (' или {"do":"redo","mode":"in_place|redraw|crop","fix_ids":["f1"],"dismiss":[],"fix":"…","refs":[],"intent_change":""}' if can_redo else "")
            + (f' или с первым вариантом/зонами: {{"do":"send","original":true{tz_schema}' + (',"say":""}' if can_say else "}") if original_part else "")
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
                    min_ok = ((x2 - x1) * (y2 - y1) >= 0.25) if raw_mode == "crop" else ((x2 - x1) >= 0.02 and (y2 - y1) >= 0.02)
                    if 0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0 and min_ok:
                        parsed_crop = (x1, y1, x2, y2)
                except (TypeError, ValueError):
                    parsed_crop = None
            if raw_mode == "crop" and parsed_crop is not None:
                return ArtCall(redo=True, repair_mode="crop", crop_box=parsed_crop, fix=str(data.get("fix") or "").strip())
            rmode = "in_place" if raw_mode in ("in_place", "inplace", "edit", "local", "patch") else "redraw"
            slavik_fix = re.sub(r"\s+", " ", str(data.get("fix") or "")).strip()
            override_qa = bool(data.get("override_qa_fix") is True)
            local_comp = bool(data.get("local_composite") is True)
            repose_t = tuple(str(x).strip() for x in (data.get("repose_targets") or []) if str(x).strip()) if isinstance(data.get("repose_targets"), list) else ()
            preserve_t = tuple(str(x).strip() for x in (data.get("preserve_ids") or []) if str(x).strip()) if isinstance(data.get("preserve_ids"), list) else ()
            fix_ids = _str_tuple(data.get("fix_ids"), lower=True)
            dismiss_ids = _str_tuple(data.get("dismiss"), lower=True)
            intent_chg = re.sub(r"\s+", " ", str(data.get("intent_change") or "")).strip()
            selected_fix_parts: list[str] = []
            if fix_ids and finding_list:
                by_id = {str(f.get("id") or "").strip().lower(): f for f in finding_list}
                for fid in fix_ids:
                    fobj = by_id.get(fid)
                    if fobj:
                        w = str(fobj.get("where") or "").strip()
                        part = str(fobj.get("how_to_fix") or fobj.get("what") or "").strip()
                        if part:
                            selected_fix_parts.append(f"[{w}] {part}" if w else part)
            if selected_fix_parts:
                sel_joined = "; ".join(selected_fix_parts)
                merged_fix = f"{sel_joined} | Additional direction: {slavik_fix}" if (slavik_fix and slavik_fix.lower() not in sel_joined.lower()) else sel_joined
            elif override_qa and slavik_fix:
                merged_fix = slavik_fix
            elif fix_hint and slavik_fix and slavik_fix.lower() not in fix_hint.lower():
                merged_fix = f"{fix_hint} | Additional direction: {slavik_fix}"
            else:
                merged_fix = fix_hint or slavik_fix or prob
            return ArtCall(
                redo=True,
                repair_mode=rmode,
                fix=merged_fix,
                refs=_ref_numbers(data.get("refs")),
                crop_box=parsed_crop,
                local_composite=local_comp,
                repose_targets=repose_t,
                preserve_ids=preserve_t,
                fix_ids=fix_ids,
                dismiss=dismiss_ids,
                intent_change=intent_chg,
            )
        raw_say = str(data.get("say") or "").strip()
        raw_fix = str(data.get("fix") or "").strip()
        if (not can_redo) and raw_fix and raw_say and raw_say.lower() == raw_fix.lower():
            raw_say = ""
        chosen_zones = _str_tuple(data.get("take_zones"), upper=True) if original_part else ()
        return ArtCall(
            original=bool(original_part and not chosen_zones and data.get("original") is True),
            say=clean_caption(raw_say) if can_say else "",
            take_zones=chosen_zones,
        )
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
