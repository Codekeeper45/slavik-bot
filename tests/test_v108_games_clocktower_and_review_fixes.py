"""Comprehensive v10.8 tests: Review #6 fixes + Host Runtime v2 + 5 upgraded modes + full «Башня» (Sects & Violets, 30 roles)."""
from __future__ import annotations

import asyncio
import io
import time
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from slavik_bot.clocktower import (
    EXILE_OPT_YES,
    PLAYER_DISTRIBUTION,
    ROLES_BY_ID,
    ROLES_LIST,
    VOTE_OPT_NO,
    VOTE_OPT_YES,
    add_player_to_lobby,
    apply_beggar_token_gift,
    apply_judge_verdict,
    apply_klutz_pick,
    apply_madness_execution,
    apply_sweetheart_drunk,
    build_player_dm_dossier,
    build_public_board,
    build_storyteller_grimoire,
    close_active_vote,
    compute_bag_counts,
    create_nomination,
    end_day_dusk,
    get_player,
    new_lobby_state,
    prepare_whisper,
    record_juggler_guesses,
    record_vote_choice,
    render_grimoire_reveal,
    render_town_square,
    resolve_role_id,
    setup_game,
    start_night_phase,
    submit_night_choice,
)
from slavik_bot.clocktower.grimoire import (
    apply_barber_swap,
    apply_cerenovus,
    apply_death,
    apply_demon_kill,
    apply_philosopher,
    apply_pit_hag,
    apply_snake_charmer,
    apply_thief,
    apply_witch,
    calc_clockmaker_distance,
    calc_juggler_hits,
    calc_mathematician_count,
    calc_oracle_dead_evil,
    check_win_condition,
    has_active_ability,
    info_must_be_false,
    is_sober_and_healthy,
    recompute_passive_statuses,
    resolve_info_value,
)
from slavik_bot.db import Database
from slavik_bot.games import ChatGameManager
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory_engine.local_dense import LocalStaticDenseIndex
from slavik_bot.quotas import QuotaManager


# ==================== 1. REVIEW #6 FIXES ====================


def test_review6_local_dense_token_cache_and_speed():
    idx = LocalStaticDenseIndex()
    rows = [(i, f"Участник {i} обсуждает Gemini, квоты, очередь активации и сортировку пузырьком #{i % 17}") for i in range(1, 1501)]
    t0 = time.monotonic()
    idx.build_chat_matrix(-1001, 1, rows)
    build_ms = (time.monotonic() - t0) * 1000
    assert idx.token_cache_size > 0
    assert build_ms < 2500.0
    t1 = time.monotonic()
    hits = idx.score_chat(-1001, "очередь активации Gemini", top_k=10)
    score_ms = (time.monotonic() - t1) * 1000
    assert len(hits) == 10
    assert score_ms < 40.0


def test_review6_positive_and_funny_reaction_classification(tmp_path):
    eng = LivingEngine(None, None, tmp_path, "")
    assert eng.classify_reaction("👍")[0] == "positive"
    assert eng.classify_reaction("❤‍🔥")[0] == "positive"
    assert eng.classify_reaction("❤️‍🔥")[0] == "positive"
    assert eng.classify_reaction("😭")[0] == "funny"
    assert eng.classify_reaction("👎")[0] == "toxic"


@pytest.mark.asyncio
async def test_host_v2_infinite_quota_during_active_game(tmp_path):
    db = Database(tmp_path / "q.db")
    await db.connect()
    try:
        cid = -100501
        await db.upsert_chat(cid, title="GameChat", chat_type="group")
        await db.update_chat(cid, enabled=1, daily_msg_limit=1, user_daily_msg_limit=1)
        qm = QuotaManager(db, owner_id=999999)
        # Normal turn consumes the 1-msg limit
        q1 = await qm.check_and_consume(cid, 42, kind="msg", is_dm=False, active_game_unlimited=False)
        assert q1.allowed is True
        q2 = await qm.check_and_consume(cid, 42, kind="msg", is_dm=False, active_game_unlimited=False)
        assert q2.allowed is False
        # Active game turn is ALWAYS unlimited!
        q_game = await qm.check_and_consume(cid, 42, kind="msg", is_dm=False, active_game_unlimited=True)
        assert q_game.allowed is True
        assert q_game.reason == "active_game_unlimited"
    finally:
        await db.close()


# ==================== 2. CLOCKTOWER 30-ROLE RULESET & GRIMOIRE ====================


def test_clocktower_snv_30_roles_and_bag_counts():
    assert len(ROLES_LIST) == 30
    assert len([r for r in ROLES_LIST if r.team == "townsfolk"]) == 13
    assert len([r for r in ROLES_LIST if r.team == "outsider"]) == 4
    assert len([r for r in ROLES_LIST if r.team == "minion"]) == 4
    assert len([r for r in ROLES_LIST if r.team == "demon"]) == 4
    assert len([r for r in ROLES_LIST if r.team == "traveller"]) == 5

    # Exact distribution table from Embro's sheet
    assert PLAYER_DISTRIBUTION[5] == (3, 0, 1, 1)
    assert PLAYER_DISTRIBUTION[7] == (5, 0, 1, 1)
    assert PLAYER_DISTRIBUTION[10] == (7, 0, 2, 1)
    assert PLAYER_DISTRIBUTION[15] == (9, 2, 3, 1)

    # Fang Gu [+1 Outsider, -1 Townsfolk] & Vigormortis [-1 Outsider, +1 Townsfolk]
    assert compute_bag_counts(7, "fang_gu") == (4, 1, 1, 1)
    assert compute_bag_counts(9, "vigormortis") == (6, 1, 1, 1)
    assert compute_bag_counts(7, "vigormortis") == (5, 0, 1, 1)

    # Alias resolution
    assert resolve_role_id("Фан Гу") == "fang_gu"
    assert resolve_role_id("Но Даши") == "no_dashii"
    assert resolve_role_id("Часовщиком") == "clockmaker"
    assert resolve_role_id("Козёл отпущения") == "scapegoat"


def _make_custom_snv_state(role_specs: list[tuple[int, str, str, str]]) -> dict:
    """Helper: [(uid, name, role_id, alignment), ...] in exact seat order 1..N."""
    st = new_lobby_state(chat_id=-100999, chat_title="Башня Тест", starter_id=role_specs[0][0])
    for idx, (uid, name, rid, align) in enumerate(role_specs, 1):
        is_tr = ROLES_BY_ID[rid].team == "traveller"
        st["players"].append({
            "seat": idx,
            "uid": uid,
            "name": name,
            "username": f"u{uid}",
            "dm_ready": True,
            "is_traveller": is_tr,
            "role_id": rid,
            "starting_role_id": rid,
            "philosopher_role_id": "",
            "alignment": align,
            "alive": True,
            "ghost_vote": True,
            "drunk_sources": [],
            "poison_sources": [],
            "death_cause": "",
            "death_day": 0,
        })
    st["phase"] = "day"
    st["day_num"] = 1
    st["night_num"] = 1
    recompute_passive_statuses(st)
    return st


def test_no_dashii_dead_townsfolk_poison_does_not_jump():
    # Circle: 1=No Dashii, 2=Mutant(Outsider), 3=Clockmaker(TF), 4=Dreamer(TF), 5=Oracle(TF), 6=Witch(Minion), 7=Artist(TF)
    st = _make_custom_snv_state([
        (1, "Демон", "no_dashii", "evil"),
        (2, "Изгой", "mutant", "good"),
        (3, "Часовщик", "clockmaker", "good"),
        (4, "Сновидец", "dreamer", "good"),
        (5, "Оракул", "oracle", "good"),
        (6, "Ведьма", "witch", "evil"),
        (7, "Художник", "artist", "good"),
    ])
    # CW nearest TF from #1 skips #2(Mutant) -> #3(Clockmaker); CCW skips nothing -> #7(Artist)
    assert set(st["no_dashii_poisoned_uids"]) == {3, 7}
    assert not is_sober_and_healthy(st, 3)
    assert is_sober_and_healthy(st, 4)

    # Kill #3 (Clockmaker): official BotC ruling -> poison STAYS on dead #3, does NOT jump to #4!
    apply_death(st, 3, cause="execution")
    assert set(st["no_dashii_poisoned_uids"]) == {3, 7}
    assert is_sober_and_healthy(st, 4)

    # Clockmaker distance from Demon #1 to Minion #6 in 7-seat circle: min(5, 2) = 2!
    assert calc_clockmaker_distance(st) == 2


def test_vortox_forces_false_info_even_when_poisoned_and_dusk_win():
    st = _make_custom_snv_state([
        (1, "Вихрь", "vortox", "evil"),
        (2, "Математик", "mathematician", "good"),
        (3, "Оракул", "oracle", "good"),
        (4, "Ведьма", "witch", "evil"),
        (5, "Милашка", "sweetheart", "good"),
        (6, "Савант", "savant", "good"),
        (7, "Художник", "artist", "good"),
    ])
    # Make Oracle drunk via Sweetheart death -> under Vortox, Oracle STILL must get false info!
    apply_sweetheart_drunk(st, 3)
    assert not is_sober_and_healthy(st, 3)
    assert info_must_be_false(st, 3) is True
    val_o, abn_o = resolve_info_value(st, 3, calc_oracle_dead_evil(st), kind="int", lo=0, hi=3)
    assert val_o != calc_oracle_dead_evil(st)
    assert abn_o is True

    # Mathematician also receives false number != true abnormal count!
    true_m = calc_mathematician_count(st)
    val_m, _ = resolve_info_value(st, 2, true_m, kind="int", lo=0, hi=4)
    assert val_m != true_m

    # Savant & Artist DM dossiers explicitly warn Slavik about live Vortox!
    dos_sav = build_player_dm_dossier(st, 6)
    assert "ВИХРЬ" in dos_sav["day_consultation_guide"]
    dos_art = build_player_dm_dossier(st, 7)
    assert "ВИХРЬ" in dos_art["day_consultation_guide"]

    # End day without execution -> Vortox wins immediately at Dusk!
    res_dusk = end_day_dusk(st)
    assert res_dusk["winner"] is not None
    assert res_dusk["winner"]["team"] == "evil"
    assert "Вихр" in res_dusk["winner"]["reason"]


def test_fang_gu_jump_snake_charmer_vigormortis_evil_twin_and_barber():
    # 1. Fang Gu jump into living Outsider (once per game)
    st = _make_custom_snv_state([
        (1, "ФанГу", "fang_gu", "evil"),
        (2, "Милашка", "sweetheart", "good"),
        (3, "Цирюльник", "barber", "good"),
        (4, "Ведьма", "witch", "evil"),
        (5, "Часовщик", "clockmaker", "good"),
        (6, "Сновидец", "dreamer", "good"),
        (7, "Мудрец", "sage", "good"),
    ])
    r1 = apply_demon_kill(st, 1, 2)
    assert r1.get("fang_gu_jumped") is True
    assert not get_player(st, 1)["alive"]
    assert get_player(st, 2)["role_id"] == "fang_gu"
    assert get_player(st, 2)["alignment"] == "evil"
    # Second Outsider kill does NOT jump again — Barber simply dies!
    r2 = apply_demon_kill(st, 2, 3)
    assert not r2.get("fang_gu_jumped")
    assert not get_player(st, 3)["alive"]
    assert st["barber_died_pending"] is True

    # Barber swap changes roles while preserving alignments!
    rb = apply_barber_swap(st, 5, 4)
    assert rb["ok"] is True
    assert get_player(st, 5)["role_id"] == "witch" and get_player(st, 5)["alignment"] == "good"
    assert get_player(st, 4)["role_id"] == "clockmaker" and get_player(st, 4)["alignment"] == "evil"

    # 2. Snake Charmer swaps with Demon and permanently poisons ex-Demon
    st2 = _make_custom_snv_state([
        (1, "Вигор", "vigormortis", "evil"),
        (2, "Змей", "snake_charmer", "good"),
        (3, "Ведьма", "witch", "evil"),
        (4, "Оракул", "oracle", "good"),
        (5, "Швея", "seamstress", "good"),
    ])
    # Vigormortis kills Minion Witch -> Witch keeps ability dead & poisons neighbor Townsfolk (#4 or #2)!
    apply_demon_kill(st2, 1, 3)
    assert not get_player(st2, 3)["alive"]
    assert has_active_ability(st2, get_player(st2, 3)) is True
    assert len(st2["vigormortis_poisoned_uids"]) == 1
    # Ensure Snake Charmer (#2) is sober for swap test
    st2["vigormortis_poisoned_uids"] = [4]
    recompute_passive_statuses(st2)
    sc_res = apply_snake_charmer(st2, 2, 1)
    assert sc_res["swapped"] is True
    assert get_player(st2, 2)["role_id"] == "vigormortis" and get_player(st2, 2)["alignment"] == "evil"
    assert get_player(st2, 1)["role_id"] == "snake_charmer" and get_player(st2, 1)["alignment"] == "good"
    assert not is_sober_and_healthy(st2, 1)

    # 3. Evil Twin victory lock + Good Twin execution instant loss
    st3 = _make_custom_snv_state([
        (1, "Демон", "no_dashii", "evil"),
        (2, "ЗлойБл", "evil_twin", "evil"),
        (3, "ДобрыйБл", "clockmaker", "good"),
        (4, "Оракул", "oracle", "good"),
        (5, "Швея", "seamstress", "good"),
    ])
    st3["evil_twin_uid"] = 2
    st3["good_twin_uid"] = 3
    # Demon dies, but both Twins are alive -> Good CANNOT win yet!
    apply_death(st3, 1, cause="execution")
    assert check_win_condition(st3, executed_uid=1) is None
    # Execute Good Twin -> Evil wins immediately!
    win_et = check_win_condition(st3, executed_uid=3)
    assert win_et is not None and win_et["team"] == "evil"


def test_voting_ghost_token_thief_beggar_judge_witch_klutz_juggler_and_renders():
    st = _make_custom_snv_state([
        (1, "Демон", "no_dashii", "evil"),
        (2, "Ведьма", "witch", "evil"),
        (3, "Жонглёр", "juggler", "good"),
        (4, "Растяпа", "klutz", "good"),
        (5, "Философ", "philosopher", "good"),
        (6, "Вор", "thief", "good"),
        (7, "Попрошайка", "beggar", "good"),
        (8, "Судья", "judge", "good"),
    ])
    # Philosopher copies Juggler -> original Juggler (#3) becomes drunk!
    ok_p, _ = apply_philosopher(st, 5, "juggler")
    assert ok_p is True
    assert not is_sober_and_healthy(st, 3)

    # Juggler Day-1 guesses
    jg = record_juggler_guesses(st, 5, "1=Но Даши, 2=Ведьма, 4=Часовщик")
    assert jg["ok"] and jg["count"] == 3
    assert calc_juggler_hits(st, 5) == 2

    # Witch curses #4 (Klutz), Thief makes #1 vote weight -1
    apply_witch(st, 2, 4)
    apply_thief(st, 6, 1)

    # #4 nominates #2 -> Witch curse kills #4 immediately AND sets klutz_pending_uid=4!
    nom = create_nomination(st, 4, "2")
    assert nom["ok"] and nom["witch_killed"] is True
    assert not get_player(st, 4)["alive"]
    assert st["klutz_pending_uid"] == 4

    # Dead #4 gives ghost vote token to Beggar (#7) -> Beggar learns #4 is Good, #4 loses ghost vote!
    bg = apply_beggar_token_gift(st, 4, "7")
    assert bg["ok"] is True
    assert "ДОБРЫЙ" in bg["dm_to_beggar"]["text"]
    assert get_player(st, 4)["ghost_vote"] is False
    # Dead #4 tries to vote YES without ghost token -> rejected!
    rv_fail = record_vote_choice(st, 4, True)
    assert rv_fail["ok"] is False

    # Votes: #1 (Thief -1), #3 (+1), #5 (+1), #6 (+1), #7 (Beggar uses gifted token +1), #8 (+1) -> effective = 4!
    for u in (1, 3, 5, 6, 7, 8):
        assert record_vote_choice(st, u, True)["ok"] is True
    closed = close_active_vote(st)
    assert closed["votes"] == 4
    assert st["on_the_block"]["uid"] == 2

    # Traveller Exile vote does NOT count as execution!
    ex = create_nomination(st, 3, "6", is_exile=True)
    assert ex["ok"] and ex["vote"]["kind"] == "exile"
    for u in (1, 2, 3, 5):
        record_vote_choice(st, u, True)
    ex_res = close_active_vote(st)
    assert ex_res["exiled"] is True
    assert st["executed_today_uid"] == 0

    # Whisper relay
    wh = prepare_whisper(st, 3, "5", "Я думаю №1 Демон")
    assert wh["ok"] and wh["dm_to_target"]["uid"] == 5 and "пошептаться" in wh["group_notice"]

    # Klutz picks evil #1 -> Evil wins immediately!
    kl = apply_klutz_pick(st, 4, 1)
    assert kl["evil_wins"] is True
    assert st["winner"]["team"] == "evil"

    # Visual Pillow cards render cleanly as valid PNGs!
    sq_png = render_town_square(st)
    gr_png = render_grimoire_reveal(st)
    assert sq_png[:8] == b"\x89PNG\r\n\x1a\n" and len(sq_png) > 10_000
    assert gr_png[:8] == b"\x89PNG\r\n\x1a\n" and len(gr_png) > 10_000


# ==================== 3. FULL END-TO-END CHAT GAME MANAGER (ALL 6 MODES) ====================


@pytest.mark.asyncio
async def test_chat_game_manager_all_6_modes_and_dm_bridge(tmp_path):
    db = Database(tmp_path / "games.db")
    await db.connect()
    sent_dms: list[tuple[int, str]] = []
    sent_group: list[str] = []
    sent_photos: list[str] = []
    sent_polls: list[tuple[str, list[str]]] = []

    async def _dm(uid: int, txt: str):
        sent_dms.append((uid, txt))
        return True, ""

    async def _gtxt(cid: int, txt: str):
        sent_group.append(txt)
        return 100

    async def _gphoto(cid: int, data: bytes, fn: str, cap: str):
        sent_photos.append(fn)
        return 101

    async def _gpoll(cid: int, q: str, opts: list[str]):
        sent_polls.append((q, opts))
        return {"poll_id": f"poll_{len(sent_polls)}", "msg_id": 200 + len(sent_polls)}

    gm = ChatGameManager(db, llm=None)
    gm.bind_runtime(send_dm_fn=_dm, send_group_text_fn=_gtxt, send_group_photo_fn=_gphoto, send_group_poll_fn=_gpoll)
    cid = -100777
    await db.upsert_chat(cid, title="Настольный Чат", chat_type="group")

    try:
        # ---- A. CLOCKTOWER FULL FLOW (Lobby -> Deal -> DM Bridge -> Poll Vote -> Anti-Spoiler) ----
        r_ct = await gm.start_game(cid, "башня", starter_id=101, starter_name="Алиса", chat_title="Настольный Чат")
        assert r_ct["ok"] and r_ct["game_type"] == "clocktower"
        for uid, nm in [(102, "Боб"), (103, "Вика"), (104, "Гоша"), (105, "Дима"), (106, "Ева"), (107, "Женя")]:
            fast_j = await gm.try_handle_fast_input(cid, uid, nm, f"u{uid}", "+", is_dm=False)
            assert fast_j and nm in fast_j["reply"]

        r_deal = await gm.advance_action(cid, "deal", user_id=101, user_name="Алиса", role="no_dashii")
        assert r_deal["ok"]
        # Every single one of 7 players got their secret role DM!
        assert len({u for u, _ in sent_dms}) == 7
        assert any("town_square" in fn for fn in sent_photos)

        # Cross-chat DM bridge finds active game for player 103
        dm_game = await gm.get_active_game_for_player(103)
        assert dm_game is not None and dm_game["chat_id"] == cid
        assert await gm.is_active_game_turn(103, 103, is_dm=True) is True

        # Group context summary MUST NOT leak hidden Demon/Minion roles!
        grp_ctx = gm.format_group_context_summary(dm_game)
        assert "Но Даши" not in grp_ctx and "Блефы Демона" not in grp_ctx
        # DM Storyteller brief DOES contain player's role & Grimoire ref
        dm_ctx = gm.format_dm_context_summary(dm_game, 103)
        assert "РАССКАЗЧИК «БАШНИ» В ЛС" in dm_ctx

        # Fast /мояроль in DM works at 0 LLM cost!
        my_role = await gm.try_handle_fast_input(103, 103, "Вика", "u103", "/мояроль", is_dm=True)
        assert my_role and "Твоя карточка в «Башне»" in my_role["reply"]

        # Drain First Night interactive choices via autopilot -> reaches Day 1!
        for _ in range(15):
            g_cur = await gm.get_active(cid)
            if g_cur["state"]["phase"] == "day":
                break
            await gm.advance_action(cid, "night_choice", data={"autopilot": True})
        g_day = await gm.get_active(cid)
        assert g_day["state"]["phase"] == "day"

        # Nomination creates Native Non-Anonymous Telegram Poll + syncs live Poll vote!
        r_nom = await gm.advance_action(cid, "nominate", user_id=101, user_name="Алиса", target="2")
        assert r_nom["ok"] and len(sent_polls) >= 1
        poll_id = g_day_poll = (await gm.get_active(cid))["state"]["active_vote"]["poll_id"]
        assert poll_id
        for voter_u in (101, 103, 104, 105):
            await gm.handle_poll_vote_update(cid, poll_id, voter_u, f"U{voter_u}", [VOTE_OPT_YES])
        r_cl = await gm.advance_action(cid, "close_vote")
        assert r_cl["ok"] and r_cl["votes"] == 4
        await gm.stop_game(cid)

        # ---- B. SPY FULL FLOW (Lobby -> Secret DMs -> Poll Vote -> Resolve) ----
        sent_dms.clear()
        r_sp = await gm.start_game(cid, "шпион", starter_id=201, starter_name="Игрок1")
        assert r_sp["ok"] and r_sp["phase"] == "lobby"
        await gm.try_handle_fast_input(cid, 202, "Игрок2", "u202", "+", is_dm=False)
        await gm.try_handle_fast_input(cid, 203, "Игрок3", "u203", "+", is_dm=False)
        r_sd = await gm.advance_action(cid, "deal", user_id=201, user_name="Игрок1")
        assert r_sd["ok"] and len(sent_dms) == 3
        assert any("ШПИОН" in txt for _, txt in sent_dms)
        assert any("Секретная локация:" in txt for _, txt in sent_dms)
        # Anti-spoiler check in group context for Spy (must NOT reveal "шпион=" or "локация=" secret!)
        g_sp = await gm.get_active(cid)
        spy_grp = gm.format_group_context_summary(g_sp)
        assert "шпион=" not in spy_grp.lower() and "локация=" not in spy_grp.lower()
        assert "АНТИ-СПОЙЛЕР" in spy_grp
        r_sv = await gm.advance_action(cid, "start_vote")
        assert r_sv["ok"] and r_sv["poll"]["poll_id"]
        sp_pid = r_sv["poll"]["poll_id"]
        await gm.handle_poll_vote_update(cid, sp_pid, 201, "Игрок1", ["Игрок2"])
        await gm.handle_poll_vote_update(cid, sp_pid, 203, "Игрок3", ["Игрок2"])
        r_sr = await gm.advance_action(cid, "resolve_vote")
        assert r_sr["ok"] and r_sr["finished"] is True

        # ---- C. DANETKI (Anti-repeat + Clue Board) ----
        r_d1 = await gm.start_game(cid, "данетки")
        assert r_d1["ok"]
        r_cl1 = await gm.advance_action(cid, "add_clue", target="Вода была не для питья", role="Да")
        assert r_cl1["ok"] and r_cl1["clues_count"] == 1
        r_dw = await gm.advance_action(cid, "award", user_id=301, user_name="Шерлок", points=200)
        assert r_dw["ok"] and r_dw["finished"] is True
        r_d2 = await gm.start_game(cid, "данетки")
        assert r_d2["ok"] and r_d2["public_prompt"] != r_d1["public_prompt"]
        await gm.stop_game(cid)

        # ---- D. QUIZ (round_scores + auto-advance + podium) ----
        r_q = await gm.start_game(cid, "викторина")
        assert r_q["ok"]
        for i in range(5):
            r_qa = await gm.advance_action(cid, "award", user_id=401 if i < 4 else 402, user_name="Знаток" if i < 4 else "Второй")
            assert r_qa["ok"]
        assert r_qa.get("finished") is True and "🥇" in (r_qa.get("podium") or "") and r_qa.get("mvp") == "Знаток"

        # ---- E. CROP GUESS (Smart detail crop + 100% reveal on win) ----
        img_p = tmp_path / "vault_sample.jpg"
        im = Image.new("RGB", (600, 600), (20, 30, 40))
        dr = ImageDraw.Draw(im)
        for k in range(0, 600, 24):
            dr.line((k, 0, 600 - k, 600), fill=(220, 180, 60), width=4)
        im.save(img_p, "JPEG")
        await db.save_media_item(
            chat_id=cid, source_msg_id=1, media_kind="photo", title="Золотая сетка",
            tags="арт, геометрия", note="", vision_desc="Яркая золотая геометрическая решётка",
            file_path=str(img_p), mime_type="image/jpeg", added_by=101,
        )
        r_cg = await gm.start_game(cid, "кроп")
        assert r_cg["ok"] and r_cg.get("crop_bytes")
        r_cg_win = await gm.advance_action(cid, "award", user_id=501, user_name="Зоркий")
        assert r_cg_win["ok"] and r_cg_win.get("crop_bytes") and r_cg_win.get("revealed") is True

        # ---- F. CUSTOM SHOW (deal_cards in DM + rounds + scores) ----
        sent_dms.clear()
        r_cs = await gm.start_game(cid, "шоу", starter_id=601, starter_name="Капитан", topic="Бункер 2099")
        assert r_cs["ok"]
        await gm.advance_action(cid, "join", user_id=602, user_name="Доктор")
        r_dc = await gm.advance_action(cid, "deal_cards", data={"cards": {"601": "Профессия: Хирург, Фобия: Темнота", "602": "Профессия: Инженер, Багаж: Генератор"}})
        assert r_dc["ok"] and r_dc["dealt"] == 2 and len(sent_dms) == 2
        await gm.stop_game(cid)
    finally:
        gm.stop_timers()
        await db.close()


@pytest.mark.asyncio
async def test_stale_zombie_game_auto_expires_and_mentions_only_chat_never_hijacked(tmp_path):
    """Regression for Toster chat incident (zombie quiz #2 from 8 days ago triggering every message)."""
    from slavik_bot.clocktower.tg_bridge import classify_group_game_trigger

    db = Database(tmp_path / "zombie.db")
    await db.connect()
    try:
        cid = -1002567687026
        await db.upsert_chat(cid, title="Тостер Скрипт (Chat)", chat_type="group")
        await db.update_chat(cid, enabled=1, allow_mentions=1, allow_spontaneous=0, allow_context_ai=0, strict_hard_limits=1)
        chat_strict = await db.get_chat(cid)
        gm = ChatGameManager(db, llm=None)

        # 1. Fresh quiz in mentions-only / strict_hard_limits chat must NOT hijack arbitrary chatter!
        r_q = await gm.start_game(cid, "quiz")
        assert r_q["ok"]
        trig_chatter, _ = await classify_group_game_trigger(gm, chat_strict, cid, 555, "как мило погода в гугле")
        assert trig_chatter is None
        trig_at, _ = await classify_group_game_trigger(gm, chat_strict, cid, 555, "@embir1 приди сюда")
        assert trig_at is None
        trig_dots, _ = await classify_group_game_trigger(gm, chat_strict, cid, 555, "...")
        assert trig_dots is None
        # Explicit 'ответ: ...' still works even in strict chat!
        trig_exp, _ = await classify_group_game_trigger(gm, chat_strict, cid, 555, "ответ: торий")
        assert trig_exp == "direct"

        # 2. Stale (>1h old) quiz automatically expires on get_active_game() and never grants unlimited quota!
        old_ts = time.time() - 7200.0
        await db.conn.execute("UPDATE game_sessions SET created_at=?, updated_at=? WHERE id=?", (old_ts, old_ts, r_q["game_id"]))
        await db.conn.commit()
        assert await db.get_active_game(cid) is None
        assert await gm.is_active_game_turn(cid, 555, is_dm=False) is False
    finally:
        await db.close()
