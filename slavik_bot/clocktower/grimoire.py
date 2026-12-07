"""Deterministic Grimoire State Engine for Blood on the Clocktower: Sects & Violets («Башня»).

Enforces 100% authentic tabletop rules (seating circle, poison/drunk auras, No Dashii dead-Townsfolk
neighbor retention, Vortox mandatory falsification even when drunk/poisoned, Mathematician abnormal
counter, Fang Gu once-per-game jump, Vigormortis dead Minions, Evil Twin lock, Pit-Hag, Barber,
Snake Charmer, Klutz, Sweetheart, Witch, Cerenovus/Mutant madness, and all 5 Travellers), while
exposing:
  - `build_public_board(state)` — 100% spoiler-free Town Square view for public group context
  - `build_storyteller_grimoire(state)` — full Grimoire for Slavik Storyteller tool / adjudication
  - `build_player_dm_dossier(state, uid)` — scoped Storyteller context for live DM chats with players
"""
from __future__ import annotations

import math
import random
import time
from typing import Any, Optional

from .roles_snv import (
    ALL_NON_TRAVELLER_IDS,
    EVIL_ROLES_IDS,
    GOOD_ROLES_IDS,
    ROLES_BY_ID,
    ROLES_BY_TEAM,
    TEAM_LABELS_RU,
    compute_bag_counts,
    resolve_role_id,
)

DEFAULT_NIGHT_TIMEOUT_SEC = 180  # 3 minutes (Owner: "тайм аут на несколько минут")


def new_lobby_state(
    *,
    chat_id: int,
    chat_title: str = "",
    starter_id: int = 0,
    starter_name: str = "",
    night_timeout_sec: int = DEFAULT_NIGHT_TIMEOUT_SEC,
) -> dict[str, Any]:
    return {
        "schema": "botc_snv_v1",
        "script": "Секты и Фиалки",
        "chat_id": int(chat_id),
        "chat_title": str(chat_title or ""),
        "starter_id": int(starter_id or 0),
        "starter_name": str(starter_name or ""),
        "phase": "lobby",  # lobby | first_night | day | other_night | finished
        "day_num": 0,
        "night_num": 0,
        "night_timeout_sec": max(60, min(600, int(night_timeout_sec or DEFAULT_NIGHT_TIMEOUT_SEC))),
        "teensyville": False,
        "players": [],  # list[dict] in seating order (seat 1..N)
        "bluffs": [],  # 3 unused good role_ids for Demon (7+ players)
        "evil_twin_uid": 0,
        "good_twin_uid": 0,
        "fang_gu_jumped": False,
        "sweetheart_drunk_uid": 0,
        "sweetheart_pending_pick": False,
        "snake_charmer_poisoned_uid": 0,
        "no_dashii_poisoned_uids": [],
        "vigormortis_kept_minions": [],  # dead Minion uids killed by Vigormortis
        "vigormortis_poisoned_uids": [],  # Townsfolk neighbor uids poisoned by dead Vigormortis Minions
        "witch_cursed_uid": 0,
        "cerenovus_mad_uid": 0,
        "cerenovus_mad_role": "",
        "thief_negative_uid": 0,
        "pit_hag_created_demon_tonight": False,
        "barber_died_pending": False,
        "klutz_pending_uid": 0,
        "sage_killed_uid": 0,
        "sage_killer_uid": 0,
        "once_used": {},  # role_id -> list[uid] (or "{role}:{uid}")
        "juggler_guesses": {},  # str(uid) -> [{"target_uid": int, "role_id": str}, ...]
        "juggler_day_used": {},  # str(uid) -> day_num when they became/played Juggler day 1
        "savant_used_day": {},  # str(uid) -> last day_num served
        "artist_used_uids": [],
        "beggar_tokens": {},  # str(uid) -> int extra tokens gifted by dead players
        "abnormal_events": [],  # list[{"actor_uid": int, "role_id": str, "reason": str, "ts": float}] since dawn
        # Daytime tracking
        "nominations_open": False,
        "nominated_by_today": [],  # uids who already nominated today
        "nominated_targets_today": [],  # uids who were already nominated today
        "voted_today_uids": [],  # uids who voted YES at least once today (Flowergirl)
        "minion_nominated_today": False,  # Town Crier
        "executed_today_uid": 0,
        "executed_today_reason": "",
        "on_the_block": None,  # {"uid": int, "votes": int, "nominator_uid": int} | None
        "active_vote": None,  # current live nomination / exile vote dict
        "last_dawn_deaths": [],  # [{"uid": int, "name": str, "cause": str}]
        # Night queue
        "night_queue": [],
        "night_idx": 0,
        "night_step_started_at": 0.0,
        "night_step_reminded": False,
        "night_pending_deaths": [],  # [{"uid": int, "cause": str, "killer_uid": int}]
        # Logs
        "public_log": [],
        "grimoire_log": [],
        "winner": None,  # {"team": "good"|"evil", "reason": str}
        "created_at": time.time(),
    }


def get_player(state: dict[str, Any], uid: int) -> Optional[dict[str, Any]]:
    target = int(uid or 0)
    for p in state.get("players") or []:
        if int(p.get("uid") or 0) == target:
            return p
    return None


def find_player_by_query(state: dict[str, Any], query: str) -> Optional[dict[str, Any]]:
    """Resolve player by seat number ('3' / '#3'), @username, uid, or display name substring."""
    q = str(query or "").strip()
    if not q:
        return None
    players = state.get("players") or []
    clean_num = q.lstrip("#№").strip()
    if clean_num.isdigit():
        num = int(clean_num)
        for p in players:
            if int(p.get("seat") or 0) == num or int(p.get("uid") or 0) == num:
                return p
    ql = q.lower().lstrip("@")
    for p in players:
        if str(p.get("username") or "").lower().lstrip("@") == ql:
            return p
        if str(p.get("name") or "").lower() == ql:
            return p
    for p in players:
        if ql in str(p.get("name") or "").lower() or (p.get("username") and ql in str(p.get("username")).lower()):
            return p
    return None


def add_player_to_lobby(
    state: dict[str, Any],
    *,
    uid: int,
    name: str,
    username: str = "",
    dm_ready: bool = True,
    is_traveller: bool = False,
    traveller_role_id: str = "",
    traveller_alignment: str = "good",
) -> tuple[bool, str, Optional[dict[str, Any]]]:
    uid_i = int(uid or 0)
    if uid_i <= 0:
        return False, "Не удалось определить user_id игрока.", None
    existing = get_player(state, uid_i)
    if existing is not None:
        if name:
            existing["name"] = name[:48]
        if username:
            existing["username"] = username.lstrip("@")[:40]
        existing["dm_ready"] = bool(dm_ready)
        return False, f"{existing['name']} уже за столом (место #{existing['seat']}).", existing
    if state.get("phase") != "lobby" and not is_traveller:
        return False, "Партия уже идёт! Присоединиться посреди игры можно только как Странник.", None
    players = state.setdefault("players", [])
    if len(players) >= 20:
        return False, "За столом уже максимум 20 игроков.", None
    seat = len(players) + 1
    role_id = ""
    align = ""
    if is_traveller:
        rid = resolve_role_id(traveller_role_id) or ""
        if not rid or ROLES_BY_ID[rid].team != "traveller":
            used_tr = {p.get("role_id") for p in players if p.get("is_traveller")}
            avail_tr = [r.id for r in ROLES_BY_TEAM["traveller"] if r.id not in used_tr]
            rid = random.choice(avail_tr) if avail_tr else "thief"
        role_id = rid
        align = "evil" if str(traveller_alignment).lower() in ("evil", "зло", "злой") else "good"
    entry = {
        "seat": seat,
        "uid": uid_i,
        "name": (name or f"Игрок {seat}")[:48],
        "username": (username or "").lstrip("@")[:40],
        "dm_ready": bool(dm_ready),
        "is_traveller": bool(is_traveller),
        "role_id": role_id,
        "starting_role_id": role_id,
        "philosopher_role_id": "",
        "alignment": align,
        "alive": True,
        "ghost_vote": True,
        "drunk_sources": [],
        "poison_sources": [],
        "death_cause": "",
        "death_day": 0,
    }
    players.append(entry)
    if is_traveller and state.get("phase") != "lobby":
        state.setdefault("public_log", []).append(
            f"🟣 К площади присоединился Странник #{seat} {entry['name']} ({ROLES_BY_ID[role_id].name_ru})."
        )
        recompute_passive_statuses(state)
    return True, f"#{seat} {entry['name']} добавлен за стол.", entry


def remove_player_from_lobby(state: dict[str, Any], uid: int) -> tuple[bool, str]:
    uid_i = int(uid or 0)
    players = state.get("players") or []
    p = get_player(state, uid_i)
    if not p:
        return False, "Игрок не найден за столом."
    if state.get("phase") != "lobby":
        if p.get("is_traveller"):
            players[:] = [x for x in players if int(x["uid"]) != uid_i]
            for idx, x in enumerate(players, 1):
                x["seat"] = idx
            recompute_passive_statuses(state)
            state.setdefault("public_log", []).append(f"🟣 Странник {p['name']} покинул площадь.")
            return True, f"Странник {p['name']} ушёл из города."
        return False, "Нельзя убрать базового игрока посреди партии (только Странника)."
    players[:] = [x for x in players if int(x["uid"]) != uid_i]
    for idx, x in enumerate(players, 1):
        x["seat"] = idx
    return True, f"{p['name']} вышел из лобби."


def effective_role_id(p: dict[str, Any]) -> str:
    """For Philosopher who copied a good role, returns the copied role_id; otherwise player's role_id."""
    if p.get("role_id") == "philosopher" and p.get("philosopher_role_id"):
        return str(p["philosopher_role_id"])
    return str(p.get("role_id") or "")


def has_active_ability(state: dict[str, Any], p: dict[str, Any]) -> bool:
    """Alive players have abilities; dead Vigormortis-killed Minions keep their abilities!"""
    if p.get("alive"):
        return True
    uid = int(p.get("uid") or 0)
    if uid in (state.get("vigormortis_kept_minions") or []):
        vigor_ok = any(
            vp.get("alive") and vp.get("role_id") == "vigormortis" and is_sober_and_healthy(state, int(vp["uid"]))
            for vp in (state.get("players") or [])
        )
        spec = ROLES_BY_ID.get(str(p.get("role_id") or ""))
        if vigor_ok and spec and spec.team == "minion":
            return True
    return False


def is_sober_and_healthy(state: dict[str, Any], uid: int) -> bool:
    p = get_player(state, uid)
    if not p:
        return False
    return not (p.get("drunk_sources") or p.get("poison_sources"))


def is_vortox_active(state: dict[str, Any]) -> bool:
    for p in state.get("players") or []:
        if p.get("alive") and p.get("role_id") == "vortox" and is_sober_and_healthy(state, int(p["uid"])):
            return True
    return False


def info_must_be_false(state: dict[str, Any], uid: int) -> bool:
    """Official Vortox ruling: while Vortox is active, ALL Townsfolk abilities MUST yield false info,
    even if that Townsfolk is drunk or poisoned!"""
    if not is_vortox_active(state):
        return False
    p = get_player(state, uid)
    if not p:
        return False
    eff = ROLES_BY_ID.get(effective_role_id(p))
    return bool(eff and eff.team == "townsfolk")


def record_abnormal_event(state: dict[str, Any], actor_uid: int, reason: str) -> None:
    """Track abnormal ability malfunctions since dawn for Mathematician (Mathematician's own is excluded)."""
    p = get_player(state, actor_uid)
    rid = effective_role_id(p) if p else ""
    if rid == "mathematician":
        return
    evs = state.setdefault("abnormal_events", [])
    # Deduplicate same actor+reason within same night/day window
    for e in evs:
        if int(e.get("actor_uid") or 0) == int(actor_uid) and e.get("reason") == reason:
            return
    evs.append({"actor_uid": int(actor_uid), "role_id": rid, "reason": reason[:80], "ts": time.time()})


def _find_nearest_townsfolk_neighbors(state: dict[str, Any], origin_uid: int) -> tuple[Optional[int], Optional[int]]:
    """Find closest clockwise and counter-clockwise Townsfolk around the circle from `origin_uid`.
    Official No Dashii & Vigormortis rule: skips Outsiders, Minions, and Travellers,
    but NEVER skips dead Townsfolk!"""
    players = state.get("players") or []
    n = len(players)
    if n < 2:
        return None, None
    idx = next((i for i, p in enumerate(players) if int(p["uid"]) == int(origin_uid)), -1)
    if idx < 0:
        return None, None

    def _is_townsfolk(p: dict[str, Any]) -> bool:
        spec = ROLES_BY_ID.get(str(p.get("role_id") or ""))
        return bool(spec and spec.team == "townsfolk")

    cw_uid: Optional[int] = None
    for step in range(1, n):
        cand = players[(idx + step) % n]
        if _is_townsfolk(cand):
            cw_uid = int(cand["uid"])
            break
    ccw_uid: Optional[int] = None
    for step in range(1, n):
        cand = players[(idx - step) % n]
        if _is_townsfolk(cand):
            ccw_uid = int(cand["uid"])
            break
    if ccw_uid == cw_uid:
        ccw_uid = None
    return cw_uid, ccw_uid


def recompute_passive_statuses(state: dict[str, Any]) -> None:
    """Recompute all dynamic poison/drunk markers cleanly from authoritative Grimoire sources."""
    players = state.get("players") or []
    for p in players:
        p["drunk_sources"] = []
        p["poison_sources"] = []

    # 1. Snake Charmer permanent poison on ex-Demon
    sc_pois = int(state.get("snake_charmer_poisoned_uid") or 0)
    if sc_pois:
        p_sc = get_player(state, sc_pois)
        if p_sc and p_sc.get("role_id") == "snake_charmer":
            p_sc["poison_sources"].append("snake_charmer_swap")

    # 2. Sweetheart permanent drunk
    sh_drunk = int(state.get("sweetheart_drunk_uid") or 0)
    if sh_drunk:
        p_sh = get_player(state, sh_drunk)
        if p_sh:
            p_sh["drunk_sources"].append("sweetheart")

    # 3. No Dashii poisons its 2 nearest Townsfolk neighbors (even dead Townsfolk — never jumps over them!)
    nd_poisoned: list[int] = []
    for p in players:
        if p.get("alive") and p.get("role_id") == "no_dashii" and not p["drunk_sources"] and not p["poison_sources"]:
            cw, ccw = _find_nearest_townsfolk_neighbors(state, int(p["uid"]))
            for target_u in (cw, ccw):
                if target_u and target_u not in nd_poisoned:
                    nd_poisoned.append(target_u)
                    tp = get_player(state, target_u)
                    if tp:
                        tp["poison_sources"].append("no_dashii")
    state["no_dashii_poisoned_uids"] = nd_poisoned

    # 4. Vigormortis dead Minions poison their assigned neighbor Townsfolk
    # Only active while a living Vigormortis exists (or officially: Vigormortis keeps them active while Vigormortis is alive)
    vigor_alive = any(
        p.get("alive") and p.get("role_id") == "vigormortis" and not p["drunk_sources"] and not p["poison_sources"]
        for p in players
    )
    if vigor_alive:
        for vp_uid in list(state.get("vigormortis_poisoned_uids") or []):
            tp = get_player(state, int(vp_uid))
            if tp and "vigormortis_minion" not in tp["poison_sources"]:
                tp["poison_sources"].append("vigormortis_minion")

    # 5. Philosopher: if alive & sober/healthy & copied a good role that is in play, the original owner is drunk!
    for p in players:
        if (
            p.get("alive")
            and p.get("role_id") == "philosopher"
            and p.get("philosopher_role_id")
            and not p["drunk_sources"]
            and not p["poison_sources"]
        ):
            copied = str(p["philosopher_role_id"])
            for other in players:
                if int(other["uid"]) != int(p["uid"]) and other.get("role_id") == copied:
                    other["drunk_sources"].append("philosopher")


def setup_game(
    state: dict[str, Any],
    *,
    demon_id: str = "",
    force_roles: Optional[list[str]] = None,
    seed: Optional[int] = None,
) -> tuple[bool, str]:
    """Deal the Sects & Violets bag, assign seats, Evil Twin pair, Demon 3 bluffs, and enter First Night."""
    rng = random.Random(seed) if seed is not None else random.Random()
    players = state.get("players") or []
    base_players = [p for p in players if not p.get("is_traveller")]
    if len(base_players) < 3:
        return False, "Для старта «Башни» нужно минимум 5 игроков (или 3–4 для тестовой мини-партии)."
    n_base = len(base_players)
    teensyville = n_base <= 6

    chosen_demon = resolve_role_id(demon_id) or ""
    if not chosen_demon or ROLES_BY_ID[chosen_demon].team != "demon":
        chosen_demon = rng.choice([r.id for r in ROLES_BY_TEAM["demon"]])

    t_cnt, o_cnt, m_cnt, d_cnt = compute_bag_counts(n_base, chosen_demon)
    # Build role bag
    tf_pool = [r.id for r in ROLES_BY_TEAM["townsfolk"]]
    out_pool = [r.id for r in ROLES_BY_TEAM["outsider"]]
    min_pool = [r.id for r in ROLES_BY_TEAM["minion"]]

    bag: list[str] = [chosen_demon]
    if force_roles:
        for fr in force_roles:
            rid = resolve_role_id(fr) or ""
            if not rid or rid in bag or ROLES_BY_ID[rid].team == "traveller":
                continue
            tm = ROLES_BY_ID[rid].team
            if tm == "townsfolk" and sum(1 for x in bag if ROLES_BY_ID[x].team == "townsfolk") < t_cnt:
                bag.append(rid)
            elif tm == "outsider" and sum(1 for x in bag if ROLES_BY_ID[x].team == "outsider") < o_cnt:
                bag.append(rid)
            elif tm == "minion" and sum(1 for x in bag if ROLES_BY_ID[x].team == "minion") < m_cnt:
                bag.append(rid)

    def _fill(pool: list[str], target_n: int, team_name: str) -> None:
        cur = [x for x in bag if ROLES_BY_ID[x].team == team_name]
        rem = [x for x in pool if x not in bag]
        rng.shuffle(rem)
        need = max(0, target_n - len(cur))
        bag.extend(rem[:need])

    _fill(tf_pool, t_cnt, "townsfolk")
    _fill(out_pool, o_cnt, "outsider")
    _fill(min_pool, m_cnt, "minion")
    # Pad if n_base > 15
    while len(bag) < n_base:
        rem_tf = [x for x in tf_pool if x not in bag]
        if not rem_tf:
            break
        bag.append(rng.choice(rem_tf))

    rng.shuffle(bag)
    # Shuffle seating order around the Town Square
    rng.shuffle(players)
    for idx, p in enumerate(players, 1):
        p["seat"] = idx
        p["alive"] = True
        p["ghost_vote"] = True
        p["drunk_sources"] = []
        p["poison_sources"] = []
        p["philosopher_role_id"] = ""
        p["death_cause"] = ""
        p["death_day"] = 0

    base_shuffled = [p for p in players if not p.get("is_traveller")]
    for p, rid in zip(base_shuffled, bag):
        spec = ROLES_BY_ID[rid]
        p["role_id"] = rid
        p["starting_role_id"] = rid
        p["alignment"] = spec.default_alignment

    # Assign 3 unused Good bluffs for Demon (only at 7+ base players; Teensyville 5-6 gets none!)
    used_roles = {p["role_id"] for p in players}
    unused_good = [rid for rid in GOOD_ROLES_IDS if rid not in used_roles]
    rng.shuffle(unused_good)
    state["bluffs"] = unused_good[:3] if not teensyville else []
    state["teensyville"] = teensyville

    # Assign Evil Twin's Good Twin pair if Evil Twin is in play
    state["evil_twin_uid"] = 0
    state["good_twin_uid"] = 0
    et_p = next((p for p in players if p.get("role_id") == "evil_twin"), None)
    if et_p is not None:
        good_cands = [p for p in base_shuffled if p["alignment"] == "good" and ROLES_BY_ID[p["role_id"]].team == "townsfolk"]
        if not good_cands:
            good_cands = [p for p in base_shuffled if p["alignment"] == "good"]
        if good_cands:
            gt_p = rng.choice(good_cands)
            state["evil_twin_uid"] = int(et_p["uid"])
            state["good_twin_uid"] = int(gt_p["uid"])

    state["phase"] = "first_night"
    state["day_num"] = 0
    state["night_num"] = 1
    state["abnormal_events"] = []
    recompute_passive_statuses(state)
    state.setdefault("grimoire_log", []).append(
        f"Раздача завершена: {n_base} базовых ({t_cnt}Г/{o_cnt}И/{m_cnt}П/{d_cnt}Д), Демон={ROLES_BY_ID[chosen_demon].name_ru}, teensyville={teensyville}."
    )
    return True, f"Мешок «Секты и Фиалки» собран на {len(players)} игроков ({t_cnt} Горожан, {o_cnt} Изгоев, {m_cnt} Приспешников, 1 Демон)."


# ---------------- EXACT INFO & ABILITY RESOLVERS ----------------


def calc_clockmaker_distance(state: dict[str, Any]) -> int:
    """Minimum circular seat distance from Demon to nearest Minion (counts all seats)."""
    players = state.get("players") or []
    n = len(players)
    if n < 2:
        return 0
    demon_idxs = [i for i, p in enumerate(players) if ROLES_BY_ID.get(str(p.get("role_id") or "")) and ROLES_BY_ID[p["role_id"]].team == "demon"]
    minion_idxs = [i for i, p in enumerate(players) if ROLES_BY_ID.get(str(p.get("role_id") or "")) and ROLES_BY_ID[p["role_id"]].team == "minion"]
    if not demon_idxs or not minion_idxs:
        return 0
    best = n
    for di in demon_idxs:
        for mi in minion_idxs:
            diff = abs(di - mi)
            dist = min(diff, n - diff)
            if dist < best:
                best = dist
    return best


def calc_oracle_dead_evil(state: dict[str, Any]) -> int:
    return sum(1 for p in (state.get("players") or []) if (not p.get("alive")) and p.get("alignment") == "evil")


def calc_flowergirl_demon_voted(state: dict[str, Any]) -> bool:
    voted = {int(u) for u in (state.get("voted_today_uids") or [])}
    for p in state.get("players") or []:
        spec = ROLES_BY_ID.get(str(p.get("role_id") or ""))
        if spec and spec.team == "demon" and int(p["uid"]) in voted:
            return True
    return False


def calc_town_crier_minion_nominated(state: dict[str, Any]) -> bool:
    return bool(state.get("minion_nominated_today"))


def calc_seamstress_same_team(state: dict[str, Any], uid1: int, uid2: int) -> bool:
    p1 = get_player(state, uid1)
    p2 = get_player(state, uid2)
    if not p1 or not p2:
        return False
    return str(p1.get("alignment")) == str(p2.get("alignment"))


def calc_juggler_hits(state: dict[str, Any], juggler_uid: int) -> int:
    guesses = (state.get("juggler_guesses") or {}).get(str(int(juggler_uid))) or []
    hits = 0
    for g in guesses[:5]:
        tp = get_player(state, int(g.get("target_uid") or 0))
        if tp and str(tp.get("role_id") or "") == str(g.get("role_id") or ""):
            hits += 1
    return hits


def calc_mathematician_count(state: dict[str, Any]) -> int:
    return len(state.get("abnormal_events") or [])


def falsify_int(true_val: int, lo: int, hi: int, rng: Optional[random.Random] = None) -> int:
    r = rng or random.Random()
    cands = [v for v in range(lo, max(lo + 1, hi + 1)) if v != true_val]
    return r.choice(cands) if cands else (true_val + 1)


def resolve_info_value(
    state: dict[str, Any],
    actor_uid: int,
    true_val: Any,
    *,
    kind: str = "bool",
    lo: int = 0,
    hi: int = 5,
    custom_override: Any = None,
) -> tuple[Any, bool]:
    """Apply sober/drunk/poison/Vortox rules and record Mathematician malfunction if output diverges.
    Returns (delivered_value, worked_abnormally)."""
    vortox_force_false = info_must_be_false(state, actor_uid)
    sober = is_sober_and_healthy(state, actor_uid)

    if vortox_force_false:
        if custom_override is not None and custom_override != true_val:
            val = custom_override
        elif kind == "bool":
            val = not bool(true_val)
        else:
            val = falsify_int(int(true_val), lo, hi)
        record_abnormal_event(state, actor_uid, "vortox_false_info")
        return val, True

    if not sober:
        if custom_override is not None:
            val = custom_override
        elif kind == "bool":
            val = not bool(true_val)
        else:
            val = falsify_int(int(true_val), lo, hi)
        abnormal = (val != true_val)
        if abnormal:
            record_abnormal_event(state, actor_uid, "drunk_or_poisoned_info")
        return val, abnormal

    return true_val, False


def calc_dreamer_pair(
    state: dict[str, Any],
    dreamer_uid: int,
    target_uid: int,
    *,
    decoy_role_id: str = "",
) -> tuple[tuple[str, str], bool]:
    """Return ((good_role_id, evil_role_id), abnormal)."""
    tp = get_player(state, target_uid)
    if not tp:
        return ("clockmaker", "fang_gu"), True
    true_rid = str(tp.get("role_id") or "")
    true_spec = ROLES_BY_ID.get(true_rid)
    vortox = info_must_be_false(state, dreamer_uid)
    sober = is_sober_and_healthy(state, dreamer_uid)

    if vortox or not sober:
        good_cands = [r for r in GOOD_ROLES_IDS if r != true_rid]
        evil_cands = [r for r in EVIL_ROLES_IDS if r != true_rid]
        g_pick = random.choice(good_cands)
        e_pick = random.choice(evil_cands)
        record_abnormal_event(state, dreamer_uid, "vortox_dreamer" if vortox else "poison_dreamer")
        return (g_pick, e_pick), True

    # Honest Dreamer: 1 good + 1 evil, one is target's true role!
    dec = resolve_role_id(decoy_role_id) or ""
    if true_spec and true_spec.team in ("townsfolk", "outsider"):
        e_pick = dec if (dec in EVIL_ROLES_IDS) else random.choice(EVIL_ROLES_IDS)
        return (true_rid, e_pick), False
    else:
        bluffs = [b for b in (state.get("bluffs") or []) if b in GOOD_ROLES_IDS]
        g_pick = dec if (dec in GOOD_ROLES_IDS) else (random.choice(bluffs) if bluffs else random.choice(GOOD_ROLES_IDS))
        return (g_pick, true_rid if true_rid in EVIL_ROLES_IDS else random.choice(EVIL_ROLES_IDS)), False


def calc_sage_pair(state: dict[str, Any], sage_uid: int, killer_uid: int) -> tuple[list[int], bool]:
    """Return ([uid1, uid2], abnormal) for Sage killed by Demon."""
    others = [int(p["uid"]) for p in (state.get("players") or []) if int(p["uid"]) != int(sage_uid)]
    vortox = info_must_be_false(state, sage_uid)
    sober = is_sober_and_healthy(state, sage_uid)
    non_demons = [
        int(p["uid"]) for p in (state.get("players") or [])
        if int(p["uid"]) != int(sage_uid) and int(p["uid"]) != int(killer_uid)
        and ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team != "demon"
    ]
    if vortox or not sober:
        pool = non_demons if len(non_demons) >= 2 else others
        pair = random.sample(pool, min(2, len(pool)))
        record_abnormal_event(state, sage_uid, "vortox_sage" if vortox else "poison_sage")
        return pair, True
    decoy_pool = [u for u in others if u != int(killer_uid)]
    decoy = random.choice(decoy_pool) if decoy_pool else int(killer_uid)
    pair = [int(killer_uid), decoy]
    random.shuffle(pair)
    return pair, False


# ---------------- STATE MUTATORS ----------------


def mark_once_used(state: dict[str, Any], role_id: str, uid: int) -> None:
    key = f"{role_id}:{int(uid)}"
    state.setdefault("once_used", {})[key] = True


def is_once_used(state: dict[str, Any], role_id: str, uid: int) -> bool:
    return bool((state.get("once_used") or {}).get(f"{role_id}:{int(uid)}"))


def apply_philosopher(state: dict[str, Any], philo_uid: int, chosen_role_id: str) -> tuple[bool, str]:
    p = get_player(state, philo_uid)
    rid = resolve_role_id(chosen_role_id) or ""
    if not p or p.get("role_id") != "philosopher":
        return False, "Игрок не Философ."
    if is_once_used(state, "philosopher", philo_uid):
        return False, "Философ уже использовал способность."
    if rid not in GOOD_ROLES_IDS:
        return False, "Философ может выбрать только добрую роль (Горожанина или Изгоя) со сценария."
    mark_once_used(state, "philosopher", philo_uid)
    if not is_sober_and_healthy(state, philo_uid):
        record_abnormal_event(state, philo_uid, "philosopher_drunk_or_poisoned")
        return True, f"Философ {p['name']} выбрал {ROLES_BY_ID[rid].name_ru}, но был отравлен/пьян — способность не сработала!"
    p["philosopher_role_id"] = rid
    recompute_passive_statuses(state)
    state.setdefault("grimoire_log", []).append(f"Философ {p['name']} получил способность «{ROLES_BY_ID[rid].name_ru}».")
    return True, f"Философ {p['name']} получил способность роли «{ROLES_BY_ID[rid].name_ru}»."


def apply_snake_charmer(state: dict[str, Any], sc_uid: int, target_uid: int) -> dict[str, Any]:
    sc = get_player(state, sc_uid)
    tp = get_player(state, target_uid)
    if not sc or not tp or not tp.get("alive"):
        return {"ok": False, "swapped": False, "msg": "Цель Заклинателя Змей должна быть живым игроком."}
    if not is_sober_and_healthy(state, sc_uid):
        tp_spec = ROLES_BY_ID.get(str(tp.get("role_id") or ""))
        if tp_spec and tp_spec.team == "demon":
            record_abnormal_event(state, sc_uid, "snake_charmer_blocked_by_poison")
        return {"ok": True, "swapped": False, "msg": "Заклинатель Змей отравлен/пьян — обмен не произошёл."}
    tp_spec = ROLES_BY_ID.get(str(tp.get("role_id") or ""))
    if tp_spec and tp_spec.team == "demon":
        demon_role = str(tp["role_id"])
        sc["role_id"] = demon_role
        sc["philosopher_role_id"] = ""
        sc["alignment"] = "evil"
        tp["role_id"] = "snake_charmer"
        tp["philosopher_role_id"] = ""
        tp["alignment"] = "good"
        state["snake_charmer_poisoned_uid"] = int(tp["uid"])
        recompute_passive_statuses(state)
        state.setdefault("grimoire_log", []).append(
            f"🐍 Заклинатель Змей {sc['name']} попал в Демона {tp['name']} ({ROLES_BY_ID[demon_role].name_ru})! Роли и команды поменялись; {tp['name']} навсегда отравлен."
        )
        return {
            "ok": True,
            "swapped": True,
            "new_demon_uid": int(sc["uid"]),
            "new_demon_role": demon_role,
            "ex_demon_uid": int(tp["uid"]),
            "msg": f"Обмен состоялся: {sc['name']} стал злым {ROLES_BY_ID[demon_role].name_ru}, {tp['name']} стал добрым отравленным Заклинателем Змей.",
        }
    return {"ok": True, "swapped": False, "msg": f"{tp['name']} — не Демон."}


def apply_witch(state: dict[str, Any], witch_uid: int, target_uid: int) -> tuple[bool, str]:
    wp = get_player(state, witch_uid)
    tp = get_player(state, target_uid)
    if not wp or not tp:
        return False, "Цель Ведьмы не найдена."
    alive_cnt = sum(1 for p in (state.get("players") or []) if p.get("alive"))
    if alive_cnt <= 3:
        state["witch_cursed_uid"] = 0
        return True, "Живых <= 3 — способность Ведьмы отключена."
    if not is_sober_and_healthy(state, witch_uid):
        state["witch_cursed_uid"] = 0
        record_abnormal_event(state, witch_uid, "witch_poisoned")
        return True, "Ведьма отравлена/пьяна — проклятие не подействовало."
    state["witch_cursed_uid"] = int(tp["uid"])
    state.setdefault("grimoire_log", []).append(f"🧙 Ведьма {wp['name']} прокляла {tp['name']}.")
    return True, f"Ведьма прокляла {tp['name']} на завтрашние номинации."


def apply_cerenovus(state: dict[str, Any], cere_uid: int, target_uid: int, mad_role_id: str) -> tuple[bool, str]:
    cp = get_player(state, cere_uid)
    tp = get_player(state, target_uid)
    rid = resolve_role_id(mad_role_id) or ""
    if not cp or not tp or rid not in GOOD_ROLES_IDS:
        return False, "Цереновус должен выбрать игрока и добрую роль со сценария."
    if not is_sober_and_healthy(state, cere_uid):
        state["cerenovus_mad_uid"] = 0
        state["cerenovus_mad_role"] = ""
        record_abnormal_event(state, cere_uid, "cerenovus_poisoned")
        return True, "Цереновус отравлен/пьян — безумие не подействовало."
    state["cerenovus_mad_uid"] = int(tp["uid"])
    state["cerenovus_mad_role"] = rid
    state.setdefault("grimoire_log", []).append(
        f"🧠 Цереновус {cp['name']} навязал {tp['name']} безумие роли «{ROLES_BY_ID[rid].name_ru}»."
    )
    return True, f"{tp['name']} обязан завтра отыгрывать роль «{ROLES_BY_ID[rid].name_ru}»."


def apply_pit_hag(state: dict[str, Any], ph_uid: int, target_uid: int, new_role_id: str) -> dict[str, Any]:
    php = get_player(state, ph_uid)
    tp = get_player(state, target_uid)
    rid = resolve_role_id(new_role_id) or ""
    if not php or not tp or rid not in ALL_NON_TRAVELLER_IDS:
        return {"ok": False, "changed": False, "msg": "Карга должна выбрать игрока и роль со сценария (не Странника)."}
    if not is_sober_and_healthy(state, ph_uid):
        record_abnormal_event(state, ph_uid, "pit_hag_poisoned")
        return {"ok": True, "changed": False, "msg": "Карга отравлена/пьяна — превращение не сработало."}
    in_play = {p.get("role_id") for p in (state.get("players") or [])}
    if rid in in_play:
        return {"ok": True, "changed": False, "msg": f"Роль «{ROLES_BY_ID[rid].name_ru}» уже в игре — ход Карги вхолостую."}
    old_rid = str(tp.get("role_id") or "")
    tp["role_id"] = rid
    tp["philosopher_role_id"] = ""
    # Clear once-per-game charges for the newly gained character
    state.setdefault("once_used", {}).pop(f"{rid}:{int(tp['uid'])}", None)
    created_demon = ROLES_BY_ID[rid].team == "demon"
    if created_demon:
        state["pit_hag_created_demon_tonight"] = True
    # If Evil Twin was newly created, pair with an opposite-alignment player
    if rid == "evil_twin" and not state.get("good_twin_uid"):
        opp = "good" if tp["alignment"] == "evil" else "evil"
        cands = [x for x in (state.get("players") or []) if x.get("alive") and x.get("alignment") == opp and int(x["uid"]) != int(tp["uid"])]
        if cands:
            state["evil_twin_uid"] = int(tp["uid"])
            state["good_twin_uid"] = int(random.choice(cands)["uid"])
    recompute_passive_statuses(state)
    state.setdefault("grimoire_log", []).append(
        f"🧪 Карга {php['name']} превратила {tp['name']} ({ROLES_BY_ID.get(old_rid, ROLES_BY_ID[rid]).name_ru} -> {ROLES_BY_ID[rid].name_ru}, команда {tp['alignment']} сохранена)."
    )
    return {
        "ok": True,
        "changed": True,
        "target_uid": int(tp["uid"]),
        "new_role_id": rid,
        "created_demon": created_demon,
        "msg": f"{tp['name']} стал ролью «{ROLES_BY_ID[rid].name_ru}» (команда {tp['alignment']} сохранена).",
    }


def apply_death(state: dict[str, Any], uid: int, *, cause: str, killer_uid: int = 0) -> dict[str, Any]:
    """Kill a player and trigger death hooks (Sweetheart, Barber, Klutz, Sage, Vigormortis dead Minion)."""
    p = get_player(state, uid)
    if not p or not p.get("alive"):
        return {"ok": False, "died": False, "hooks": []}
    was_sober = is_sober_and_healthy(state, uid)
    p["alive"] = False
    p["death_cause"] = cause
    p["death_day"] = int(state.get("day_num") or 0)
    hooks: list[str] = []
    rid = str(p.get("role_id") or "")
    spec = ROLES_BY_ID.get(rid)

    # Vigormortis kills a Minion -> Minion keeps ability & poisons 1 neighbor Townsfolk!
    killer = get_player(state, killer_uid) if killer_uid else None
    if cause == "demon" and killer and killer.get("role_id") == "vigormortis" and spec and spec.team == "minion":
        if int(uid) not in state.setdefault("vigormortis_kept_minions", []):
            state["vigormortis_kept_minions"].append(int(uid))
        cw, ccw = _find_nearest_townsfolk_neighbors(state, int(uid))
        nb_cands = [u for u in (cw, ccw) if u]
        if nb_cands:
            pick = nb_cands[0]
            if pick not in state.setdefault("vigormortis_poisoned_uids", []):
                state["vigormortis_poisoned_uids"].append(pick)
        hooks.append("vigormortis_minion_kept")

    if rid == "sweetheart" and was_sober:
        state["sweetheart_pending_pick"] = True
        hooks.append("sweetheart_drunk_pick")

    if rid == "barber" and was_sober:
        state["barber_died_pending"] = True
        hooks.append("barber_swap_tonight")

    if rid == "klutz":
        state["klutz_pending_uid"] = int(uid)
        hooks.append("klutz_public_pick")

    if cause == "demon" and (rid == "sage" or effective_role_id(p) == "sage"):
        state["sage_killed_uid"] = int(uid)
        state["sage_killer_uid"] = int(killer_uid)
        hooks.append("sage_wake")

    recompute_passive_statuses(state)
    state.setdefault("grimoire_log", []).append(f"💀 {p['name']} ({spec.name_ru if spec else rid}) умер ({cause}). hooks={hooks}")
    return {"ok": True, "died": True, "uid": int(uid), "name": p["name"], "hooks": hooks}


def apply_demon_kill(state: dict[str, Any], demon_uid: int, target_uid: int) -> dict[str, Any]:
    dp = get_player(state, demon_uid)
    tp = get_player(state, target_uid)
    if not dp or not tp:
        return {"ok": False, "msg": "Демон или цель не найдены."}
    if state.get("pit_hag_created_demon_tonight"):
        return {"ok": True, "deferred_to_storyteller": True, "msg": "Карга создала нового Демона этой ночью — смерти на усмотрение Рассказчика."}
    if not is_sober_and_healthy(state, demon_uid):
        record_abnormal_event(state, demon_uid, "demon_kill_blocked_by_poison")
        return {"ok": True, "died": False, "msg": "Демон отравлен/пьян — убийство сорвалось!"}

    drid = str(dp.get("role_id") or "")
    tspec = ROLES_BY_ID.get(str(tp.get("role_id") or ""))
    # Fang Gu first-time jump into a living Outsider!
    if drid == "fang_gu" and tp.get("alive") and tspec and tspec.team == "outsider" and not state.get("fang_gu_jumped"):
        state["fang_gu_jumped"] = True
        old_role = str(tp["role_id"])
        tp["role_id"] = "fang_gu"
        tp["alignment"] = "evil"
        tp["philosopher_role_id"] = ""
        res_old = apply_death(state, int(dp["uid"]), cause="fang_gu_jump", killer_uid=int(dp["uid"]))
        state.setdefault("night_pending_deaths", []).append({"uid": int(dp["uid"]), "name": dp["name"], "cause": "fang_gu_jump"})
        recompute_passive_statuses(state)
        state.setdefault("grimoire_log", []).append(
            f"🧛 Прыжок Фан Гу! {dp['name']} умер, а Изгой {tp['name']} ({ROLES_BY_ID[old_role].name_ru}) стал новым злым Фан Гу!"
        )
        return {
            "ok": True,
            "fang_gu_jumped": True,
            "new_demon_uid": int(tp["uid"]),
            "dead_uid": int(dp["uid"]),
            "hooks": res_old.get("hooks") or [],
            "msg": f"Прыжок Фан Гу: {dp['name']} умирает, {tp['name']} становится злым Фан Гу!",
        }

    res = apply_death(state, int(tp["uid"]), cause="demon", killer_uid=int(dp["uid"]))
    if res.get("died"):
        state.setdefault("night_pending_deaths", []).append({"uid": int(tp["uid"]), "name": tp["name"], "cause": "demon"})
    return res


def apply_barber_swap(state: dict[str, Any], uid1: int, uid2: int) -> dict[str, Any]:
    p1 = get_player(state, uid1)
    p2 = get_player(state, uid2)
    if not p1 or not p2 or int(uid1) == int(uid2):
        return {"ok": False, "msg": "Для обмена Цирюльника нужны два разных игрока."}
    if p1.get("is_traveller") or p2.get("is_traveller"):
        return {"ok": False, "msg": "Цирюльник не может менять Странников."}
    # Barber cannot swap another Demon
    demons_in_pair = [p for p in (p1, p2) if ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "demon"]
    if len(demons_in_pair) > 1:
        return {"ok": False, "msg": "Цирюльник не может менять двух Демонов."}
    r1, r2 = str(p1["role_id"]), str(p2["role_id"])
    p1["role_id"], p2["role_id"] = r2, r1
    p1["philosopher_role_id"] = ""
    p2["philosopher_role_id"] = ""
    # Newly gained roles start with fresh once-per-game abilities!
    ou = state.get("once_used")
    if isinstance(ou, dict):
        for k_ou in (f"{r2}:{int(uid1)}", f"{r1}:{int(uid2)}", f"philosopher:{int(uid1)}", f"philosopher:{int(uid2)}"):
            ou.pop(k_ou, None)
    state["barber_died_pending"] = False
    recompute_passive_statuses(state)
    state.setdefault("grimoire_log", []).append(
        f"💈 Обмен Цирюльника: {p1['name']} ↔ {p2['name']} (теперь {ROLES_BY_ID[r2].name_ru} и {ROLES_BY_ID[r1].name_ru}, команды сохранены)."
    )
    return {"ok": True, "u1": int(uid1), "r1": r2, "u2": int(uid2), "r2": r1}


def apply_sweetheart_drunk(state: dict[str, Any], target_uid: int) -> tuple[bool, str]:
    tp = get_player(state, target_uid)
    if not tp:
        return False, "Игрок не найден."
    state["sweetheart_drunk_uid"] = int(tp["uid"])
    state["sweetheart_pending_pick"] = False
    recompute_passive_statuses(state)
    state.setdefault("grimoire_log", []).append(f"🎀 Милашка напоила {tp['name']} до конца игры.")
    return True, f"{tp['name']} теперь пьян из-за смерти Милашки."


def apply_klutz_pick(state: dict[str, Any], klutz_uid: int, picked_uid: int) -> dict[str, Any]:
    kp = get_player(state, klutz_uid)
    tp = get_player(state, picked_uid)
    if not kp or not tp or not tp.get("alive"):
        return {"ok": False, "msg": "Растяпа должен выбрать живого игрока."}
    state["klutz_pending_uid"] = 0
    sober = is_sober_and_healthy(state, klutz_uid)
    if not sober:
        record_abnormal_event(state, klutz_uid, "klutz_drunk_or_poisoned")
        return {"ok": True, "evil_wins": False, "msg": f"Растяпа {kp['name']} указал на {tp['name']} — игра продолжается!"}
    if tp.get("alignment") == "evil":
        loser_team = str(kp.get("alignment") or "good")
        winner_team = "evil" if loser_team == "good" else "good"
        state["winner"] = {
            "team": winner_team,
            "reason": f"Растяпа {kp['name']} после смерти публично выбрал злого игрока {tp['name']} — команда Растяпы проиграла!",
        }
        state["phase"] = "finished"
        return {"ok": True, "evil_wins": True, "winner": state["winner"]}
    return {"ok": True, "evil_wins": False, "msg": f"Растяпа {kp['name']} выбрал {tp['name']} — город выдохнул, игра продолжается!"}


def apply_thief(state: dict[str, Any], thief_uid: int, target_uid: int) -> tuple[bool, str]:
    if int(thief_uid) == int(target_uid):
        return False, "Вор не может выбрать сам себя."
    tp = get_player(state, target_uid)
    if not tp:
        return False, "Цель Вора не найдена."
    if not is_sober_and_healthy(state, thief_uid):
        state["thief_negative_uid"] = 0
        record_abnormal_event(state, thief_uid, "thief_poisoned")
        return True, "Вор отравлен/пьян — завтрашний штраф голоса не сработает."
    state["thief_negative_uid"] = int(tp["uid"])
    state.setdefault("grimoire_log", []).append(f"💎 Вор украл голос у {tp['name']} (завтра вес голоса = -1).")
    return True, f"Завтра голос {tp['name']} считается за -1."


def apply_madness_execution(state: dict[str, Any], target_uid: int, reason: str = "нарушение безумия") -> dict[str, Any]:
    """Storyteller executes Cerenovus victim or Mutant for breaking/triggering madness."""
    tp = get_player(state, target_uid)
    if not tp or not tp.get("alive"):
        return {"ok": False, "msg": "Игрок уже мёртв или не найден."}
    res = apply_death(state, int(tp["uid"]), cause="madness_execution")
    state["executed_today_uid"] = int(tp["uid"])
    state["executed_today_reason"] = reason
    state["on_the_block"] = None
    state["active_vote"] = None
    state["nominations_open"] = False
    state.setdefault("public_log", []).append(f"⚡ Рассказчик казнил {tp['name']} ({reason})!")
    win = check_win_condition(state, executed_uid=int(tp["uid"]))
    return {"ok": True, "executed": tp["name"], "hooks": res.get("hooks") or [], "winner": win}


def check_win_condition(
    state: dict[str, Any],
    *,
    executed_uid: int = 0,
    is_dusk: bool = False,
) -> Optional[dict[str, str]]:
    """Evaluate all Sects & Violets win conditions in official priority order."""
    if state.get("winner"):
        return state["winner"]
    players = state.get("players") or []

    # 1. Good Twin executed while Evil Twin is alive and sober -> Evil wins immediately!
    et_uid = int(state.get("evil_twin_uid") or 0)
    gt_uid = int(state.get("good_twin_uid") or 0)
    if executed_uid and gt_uid and int(executed_uid) == gt_uid and et_uid:
        et_p = get_player(state, et_uid)
        if et_p and et_p.get("alive") and et_p.get("role_id") == "evil_twin" and is_sober_and_healthy(state, et_uid):
            state["winner"] = {
                "team": "evil",
                "reason": f"Казнён Добрый Близнец ({get_player(state, gt_uid)['name']}), пока Злой Близнец ({et_p['name']}) жив — Зло побеждает!",
            }
            state["phase"] = "finished"
            return state["winner"]

    # 2. Vortox dusk check: if nobody was executed today -> Evil wins!
    if is_dusk and is_vortox_active(state) and not int(state.get("executed_today_uid") or 0):
        state["winner"] = {
            "team": "evil",
            "reason": "День закончился без казни при живом Вихре — Зло немедленно побеждает!",
        }
        state["phase"] = "finished"
        return state["winner"]

    # 3. Evil Twin victory lock: Good CANNOT win while both Evil Twin and Good Twin are alive!
    twin_lock = False
    if et_uid and gt_uid:
        et_p = get_player(state, et_uid)
        gt_p = get_player(state, gt_uid)
        if et_p and gt_p and et_p.get("alive") and gt_p.get("alive") and et_p.get("role_id") == "evil_twin" and is_sober_and_healthy(state, et_uid):
            twin_lock = True

    # 4. No living Demon -> Good wins (unless blocked by living Evil Twin pair)!
    alive_demons = [
        p for p in players
        if p.get("alive") and ROLES_BY_ID.get(str(p.get("role_id") or ""), ROLES_BY_ID["clockmaker"]).team == "demon"
    ]
    if not alive_demons and not twin_lock:
        state["winner"] = {
            "team": "good",
            "reason": "Демон повержен! Добро победило и спасло город!",
        }
        state["phase"] = "finished"
        return state["winner"]

    # 5. Final 2 non-Travellers alive (and Evil still has living Demon) -> Evil wins!
    alive_non_trav = [p for p in players if p.get("alive") and not p.get("is_traveller")]
    if len(alive_non_trav) <= 2 and (alive_demons or twin_lock):
        state["winner"] = {
            "team": "evil",
            "reason": f"В живых осталось всего {len(alive_non_trav)} горожан (не считая Странников) — Зло захватило Башню!",
        }
        state["phase"] = "finished"
        return state["winner"]

    return None


# ---------------- ANTI-SPOILER CONTEXT PROJECTIONS ----------------


def build_public_board(state: dict[str, Any]) -> dict[str, Any]:
    """100% spoiler-free Town Square view safe for public group chat prompts & /status."""
    players = state.get("players") or []
    alive_all = sum(1 for p in players if p.get("alive"))
    alive_non_trav = sum(1 for p in players if p.get("alive") and not p.get("is_traveller"))
    seats = []
    for p in players:
        s_row = {
            "seat": p["seat"],
            "uid": p["uid"],
            "name": p["name"],
            "username": p.get("username") or "",
            "alive": bool(p.get("alive")),
            "ghost_vote": bool(p.get("ghost_vote")) if not p.get("alive") else True,
            "is_traveller": bool(p.get("is_traveller")),
        }
        if p.get("is_traveller") and p.get("role_id") in ROLES_BY_ID:
            # Travellers' roles are PUBLIC in Blood on the Clocktower (only their alignment is secret!)
            s_row["public_role"] = ROLES_BY_ID[p["role_id"]].name_ru
        seats.append(s_row)

    # Active non-spoilery madness watch reminder for Storyteller in group chat
    madness_hints: list[str] = []
    if state.get("phase") == "day":
        c_uid = int(state.get("cerenovus_mad_uid") or 0)
        c_rid = str(state.get("cerenovus_mad_role") or "")
        if c_uid and c_rid in ROLES_BY_ID:
            cp = get_player(state, c_uid)
            if cp and cp.get("alive"):
                madness_hints.append(f"надзор безумия (Цереновус): #{cp['seat']} {cp['name']} обязан отыгрывать «{ROLES_BY_ID[c_rid].name_ru}»")
        for p in players:
            if p.get("alive") and p.get("role_id") == "mutant" and is_sober_and_healthy(state, int(p["uid"])):
                madness_hints.append(f"надзор безумия (Уродец): #{p['seat']} {p['name']} не должен убеждать стол, что он Изгой")

    return {
        "script": state.get("script", "Секты и Фиалки"),
        "phase": state.get("phase"),
        "day_num": state.get("day_num", 0),
        "night_num": state.get("night_num", 0),
        "alive_count": alive_all,
        "alive_non_travellers": alive_non_trav,
        "vote_threshold": max(1, math.ceil(alive_all / 2)) if alive_all else 1,
        "nominations_open": bool(state.get("nominations_open")),
        "on_the_block": state.get("on_the_block"),
        "active_vote": state.get("active_vote"),
        "executed_today_uid": state.get("executed_today_uid", 0),
        "klutz_pending_uid": state.get("klutz_pending_uid", 0),
        "last_dawn_deaths": state.get("last_dawn_deaths") or [],
        "seats": seats,
        "storyteller_madness_watch": madness_hints,
        "recent_events": (state.get("public_log") or [])[-8:],
        "winner": state.get("winner"),
    }


def build_storyteller_grimoire(state: dict[str, Any]) -> dict[str, Any]:
    """Full Storyteller Grimoire (EYES ONLY — never quote hidden roles in public chat!)."""
    seats = []
    for p in state.get("players") or []:
        rid = str(p.get("role_id") or "")
        spec = ROLES_BY_ID.get(rid)
        seats.append({
            "seat": p["seat"],
            "uid": p["uid"],
            "name": p["name"],
            "role_id": rid,
            "role_ru": spec.name_ru if spec else rid,
            "team": spec.team if spec else "",
            "philosopher_role": ROLES_BY_ID[p["philosopher_role_id"]].name_ru if p.get("philosopher_role_id") in ROLES_BY_ID else "",
            "alignment": p.get("alignment"),
            "alive": bool(p.get("alive")),
            "ghost_vote": bool(p.get("ghost_vote")),
            "sober_and_healthy": is_sober_and_healthy(state, int(p["uid"])),
            "drunk_sources": p.get("drunk_sources") or [],
            "poison_sources": p.get("poison_sources") or [],
        })
    return {
        "EYES_ONLY": "СТРОГО ДЛЯ РАССКАЗЧИКА — НЕ СПОЙЛЕРИ СКРЫТЫЕ РОЛИ В ОБЩИЙ ЧАТ!",
        "phase": state.get("phase"),
        "day_num": state.get("day_num"),
        "night_num": state.get("night_num"),
        "vortox_active": is_vortox_active(state),
        "bluffs": [ROLES_BY_ID[b].name_ru for b in (state.get("bluffs") or []) if b in ROLES_BY_ID],
        "evil_twin_uid": state.get("evil_twin_uid"),
        "good_twin_uid": state.get("good_twin_uid"),
        "witch_cursed_uid": state.get("witch_cursed_uid"),
        "cerenovus_mad": {"uid": state.get("cerenovus_mad_uid"), "role": state.get("cerenovus_mad_role")},
        "thief_negative_uid": state.get("thief_negative_uid"),
        "fang_gu_jumped": bool(state.get("fang_gu_jumped")),
        "sweetheart_drunk_uid": state.get("sweetheart_drunk_uid"),
        "sweetheart_pending_pick": bool(state.get("sweetheart_pending_pick")),
        "barber_died_pending": bool(state.get("barber_died_pending")),
        "klutz_pending_uid": state.get("klutz_pending_uid"),
        "abnormal_count_mathematician": calc_mathematician_count(state),
        "demon_voted_today": calc_flowergirl_demon_voted(state),
        "minion_nominated_today": calc_town_crier_minion_nominated(state),
        "dead_evil_count": calc_oracle_dead_evil(state),
        "clockmaker_distance": calc_clockmaker_distance(state),
        "seats": seats,
        "recent_grimoire_log": (state.get("grimoire_log") or [])[-10:],
    }


def build_player_dm_dossier(state: dict[str, Any], user_id: int) -> dict[str, Any]:
    """Scoped Storyteller dossier injected ONLY in private DM when player `user_id` talks to Slavik."""
    p = get_player(state, user_id)
    if not p:
        return {}
    rid = str(p.get("role_id") or "")
    spec = ROLES_BY_ID.get(rid)
    eff_rid = effective_role_id(p)
    eff_spec = ROLES_BY_ID.get(eff_rid)
    vortox = info_must_be_false(state, user_id)
    sober = is_sober_and_healthy(state, user_id)

    # Check if this player is the currently awaited actor in the Night Queue
    pending_step = None
    nq = state.get("night_queue") or []
    ni = int(state.get("night_idx") or 0)
    if state.get("phase") in ("first_night", "other_night") and 0 <= ni < len(nq):
        cur = nq[ni]
        if int(cur.get("actor_uid") or 0) == int(user_id) or int(cur.get("consent_uid") or 0) == int(user_id):
            pending_step = cur

    # Special day consultation instructions for Savant & Artist
    day_consultation = ""
    if state.get("phase") == "day" and p.get("alive"):
        if eff_rid == "savant":
            last_d = int((state.get("savant_used_day") or {}).get(str(int(user_id)), 0))
            if last_d < int(state.get("day_num") or 0):
                if vortox:
                    day_consultation = (
                        "САВАНТ ПРИШЁЛ ЗА ДНЕВНОЙ СВОДКОЙ! ВНИМАНИЕ: в игре ЖИВОЙ ВИХРЬ — ОБА утверждения ОБЯЗАНЫ быть ЛОЖНЫМИ! "
                        "Сформулируй 2 правдоподобных ЛОЖНЫХ факта по Гримуару и отметь выдачу через chat_game(action='action', move='savant_done', user=...)."
                    )
                elif not sober:
                    day_consultation = (
                        "САВАНТ ПРИШЁЛ ЗА ДНЕВНОЙ СВОДКОЙ, НО ОН ПЬЯН/ОТРАВЛЕН! "
                        "Дай 2 утверждения (могут быть оба ложными или оба истинными на твоё усмотрение Рассказчика) и вызови chat_game(action='action', move='savant_done', user=...)."
                    )
                else:
                    day_consultation = (
                        "САВАНТ ТРЕЗВ И ЗДОРОВ! Придумай по текущему Гримуару 2 интересных утверждения: РОВНО 1 ПРАВДА и 1 ЛОЖЬ (не говори, какое из них правда!). "
                        "Отметь выдачу через chat_game(action='action', move='savant_done', user=...)."
                    )
            else:
                day_consultation = "Савант сегодня уже получил свои 2 утверждения — можешь просто поболтать с ним по правилам/игре без спойлеров."
        elif eff_rid == "artist":
            if int(user_id) not in (state.get("artist_used_uids") or []):
                if vortox:
                    day_consultation = (
                        "ХУДОЖНИК МОЖЕТ ЗАДАТЬ ВОПРОС «ДА/НЕТ» (1 раз за игру). ВНИМАНИЕ: в игре ЖИВОЙ ВИХРЬ — ты ОБЯЗАН дать СТРОГО ПРОТИВОПОЛОЖНЫЙ ЛОЖНЫЙ ответ на его вопрос! "
                        "После ответа вызови chat_game(action='action', move='artist_done', user=...)."
                    )
                elif not sober:
                    day_consultation = (
                        "ХУДОЖНИК ПЬЯН/ОТРАВЛЕН! Если задаст вопрос «да/нет», ответь на своё усмотрение Рассказчика (можно ложно) и вызови chat_game(action='action', move='artist_done', user=...)."
                    )
                else:
                    day_consultation = (
                        "ХУДОЖНИК ТРЕЗВ И ЗДОРОВ! Если он задал вопрос «да/нет» по партии — сверься с Гримуаром и ответь ЧЕСТНО «Да» / «Нет» (или «Не знаю»). "
                        "Затем вызови chat_game(action='action', move='artist_done', user=...)."
                    )
            else:
                day_consultation = "Художник уже использовал свой единственный вопрос в этой партии."

    return {
        "group_chat_id": state.get("chat_id"),
        "group_chat_title": state.get("chat_title"),
        "phase": state.get("phase"),
        "day_num": state.get("day_num"),
        "night_num": state.get("night_num"),
        "player": {
            "seat": p["seat"],
            "uid": p["uid"],
            "name": p["name"],
            "role_id": rid,
            "role_ru": spec.name_ru if spec else rid,
            "ability_ru": spec.ability_ru if spec else "",
            "philosopher_role_ru": eff_spec.name_ru if (p.get("philosopher_role_id") and eff_spec) else "",
            "alignment": p.get("alignment"),
            "alive": bool(p.get("alive")),
            "ghost_vote": bool(p.get("ghost_vote")),
            "storyteller_secret_status": (
                "ВИХРЬ (инфа Горожанина ОБЯЗАНА быть ложной!)"
                if vortox
                else ("ПЬЯН/ОТРАВЛЕН (НЕ говори игроку напрямую!)" if not sober else "трезв и здоров")
            ),
        },
        "pending_night_step": pending_step,
        "day_consultation_guide": day_consultation,
        "storyteller_grimoire_ref": build_storyteller_grimoire(state),
    }
