"""Comprehensive tests for Eq. 5 Cross-Chat Federation & Strided 50-Message Dialogue Sliding Window."""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from slavik_bot.db import Database
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine, compute_chat_overlap
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.ref_engine import RefEngine
from slavik_bot.web_panel import create_app


def test_eq5_overlap_math_boundaries():
    # Empty set -> fail closed
    assert not compute_chat_overlap([], [1, 2, 3]).qualified
    # Tiny 2-person chat -> blocked (pseudo-DM protection)
    r_tiny = compute_chat_overlap([1, 2], [1, 2, 3, 4])
    assert not r_tiny.qualified and r_tiny.reason == "below_min_active_each"
    # 3 spammers inside a 100-person chat -> jaccard = 3/100 = 0.03 < 0.15 -> blocked!
    r_spam = compute_chat_overlap([1, 2, 3], list(range(1, 101)))
    assert not r_spam.qualified and r_spam.reason == "below_min_jaccard"
    # 4-person inner subchat inside a 20-person main chat -> overlap=1.0, jaccard=0.20 >= 0.15 -> QUALIFIED!
    r_sub = compute_chat_overlap([1, 2, 3, 4], list(range(1, 21)))
    assert r_sub.qualified
    assert r_sub.shared_count == 4
    assert r_sub.overlap_ratio == 1.0
    assert r_sub.jaccard == 0.2


@pytest.mark.asyncio
async def test_cross_chat_federation_end_to_end_and_security(tmp_path: Path):
    db = Database(tmp_path / "fed.db")
    await db.connect()
    eng = MemoryEngine(db)
    ref = RefEngine(db, llm=None, memory_engine=eng)
    await eng.ensure_schema()

    chat_a = -100100001
    chat_b = -100100002
    chat_c = -100100003
    dm_chat = 555111
    now = time.time()

    try:
        for cid, title, ctype in (
            (chat_a, "Основной Тостер", "supergroup"),
            (chat_b, "Сабчат Мемов", "supergroup"),
            (chat_c, "Чужая Группа", "supergroup"),
            (dm_chat, "Личка", "dm"),
        ):
            await db.upsert_chat(cid, title, ctype)
            await db.update_chat(cid, enabled=1)

        async def _put(c: int, mid: int, uid: int, name: str, txt: str, ts_v: float, bot_flag: bool = False):
            await db.save_message(
                chat_id=c, msg_id=mid, sender_id=uid, sender_name=name,
                sender_username="", text=txt, reply_to_msg_id=None, ts=ts_v, is_bot=bot_flag,
            )

        # Seed 4 shared active humans in A & B (each sends 2+ messages), plus 2 extra in A -> overlap=1.0, jaccard=4/6=0.67
        # Chat C has completely different people (users 901..905)
        msg_id = 1
        for uid in (101, 102, 103, 104):
            for _ in range(2):
                await _put(chat_a, msg_id, uid, f"U{uid}", "hi a", now - 60)
                msg_id += 1
                await _put(chat_b, msg_id, uid, f"U{uid}", "hi b", now - 60)
                msg_id += 1
        for uid in (105, 106):
            for _ in range(2):
                await _put(chat_a, msg_id, uid, f"U{uid}", "only a", now - 60)
                msg_id += 1
        for uid in (901, 902, 903, 904):
            for _ in range(2):
                await _put(chat_c, msg_id, uid, f"U{uid}", "hi c", now - 60)
                msg_id += 1
        # DM messages from shared user 101 must NEVER federate
        await _put(dm_chat, 1, 101, "U101", "dm secret", now - 60)

        rec = await eng.recompute_chat_federation()
        assert rec["auto_qualified"] == 1

        peers_b = await eng.get_federated_peers(chat_b)
        assert [p["chat_id"] for p in peers_b] == [chat_a]
        assert await eng.get_federated_peers(chat_c) == []
        assert await eng.get_federated_peers(dm_chat) == []

        # Store 1 federated fact, 1 local-only fact, and 1 re-ingested (non-native origin) fact in Chat A
        r_fed = await eng.upsert_memory_item(
            chat_id=chat_a, family="atomic", subject_user_id=101, speaker_user_id=101,
            statement="Участник 101 собирает ретро-синтезаторы Roland Juno",
            associative_cues=["синтезатор", "roland", "juno"],
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
            share_scope="federated",
        )
        r_loc = await eng.upsert_memory_item(
            chat_id=chat_a, family="atomic", subject_user_id=101, speaker_user_id=101,
            statement="Секретный локальный пароль синтезатора Roland 999",
            associative_cues=["синтезатор", "пароль", "roland"],
            authority_tier=int(AuthorityTier.ADMIN_POLICY),
            share_scope="local",
        )
        r_2hop = await eng.upsert_memory_item(
            chat_id=chat_a, origin_chat_id=chat_c, family="atomic", subject_user_id=901,
            statement="Транзитный факт из C про синтезатор Roland",
            associative_cues=["синтезатор", "roland"],
            authority_tier=int(AuthorityTier.ADMIN_POLICY),
            share_scope="federated",
        )

        # Recall in Chat B MUST surface r_fed with attribution, NEVER r_loc (local) or r_2hop (non-native origin)!
        s1_b = await eng.recall_system1(chat_id=chat_b, query="кто любит синтезаторы Roland Juno?", sender_id=102)
        ids_b = [f["id"] for f in s1_b.facts_situations]
        assert r_fed["id"] in ids_b
        assert r_loc["id"] not in ids_b
        assert r_2hop["id"] not in ids_b
        hit = next(f for f in s1_b.facts_situations if f["id"] == r_fed["id"])
        assert hit["is_federated"] is True
        assert hit["source_chat_title"] == "Основной Тостер"
        assert "Основной Тостер" in s1_b.rendered_dynamic_block

        # memory_open across federated boundary succeeds for r_fed, denies r_loc & r_2hop!
        op_ok = await eng.memory_open(chat_id=chat_b, ref=f"#{r_fed['id']}")
        assert op_ok["ok"] is True
        op_loc = await eng.memory_open(chat_id=chat_b, ref=f"#{r_loc['id']}")
        assert op_loc["ok"] is False
        op_2hop = await eng.memory_open(chat_id=chat_b, ref=f"#{r_2hop['id']}")
        assert op_2hop["ok"] is False

        # Visual entity registered in Chat A is discoverable in federated Chat B!
        await ref.upsert_visual_entity(
            chat_id=chat_a, slug="zaya_oc", name="Зая", aliases="Зайка",
            namespace="community_oc", must_have="белые ушки",
        )
        ve_b = await ref.resolve_visual_entity(chat_b, "нарисуй Заю")
        assert ve_b is not None and ve_b["slug"] == "zaya_oc" and ve_b["is_federated"] is True

        # Bilateral forget_me in TARGET chat B immediately blocks user 101's federated facts from Chat A!
        await eng.forget_user(chat_id=chat_b, user_id=101, all_chats=False)
        s1_b_after_forget = await eng.recall_system1(chat_id=chat_b, query="синтезаторы Roland Juno", sender_id=102)
        assert r_fed["id"] not in [f["id"] for f in s1_b_after_forget.facts_situations]
        op_fgt = await eng.memory_open(chat_id=chat_b, ref=f"#{r_fed['id']}")
        assert op_fgt["ok"] is False and op_fgt.get("status") == "erased"

        # Bilateral blocked override vetoes link completely
        await eng.set_federation_link(chat_a, chat_b, "blocked")
        assert await eng.get_federated_peers(chat_b) == []
        assert await eng.get_federated_peers(chat_a) == []

        # Even if linked, setting `isolated` on either side vetoes everything!
        await eng.set_federation_link(chat_a, chat_b, "linked")
        assert len(await eng.get_federated_peers(chat_b)) == 1
        # Resetting to `auto` MUST NOT deadlock on _write_lock!
        res_auto = await eng.set_federation_link(chat_a, chat_b, "auto")
        assert res_auto["ok"] is True and res_auto["status"] == "auto"

        # Cross-chat & non-owner authority tampering via change_item MUST raise PermissionError!
        with pytest.raises(PermissionError):
            await eng.change_item(item_id=r_fed["id"], op="archive", expected_chat_id=chat_b)
        with pytest.raises(PermissionError):
            await eng.change_item(
                item_id=r_fed["id"], op="archive",
                actor_user_id=999, authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
                expected_chat_id=chat_a,
            )

        await eng.set_policy(chat_a, patch={"federation_mode": "isolated"})
        assert await eng.get_federated_peers(chat_b) == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_strided_50_message_sliding_window_and_kv_cache_prefix(tmp_path: Path):
    db = Database(tmp_path / "win.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()

    cid = -100999888
    now = time.time()
    try:
        await db.upsert_chat(cid, "Dialogue Chat", "supergroup")
        await db.update_chat(cid, enabled=1)

        # Seed 75 alternating messages (msg_id 1..75)
        for i in range(1, 76):
            is_bot = (i % 4 == 0)
            await db.save_message(
                chat_id=cid,
                msg_id=i,
                sender_id=0 if is_bot else (200 + (i % 3)),
                sender_name="Славик" if is_bot else f"Юзер{i % 3}",
                sender_username="",
                text=f"Реплика номер {i} в живом диалоге",
                reply_to_msg_id=None,
                ts=now - (100 - i) * 10,
                is_bot=is_bot,
            )

        # 1. First window resolution -> exact last 50 messages (#26..#75), exact earlier_count=25!
        w1 = await eng.resolve_sliding_window(chat_id=cid)
        assert w1["window_count"] == 50
        assert w1["first_msg_id"] == 26
        assert w1["last_msg_id"] == 75
        assert w1["anchor_msg_id"] == 26
        assert w1["earlier_count"] == 25

        p1 = assemble_chat_messages(
            static_sys="SYS_STATIC",
            dyn_ctx="DYN_TURN_1",
            recent_msgs=w1["messages"],
            sender_name="Юзер1",
            msg_id=75,
            trigger_text="Реплика номер 75",
            window_meta=w1,
            pure_dialogue_window=True,
        )
        # Ensure all 50 messages are inside the dialogue turns and boundary marker is in final volatile tail!
        assert p1.blocks["window"]["count"] == 50
        assert p1.blocks["window"]["earlier_count"] == 25
        assert "последние 50 сообщ. (#26..#75)" in p1.messages[-1]["content"]
        assert "ещё 25 сообщ." in p1.messages[-1]["content"]

        # 2. Append 8 more messages (#76..#83 -> total 58 <= 50 + 16): anchor MUST stay 26 & earlier messages byte-identical!
        for i in range(76, 84):
            is_bot = (i % 4 == 0)
            await db.save_message(
                chat_id=cid, msg_id=i, sender_id=0 if is_bot else 201,
                sender_name="Славик" if is_bot else "Юзер1",
                sender_username="", text=f"Новая реплика {i}", reply_to_msg_id=None, ts=now + i, is_bot=is_bot,
            )
        w2 = await eng.resolve_sliding_window(chat_id=cid)
        assert w2["anchor_msg_id"] == 26
        assert w2["window_count"] == 58
        assert w2["advanced"] is False
        assert w2["earlier_count"] == 25

        p2 = assemble_chat_messages(
            static_sys="SYS_STATIC",
            dyn_ctx="DYN_TURN_2_DIFFERENT",
            recent_msgs=w2["messages"],
            sender_name="Юзер1",
            msg_id=83,
            trigger_text="Новая реплика 83",
            window_meta=w2,
            pure_dialogue_window=True,
        )
        # Every message before the appended tail MUST remain 100% byte-identical for KV-cache reuse!
        assert p1.messages[:-1] == p2.messages[: len(p1.messages) - 1]

        # 3. Append 9 more messages (#84..#92 -> 67 > 50 + 16): anchor cleanly advances to #43 (leaving exact 50 msgs)!
        for i in range(84, 93):
            await db.save_message(
                chat_id=cid, msg_id=i, sender_id=202, sender_name="Юзер2",
                sender_username="", text=f"Ролловер реплика {i}", reply_to_msg_id=None, ts=now + i, is_bot=False,
            )
        w3 = await eng.resolve_sliding_window(chat_id=cid)
        assert w3["advanced"] is True
        assert w3["window_count"] == 50
        assert w3["first_msg_id"] == 43
        assert w3["anchor_msg_id"] == 43
        assert w3["earlier_count"] == 42

        # 4. Panel 2.0 API endpoints for federation & dry-run window preview
        settings = SimpleNamespace(
            db_path=tmp_path / "win.db",
            web_panel_token="tok-v60",
            owner_id=1529155574,
            owner_username="Embir1",
            live_context_char_budget=42000,
        )
        bot = SimpleNamespace(memory_engine=eng, ref_engine=RefEngine(db, None, eng), me=None)
        app = create_app(settings=settings, db=db, llm=None, bot=bot)
        headers = {"Authorization": "Bearer tok-v60"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            r_prev = await client.post(
                "/api/v2/recall/preview",
                json={"chat_id": cid, "query": "проверка окна"},
                headers=headers,
            )
            assert r_prev.status_code == 200
            pj = r_prev.json()
            assert pj["side_effects"] == 0
            assert pj["window"]["window_count"] == 50
            assert pj["window"]["earlier_count"] == 42

            r_fed = await client.get(f"/api/v2/chats/{cid}/federation", headers=headers)
            assert r_fed.status_code == 200 and r_fed.json()["chat_id"] == cid

            r_rec = await client.post("/api/v2/federation/recompute", headers=headers)
            assert r_rec.status_code == 200 and r_rec.json()["ok"] is True
    finally:
        await db.close()
