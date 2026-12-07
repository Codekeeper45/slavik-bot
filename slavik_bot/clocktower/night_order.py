"""Official Sects & Violets («Секты и Фиалки») First Night & Other Nights Queue Engine.

Handles:
  - Dynamic night queue generation in exact canonical order (including Philosopher's copied role,
    Vigormortis's dead Minions keeping abilities, Barber death swap, Sweetheart drunk, Sage Demon-kill wake,
    and Harlot two-step visit consent)
  - Automatic DM delivery for passive info steps (`minion_info`, `demon_info`, `evil_twin`,
    `clockmaker`, `flowergirl`, `town_crier`, `oracle`, `juggler`, `sage`, `mathematician`)
  - Interactive player choice parsing in DM (`"3"`, `"Вася"`, `"2 5"`, `"3 Часовщик"`, `"пас"`, `"да"/"нет"`)
  - Safe Storyteller autopilot fallback when the configurable multi-minute AFK timer (default 180s) expires.
"""
from __future__ import annotations

import random
import re
import time
from typing import Any, Optional, Sequence

from .grimoire import (
    apply_barber_swap,
    apply_cerenovus,
    apply_death,
    apply_demon_kill,
    apply_philosopher,
    apply_pit_hag,
    apply_snake_charmer,
    apply_sweetheart_drunk,
    apply_thief,
    apply_witch,
    calc_clockmaker_distance,
    calc_dreamer_pair,
    calc_flowergirl_demon_voted,
    calc_juggler_hits,
    calc_mathematician_count,
    calc_oracle_dead_evil,
    calc_sage_pair,
    calc_seamstress_same_team,
    calc_town_crier_minion_nominated,
    check_win_condition,
    effective_role_id,
    find_player_by_query,
    get_player,
    has_active_ability,
    is_once_used,
    is_sober_and_healthy,
    mark_once_used,
    recompute_passive_statuses,
    record_abnormal_event,
    resolve_info_value,
)
from .roles_snv import (
    ALL_NON_TRAVELLER_IDS,
    GOOD_ROLES_IDS,
    ROLES_BY_ID,
    TEAM_LABELS_RU,
    resolve_role_id,
)

# Canonical Night Order slots (exact numbers from Sects & Violets official Night Sheet)
FIRST_NIGHT_SLOTS: tuple[tuple[int, str], ...] = (
    (1, "thief"),
    (2, "philosopher"),
    (7, "minion_info"),
    (10, "demon_info"),
    (20, "snake_charmer"),
    (23, "evil_twin"),
    (24, "witch"),
    (25, "cerenovus"),
    (41, "clockmaker"),
    (42, "dreamer"),
    (43, "seamstress"),
    (52, "mathematician"),
)

OTHER_NIGHT_SLOTS: tuple[tuple[int, str], ...] = (
    (1, "thief"),
    (2, "harlot"),
    (3, "philosopher"),
    (11, "snake_charmer"),
    (14, "witch"),
    (15, "cerenovus"),
    (16, "pit_hag"),
    (29, "fang_gu"),
    (30, "no_dashii"),
    (31, "vortox"),
    (32, "vigormortis"),
    (40, "barber"),
    (41, "sweetheart"),
    (42, "sage"),
    (56, "dreamer"),
    (57, "flowergirl"),
    (58, "town_crier"),
    (59, "oracle"),
    (60, "seamstress"),
    (61, "juggler"),
    (71, "mathematician"),
)


def _format_seats_menu(state: dict[str, Any], *, exclude_uid: int = 0, alive_only: bool = False, exclude_travellers: bool = False) -> str:
    lines = []
    for p in state.get("players") or []:
        uid = int(p["uid"])
        if exclude_uid and uid == exclude_uid:
            continue
        if alive_only and not p.get("alive"):
            continue
        if exclude_travellers and p.get("is_traveller"):
            continue
        st = "🟢" if p.get("alive") else "💀"
        tr = " [Странник]" if p.get("is_traveller") else ""
        lines.append(f"  {p['seat']}. {st} {p['name']}{tr}")
    return "\n".join(lines)


def _find_actors_for_role(state: dict[str, Any], role_id: str) -> list[dict[str, Any]]:
    out = []
    for p in state.get("players") or []:
        if not has_active_ability(state, p):
            continue
        if p.get("role_id") == role_id or effective_role_id(p) == role_id:
            out.append(p)
    return out


def build_night_queue(state: dict[str, Any], *, is_first_night: bool) -> list[dict[str, Any]]:
    """Build ordered step queue for the current Night."""
    slots = FIRST_NIGHT_SLOTS if is_first_night else OTHER_NIGHT_SLOTS
    queue: list[dict[str, Any]] = []
    alive_all = sum(1 for p in (state.get("players") or []) if p.get("alive"))

    for _prio, slot_kind in slots:
        if slot_kind == "minion_info":
            if state.get("teensyville"):
                continue
            minions = [p for p in (state.get("players") or []) if ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "minion"]
            for mp in minions:
                queue.append({"kind": "minion_info", "actor_uid": int(mp["uid"]), "interactive": False})
            continue
        if slot_kind == "demon_info":
            if state.get("teensyville"):
                continue
            demons = [p for p in (state.get("players") or []) if ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "demon"]
            for dp in demons:
                queue.append({"kind": "demon_info", "actor_uid": int(dp["uid"]), "interactive": False})
            continue
        if slot_kind == "evil_twin":
            et_uid = int(state.get("evil_twin_uid") or 0)
            gt_uid = int(state.get("good_twin_uid") or 0)
            if et_uid and gt_uid:
                queue.append({"kind": "evil_twin", "actor_uid": et_uid, "partner_uid": gt_uid, "interactive": False})
            continue
        if slot_kind == "barber":
            if state.get("barber_died_pending"):
                demons = [p for p in (state.get("players") or []) if p.get("alive") and ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "demon"]
                if demons:
                    queue.append({"kind": "barber", "actor_uid": int(demons[0]["uid"]), "interactive": True})
            continue
        if slot_kind == "sweetheart":
            if state.get("sweetheart_pending_pick"):
                queue.append({"kind": "sweetheart", "actor_uid": 0, "interactive": False})
            continue
        if slot_kind == "sage":
            if int(state.get("sage_killed_uid") or 0) > 0:
                queue.append({"kind": "sage", "actor_uid": int(state["sage_killed_uid"]), "interactive": False})
            continue

        actors = _find_actors_for_role(state, slot_kind)
        for p in actors:
            uid = int(p["uid"])
            if slot_kind == "philosopher" and is_once_used(state, "philosopher", uid):
                continue
            if slot_kind == "seamstress" and is_once_used(state, "seamstress", uid):
                continue
            if slot_kind == "witch" and alive_all <= 3:
                continue
            if slot_kind == "juggler":
                jg_day = int((state.get("juggler_day_used") or {}).get(str(uid), 0))
                if jg_day != int(state.get("day_num") or 0) or not (state.get("juggler_guesses") or {}).get(str(uid)):
                    continue
            spec = ROLES_BY_ID[slot_kind]
            queue.append({
                "kind": slot_kind,
                "actor_uid": uid,
                "interactive": bool(spec.needs_night_choice),
                "substage": "choose",
            })
    return queue


def start_night_phase(state: dict[str, Any], *, is_first_night: bool) -> list[dict[str, Any]]:
    """Initialize night state, build queue, and auto-advance through passive steps until first interactive choice or Dawn.
    Returns list of outgoing DM payloads `[{"uid": int, "text": str}]` to send immediately."""
    state["phase"] = "first_night" if is_first_night else "other_night"
    state["night_num"] = 1 if is_first_night else (int(state.get("night_num") or 1) + 1)
    state["nominations_open"] = False
    state["active_vote"] = None
    state["on_the_block"] = None
    state["witch_cursed_uid"] = 0
    state["cerenovus_mad_uid"] = 0
    state["cerenovus_mad_role"] = ""
    state["thief_negative_uid"] = 0
    state["pit_hag_created_demon_tonight"] = False
    state["sage_killed_uid"] = 0
    state["sage_killer_uid"] = 0
    state["night_pending_deaths"] = []
    if is_first_night:
        state["abnormal_events"] = []
    state["night_queue"] = build_night_queue(state, is_first_night=is_first_night)
    state["night_idx"] = 0
    state["night_step_started_at"] = time.time()
    state["night_step_reminded"] = False
    return advance_night_queue(state)


def build_role_deal_dms(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Build initial secret role card DMs for every player at the start of First Night."""
    dms: list[dict[str, Any]] = []
    seats_txt = _format_seats_menu(state)
    for p in state.get("players") or []:
        rid = str(p.get("role_id") or "")
        spec = ROLES_BY_ID.get(rid)
        if not spec:
            continue
        team_ru = TEAM_LABELS_RU.get(spec.team, spec.team)
        align_ru = "🔵 ДОБРО" if p.get("alignment") == "good" else "🔴 ЗЛО"
        msg = (
            f"🕰 **БАШНЯ — Сценарий «Секты и Фиалки»**\n"
            f"Чат: {state.get('chat_title') or state.get('chat_id')}\n"
            f"Твоё место за столом: **#{p['seat']}**\n\n"
            f"🎭 Твоя роль: **{spec.name_ru}** ({team_ru})\n"
            f"Команда: **{align_ru}**\n"
            f"Способность: {spec.ability_ru}\n\n"
            f"Круг игроков:\n{seats_txt}\n\n"
            f"💬 Можешь общаться со мной прямо здесь в ЛС — спрашивать правила, консультироваться по блефам или отправлять `/мояроль` и `шепот номер: текст` днём!"
        )
        dms.append({"uid": int(p["uid"]), "text": msg})
    return dms


def _insert_dynamic_steps_after(state: dict[str, Any], after_idx: int, new_steps: list[dict[str, Any]]) -> None:
    nq = state.setdefault("night_queue", [])
    existing_keys = {(s.get("kind"), int(s.get("actor_uid") or 0)) for s in nq[after_idx + 1 :]}
    insert_pos = after_idx + 1
    for st in new_steps:
        key = (st.get("kind"), int(st.get("actor_uid") or 0))
        if key not in existing_keys:
            nq.insert(insert_pos, st)
            insert_pos += 1
            existing_keys.add(key)


def _prompt_for_interactive_step(state: dict[str, Any], step: dict[str, Any]) -> dict[str, Any]:
    kind = str(step.get("kind") or "")
    uid = int(step.get("actor_uid") or 0)
    timeout_min = round(int(state.get("night_timeout_sec") or 180) / 60, 1)
    t_lbl = f"{int(timeout_min)} мин" if timeout_min == int(timeout_min) else f"{timeout_min} мин"

    if kind == "harlot" and step.get("substage") == "consent":
        target_uid = int(step.get("consent_uid") or 0)
        hp = get_player(state, uid)
        return {
            "uid": target_uid,
            "text": (
                f"🌙 Ночь {state.get('night_num')}: к тебе заглянула **Куртизанка** ({hp['name'] if hp else 'Странник'}).\n"
                f"Согласен(на) открыть ей свою роль? (Помни: если согласишься, вы оба рискуете умереть этой ночью!)\n"
                f"Ответь **«да»** или **«нет»** (тайм-аут {t_lbl})."
            ),
        }

    if kind == "philosopher":
        roles_str = ", ".join(ROLES_BY_ID[r].name_ru for r in GOOD_ROLES_IDS if r != "philosopher")
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Философа (раз за игру)**\n"
                f"Хочешь перенять способность одной из добрых ролей? Напиши название роли или **«пас»** (тайм-аут {t_lbl}):\n{roles_str}"
            ),
        }
    if kind == "snake_charmer":
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Заклинателя Змей**\n"
                f"Выбери **живого игрока** (номер места или имя). Если попадёшь в Демона — поменяетесь ролями и командами! (тайм-аут {t_lbl})\n"
                + _format_seats_menu(state, alive_only=True)
            ),
        }
    if kind == "witch":
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Ведьмы**\n"
                f"Кого проклясть на завтрашние номинации? (Если завтра номинирует — сразу умрёт.) Напиши номер или имя (тайм-аут {t_lbl}):\n"
                + _format_seats_menu(state)
            ),
        }
    if kind == "cerenovus":
        good_str = ", ".join(ROLES_BY_ID[r].name_ru for r in GOOD_ROLES_IDS)
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Цереновуса**\n"
                f"Напиши **номер/имя игрока и добрую роль** (например: `3 Часовщик`). Завтра этот игрок обязан отыгрывать эту роль! (тайм-аут {t_lbl})\n"
                + _format_seats_menu(state)
                + f"\nДобрые роли: {good_str}"
            ),
        }
    if kind == "pit_hag":
        all_str = ", ".join(ROLES_BY_ID[r].name_ru for r in ALL_NON_TRAVELLER_IDS)
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Карги**\n"
                f"Напиши **номер/имя игрока и роль со сценария** (например: `2 Фан Гу` или `5 Уродец`). Если роли нет в игре, игрок станет ею! (тайм-аут {t_lbl})\n"
                + _format_seats_menu(state)
                + f"\nРоли: {all_str}"
            ),
        }
    if kind in ("fang_gu", "no_dashii", "vortox", "vigormortis"):
        spec = ROLES_BY_ID[kind]
        extra = " (Помни: первый убитый Изгой станет новым злым Фан Гу вместо тебя!)" if kind == "fang_gu" and not state.get("fang_gu_jumped") else ""
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Демона ({spec.name_ru})**\n"
                f"Выбери жертву этой ночи (номер или имя){extra} (тайм-аут {t_lbl}):\n"
                + _format_seats_menu(state)
            ),
        }
    if kind == "barber":
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Смерть Цирюльника!**\n"
                f"Цирюльник погиб! Как Демон, ты можешь поменять ролями **2 любых игроков** (напиши два номера, например `2 5`, или **«пас»**, тайм-аут {t_lbl}):\n"
                + _format_seats_menu(state)
            ),
        }
    if kind == "dreamer":
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Сновидца**\n"
                f"Выбери игрока (не себя и не Странника), чтобы увидеть 1 добрую и 1 злую его возможную роль (тайм-аут {t_lbl}):\n"
                + _format_seats_menu(state, exclude_uid=uid, exclude_travellers=True)
            ),
        }
    if kind == "seamstress":
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Швеи (раз за игру)**\n"
                f"Напиши **2 номера/имени игроков** (не себя, например `2 6`), чтобы узнать, в одной ли они команде, или **«пас»** (тайм-аут {t_lbl}):\n"
                + _format_seats_menu(state, exclude_uid=uid)
            ),
        }
    if kind == "thief":
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Вора**\n"
                f"У кого завтра голос будет весить `-1`? Выбери игрока кроме себя (тайм-аут {t_lbl}):\n"
                + _format_seats_menu(state, exclude_uid=uid)
            ),
        }
    if kind == "harlot":
        return {
            "uid": uid,
            "text": (
                f"🌙 **Ночь {state.get('night_num')} — Ход Куртизанки**\n"
                f"К какому **живому игроку** зайти этой ночью? Напиши номер или имя (или **«пас»**, тайм-аут {t_lbl}):\n"
                + _format_seats_menu(state, exclude_uid=uid, alive_only=True)
            ),
        }
    return {"uid": uid, "text": f"🌙 Ночь {state.get('night_num')}: твой ход ({kind}). Напиши выбор в ЛС."}


def _execute_passive_step(state: dict[str, Any], step: dict[str, Any]) -> list[dict[str, Any]]:
    kind = str(step.get("kind") or "")
    uid = int(step.get("actor_uid") or 0)
    dms: list[dict[str, Any]] = []

    if kind == "minion_info":
        demons = [p for p in (state.get("players") or []) if ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "demon"]
        minions = [p for p in (state.get("players") or []) if ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "minion" and int(p["uid"]) != uid]
        d_txt = ", ".join(f"#{d['seat']} {d['name']} ({ROLES_BY_ID[d['role_id']].name_ru})" for d in demons) or "—"
        m_txt = ", ".join(f"#{m['seat']} {m['name']} ({ROLES_BY_ID[m['role_id']].name_ru})" for m in minions) or "ты единственный Приспешник"
        dms.append({"uid": uid, "text": f"🔴 **Знакомство зла (1-я ночь):**\nТвой Демон: **{d_txt}**\nДругие Приспешники: {m_txt}"})
        return dms

    if kind == "demon_info":
        minions = [p for p in (state.get("players") or []) if ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "minion"]
        m_txt = ", ".join(f"#{m['seat']} {m['name']} ({ROLES_BY_ID[m['role_id']].name_ru})" for m in minions) or "нет"
        bluffs = [ROLES_BY_ID[b].name_ru for b in (state.get("bluffs") or []) if b in ROLES_BY_ID]
        b_txt = ", ".join(bluffs) if bluffs else "нет (мини-партия)"
        dms.append({
            "uid": uid,
            "text": (
                f"😈 **Знакомство Демона (1-я ночь):**\n"
                f"Твои Приспешники: **{m_txt}**\n"
                f"Твои 3 свободные добрые роли для блефа: **{b_txt}** (этих ролей сейчас нет в игре!)."
            ),
        })
        return dms

    if kind == "evil_twin":
        et_p = get_player(state, uid)
        gt_p = get_player(state, int(step.get("partner_uid") or 0))
        if et_p and gt_p:
            gt_role = ROLES_BY_ID.get(str(gt_p.get("role_id") or ""))
            dms.append({
                "uid": int(et_p["uid"]),
                "text": (
                    f"👯 **Злой Близнец (1-я ночь):**\n"
                    f"Твой Добрый Близнец: **#{gt_p['seat']} {gt_p['name']}**, его настоящая роль — **{gt_role.name_ru if gt_role else gt_p['role_id']}**.\n"
                    f"Если казнят его — зло сразу побеждает; пока вы оба живы — добро не может победить!"
                ),
            })
            dms.append({
                "uid": int(gt_p["uid"]),
                "text": (
                    f"👯 **Близнецы (1-я ночь):**\n"
                    f"Игрок **#{et_p['seat']} {et_p['name']}** — твой **Злой Близнец**! Он знает твою точную роль. "
                    f"Если город казнит тебя — зло победит мгновенно; пока вы оба живы — добро не выиграет!"
                ),
            })
        return dms

    if kind == "clockmaker":
        true_d = calc_clockmaker_distance(state)
        max_d = max(1, len(state.get("players") or []) // 2)
        val, _abn = resolve_info_value(state, uid, true_d, kind="int", lo=1, hi=max_d)
        dms.append({"uid": uid, "text": f"🕰 **Часовщик (1-я ночь):** расстояние по кругу от Демона до ближайшего Приспешника — **{val}**."})
        return dms

    if kind == "flowergirl":
        true_v = calc_flowergirl_demon_voted(state)
        val, _abn = resolve_info_value(state, uid, true_v, kind="bool")
        ans = "ДА, Демон сегодня голосовал" if val else "НЕТ, Демон сегодня не голосовал"
        dms.append({"uid": uid, "text": f"🌸 **Цветочница (Ночь {state.get('night_num')}):** {ans}."})
        return dms

    if kind == "town_crier":
        true_v = calc_town_crier_minion_nominated(state)
        val, _abn = resolve_info_value(state, uid, true_v, kind="bool")
        ans = "ДА, сегодня номинировал Приспешник" if val else "НЕТ, Приспешники сегодня не номинировали"
        dms.append({"uid": uid, "text": f"🔔 **Глашатай (Ночь {state.get('night_num')}):** {ans}."})
        return dms

    if kind == "oracle":
        true_v = calc_oracle_dead_evil(state)
        dead_cnt = sum(1 for p in (state.get("players") or []) if not p.get("alive"))
        val, _abn = resolve_info_value(state, uid, true_v, kind="int", lo=0, hi=max(1, dead_cnt))
        dms.append({"uid": uid, "text": f"👁 **Оракул (Ночь {state.get('night_num')}):** среди мёртвых игроков сейчас злых — **{val}**."})
        return dms

    if kind == "juggler":
        true_v = calc_juggler_hits(state, uid)
        val, _abn = resolve_info_value(state, uid, true_v, kind="int", lo=0, hi=5)
        dms.append({"uid": uid, "text": f"🤹 **Жонглёр (Ночь {state.get('night_num')}):** точных попаданий из твоего жонгляжа — **{val}**."})
        return dms

    if kind == "sage":
        killer_uid = int(state.get("sage_killer_uid") or 0)
        pair_uids, _abn = calc_sage_pair(state, uid, killer_uid)
        names = [f"#{get_player(state, u)['seat']} {get_player(state, u)['name']}" for u in pair_uids if get_player(state, u)]
        state["sage_killed_uid"] = 0
        dms.append({
            "uid": uid,
            "text": f"🕯 **Мудрец (тебя убил Демон!):** перед гибелью ты чувствуешь след зла — один из этих двоих игроков Демон: **{' или '.join(names)}**.",
        })
        return dms

    if kind == "sweetheart":
        # Auto-pick a living good player if Storyteller hasn't explicitly chosen one yet
        if state.get("sweetheart_pending_pick"):
            cands = [p for p in (state.get("players") or []) if p.get("alive") and p.get("alignment") == "good" and not p.get("is_traveller")]
            if not cands:
                cands = [p for p in (state.get("players") or []) if p.get("alive")]
            if cands:
                apply_sweetheart_drunk(state, int(random.choice(cands)["uid"]))
        return dms

    if kind == "mathematician":
        true_v = calc_mathematician_count(state)
        val, _abn = resolve_info_value(state, uid, true_v, kind="int", lo=0, hi=max(3, true_v + 2))
        dms.append({
            "uid": uid,
            "text": f"📐 **Математик (Ночь {state.get('night_num')}):** способностей сработало ненормально с прошлого рассвета — **{val}**.",
        })
        return dms

    return dms


_NON_ROLE_STEPS = frozenset({"minion_info", "demon_info", "evil_twin", "barber", "sweetheart", "sage"})
_ON_DEATH_ROLES = frozenset({"barber", "sweetheart", "sage"})


def _slot_order_for_kind(kind: str, is_first_night: bool) -> int:
    slots = FIRST_NIGHT_SLOTS if is_first_night else OTHER_NIGHT_SLOTS
    for num, k in slots:
        if k == kind:
            return num
    return 45  # sensible mid-night default (e.g., Philosopher->Clockmaker on Night 2+)


def _insert_ordered_night_step(state: dict[str, Any], cur_idx: int, step: dict[str, Any]) -> None:
    """Insert a dynamically gained night step at its canonical night-order slot among remaining steps."""
    nq = state.setdefault("night_queue", [])
    is_fn = state.get("phase") == "first_night"
    target_slot = _slot_order_for_kind(str(step.get("kind") or ""), is_fn)
    # Prevent duplicate identical (kind, actor_uid) ahead in queue
    for ex in nq[cur_idx + 1 :]:
        if ex.get("kind") == step.get("kind") and int(ex.get("actor_uid") or 0) == int(step.get("actor_uid") or 0):
            return
    insert_at = len(nq)
    for pos in range(cur_idx + 1, len(nq)):
        if _slot_order_for_kind(str(nq[pos].get("kind") or ""), is_fn) > target_slot:
            insert_at = pos
            break
    nq.insert(insert_at, step)


def _sync_role_change_in_night_queue(state: dict[str, Any], cur_idx: int, changed_uids: Sequence[int]) -> None:
    """After a mid-night role swap/mutation (Snake Charmer / Pit-Hag / Barber), ensure remaining
    night steps wake the player who NOW holds that role if its canonical slot is still ahead."""
    is_fn = state.get("phase") == "first_night"
    nq = state.get("night_queue") or []
    cur_kind = str(nq[cur_idx].get("kind") or "") if 0 <= cur_idx < len(nq) else ""
    cur_slot = _slot_order_for_kind(cur_kind, is_fn)
    for uid in changed_uids:
        p = get_player(state, int(uid))
        if not p or not has_active_ability(state, p):
            continue
        rid = effective_role_id(p)
        if rid in _ON_DEATH_ROLES:
            continue
        spec = ROLES_BY_ID.get(rid)
        if not spec:
            continue
        acts = (spec.first_night > 0) if is_fn else (spec.other_night > 0)
        if not acts:
            continue
        if _slot_order_for_kind(rid, is_fn) <= cur_slot:
            continue
        _insert_ordered_night_step(
            state,
            cur_idx,
            {"kind": rid, "actor_uid": int(uid), "interactive": bool(spec.needs_night_choice), "substage": "choose"},
        )


def advance_night_queue(state: dict[str, Any]) -> list[dict[str, Any]]:
    """Process all consecutive passive steps and prompt the next interactive player (or finish Night -> Dawn)."""
    dms: list[dict[str, Any]] = []
    nq = state.get("night_queue") or []
    while int(state.get("night_idx") or 0) < len(nq):
        idx = int(state["night_idx"])
        step = nq[idx]
        kind = str(step.get("kind") or "")
        uid = int(step.get("actor_uid") or 0)
        # Validate actor still exists, is active, and still holds this role (guards mid-night swaps!)
        if kind not in _NON_ROLE_STEPS and uid > 0:
            p = get_player(state, uid)
            if not p or not has_active_ability(state, p) or effective_role_id(p) != kind:
                state["night_idx"] = idx + 1
                continue
        if not step.get("interactive"):
            dms.extend(_execute_passive_step(state, step))
            state["night_idx"] = idx + 1
            continue
        p = get_player(state, uid)
        if not p or (kind != "barber" and not has_active_ability(state, p)):
            state["night_idx"] = idx + 1
            continue
        # Prompt active player and pause queue for their DM reply
        state["night_step_started_at"] = time.time()
        state["night_step_reminded"] = False
        dms.append(_prompt_for_interactive_step(state, step))
        return dms

    # Queue exhausted -> transition to Dawn (Day phase)!
    finish_night_to_dawn(state)
    return dms


def finish_night_to_dawn(state: dict[str, Any]) -> None:
    """Complete Night, reset daily flags, check overnight win conditions, and open Day."""
    deaths = list(state.get("night_pending_deaths") or [])
    state["last_dawn_deaths"] = deaths
    state["night_pending_deaths"] = []
    state["night_queue"] = []
    state["night_idx"] = 0
    state["day_num"] = int(state.get("day_num") or 0) + 1
    state["nominated_by_today"] = []
    state["nominated_targets_today"] = []
    state["voted_today_uids"] = []
    state["minion_nominated_today"] = False
    state["executed_today_uid"] = 0
    state["executed_today_reason"] = ""
    state["on_the_block"] = None
    state["highest_tie_votes"] = 0
    state["active_vote"] = None
    state["nominations_open"] = False
    state["abnormal_events"] = []  # Mathematician counts since dawn!

    if deaths:
        names = ", ".join(d["name"] for d in deaths)
        state.setdefault("public_log", []).append(f"🌅 День {state['day_num']}: ночью погибли — {names}.")
    else:
        state.setdefault("public_log", []).append(f"🌅 День {state['day_num']}: рассвет наступил — ночью никто не погиб.")

    win = check_win_condition(state)
    if not win:
        state["phase"] = "day"


def get_current_awaited_dm_uid(state: dict[str, Any]) -> int:
    if state.get("phase") not in ("first_night", "other_night"):
        return 0
    nq = state.get("night_queue") or []
    ni = int(state.get("night_idx") or 0)
    if 0 <= ni < len(nq):
        step = nq[ni]
        if step.get("kind") == "harlot" and step.get("substage") == "consent":
            return int(step.get("consent_uid") or 0)
        return int(step.get("actor_uid") or 0)
    return 0


def _is_pass_text(text: str) -> bool:
    low = (text or "").strip().lower()
    return low in ("пас", "пасс", "pass", "skip", "нет", "не хочу", "пропуск", "-", "0")


def _extract_two_players(state: dict[str, Any], text: str, *, exclude_uid: int = 0) -> tuple[Optional[dict[str, Any]], Optional[dict[str, Any]]]:
    toks = [t for t in re.split(r"[\s,;/+&]+", (text or "").strip()) if t]
    found: list[dict[str, Any]] = []
    seen: set[int] = set()
    for t in toks:
        p = find_player_by_query(state, t)
        if p and int(p["uid"]) != exclude_uid and int(p["uid"]) not in seen:
            found.append(p)
            seen.add(int(p["uid"]))
            if len(found) == 2:
                return found[0], found[1]
    return (found[0] if found else None), None


def _extract_player_and_role(state: dict[str, Any], text: str) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    raw = (text or "").strip()
    parts = raw.split(None, 1)
    if len(parts) < 2:
        return None, None
    p = find_player_by_query(state, parts[0])
    rid = resolve_role_id(parts[1])
    if p and rid:
        return p, rid
    # Try matching role at the end (e.g. "Макс ВамНезнать Злой Близнец")
    words = raw.split()
    for split_i in range(1, len(words)):
        p_try = find_player_by_query(state, " ".join(words[:split_i]))
        r_try = resolve_role_id(" ".join(words[split_i:]))
        if p_try and r_try:
            return p_try, r_try
    return None, None


def submit_night_choice(
    state: dict[str, Any],
    sender_uid: int,
    raw_input: str,
    *,
    is_autopilot: bool = False,
) -> dict[str, Any]:
    """Process the current interactive Night Queue step from a player's DM (or Storyteller autopilot).
    Returns {ok, handled, reply_dm, extra_dms, night_finished, message}."""
    if state.get("phase") not in ("first_night", "other_night"):
        return {"ok": False, "handled": False, "message": "Сейчас не ночь."}
    nq = state.get("night_queue") or []
    idx = int(state.get("night_idx") or 0)
    if not (0 <= idx < len(nq)):
        return {"ok": False, "handled": False, "message": "Ночная очередь уже завершена."}
    step = nq[idx]
    kind = str(step.get("kind") or "")
    expected_uid = get_current_awaited_dm_uid(state)
    if not is_autopilot and int(sender_uid) != expected_uid:
        return {"ok": False, "handled": False, "message": "Сейчас ход другого игрока."}

    extra_dms: list[dict[str, Any]] = []
    reply_dm = ""
    txt = (raw_input or "").strip()

    # 1. Harlot consent substage
    if kind == "harlot" and step.get("substage") == "consent":
        low = txt.lower()
        yes_set = ("да", "yes", "ага", "+", "ок", "согласен", "согласна")
        no_set = ("нет", "no", "не", "-", "отказ", "отказываюсь", "не согласен", "не согласна", "пас")
        if not is_autopilot and low not in yes_set and low not in no_set:
            return {"ok": False, "handled": False, "message": "Ответь «да» или «нет», согласен(на) ли открыть свою роль Куртизанке."}
        consented = (low in yes_set) if not is_autopilot else False
        hp = get_player(state, int(step["actor_uid"]))
        tp = get_player(state, int(step["consent_uid"]))
        if consented and hp and tp:
            hp_sober = is_sober_and_healthy(state, int(hp["uid"]))
            if hp_sober:
                tr_spec = ROLES_BY_ID.get(str(tp.get("role_id") or ""))
                shown_name = tr_spec.name_ru if tr_spec else tp["role_id"]
            else:
                fake_rid = random.choice([r for r in ALL_NON_TRAVELLER_IDS if r != tp.get("role_id")] or list(ALL_NON_TRAVELLER_IDS))
                shown_name = ROLES_BY_ID[fake_rid].name_ru
            extra_dms.append({
                "uid": int(hp["uid"]),
                "text": f"💋 **Куртизанка:** {tp['name']} согласился открыть свою роль — это **{shown_name}**!",
            })
            die_prob = (0.45 if tp.get("alignment") == "evil" else 0.15) if hp_sober else 0.0
            if die_prob > 0 and random.random() < die_prob:
                apply_death(state, int(hp["uid"]), cause="harlot")
                apply_death(state, int(tp["uid"]), cause="harlot")
                state.setdefault("night_pending_deaths", []).extend([
                    {"uid": int(hp["uid"]), "name": hp["name"], "cause": "harlot"},
                    {"uid": int(tp["uid"]), "name": tp["name"], "cause": "harlot"},
                ])
                dyn_h: list[dict[str, Any]] = []
                if state.get("barber_died_pending"):
                    dem_p = next((x for x in (state.get("players") or []) if x.get("alive") and ROLES_BY_ID.get(str(x.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "demon"), None)
                    if dem_p:
                        dyn_h.append({"kind": "barber", "actor_uid": int(dem_p["uid"]), "interactive": True})
                if state.get("sweetheart_pending_pick"):
                    dyn_h.append({"kind": "sweetheart", "actor_uid": 0, "interactive": False})
                for ds in dyn_h:
                    _insert_ordered_night_step(state, idx, ds)
            reply_dm = "Принято — ты открыл(а) свою роль Куртизанке."
        else:
            if hp:
                extra_dms.append({"uid": int(hp["uid"]), "text": f"💋 **Куртизанка:** {tp['name'] if tp else 'цель'} отказался открыть свою роль."})
            reply_dm = "Принято — ты отказался открывать свою роль."
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") not in ("first_night", "other_night")}

    # 2. Philosopher (once per game, optional pass)
    if kind == "philosopher":
        if is_autopilot or _is_pass_text(txt):
            reply_dm = "Принято: Философ пока приберегает свою способность."
        else:
            rid = resolve_role_id(txt)
            if not rid or rid not in GOOD_ROLES_IDS or rid == "philosopher":
                return {"ok": False, "handled": False, "message": "Назови любую добрую роль со сценария (или напиши «пас»)."}
            ok_p, msg_p = apply_philosopher(state, expected_uid, rid)
            if not ok_p:
                return {"ok": False, "handled": False, "message": msg_p}
            reply_dm = f"Принято! Ты перенял способность роли **{ROLES_BY_ID[rid].name_ru}**."
            # Dynamically insert the copied role at its canonical night-order slot (NEVER trigger on-death roles immediately!)
            if rid not in _ON_DEATH_ROLES:
                spec_c = ROLES_BY_ID[rid]
                is_fn = state.get("phase") == "first_night"
                if (is_fn and spec_c.first_night > 0) or ((not is_fn) and (spec_c.other_night > 0 or rid == "clockmaker")):
                    _insert_ordered_night_step(
                        state, idx, {"kind": rid, "actor_uid": expected_uid, "interactive": bool(spec_c.needs_night_choice), "substage": "choose"}
                    )
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 3. Snake Charmer (living player)
    if kind == "snake_charmer":
        if is_autopilot:
            cands = [p for p in (state.get("players") or []) if p.get("alive") and int(p["uid"]) != expected_uid]
            tp = random.choice(cands) if cands else None
            if not tp:
                state["night_idx"] = idx + 1
                extra_dms.extend(advance_night_queue(state))
                return {"ok": True, "handled": True, "reply_dm": "Автопилот: нет доступных целей.", "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}
        else:
            tp = find_player_by_query(state, txt)
        if not tp:
            return {"ok": False, "handled": False, "message": "Нужно выбрать живого игрока (номер места или имя)."}
        if not tp.get("alive"):
            return {
                "ok": False, "handled": False, "rule_reject": True,
                "message": f"💀 #{tp['seat']} {tp['name']} уже мёртв — Заклинатель Змей выбирает только ЖИВОГО игрока (назови другое имя или номер).",
            }
        res = apply_snake_charmer(state, expected_uid, int(tp["uid"]))
        if res.get("swapped"):
            nd_role = ROLES_BY_ID[res["new_demon_role"]].name_ru
            reply_dm = f"🐍 **ОБМЕН!** {tp['name']} был Демоном! Теперь **ТЫ — ЗЛОЙ {nd_role}**!"
            extra_dms.append({
                "uid": int(res["ex_demon_uid"]),
                "text": "🐍 **Заклинатель Змей выбрал тебя!** Ты больше НЕ Демон — ты стал добрым **Заклинателем Змей** (и навсегда отравлен).",
            })
            _sync_role_change_in_night_queue(state, idx, [expected_uid, int(res["ex_demon_uid"])])
        else:
            reply_dm = f"🐍 {tp['name']} — не Демон. Засыпай."
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 4. Witch
    if kind == "witch":
        if is_autopilot:
            w_cands = [p for p in (state.get("players") or []) if p.get("alive")]
            tp = random.choice(w_cands) if w_cands else None
            if not tp:
                state["night_idx"] = idx + 1
                extra_dms.extend(advance_night_queue(state))
                return {"ok": True, "handled": True, "reply_dm": "Автопилот: нет живых целей для Ведьмы.", "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}
        else:
            tp = find_player_by_query(state, txt)
        if not tp:
            return {"ok": False, "handled": False, "message": "Не понял цель Ведьмы — укажи номер места или имя игрока."}
        apply_witch(state, expected_uid, int(tp["uid"]))
        reply_dm = f"🧙 Проклятие Ведьмы наложено на **#{tp['seat']} {tp['name']}**."
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 5. Cerenovus (player + good role)
    if kind == "cerenovus":
        if is_autopilot:
            cands = [p for p in (state.get("players") or []) if p.get("alive") and p.get("alignment") == "good"]
            tp = random.choice(cands) if cands else (state.get("players") or [None])[0]
            rid = random.choice(GOOD_ROLES_IDS)
            if not tp:
                state["night_idx"] = idx + 1
                extra_dms.extend(advance_night_queue(state))
                return {"ok": True, "handled": True, "reply_dm": "Автопилот: нет целей для Цереновуса.", "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}
        else:
            tp, rid = _extract_player_and_role(state, txt)
        if not tp or not rid or rid not in GOOD_ROLES_IDS:
            return {"ok": False, "handled": False, "message": "Укажи игрока и добрую роль, например: `3 Часовщик`."}
        apply_cerenovus(state, expected_uid, int(tp["uid"]), rid)
        reply_dm = f"🧠 Принято: **#{tp['seat']} {tp['name']}** завтра помешан на роли **{ROLES_BY_ID[rid].name_ru}**."
        if int(state.get("cerenovus_mad_uid") or 0) == int(tp["uid"]):
            extra_dms.append({
                "uid": int(tp["uid"]),
                "text": (
                    f"🧠 **Цереновус наложил на тебя безумие!**\n"
                    f"Весь завтрашний день ты обязан убедительно отыгрывать, что твоя роль — **{ROLES_BY_ID[rid].name_ru}**, "
                    f"иначе Рассказчик Славик вправе казнить тебя прямо посреди дня!"
                ),
            })
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 6. Pit-Hag (player + any non-traveller role)
    if kind == "pit_hag":
        if is_autopilot:
            reply_dm = "Автопилот: Карга сегодня пропустила превращение."
        else:
            tp, rid = _extract_player_and_role(state, txt)
            if not tp or not rid or rid not in ALL_NON_TRAVELLER_IDS:
                return {"ok": False, "handled": False, "message": "Укажи игрока и роль со сценария, например: `4 Уродец`."}
            res_ph = apply_pit_hag(state, expected_uid, int(tp["uid"]), rid)
            reply_dm = f"🧪 {res_ph.get('msg')}"
            if res_ph.get("changed"):
                extra_dms.append({
                    "uid": int(tp["uid"]),
                    "text": f"🧪 **Карга изменила тебя!** Твоя новая роль — **{ROLES_BY_ID[rid].name_ru}** (твоя команда осталась прежней!).",
                })
                if res_ph.get("created_demon"):
                    old_demons = [
                        p for p in (state.get("players") or [])
                        if p.get("alive") and int(p["uid"]) != int(tp["uid"])
                        and ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "demon"
                    ]
                    for od in old_demons:
                        apply_death(state, int(od["uid"]), cause="pit_hag_demon_replace")
                        state.setdefault("night_pending_deaths", []).append({"uid": int(od["uid"]), "name": od["name"], "cause": "pit_hag"})
                _sync_role_change_in_night_queue(state, idx, [int(tp["uid"])])
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 7. Demon Kill (Fang Gu / No Dashii / Vortox / Vigormortis)
    if kind in ("fang_gu", "no_dashii", "vortox", "vigormortis"):
        if is_autopilot:
            cands = [p for p in (state.get("players") or []) if p.get("alive") and p.get("alignment") == "good"]
            if not cands:
                cands = [p for p in (state.get("players") or []) if p.get("alive") and int(p["uid"]) != expected_uid]
            tp = random.choice(cands) if cands else None
            if not tp:
                state["night_idx"] = idx + 1
                extra_dms.extend(advance_night_queue(state))
                return {"ok": True, "handled": True, "reply_dm": "Автопилот: нет доступной цели для Демона.", "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}
        else:
            tp = find_player_by_query(state, txt)
        if not tp:
            return {"ok": False, "handled": False, "message": "Укажи жертву этой ночи (номер места или имя)."}
        res_k = apply_demon_kill(state, expected_uid, int(tp["uid"]))
        if res_k.get("fang_gu_jumped"):
            reply_dm = f"🧛 **Прыжок Фан Гу!** {tp['name']} был Изгоем — ты умираешь, а он становится новым злым Фан Гу!"
            extra_dms.append({
                "uid": int(res_k["new_demon_uid"]),
                "text": "🧛 **Фан Гу прыгнул в тебя!** Старый Демон погиб, а ТЫ теперь — **ЗЛОЙ Фан Гу**! Играй за команду Зла!",
            })
        elif res_k.get("deferred_to_storyteller"):
            reply_dm = "😈 Выбор принят (этой ночью Карга создала Демона, поэтому смерти решает Рассказчик)."
        else:
            reply_dm = f"😈 Выбор принят: цель этой ночи — **#{tp['seat']} {tp['name']}**."
        # Dynamically wake Barber / Sweetheart / Sage if triggered by this kill!
        dyn_steps: list[dict[str, Any]] = []
        if state.get("barber_died_pending"):
            dyn_steps.append({"kind": "barber", "actor_uid": int(res_k.get("new_demon_uid") or expected_uid), "interactive": True})
        if state.get("sweetheart_pending_pick"):
            dyn_steps.append({"kind": "sweetheart", "actor_uid": 0, "interactive": False})
        if int(state.get("sage_killed_uid") or 0) > 0:
            dyn_steps.append({"kind": "sage", "actor_uid": int(state["sage_killed_uid"]), "interactive": False})
        if dyn_steps:
            _insert_dynamic_steps_after(state, idx, dyn_steps)
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 8. Barber (Demon chooses 2 players to swap or pass)
    if kind == "barber":
        if is_autopilot or _is_pass_text(txt):
            state["barber_died_pending"] = False
            reply_dm = "💈 Принято: ты отказался от обмена Цирюльника."
        else:
            p1, p2 = _extract_two_players(state, txt)
            if not p1 or not p2:
                return {"ok": False, "handled": False, "message": "Назови 2 разных игроков (например `2 5`) или «пас»."}
            res_b = apply_barber_swap(state, int(p1["uid"]), int(p2["uid"]))
            if not res_b.get("ok"):
                return {"ok": False, "handled": False, "message": res_b.get("msg", "Ошибка обмена.")}
            reply_dm = f"💈 Обмен состоялся: {p1['name']} и {p2['name']} поменялись ролями!"
            extra_dms.append({"uid": int(p1["uid"]), "text": f"💈 **Цирюльник сработал!** Твоя новая роль — **{ROLES_BY_ID[res_b['r1']].name_ru}** (команда прежняя!)."})
            extra_dms.append({"uid": int(p2["uid"]), "text": f"💈 **Цирюльник сработал!** Твоя новая роль — **{ROLES_BY_ID[res_b['r2']].name_ru}** (команда прежняя!)."})
            _sync_role_change_in_night_queue(state, idx, [int(p1["uid"]), int(p2["uid"])])
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 9. Dreamer (player != self, not Traveller)
    if kind == "dreamer":
        if is_autopilot:
            cands = [p for p in (state.get("players") or []) if int(p["uid"]) != expected_uid and not p.get("is_traveller")]
            tp = random.choice(cands) if cands else None
            if not tp:
                state["night_idx"] = idx + 1
                extra_dms.extend(advance_night_queue(state))
                return {"ok": True, "handled": True, "reply_dm": "Автопилот: нет целей для Сновидца.", "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}
        else:
            tp = find_player_by_query(state, txt)
        if not tp:
            return {"ok": False, "handled": False, "message": "Сновидец выбирает другого игрока (не себя и не Странника)."}
        if int(tp["uid"]) == expected_uid or tp.get("is_traveller"):
            return {
                "ok": False, "handled": False, "rule_reject": True,
                "message": "Сновидец не может выбирать себя или Странника — назови другого игрока (номер или имя).",
            }
        (g_rid, e_rid), _abn = calc_dreamer_pair(state, expected_uid, int(tp["uid"]))
        reply_dm = (
            f"💤 **Сновидец:** во сне вокруг **#{tp['seat']} {tp['name']}** витают две роли — "
            f"**{ROLES_BY_ID[g_rid].name_ru}** (добрая) или **{ROLES_BY_ID[e_rid].name_ru}** (злая)."
        )
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 10. Seamstress (2 players != self, once per game)
    if kind == "seamstress":
        if is_autopilot or _is_pass_text(txt):
            reply_dm = "✂️ Принято: Швея пока приберегает свою способность."
        else:
            p1, p2 = _extract_two_players(state, txt, exclude_uid=expected_uid)
            if not p1 or not p2:
                return {"ok": False, "handled": False, "message": "Назови 2 других игроков (например `2 6`) или «пас»."}
            mark_once_used(state, "seamstress", expected_uid)
            true_same = calc_seamstress_same_team(state, int(p1["uid"]), int(p2["uid"]))
            val, _abn = resolve_info_value(state, expected_uid, true_same, kind="bool")
            ans = "ДА, они в ОДНОЙ команде" if val else "НЕТ, они в РАЗНЫХ командах"
            reply_dm = f"✂️ **Швея:** #{p1['seat']} {p1['name']} и #{p2['seat']} {p2['name']} — **{ans}**!"
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 11. Thief (player != self)
    if kind == "thief":
        if is_autopilot:
            cands = [p for p in (state.get("players") or []) if int(p["uid"]) != expected_uid and p.get("alive")]
            tp = random.choice(cands) if cands else None
            if not tp:
                state["night_idx"] = idx + 1
                extra_dms.extend(advance_night_queue(state))
                return {"ok": True, "handled": True, "reply_dm": "Автопилот: нет целей для Вора.", "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}
        else:
            tp = find_player_by_query(state, txt)
        if not tp:
            return {"ok": False, "handled": False, "message": "Вор выбирает любого игрока кроме себя."}
        if int(tp["uid"]) == expected_uid:
            return {
                "ok": False, "handled": False, "rule_reject": True,
                "message": "Вор не может выбрать сам себя — назови другого игрока (номер или имя).",
            }
        apply_thief(state, expected_uid, int(tp["uid"]))
        reply_dm = f"💎 Принято: завтра голос **#{tp['seat']} {tp['name']}** весит `-1`."
        state["night_idx"] = idx + 1
        extra_dms.extend(advance_night_queue(state))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}

    # 12. Harlot (choose living player -> switch to consent substage)
    if kind == "harlot":
        if is_autopilot or _is_pass_text(txt):
            reply_dm = "💋 Куртизанка сегодня осталась дома."
            state["night_idx"] = idx + 1
            extra_dms.extend(advance_night_queue(state))
            return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}
        tp = find_player_by_query(state, txt)
        if not tp:
            return {"ok": False, "handled": False, "message": "Выбери живого игрока (не себя) или «пас»."}
        if not tp.get("alive") or int(tp["uid"]) == expected_uid:
            return {
                "ok": False, "handled": False, "rule_reject": True,
                "message": f"Куртизанка выбирает только ЖИВОГО другого игрока (не #{tp['seat']} {tp['name']}) или напиши «пас».",
            }
        step["substage"] = "consent"
        step["consent_uid"] = int(tp["uid"])
        state["night_step_started_at"] = time.time()
        state["night_step_reminded"] = False
        reply_dm = f"💋 Ждём ответа от **#{tp['seat']} {tp['name']}**, откроет ли он(а) свою роль..."
        extra_dms.append(_prompt_for_interactive_step(state, step))
        return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": False}

    state["night_idx"] = idx + 1
    extra_dms.extend(advance_night_queue(state))
    return {"ok": True, "handled": True, "reply_dm": reply_dm, "extra_dms": extra_dms, "night_finished": state.get("phase") in ("day", "finished")}
