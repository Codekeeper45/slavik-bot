"""Daytime Town Square Engine for Blood on the Clocktower: Sects & Violets («Башня»).

Covers:
  - Whispers relay (`/шепот` or DM `шепот <игрок>: <текст>`) with atmospheric public group note
  - Juggler Day-1 public guess parsing (`1=Часовщик, 3=Фан Гу`)
  - Savant & Artist DM consultation tracking
  - Nominations (1/day per nominator, 1/day per nominee, Witch curse instant kill, Town Crier flag)
  - Hybrid Voting: Native Non-Anonymous Telegram Poll (primary) + text (`+` / `-` / `+ жетон`) in parallel!
  - Dead Ghost Vote Token enforcement, Thief (`-1`), Beggar token gift & alignment reveal,
    Judge once-per-game force execute/pardon, Scapegoat substitution, Traveller Exile (`>= 50%` all players),
    Execution & Dusk (including Vortox no-execution instant Evil win!).
"""
from __future__ import annotations

import math
import re
import time
from typing import Any, Optional

from .grimoire import (
    apply_death,
    check_win_condition,
    effective_role_id,
    find_player_by_query,
    get_player,
    has_active_ability,
    is_once_used,
    is_sober_and_healthy,
    mark_once_used,
    record_abnormal_event,
)
from .roles_snv import ALL_NON_TRAVELLER_IDS, ROLES_BY_ID, resolve_role_id

VOTE_OPT_YES = "✋ ЗА казнь (живой / трачу призрачный жетон)"
VOTE_OPT_NO = "🙅 ПРОТИВ / воздержаться"
EXILE_OPT_YES = "🟣 ЗА изгнание Странника"
EXILE_OPT_NO = "🙅 ПРОТИВ изгнания"


def open_nominations(state: dict[str, Any]) -> tuple[bool, str]:
    if state.get("phase") != "day":
        return False, "Номинации открываются только днём."
    if int(state.get("klutz_pending_uid") or 0) > 0:
        kp = get_player(state, int(state["klutz_pending_uid"]))
        return False, f"Сначала Растяпа ({kp['name'] if kp else 'игрок'}) обязан публично выбрать живого игрока!"
    state["nominations_open"] = True
    state.setdefault("public_log", []).append(f"⚖️ День {state['day_num']}: номинации открыты!")
    return True, "Номинации открыты! Можно выдвигать кандидатов (`выдвигаю Имя` или `/слигра номинация номер`)."


def record_juggler_guesses(state: dict[str, Any], juggler_uid: int, raw_text: str) -> dict[str, Any]:
    """Parse up to 5 public 'Player=Role' guesses on Juggler's 1st day."""
    if state.get("phase") != "day":
        return {"ok": False, "msg": "Жонглёр делает заявки только днём в общем чате."}
    p = get_player(state, juggler_uid)
    if not p or not p.get("alive"):
        return {"ok": False, "msg": "Игрок не жив."}
    # Anyone can publicly claim Juggler (even bluffing!) — we record guesses for anyone so bluffing works!
    parts = [x.strip() for x in re.split(r"[,;\n]+", raw_text or "") if x.strip()]
    parsed: list[dict[str, Any]] = []
    for item in parts[:5]:
        m = re.split(r"\s*(?:=|:|-|—|это)\s*", item, maxsplit=1)
        if len(m) < 2:
            toks = item.split(None, 1)
            if len(toks) < 2:
                continue
            p_raw, r_raw = toks[0], toks[1]
        else:
            p_raw, r_raw = m[0], m[1]
        tp = find_player_by_query(state, p_raw)
        rid = resolve_role_id(r_raw)
        if tp and rid and rid in ALL_NON_TRAVELLER_IDS:
            parsed.append({"target_uid": int(tp["uid"]), "target_name": tp["name"], "role_id": rid, "role_ru": ROLES_BY_ID[rid].name_ru})
    if not parsed:
        return {"ok": False, "msg": "Не удалось распознать пары «Игрок = Роль». Пример: `жонглёр: 1=Часовщик, 3=Фан Гу`."}
    uid_s = str(int(juggler_uid))
    if uid_s not in state.setdefault("juggler_day_used", {}):
        state["juggler_day_used"][uid_s] = int(state.get("day_num") or 1)
    state.setdefault("juggler_guesses", {})[uid_s] = parsed
    pretty = ", ".join(f"{g['target_name']}={g['role_ru']}" for g in parsed)
    state.setdefault("public_log", []).append(f"🤹 {p['name']} публично жонглирует ({len(parsed)}/5): {pretty}.")
    return {"ok": True, "count": len(parsed), "pretty": pretty, "msg": f"Записан жонгляж {p['name']} ({len(parsed)}/5): {pretty}."}


def create_nomination(
    state: dict[str, Any],
    nominator_uid: int,
    target_query: str,
    *,
    is_exile: bool = False,
) -> dict[str, Any]:
    """Register a nomination (or Traveller Exile vote) and immediately evaluate Witch curse & Town Crier."""
    if state.get("phase") != "day":
        return {"ok": False, "msg": "Номинировать можно только днём."}
    if not is_exile and int(state.get("klutz_pending_uid") or 0) > 0:
        return {"ok": False, "msg": "Сначала Растяпа должен сделать свой публичный выбор!"}
    if state.get("active_vote"):
        return {"ok": False, "msg": "Сейчас уже идёт активное голосование — сначала закрой его."}
    nom_p = get_player(state, nominator_uid)
    tgt_p = find_player_by_query(state, target_query)
    if not nom_p:
        return {"ok": False, "msg": "Ты не числишься среди игроков за столом."}
    if not tgt_p:
        return {"ok": False, "msg": f"Игрок «{target_query}» не найден за столом."}

    if is_exile or tgt_p.get("is_traveller"):
        if not tgt_p.get("is_traveller"):
            return {"ok": False, "msg": "Изгнание доступно только для Странников (обычных игроков номинируют на казнь)."}
        if not tgt_p.get("alive"):
            return {"ok": False, "msg": "Этот Странник уже мёртв."}
        total_p = len(state.get("players") or [])
        needed = max(1, math.ceil(total_p / 2))
        vote_obj = {
            "kind": "exile",
            "nominator_uid": int(nom_p["uid"]),
            "nominator_name": nom_p["name"],
            "target_uid": int(tgt_p["uid"]),
            "target_name": tgt_p["name"],
            "needed": needed,
            "votes_yes": [],  # list[uid]
            "votes_no": [],
            "poll_id": "",
            "poll_msg_id": 0,
            "started_at": time.time(),
        }
        state["active_vote"] = vote_obj
        state.setdefault("public_log", []).append(
            f"🟣 {nom_p['name']} предложил изгнать Странника {tgt_p['name']} (нужно {needed} из {total_p} голосов; не считается казнью)."
        )
        return {
            "ok": True,
            "vote": vote_obj,
            "poll_question": f"🟣 Изгнать Странника #{tgt_p['seat']} {tgt_p['name']}? (нужно {needed} гол., не казнь)",
            "poll_options": [EXILE_OPT_YES, EXILE_OPT_NO],
            "msg": f"Открыто голосование за изгнание Странника {tgt_p['name']} (порог: {needed}).",
        }

    # Regular execution nomination
    if not nom_p.get("alive"):
        return {"ok": False, "msg": "Мёртвые игроки не могут выдвигать номинации на казнь."}
    if int(nom_p["uid"]) in (state.get("nominated_by_today") or []):
        return {"ok": False, "msg": f"{nom_p['name']} уже выдвигал номинацию сегодня (лимит — 1 в день)."}
    if int(tgt_p["uid"]) in (state.get("nominated_targets_today") or []):
        return {"ok": False, "msg": f"{tgt_p['name']} уже был номинирован сегодня (лимит — 1 раз в день)."}
    if int(state.get("executed_today_uid") or 0) > 0:
        return {"ok": False, "msg": "Сегодня казнь уже состоялась."}

    state["nominations_open"] = True
    state.setdefault("nominated_by_today", []).append(int(nom_p["uid"]))
    state.setdefault("nominated_targets_today", []).append(int(tgt_p["uid"]))

    # Town Crier check: did a Minion nominate today?
    nom_spec = ROLES_BY_ID.get(str(nom_p.get("role_id") or ""))
    if nom_spec and nom_spec.team == "minion":
        state["minion_nominated_today"] = True

    # Witch curse check! (Official BotC: cursed nominator dies immediately at >=4 alive, nomination proceeds!)
    witch_killed = False
    witch_hooks: list[str] = []
    alive_all_before = sum(1 for p in (state.get("players") or []) if p.get("alive"))
    if int(state.get("witch_cursed_uid") or 0) == int(nom_p["uid"]) and alive_all_before >= 4:
        # Verify Witch still has active ability & is sober
        witches = [p for p in (state.get("players") or []) if p.get("role_id") == "witch" and has_active_ability(state, p) and is_sober_and_healthy(state, int(p["uid"]))]
        if witches:
            res_w = apply_death(state, int(nom_p["uid"]), cause="witch_curse", killer_uid=int(witches[0]["uid"]))
            witch_killed = bool(res_w.get("died"))
            witch_hooks = res_w.get("hooks") or []
            state.setdefault("public_log", []).append(f"🧙 Проклятие Ведьмы! {nom_p['name']} упал замертво в момент выдвижения номинации!")
        else:
            record_abnormal_event(state, int(nom_p["uid"]), "witch_inactive")

    win = check_win_condition(state)
    if win:
        return {"ok": True, "witch_killed": witch_killed, "witch_hooks": witch_hooks, "winner": win, "msg": win["reason"]}

    alive_now = sum(1 for p in (state.get("players") or []) if p.get("alive"))
    base_thr = max(1, math.ceil(alive_now / 2))
    block = state.get("on_the_block")
    needed = max(base_thr, int(block["votes"]) + 1) if block else base_thr

    vote_obj = {
        "kind": "execution",
        "nominator_uid": int(nom_p["uid"]),
        "nominator_name": nom_p["name"],
        "target_uid": int(tgt_p["uid"]),
        "target_name": tgt_p["name"],
        "base_threshold": base_thr,
        "needed": needed,
        "votes_yes": [],
        "votes_no": [],
        "poll_id": "",
        "poll_msg_id": 0,
        "judge_override": "",
        "started_at": time.time(),
    }
    state["active_vote"] = vote_obj
    state.setdefault("public_log", []).append(
        f"⚖️ {nom_p['name']} номинирует #{tgt_p['seat']} {tgt_p['name']} (нужно ≥{needed} голосов для плахи)."
    )
    witch_note = (
        f"🧙 **Проклятие Ведьмы!** #{nom_p['seat']} {nom_p['name']} упал замертво прямо в момент выдвижения номинации!\n"
        if witch_killed
        else ""
    )
    return {
        "ok": True,
        "vote": vote_obj,
        "witch_killed": witch_killed,
        "witch_hooks": witch_hooks,
        "poll_question": f"⚖️ Казнить #{tgt_p['seat']} {tgt_p['name']}? (выдвинул {nom_p['name']}, нужно ≥{needed} гол.)",
        "poll_options": [VOTE_OPT_YES, VOTE_OPT_NO],
        "msg": f"{witch_note}Номинация на #{tgt_p['seat']} {tgt_p['name']} открыта (нужно ≥{needed} голосов).",
    }


def record_vote_choice(
    state: dict[str, Any],
    voter_uid: int,
    vote_yes: bool,
    *,
    retract: bool = False,
) -> dict[str, Any]:
    """Record or update a player's vote (from either Telegram Poll update OR chat text '+'/'-')."""
    av = state.get("active_vote")
    if not av:
        return {"ok": False, "msg": "Сейчас нет активного голосования."}
    vp = get_player(state, voter_uid)
    if not vp:
        return {"ok": False, "ignored": True, "msg": "Голосовать могут только игроки за столом."}
    uid = int(vp["uid"])
    yes_list: list[int] = [int(u) for u in (av.get("votes_yes") or []) if int(u) != uid]
    no_list: list[int] = [int(u) for u in (av.get("votes_no") or []) if int(u) != uid]

    if retract:
        av["votes_yes"] = yes_list
        av["votes_no"] = no_list
        return {"ok": True, "msg": f"{vp['name']} отозвал голос."}

    if vote_yes:
        if av.get("kind") == "execution":
            # Dead players can vote YES only if they still hold their single Ghost Vote Token!
            if not vp.get("alive") and not vp.get("ghost_vote"):
                av["votes_yes"] = yes_list
                av["votes_no"] = no_list
                return {"ok": False, "msg": f"💀 {vp['name']}, твой единственный призрачный жетон голоса уже потрачен!"}
            # Beggar can only vote if they have received a gifted ghost vote token!
            if vp.get("role_id") == "beggar" and vp.get("alive"):
                toks = int((state.get("beggar_tokens") or {}).get(str(uid), 0))
                if toks <= 0:
                    av["votes_yes"] = yes_list
                    av["votes_no"] = no_list
                    return {"ok": False, "msg": f"🥣 {vp['name']} (Попрошайка) может голосовать, только потратив подаренный мёртвым жетон!"}
        yes_list.append(uid)
    else:
        no_list.append(uid)

    av["votes_yes"] = yes_list
    av["votes_no"] = no_list
    return {"ok": True, "yes_count": len(yes_list), "msg": f"Голос {vp['name']}: {'ЗА' if vote_yes else 'ПРОТИВ'}."}


def apply_beggar_token_gift(state: dict[str, Any], dead_uid: int, beggar_query: str) -> dict[str, Any]:
    """Dead player gives their single Ghost Vote Token to Beggar -> Beggar privately learns dead player's alignment!"""
    dp = get_player(state, dead_uid)
    bp = find_player_by_query(state, beggar_query)
    if not dp or dp.get("alive"):
        return {"ok": False, "msg": "Отдать призрачный жетон Попрошайке может только мёртвый игрок."}
    if not dp.get("ghost_vote"):
        return {"ok": False, "msg": "У тебя уже нет жетона голоса."}
    if not bp or bp.get("role_id") != "beggar" or not bp.get("alive"):
        return {"ok": False, "msg": "Получатель должен быть живым Попрошайкой."}
    dp["ghost_vote"] = False
    b_uid = str(int(bp["uid"]))
    state.setdefault("beggar_tokens", {})[b_uid] = int((state.get("beggar_tokens") or {}).get(b_uid, 0)) + 1
    sober = is_sober_and_healthy(state, int(bp["uid"]))
    align = str(dp.get("alignment") or "good")
    shown_align = align if sober else ("evil" if align == "good" else "good")
    if not sober:
        record_abnormal_event(state, int(bp["uid"]), "beggar_poisoned")
    align_ru = "🔵 ДОБРЫЙ" if shown_align == "good" else "🔴 ЗЛОЙ"
    state.setdefault("public_log", []).append(f"🥣 Мёртвый {dp['name']} отдал свой жетон голоса Попрошайке {bp['name']}.")
    return {
        "ok": True,
        "dm_to_beggar": {"uid": int(bp["uid"]), "text": f"🥣 **Попрошайка:** {dp['name']} отдал тебе свой жетон голоса. Он — **{align_ru}**!"},
        "msg": f"{dp['name']} отдал призрачный жетон Попрошайке {bp['name']}.",
    }


def apply_judge_verdict(state: dict[str, Any], judge_uid: int, verdict: str) -> dict[str, Any]:
    """Judge once-per-game force execute or pardon on someone else's nomination."""
    jp = get_player(state, judge_uid)
    av = state.get("active_vote")
    if not jp or not jp.get("alive") or jp.get("role_id") != "judge":
        return {"ok": False, "msg": "Объявить приговор может только живой Судья."}
    if not av or av.get("kind") != "execution":
        return {"ok": False, "msg": "Судья действует только во время голосования по номинации на казнь."}
    if int(av.get("nominator_uid") or 0) == int(jp["uid"]):
        return {"ok": False, "msg": "Судья может вмешаться только в чужую номинацию!"}
    if is_once_used(state, "judge", int(jp["uid"])):
        return {"ok": False, "msg": "Судья уже использовал свой приговор в этой партии."}
    v = "execute" if str(verdict).lower() in ("execute", "казнить", "казнь", "виновен") else "pardon"
    mark_once_used(state, "judge", int(jp["uid"]))
    if not is_sober_and_healthy(state, int(jp["uid"])):
        record_abnormal_event(state, int(jp["uid"]), "judge_poisoned")
        return {"ok": True, "msg": f"⚖️ Судья {jp['name']} ударил молотком, но приговор не возымел силы!"}
    av["judge_override"] = v
    state.setdefault("public_log", []).append(f"🔨 Судья {jp['name']} вынес приговор: {'КАЗНИТЬ!' if v == 'execute' else 'ПОМИЛОВАТЬ!'}")
    return close_active_vote(state)


def close_active_vote(state: dict[str, Any]) -> dict[str, Any]:
    """Tally active vote (enforcing ghost tokens, Thief -1, Beggar token, Flowergirl tracking, Judge, Ties)."""
    av = state.get("active_vote")
    if not av:
        return {"ok": False, "msg": "Нет открытого голосования."}
    state["active_vote"] = None
    tgt_p = get_player(state, int(av["target_uid"]))
    yes_uids = [int(u) for u in (av.get("votes_yes") or [])]

    # Traveller Exile vote
    if av.get("kind") == "exile":
        needed = int(av.get("needed") or 1)
        total = len(yes_uids)
        if total >= needed and tgt_p:
            apply_death(state, int(tgt_p["uid"]), cause="exile")
            state.setdefault("public_log", []).append(
                f"🟣 Странник {tgt_p['name']} изгнан ({total}/{needed} голосов). Это НЕ считается казнью!"
            )
            return {"ok": True, "kind": "exile", "exiled": True, "votes": total, "needed": needed, "msg": f"Странник {tgt_p['name']} изгнан ({total} гол.)."}
        state.setdefault("public_log", []).append(f"🟣 Странник {tgt_p['name'] if tgt_p else '?'} остался в городе ({total}/{needed}).")
        return {"ok": True, "kind": "exile", "exiled": False, "votes": total, "needed": needed, "msg": f"Голосов не хватило ({total}/{needed}) — Странник остаётся."}

    # Execution nomination tally
    thief_uid = int(state.get("thief_negative_uid") or 0)
    effective_votes = 0
    voters_names: list[str] = []
    spent_ghosts: list[str] = []

    for uid in yes_uids:
        vp = get_player(state, uid)
        if not vp:
            continue
        # Record for Flowergirl (Demon voted today!)
        if uid not in state.setdefault("voted_today_uids", []):
            state["voted_today_uids"].append(uid)
        # Deduct dead Ghost Vote Token
        if not vp.get("alive"):
            if not vp.get("ghost_vote"):
                continue
            vp["ghost_vote"] = False
            spent_ghosts.append(vp["name"])
        elif vp.get("role_id") == "beggar":
            cur_bt = int((state.get("beggar_tokens") or {}).get(str(uid), 0))
            if cur_bt <= 0:
                continue
            state["beggar_tokens"][str(uid)] = cur_bt - 1

        weight = -1 if (thief_uid and uid == thief_uid) else 1
        effective_votes += weight
        voters_names.append(vp["name"])

    # Judge override?
    j_ov = str(av.get("judge_override") or "")
    if j_ov == "execute" and tgt_p:
        return execute_player(state, int(tgt_p["uid"]), cause="judge_execution")
    if j_ov == "pardon":
        state.setdefault("public_log", []).append(f"🔨 Судья помиловал {tgt_p['name'] if tgt_p else '?'}!")
        return {"ok": True, "kind": "execution", "on_block": False, "votes": effective_votes, "msg": "Судья помиловал кандидата."}

    base_thr = int(av.get("base_threshold") or 1)
    prev_block = state.get("on_the_block")
    tie_high = int(state.get("highest_tie_votes") or 0)
    if effective_votes < base_thr:
        msg = f"Голосование по {tgt_p['name'] if tgt_p else '?'}: {effective_votes} гол. (нужно ≥{base_thr}) — не хватает для плахи."
        state.setdefault("public_log", []).append(f"🗳 {msg}")
        return {"ok": True, "kind": "execution", "on_block": False, "votes": effective_votes, "spent_ghosts": spent_ghosts, "msg": msg}

    if prev_block:
        prev_v = int(prev_block.get("votes") or 0)
        if effective_votes > prev_v:
            state["on_the_block"] = {"uid": int(tgt_p["uid"]), "name": tgt_p["name"], "votes": effective_votes}
            state["highest_tie_votes"] = 0
            msg = f"⚔️ {tgt_p['name']} набрал {effective_votes} гол. (обошёл {prev_block['name']} с {prev_v}) — теперь на плахе {tgt_p['name']}!"
        elif effective_votes == prev_v:
            state["on_the_block"] = None
            state["highest_tie_votes"] = max(tie_high, effective_votes)
            msg = f"⚖️ НИЧЬЯ ({effective_votes} vs {prev_v})! Никто не на плахе — чтобы перебить ничью, нужно >{state['highest_tie_votes']} гол."
        else:
            msg = f"🗳 {tgt_p['name']} набрал {effective_votes} гол., но на плахе остаётся {prev_block['name']} ({prev_v} гол.)."
    elif tie_high > 0 and effective_votes <= tie_high:
        msg = f"⚖️ {tgt_p['name']} набрал {effective_votes} гол., но не перебил сегодняшнюю ничью ({tie_high} гол.) — никто не на плахе."
    else:
        state["on_the_block"] = {"uid": int(tgt_p["uid"]), "name": tgt_p["name"], "votes": effective_votes}
        state["highest_tie_votes"] = 0
        msg = f"⚔️ {tgt_p['name']} набрал {effective_votes} гол. (порог {base_thr}) — отправляется на плаху!"

    state.setdefault("public_log", []).append(msg)
    return {
        "ok": True,
        "kind": "execution",
        "votes": effective_votes,
        "voters": voters_names,
        "spent_ghosts": spent_ghosts,
        "on_the_block": state.get("on_the_block"),
        "msg": msg,
    }


def execute_player(state: dict[str, Any], target_uid: int, *, cause: str = "execution", use_scapegoat: bool = False) -> dict[str, Any]:
    """Execute the player on the block (supporting Scapegoat substitution & Evil Twin / Klutz / Barber / Sweetheart)."""
    tp = get_player(state, target_uid)
    if not tp:
        return {"ok": False, "msg": "Кандидат на казнь не найден."}
    actual_uid = int(tp["uid"])
    if use_scapegoat:
        sg = next(
            (p for p in (state.get("players") or [])
             if p.get("alive") and p.get("role_id") == "scapegoat"
             and p.get("alignment") == tp.get("alignment") and int(p["uid"]) != actual_uid),
            None,
        )
        if sg:
            actual_uid = int(sg["uid"])
            tp = sg
            cause = "scapegoat_execution"
    res = apply_death(state, actual_uid, cause=cause)
    state["executed_today_uid"] = actual_uid
    state["executed_today_reason"] = cause
    state["on_the_block"] = None
    state["nominations_open"] = False
    state.setdefault("public_log", []).append(f"🪓 Казнён: #{tp['seat']} {tp['name']}!")
    win = check_win_condition(state, executed_uid=actual_uid)
    return {
        "ok": True,
        "executed_uid": actual_uid,
        "executed_name": tp["name"],
        "hooks": res.get("hooks") or [],
        "winner": win,
        "msg": f"Казнён #{tp['seat']} {tp['name']}!" + (f" {win['reason']}" if win else ""),
    }


def end_day_dusk(state: dict[str, Any]) -> dict[str, Any]:
    """Close Day at Dusk: execute nominee on the block (if any), check Vortox no-execution win, prepare Other Night."""
    if state.get("phase") != "day":
        return {"ok": False, "msg": "Сейчас не день."}
    if state.get("active_vote"):
        close_active_vote(state)

    exec_res = None
    block = state.get("on_the_block")
    if block and not int(state.get("executed_today_uid") or 0):
        exec_res = execute_player(state, int(block["uid"]), cause="execution")
        if exec_res.get("winner"):
            return {"ok": True, "executed": exec_res, "winner": exec_res["winner"], "go_to_night": False}

    # Check if Klutz died during execution and still needs to pick before night!
    if int(state.get("klutz_pending_uid") or 0) > 0:
        kp = get_player(state, int(state["klutz_pending_uid"]))
        return {
            "ok": True,
            "executed": exec_res,
            "klutz_pending": True,
            "go_to_night": False,
            "msg": f"Сначала Растяпа ({kp['name'] if kp else '?'}) обязан публично выбрать живого игрока!",
        }

    # Vortox Dusk check (if no execution happened today -> Evil wins!)
    win = check_win_condition(state, is_dusk=True)
    if win:
        return {"ok": True, "executed": exec_res, "winner": win, "go_to_night": False}

    return {"ok": True, "executed": exec_res, "winner": None, "go_to_night": True}


def prepare_whisper(state: dict[str, Any], sender_uid: int, target_query: str, message_text: str) -> dict[str, Any]:
    """Validate and package a daytime private whisper relayed via Slavik DM with a public group observation note."""
    if state.get("phase") != "day":
        return {"ok": False, "msg": "Шептаться можно только днём!"}
    sp = get_player(state, sender_uid)
    tp = find_player_by_query(state, target_query)
    if not sp:
        return {"ok": False, "msg": "Ты не участвуешь в этой партии."}
    if not tp or int(tp["uid"]) == int(sp["uid"]):
        return {"ok": False, "msg": f"Игрок «{target_query}» не найден за столом."}
    body = (message_text or "").strip()[:600]
    if not body:
        return {"ok": False, "msg": "Пустой шёпот — напиши текст после имени игрока."}
    return {
        "ok": True,
        "dm_to_target": {
            "uid": int(tp["uid"]),
            "text": f"🤫 **Шёпот от #{sp['seat']} {sp['name']}** (День {state.get('day_num')}):\n«{body}»\n\n_(Ответить: `шепот {sp['seat']}: твой текст`)_",
        },
        "group_notice": f"👀 #{sp['seat']} {sp['name']} и #{tp['seat']} {tp['name']} отошли пошептаться у Башни...",
        "msg": f"Шёпот доставлен игроку #{tp['seat']} {tp['name']}.",
    }
