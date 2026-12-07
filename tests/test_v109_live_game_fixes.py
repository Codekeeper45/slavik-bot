"""Regression tests for all real game & Storyteller bugs caught during v10.9 live Telegram Forum chaos runs."""
from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from slavik_bot.db import Database
from slavik_bot.games import ChatGameManager


def _make_photo_file(path: Path, seed_rgb: tuple[int, int, int]) -> Path:
    im = Image.new("RGB", (480, 480), seed_rgb)
    # Add high-contrast pattern so luminance stddev > 14 passes crop_guess junk filter
    px = im.load()
    for y in range(0, 480, 16):
        for x in range(0, 480, 16):
            if (x // 16 + y // 16) % 2 == 0:
                for dy in range(16):
                    for dx in range(16):
                        px[x + dx, y + dy] = (240 - seed_rgb[0] // 2, 230 - seed_rgb[1] // 2, 220 - seed_rgb[2] // 2)
    im.save(path, format="PNG")
    return path


@pytest.mark.asyncio
async def test_crop_guess_strictly_isolated_per_chat_and_anti_repeat(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "crop_iso.db"))
    await db.connect()
    try:
        # Other chat has a cross-chat visible photo ("фото от Алексей") — MUST NEVER leak into chat B's crop_guess!
        await db.upsert_chat(-100111, "Toster", "", "group")
        await db.upsert_chat(-100222, "Game Club", "", "group")
        p_other = _make_photo_file(tmp_path / "other.png", (40, 40, 40))
        p_cat = _make_photo_file(tmp_path / "cat.png", (200, 110, 40))
        p_rocket = _make_photo_file(tmp_path / "rocket.png", (40, 80, 210))

        await db.save_media_item(
            chat_id=-100111, source_msg_id=1, media_kind="photo",
            title="фото от Алексей", tags="фото, Алексей", note="", vision_desc="",
            file_path=str(p_other), mime_type="image/png", added_by=1,
        )
        await db.save_media_item(
            chat_id=-100222, source_msg_id=2, media_kind="photo",
            title="Рыжий кот", tags="кот, рыжий", note="", vision_desc="Рыжий кот на зелёном фоне",
            file_path=str(p_cat), mime_type="image/png", added_by=1,
        )
        await db.save_media_item(
            chat_id=-100222, source_msg_id=3, media_kind="photo",
            title="Красная ракета", tags="ракета, космос", note="", vision_desc="Красная ракета в космосе",
            file_path=str(p_rocket), mime_type="image/png", added_by=1,
        )

        gm = ChatGameManager(db, llm=None)  # type: ignore[arg-type]
        seen_answers: set[str] = set()
        for _ in range(2):
            res = await gm.start_game(-100222, "crop_guess", starter_id=10, starter_name="Alisa", thread_id=7)
            assert res["ok"] is True
            g = await gm.get_active(-100222)
            assert g is not None
            ans = g["state"]["answer"]
            assert "Алексей" not in ans
            assert ans in ("Рыжий кот", "Красная ракета")
            seen_answers.add(ans)
            await gm.stop_game(-100222)
        assert len(seen_answers) == 2, f"Expected anti-repeat across 2 rounds, got {seen_answers}"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_custom_show_deal_fuzzy_cards_aliases_and_midgame_leave(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "show.db"))
    await db.connect()
    try:
        sent_dms: list[tuple[int, str]] = []

        async def _fake_dm(uid: int, text: str):
            sent_dms.append((uid, text))
            return True, ""

        async def _noop_text(*a, **kw):
            return 1

        async def _noop_photo(*a, **kw):
            return 2

        async def _noop_poll(*a, **kw):
            return {}

        gm = ChatGameManager(db, llm=None)  # type: ignore[arg-type]
        gm.bind_runtime(send_dm_fn=_fake_dm, send_group_text_fn=_noop_text, send_group_photo_fn=_noop_photo, send_group_poll_fn=_noop_poll)

        r0 = await gm.start_game(-100333, "custom_show", starter_id=1, starter_name="Алиса (Embro)", topic="Бункер", thread_id=8)
        assert r0["ok"] is True
        assert "deal_cards" not in r0["public_prompt"]

        await gm.advance_action(-100333, "join", user_id=2, user_name="Боря (Embro)", username="embro_borya")
        r_start = await gm.advance_action(-100333, "deal", user_id=1, user_name="Алиса (Embro)")
        assert r_start["ok"] is True
        assert r_start["phase"] == "playing"

        # Empty deal_cards returns helpful self-correction guidance
        r_empty = await gm.advance_action(-100333, "deal_cards", data={})
        assert r_empty["ok"] is False
        assert "cards" in r_empty["message"]

        # Fuzzy first-name keys AND top-level dict without nested "cards" BOTH work
        r_cards = await gm.advance_action(-100333, "deal_cards", data={"Алиса": "Инженер", "Боря": "Хирург"})
        assert r_cards["ok"] is True
        assert r_cards["dealt"] == 2
        assert len(sent_dms) == 2

        # Mid-game leave sets status="left" cleanly
        r_lv = await gm.try_handle_fast_input(-100333, 2, "Боря (Embro)", "embro_borya", "выхожу", is_dm=False, thread_id=8)
        assert r_lv and "покинул шоу" in (r_lv.get("reply") or "")

        # Aliases: score / end work seamlessly
        r_aw = await gm.advance_action(-100333, "score", user_id=1, user_name="Алиса (Embro)", points=150)
        assert r_aw["ok"] is True and r_aw["awarded"] == 150
        r_end = await gm.advance_action(-100333, "end", user_id=1, user_name="Алиса (Embro)")
        assert r_end["ok"] is True and r_end["finished"] is True
        assert await gm.get_active(-100333) is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_clocktower_passive_night1_no_duplicate_night_photo_and_grimoire_thread_id(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "ct_thread.db"))
    await db.connect()
    try:
        photos: list[tuple[str, str, int]] = []

        async def _fake_dm(uid: int, text: str):
            return True, ""

        async def _fake_text(cid: int, text: str, *, thread_id: int = 0):
            return 10

        async def _fake_photo(cid: int, data: bytes, filename: str, caption: str, *, thread_id: int = 0):
            photos.append((filename, caption, thread_id))
            return 20

        async def _fake_poll(cid: int, question: str, options: list[str], *, thread_id: int = 0):
            return {"poll_id": "p1", "msg_id": 30}

        gm = ChatGameManager(db, llm=None)  # type: ignore[arg-type]
        gm.bind_runtime(send_dm_fn=_fake_dm, send_group_text_fn=_fake_text, send_group_photo_fn=_fake_photo, send_group_poll_fn=_fake_poll)

        await gm.start_game(-100444, "clocktower", starter_id=1, starter_name="Алиса", thread_id=3)
        for uid, nm in [(2, "Боря"), (3, "Вика"), (4, "Глеб"), (5, "Дима")]:
            await gm.advance_action(-100444, "join", user_id=uid, user_name=nm)

        # Force 5 passive-only Night 1 roles (no interactive Night 1 DM choice)
        r_deal = await gm.advance_action(
            -100444, "deal", user_id=1, user_name="Алиса",
            data={"demon": "vortox", "roles": ["flowergirl", "town_crier", "mathematician", "evil_twin", "vortox"]},
        )
        assert r_deal["ok"] is True
        assert r_deal["phase"] == "day"
        assert "мгновенно" in r_deal["message"]
        # Must post ONLY Dawn photo (in thread_id=3), NOT a contradictory "Первая ночь" photo after Dawn!
        assert len(photos) == 1
        assert "day1" in photos[0][0]
        assert photos[0][2] == 3

        # Natural "+1" vote during active nomination works
        r_nom = await gm.try_handle_fast_input(-100444, 1, "Алиса", "", "номинирую Боря", is_dm=False, thread_id=3)
        assert r_nom and "Номинация" in (r_nom.get("reply") or "")
        r_v = await gm.try_handle_fast_input(-100444, 1, "Алиса", "", "+1", is_dm=False, thread_id=3)
        assert r_v and "ЗА" in (r_v.get("reply") or "")

        # Stop game posts Grimoire reveal PNG strictly to thread_id=3 (NOT 0!)
        photos.clear()
        r_stop = await gm.stop_game(-100444)
        assert r_stop["ok"] is True
        assert len(photos) == 1
        assert photos[0][0] == "grimoire_reveal.png"
        assert photos[0][2] == 3
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_spy_natural_voting_guess_and_clean_dm_placeholders(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "spy_nat.db"))
    await db.connect()
    try:
        dms: list[tuple[int, str]] = []

        async def _fake_dm(uid: int, text: str):
            dms.append((uid, text))
            return True, ""

        async def _noop(*a, **kw):
            return {}

        gm = ChatGameManager(db, llm=None)  # type: ignore[arg-type]
        gm.bind_runtime(send_dm_fn=_fake_dm, send_group_text_fn=_noop, send_group_photo_fn=_noop, send_group_poll_fn=_noop)

        await gm.start_game(-100555, "spy", starter_id=1, starter_name="Алиса", thread_id=4)
        await gm.advance_action(-100555, "join", user_id=2, user_name="Боря")
        await gm.advance_action(-100555, "join", user_id=3, user_name="Вика")
        r_deal = await gm.advance_action(-100555, "deal", user_id=1, user_name="Алиса")
        assert r_deal["ok"] is True
        # No raw angle-bracket placeholders like <название> that get stripped by HTML cleaners
        for _, txt in dms:
            assert "<название>" not in txt

        # Natural Russian "голосую за Боря" works & formats tally cleanly without raw Python dict
        r_vote = await gm.try_handle_fast_input(-100555, 1, "Алиса", "", "голосую за Боря", is_dm=False, thread_id=4)
        assert r_vote and "Голос принят за **Боря** (Боря: 1)." == (r_vote.get("reply") or "")
        assert "{" not in (r_vote.get("reply") or "")

        # Spy "шпион: <location>" works
        g = await gm.get_active(-100555)
        assert g is not None
        spy_uid = int(g["state"]["spy_uids"][0])
        loc = g["state"]["location"]
        r_guess = await gm.try_handle_fast_input(-100555, spy_uid, "Шпион", "", f"шпион: {loc}", is_dm=False, thread_id=4)
        assert r_guess and "угадал локацию" in (r_guess.get("reply") or "")
        assert await gm.get_active(-100555) is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_clocktower_witch_curse_public_msg_and_dead_snake_charmer_rule_reject(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "ct_witch_sc.db"))
    await db.connect()
    try:
        async def _fake_dm(uid: int, text: str):
            return True, ""

        async def _noop(*a, **kw):
            return 1

        async def _noop_poll(*a, **kw):
            return {"poll_id": "p2", "msg_id": 2}

        gm = ChatGameManager(db, llm=None)  # type: ignore[arg-type]
        gm.bind_runtime(send_dm_fn=_fake_dm, send_group_text_fn=_noop, send_group_photo_fn=_noop, send_group_poll_fn=_noop_poll)

        await gm.start_game(-100666, "clocktower", starter_id=1, starter_name="Алиса", thread_id=3)
        for uid, nm in [(2, "Боря"), (3, "Вика"), (4, "Глеб"), (5, "Дима")]:
            await gm.advance_action(-100666, "join", user_id=uid, user_name=nm)

        await gm.advance_action(
            -100666, "deal", user_id=1, user_name="Алиса",
            data={"demon": "no_dashii", "roles": ["snake_charmer", "clockmaker", "flowergirl", "witch", "no_dashii"]},
        )
        g = await gm.get_active(-100666)
        assert g is not None
        st = g["state"]
        sc_p = next(p for p in st["players"] if p["role_id"] == "snake_charmer")
        witch_p = next(p for p in st["players"] if p["role_id"] == "witch")
        cm_p = next(p for p in st["players"] if p["role_id"] == "clockmaker")
        fg_p = next(p for p in st["players"] if p["role_id"] == "flowergirl")

        # Complete Night 1: Snake Charmer picks cm_p, Witch curses cm_p!
        for _ in range(4):
            g_n = await gm.get_active(-100666)
            if not g_n or g_n["state"]["phase"] == "day":
                break
            auid = int(g_n["state"]["night_queue"][g_n["state"]["night_idx"]]["actor_uid"])
            await gm.try_handle_fast_input(auid, auid, "P", "", cm_p["name"], is_dm=True)

        g_d = await gm.get_active(-100666)
        assert g_d and g_d["state"]["phase"] == "day"

        # Cursed player (cm_p) nominates fg_p -> Witch curse MUST announce death publicly in reply!
        r_nom = await gm.try_handle_fast_input(-100666, int(cm_p["uid"]), cm_p["name"], "", f"номинирую {fg_p['name']}", is_dm=False, thread_id=3)
        assert r_nom and "Проклятие Ведьмы" in (r_nom.get("reply") or "")
        assert cm_p["name"] in (r_nom.get("reply") or "")

        # Close vote (0 votes -> no exec) and go to Night 2 so Snake Charmer wakes while cm_p is DEAD
        await gm.advance_action(-100666, "close_vote")
        await gm.advance_action(-100666, "dusk")

        # Snake Charmer tries to pick dead cm_p in DM -> instant rule_reject re-prompt!
        r_rej = await gm.try_handle_fast_input(int(sc_p["uid"]), int(sc_p["uid"]), sc_p["name"], "", cm_p["name"], is_dm=True)
        assert r_rej and r_rej.get("handled") is True
        assert "уже мёртв" in (r_rej.get("reply") or "")
        # Still awaiting Snake Charmer's living target!
        g_n2 = await gm.get_active(-100666)
        assert g_n2 and g_n2["state"]["phase"] == "other_night"
    finally:
        await db.close()
