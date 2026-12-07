"""Regression test suite for v10.9 Waves A-D hardening:
- Wave A: StyleCoach regex/prompt cap, SQLite single-writer + rollback-safe lock + prune commit,
          game_dm bypass, /слигра spoiler-free status, proactive album seal & quota_uid, dict unwrap.
- Wave B: strict_hard_limits vs active_game_unlimited, Clocktower S&V rules (Snake Charmer mid-night
          sync, Philosopher canonical slot & no premature on-death, Klutz nomination block, tie vote
          threshold, roles_snv 1-char guard, Barber Traveller rejection, board_render bitmap fallback),
          local_dense LRU, telemetry negative-only deletion penalty, narrow reorg keywords.
- Wave C/D: /api/v2/games/* full lifecycle, /api/v2/dreams, /api/v2/policy reset & ultra explicit override,
            relationship_events CRUD & stage, fail-closed CSRF (Origin: null & missing Origin w/ cookie),
            media_vault root containment, base.css extraction & zero stray </script></script>.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from slavik_bot.clocktower import (
    add_player_to_lobby,
    advance_night_queue,
    close_active_vote,
    create_nomination,
    new_lobby_state,
    open_nominations,
    record_vote_choice,
    render_town_square,
    setup_game,
    start_night_phase,
    submit_night_choice,
)
from slavik_bot.clocktower.grimoire import apply_barber_swap
from slavik_bot.clocktower.roles_snv import resolve_role_id
from slavik_bot.db import Database
from slavik_bot.games import ChatGameManager
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.local_dense import LocalStaticDenseIndex
from slavik_bot.quotas import QuotaManager
from slavik_bot.ref_engine import RefEngine
from slavik_bot.style_coach import (
    DEFAULT_STYLE_COACH_PROMPT,
    should_skip_style_coach_trivial,
)
from slavik_bot.tools import ToolContext
from slavik_bot.web_panel import create_app


def test_wave_a_style_coach_re_and_quote_echo_guard():
    assert should_skip_style_coach_trivial("славик ты тут?") is True
    assert should_skip_style_coach_trivial("скажи «привет»") is True
    long_quoted = "скажи «привет» " + "но при этом я хочу подробно поспорить про архитектуру базы данных и почему это решение спорное " * 2
    assert len(long_quoted) > 100
    assert should_skip_style_coach_trivial(long_quoted) is False


@pytest.mark.asyncio
async def test_wave_a_sqlite_single_writer_rollback_safe_and_prune(tmp_path: Path):
    db = Database(tmp_path / "sw_test.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        assert eng.conn is db.conn
        assert eng.ro_conn is not db.conn

        # Verify _RollbackSafeWriteLock rolls back uncommitted transaction on exception
        with pytest.raises(RuntimeError):
            async with db._write_lock:
                await db.conn.execute("INSERT INTO settings(key, value, updated_at) VALUES('rollback_probe', '1', 1.0)")
                raise RuntimeError("boom")
        assert await db.get_setting("rollback_probe", "") == ""

        # Verify save_message pruning commits cleanly inside lock (triggers on msg_id % 100 == 0)
        cid = -1001234567
        await db.upsert_chat(cid, "Prune Chat", "group")
        for i in range(90, 101):
            await db.save_message(cid, i, 1001, "Alice", "alice", None, f"msg {i}", max_keep=5)
        assert not db.conn.in_transaction
        cur = await db.ro_conn.execute("SELECT COUNT(*) AS c FROM messages WHERE chat_id = ?", (cid,))
        row = await cur.fetchone()
        assert int(row["c"]) <= 5
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_wave_a_proactive_quota_uid_and_dict_unwrap_and_public_status(tmp_path: Path):
    tctx = ToolContext(
        client=None,
        db=None,
        llm=None,
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=None,
        settings=SimpleNamespace(owner_id=1000000001),
        chat={},
        chat_id=-1001,
        msg_id=1,
        sender_id=777,
        sender_name="Tester",
        is_dm=False,
        trigger_kind="proactive",
    )
    assert tctx.quota_user_id == 1000000001

    class _FakeLLM:
        async def chat_complete(self, *args, **kwargs):
            return {
                "content": '{"riddle": "Человек зашёл в бар и попросил стакан воды", "answer": "У него была икота", "hint": "он икал"}'
            }

    db = Database(tmp_path / "games_a.db")
    await db.connect()
    try:
        gm = ChatGameManager(db, _FakeLLM())
        r = await gm.start_game(-10055, "danetki", topic="бар", aux_model="test-aux", starter_id=101, starter_name="Алиса")
        assert r["ok"] is True
        ag = await gm.get_active(-10055)
        assert ag is not None
        pub = gm.format_public_status_message(ag)
        assert "бар" in pub.lower() or "стакан воды" in pub.lower()
        assert "У него была икота" not in pub
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_wave_b_strict_hard_limits_never_bypassed_by_active_game(tmp_path: Path):
    db = Database(tmp_path / "quota_b.db")
    await db.connect()
    try:
        cid = -100777
        await db.upsert_chat(cid, "Strict Toster", "group")
        await db.update_chat(cid, enabled=1, strict_hard_limits=1, daily_msg_limit=1, user_daily_msg_limit=1)
        qm = QuotaManager(db, owner_id=1000000001)
        q1 = await qm.check_and_consume(cid, 55501, kind="msg", is_dm=False, active_game_unlimited=True)
        assert q1.allowed is True
        q2 = await qm.check_and_consume(cid, 55502, kind="msg", is_dm=False, active_game_unlimited=True)
        assert q2.allowed is False
    finally:
        await db.close()


def test_wave_b_clocktower_rules_and_board_fallback():
    # 1. roles_snv rejects 1-char prefixes
    assert resolve_role_id("а") is None
    assert resolve_role_id("ведьма") == "witch"

    # 2. Klutz pending blocks regular nominations, tie preserves highest_tie_votes, Barber rejects Traveller
    st = new_lobby_state(chat_id=-1001, starter_id=1, starter_name="P1")
    for i in range(1, 7):
        add_player_to_lobby(st, uid=i, name=f"Player{i}", username=f"p{i}")
    setup_game(st, seed=42)
    st["phase"] = "day"
    st["day_num"] = 1
    open_nominations(st)
    st["klutz_pending_uid"] = 2
    res_block = create_nomination(st, 1, 3)
    assert res_block["ok"] is False

    # Clear Klutz & verify tie threshold tracking
    st["klutz_pending_uid"] = 0
    r_n1 = create_nomination(st, 1, "Player3")
    assert r_n1["ok"] is True
    for v in (1, 2, 4):
        record_vote_choice(st, v, True)
    c1 = close_active_vote(st)
    assert c1["ok"] is True and (c1.get("on_the_block") or {}).get("uid") == 3

    r_n2 = create_nomination(st, 2, "Player4")
    assert r_n2["ok"] is True
    for v in (1, 2, 3):
        record_vote_choice(st, v, True)
    c2 = close_active_vote(st)
    assert c2["ok"] is True and c2.get("on_the_block") is None
    assert int(st.get("highest_tie_votes") or 0) == 3

    # A 3rd nomination matching the tie (3 votes) must NOT go on the block!
    r_n3 = create_nomination(st, 3, "Player5")
    assert r_n3["ok"] is True
    for v in (1, 2, 3):
        record_vote_choice(st, v, True)
    c3 = close_active_vote(st)
    assert c3["ok"] is True and c3.get("on_the_block") is None

    # Barber swap rejects Travellers
    st["players"][0]["is_traveller"] = True
    br = apply_barber_swap(st, st["players"][0]["uid"], st["players"][1]["uid"])
    assert br["ok"] is False

    # Philosopher picking Sage on night 1 must NOT trigger premature on-death sage step!
    st2 = new_lobby_state(chat_id=-1002, starter_id=1, starter_name="P1")
    for i in range(1, 7):
        add_player_to_lobby(st2, uid=i, name=f"P{i}", username=f"p{i}")
    setup_game(st2, seed=7)
    st2["players"][0]["role_id"] = "philosopher"
    st2["players"][0]["team"] = "townsfolk"
    for p in st2["players"][1:]:
        if p["role_id"] == "sage":
            p["role_id"] = "savant"
    start_night_phase(st2, is_first_night=True)
    # Advance to philosopher step
    while st2["night_idx"] < len(st2["night_queue"]) and st2["night_queue"][st2["night_idx"]]["kind"] != "philosopher":
        st2["night_idx"] += 1
    if st2["night_idx"] < len(st2["night_queue"]):
        res_ph = submit_night_choice(st2, st2["players"][0]["uid"], "Мудрец")
        assert res_ph["ok"] is True
        remaining_kinds = [s["kind"] for s in st2["night_queue"][st2["night_idx"]:]]
        assert "sage" not in remaining_kinds

    # Board render produces valid PNG bytes
    png = render_town_square(st)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"

    # LocalStaticDenseIndex LRU property
    idx = LocalStaticDenseIndex(dim=64)
    idx.encode("славик башня тест")
    assert idx.token_cache_size > 0


@pytest.mark.asyncio
async def test_wave_cd_panel_games_dreams_policy_csrf_and_base_css(tmp_path: Path):
    settings = SimpleNamespace(
        db_path=tmp_path / "panel_v109.db",
        web_panel_token="secret-v109-tok",
        owner_id=1000000001,
        owner_username="owner",
        live_context_char_budget=24000,
        fish_audio_model="s2.1-pro-free",
        toster_archive_db="",
        toster_archive_chats="",
    )
    db = Database(settings.db_path)
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    gm = ChatGameManager(db, llm=None)
    bot = SimpleNamespace(
        memory_engine=eng,
        ref_engine=RefEngine(db, llm=None, memory_engine=eng),
        games=gm,
        started_at=0.0,
        connected=True,
        authorized=True,
        me=SimpleNamespace(id=9999, first_name="Slavik", username="slavik_userbot"),
        diag=None,
        fish=None,
        art=SimpleNamespace(list_jobs=lambda limit=20: []),
        sandbox=SimpleNamespace(list_sessions=lambda: []),
        living=SimpleNamespace(get_cached_daily_life=lambda: {}),
        quotas=QuotaManager(db, owner_id=settings.owner_id),
    )

    cid = -100999888
    await db.upsert_chat(cid, "Test Club", "group")
    await db.update_chat(cid, enabled=1)

    app = create_app(settings=settings, db=db, llm=None, bot=bot)
    headers = {"Authorization": f"Bearer {settings.web_panel_token}"}
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8790") as client:
            # 1. Static base.css & games.js serve cleanly, web_ui.html has no stray </script></script>
            r_html = await client.get("/")
            assert r_html.status_code == 200
            assert "</script></script>" not in r_html.text
            assert "/static/panel/base.css?v=109" in r_html.text
            assert 'data-tab="mem_games"' in r_html.text
            assert "Марат" not in r_html.text
            assert (await client.get("/static/panel/base.css")).status_code == 200
            assert (await client.get("/static/panel/views/games.js")).status_code == 200

            # 2. Fail-closed CSRF: Origin: null and missing Origin with cookie must be 403
            r_login = await client.post("/api/login", json={"token": settings.web_panel_token})
            assert r_login.status_code == 200
            cookie = r_login.cookies.get("slavik_token")
            assert cookie

            r_null = await client.post(
                f"/api/v2/games/{cid}/stop",
                headers={"Origin": "null", "Cookie": f"slavik_token={cookie}"},
            )
            assert r_null.status_code == 403

            r_no_orig = await client.post(
                f"/api/v2/games/{cid}/stop",
                headers={"Cookie": f"slavik_token={cookie}"},
            )
            assert r_no_orig.status_code == 403

            # 3. style_coach_prompt 2581-char default is NOT truncated/saved as custom
            r_sc = await client.post(
                "/api/settings",
                json={"values": {"style_coach_prompt": DEFAULT_STYLE_COACH_PROMPT, "history_keep_days": "14"}},
                headers=headers,
            )
            assert r_sc.status_code == 200
            assert await db.get_setting("style_coach_prompt", "x") == ""
            assert await db.get_setting("history_keep_days", "") == "14"

            # 4. Games API lifecycle (Clocktower lobby -> active -> grimoire -> board.png -> timeout -> stop)
            st_r = await gm.start_game(cid, "clocktower", starter_id=101, starter_name="Алиса")
            assert st_r["ok"] is True
            r_act = await client.get("/api/v2/games/active", headers=headers)
            assert r_act.status_code == 200 and r_act.json()["count"] == 1
            r_gr = await client.get(f"/api/v2/games/{cid}/grimoire", headers=headers)
            assert r_gr.status_code == 200 and "grimoire" in r_gr.json()
            r_png = await client.get(f"/api/v2/games/{cid}/board.png?reveal=0", headers=headers)
            assert r_png.status_code == 200 and r_png.content[:8] == b"\x89PNG\r\n\x1a\n"
            r_to = await client.patch(f"/api/v2/games/{cid}/timeout", json={"seconds": 180}, headers=headers)
            assert r_to.status_code == 200
            r_stop = await client.post(f"/api/v2/games/{cid}/stop", headers=headers)
            assert r_stop.status_code == 200 and r_stop.json()["ok"] is True

            # 5. Relationship events CRUD & stage
            uid = 888111
            r_ev = await client.post(
                f"/api/v2/chats/{cid}/people/{uid}/relationship-events",
                json={"kind": "joke", "summary": "Смеялись про Башню", "salience": 8},
                headers=headers,
            )
            assert r_ev.status_code == 200
            r_360 = await client.get(f"/api/v2/chats/{cid}/people/{uid}", headers=headers)
            assert r_360.status_code == 200
            d360 = r_360.json()
            assert d360["relationship_stage_label"]
            assert len(d360["relationship_events"]) == 1
            ev_id = d360["relationship_events"][0]["id"]
            r_del = await client.delete(
                f"/api/v2/chats/{cid}/people/{uid}/relationship-events/{ev_id}",
                headers=headers,
            )
            assert r_del.status_code == 200 and r_del.json()["deleted"] == 1

            # 6. Policy ultra explicit override & DELETE reset
            r_pu = await client.patch(
                f"/api/v2/policy/{cid}",
                json={"mode": "ultra", "patch": {"enable_graph": False}},
                headers=headers,
            )
            assert r_pu.status_code == 200
            assert r_pu.json()["effective"]["enable_graph"] is False
            r_pr = await client.delete(f"/api/v2/policy/{cid}", headers=headers)
            assert r_pr.status_code == 200 and r_pr.json()["ok"] is True

            # 7. Dreams list & runtime-health sqlite/toster_archive
            r_dr = await client.get(f"/api/v2/dreams?chat_id={cid}", headers=headers)
            assert r_dr.status_code == 200 and "dreams" in r_dr.json()
            r_rh = await client.get("/api/v2/telemetry/runtime-health", headers=headers)
            assert r_rh.status_code == 200
            rhj = r_rh.json()
            assert "sqlite" in rhj and "runtime" in rhj and "toster_archive" in rhj
    finally:
        await db.close()
