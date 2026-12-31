from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telethon.errors import UserPrivacyRestrictedError
from telethon.tl.types import PeerChat

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.dm_bridge import (
    check_dm_incoming_access,
    ensure_dm_chat_provisioned,
    execute_send_dm,
    execute_shared_group_messages,
    invalidate_common_chats_cache,
    is_native_vision_enabled,
    reset_peer_flood_cooldown,
    resolve_verified_shared_groups,
)
from slavik_bot.llm import LLMClient
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.quotas import QuotaManager


@pytest.mark.asyncio
async def test_native_vision_per_chat_policy_and_llm_403_200_failopen():
    # Per-chat policy: SFW -> on, NSFW auto -> off, explicit override (Baza Bubra) -> on, explicit off -> off
    assert is_native_vision_enabled({"allow_nsfw": 0, "native_vision": -1}) is True
    assert is_native_vision_enabled({"allow_nsfw": 1, "native_vision": -1}) is False
    assert is_native_vision_enabled({"allow_nsfw": 1, "native_vision": 1}) is True
    assert is_native_vision_enabled({"allow_nsfw": 0, "native_vision": 0}) is False

    settings = Settings(
        telegram_api_id=1,
        telegram_api_hash="h",
        owner_id=1529155574,
        cliproxy_base_url="http://cliproxy.test/v1",
        cliproxy_api_key="test-key",
        default_chat_model="gpt-6.1-terra",
    )
    llm = LLMClient(settings)
    req = httpx.Request("POST", "http://cliproxy.test/v1/chat/completions")

    img_msgs = [
        {"role": "system", "content": "Ты Славик."},
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "Оцени арт [фото: девушка в аниме стиле]"},
                {"type": "text", "text": "[Прямое зрение: фото из #1]"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            ],
        },
    ]

    # Case 1: HTTP 403 content_policy / model_access_frozen -> retries text-only seamlessly
    seen_403: list[dict] = []

    async def fake_post_403(url, headers, json, timeout):
        seen_403.append(dict(json))
        if len(seen_403) == 1:
            return httpx.Response(
                403,
                request=req,
                text='{"error":{"code":"model_access_frozen","message":"The request did not pass content moderation"}}',
            )
        return httpx.Response(
            200,
            request=req,
            json={"choices": [{"message": {"content": "Нормальный арт по описанию"}, "finish_reason": "stop"}]},
        )

    llm._provider_post = fake_post_403
    out1 = await llm.chat_complete(img_msgs, model="gpt-6.1-terra", allow_fallback=False)
    assert out1["content"] == "Нормальный арт по описанию"
    assert len(seen_403) == 2
    assert isinstance(seen_403[0]["messages"][-1]["content"], list)
    assert isinstance(seen_403[1]["messages"][-1]["content"], str)

    # Case 2: HTTP 200 soft policy refusal -> retries text-only seamlessly on same model
    seen_200: list[dict] = []

    async def fake_post_200(url, headers, json, timeout):
        seen_200.append(dict(json))
        if len(seen_200) == 1:
            return httpx.Response(
                200,
                request=req,
                json={"choices": [{"message": {"content": "Извини, я не могу обработать откровенное изображение."}, "finish_reason": "stop"}]},
            )
        return httpx.Response(
            200,
            request=req,
            json={"choices": [{"message": {"content": "Стильный аниме-арт, свет хорошо лёг"}, "finish_reason": "stop"}]},
        )

    llm._provider_post = fake_post_200
    out2 = await llm.chat_complete(img_msgs, model="gpt-6.1-terra", allow_fallback=False)
    assert out2["content"] == "Стильный аниме-арт, свет хорошо лёг"
    assert len(seen_200) == 2
    assert isinstance(seen_200[0]["messages"][-1]["content"], list)
    assert isinstance(seen_200[1]["messages"][-1]["content"], str)


@pytest.mark.asyncio
async def test_dm_access_and_separate_tariff_quotas(tmp_path):
    invalidate_common_chats_cache()
    db = Database(tmp_path / "dm_quota.db")
    await db.connect()
    try:
        owner_id = 1529155574
        user_id = 777001
        stranger_id = 888002
        g1, g2, g3 = -100101, -100102, -100103

        await db.upsert_chat(g1, title="База Бубра", chat_type="group")
        await db.update_chat(g1, enabled=1, user_daily_msg_limit=24, user_daily_art_limit=6, daily_msg_limit=450)
        await db.upsert_chat(g2, title="Sharys Team", chat_type="group")
        await db.update_chat(g2, enabled=1, user_daily_msg_limit=24, user_daily_art_limit=6, daily_msg_limit=450)
        await db.upsert_chat(g3, title="Старая группа", chat_type="group")
        await db.update_chat(g3, enabled=1, user_daily_msg_limit=24, user_daily_art_limit=6)

        # Stranger with no common active groups is denied
        ok_s, rsn_s = await check_dm_incoming_access(
            None, db, None, stranger_id, None, common_chat_ids_override=set()
        )
        assert not ok_s and rsn_s == "dm_no_shared_group"

        # User sharing active group g1 is allowed and provisioned with 24/6/1 separate DM base
        ok_u, rsn_u = await check_dm_incoming_access(
            None, db, None, user_id, None, common_chat_ids_override={g1}
        )
        assert ok_u and rsn_u == "dm_shared_group"
        dm_chat = await ensure_dm_chat_provisioned(db, user_id, title="Вася", username="vasya")
        assert dm_chat["enabled"] == 1
        assert dm_chat["chat_type"] == "dm"
        assert dm_chat["user_daily_msg_limit"] == 24
        assert dm_chat["user_daily_art_limit"] == 6
        assert dm_chat["daily_msg_limit"] == 0
        assert dm_chat["dynamic_limits_enabled"] == 0

        # Manual opt-out (/слвыкл in DM) blocks incoming DM even with shared groups
        await db.update_chat(user_id, enabled=0, dm_opt_out=1)
        ok_opt, rsn_opt = await check_dm_incoming_access(
            None, db, None, user_id, await db.get_chat(user_id), common_chat_ids_override={g1}
        )
        assert not ok_opt and rsn_opt == "dm_opt_out"
        await db.update_chat(user_id, enabled=1, dm_opt_out=0)

        # Tariff inheritance in DM: PLUS in g1 (with +50 group bonus), PRO in g2, expired MAX in g3
        await db.set_subscription(g1, user_id, "plus", expires_at=None, bonus_msg=50, bonus_art=10)
        await db.set_subscription(g2, user_id, "pro", expires_at=time.time() + 86400)
        await db.set_subscription(g3, user_id, "max", expires_at=time.time() - 60)

        qm = QuotaManager(db, owner_id=owner_id)
        tier, bm, ba, _, src = await qm.get_effective_tier_with_source(user_id, user_id)
        assert tier == "pro"
        assert src == "group"
        # Group bonus_msg=50 must NOT bleed into DM!
        assert bm == 0 and ba == 0

        # Separate counters: consuming 3 messages in DM does NOT affect g1 usage (and vice versa)
        for _ in range(3):
            dec = await qm.check_and_consume(user_id, user_id, kind="msg", is_dm=True)
            assert dec.allowed
            assert dec.tier == "pro"
        # PRO in DM: 24 * 6 = 144 daily -> 141 remaining
        assert dec.remaining_daily == 141

        dec_g1 = await qm.check_and_consume(g1, user_id, kind="msg", is_dm=False)
        assert dec_g1.allowed
        assert dec_g1.tier == "plus"
        # PLUS in g1: 24 * 3 + 50 = 122 -> 121 remaining (untouched by 3 DM messages!)
        assert dec_g1.remaining_daily == 121

        # DM status mentions separate DM limits and inherited group tier
        st_html = await qm.format_user_status(user_id, user_id, "Вася")
        assert "Лимиты в ЛС (отдельно от групп)" in st_html
        assert "PRO" in st_html and "из группы" in st_html
        assert "3/144" in st_html
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_dm_shared_group_privacy_gate_and_memory_isolation(tmp_path):
    invalidate_common_chats_cache()
    db = Database(tmp_path / "dm_privacy.db")
    await db.connect()
    mem = MemoryEngine(db)
    await mem.ensure_schema()
    try:
        alice_id = 555001
        other_dm_id = 666002
        g_shared = -100501   # Both present + Alice chatted -> ALLOWED
        g_lurk = -100502     # Both present, Alice NEVER chatted -> DENIED for history/context
        g_kicked = -100503   # Alice chatted before, then KICKED (not in live common chats) -> DENIED
        g_secret = -100504   # Alice never in it -> DENIED

        for gid, title in (
            (g_shared, "Общая группа А"),
            (g_lurk, "Группа Молчуна Б"),
            (g_kicked, "Группа Откуда Кикнули В"),
            (g_secret, "Секретная Группа Г"),
        ):
            await db.upsert_chat(gid, title=title, chat_type="group")
            await db.update_chat(gid, enabled=1)

        await db.upsert_chat(alice_id, title="Алиса", chat_type="dm")
        await db.update_chat(alice_id, enabled=1)
        await db.upsert_chat(other_dm_id, title="Боб", chat_type="dm")
        await db.update_chat(other_dm_id, enabled=1)

        now = time.time()
        await db.save_message(g_shared, 10, alice_id, "Алиса", "alice", None, "Я люблю рамен из Акихабары", "", "", 0, now - 100)
        await db.save_message(g_lurk, 11, 999, "Петя", "petya", None, "Секрет группы Б", "", "", 0, now - 90)
        await db.save_message(g_kicked, 12, alice_id, "Алиса", "alice", None, "Старое сообщение до кика", "", "", 0, now - 80)
        await db.save_message(g_secret, 13, 999, "Петя", "petya", None, "Секрет группы Г", "", "", 0, now - 70)
        await db.save_message(other_dm_id, 14, other_dm_id, "Боб", "bob", None, "Приватный секрет Боба", "", "", 0, now - 60)

        # Live membership: Alice is currently ONLY in g_shared and g_lurk (kicked from g_kicked, never in g_secret)
        shared = await resolve_verified_shared_groups(
            None,
            db,
            alice_id,
            require_user_messages=True,
            common_chat_ids_override={g_shared, g_lurk},
        )
        assert [g["chat_id"] for g in shared] == [g_shared]

        # Tool security gate
        ctx = SimpleNamespace(
            is_dm=True,
            is_owner=False,
            chat_id=alice_id,
            sender_id=alice_id,
            chat={"chat_id": alice_id, "dm_source_chat_id": 0},
            db=db,
            client=None,
            shared_groups=shared,
        )
        ok_res = await execute_shared_group_messages(ctx, {"chat_id": g_shared, "action": "recent", "limit": 10})
        assert "Акихабары" in ok_res

        for forbidden_cid in (g_lurk, g_kicked, g_secret, other_dm_id):
            deny_raw = await execute_shared_group_messages(ctx, {"chat_id": forbidden_cid, "action": "recent"})
            deny = json.loads(deny_raw)
            assert deny["ok"] is False
            assert deny["error"] == "access_denied"

        # Memory 3.0 isolation: Alice's DM recalls federated fact from g_shared, NEVER from g_secret/other_dm,
        # and Alice's DM fact NEVER leaks back into g_shared!
        r_sh = await mem.upsert_memory_item(
            chat_id=g_shared, family="atomic", kind="fact",
            statement="Алиса обожает острый рамен из Акихабары",
            associative_cues=["Алиса", "рамен", "Акихабара"],
            subject_user_id=alice_id, speaker_user_id=alice_id,
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION), share_scope="federated",
        )
        await mem.upsert_memory_item(
            chat_id=g_secret, family="atomic", kind="fact",
            statement="Петя спрятал пароль от сейфа Акихабара",
            associative_cues=["сейф", "Акихабара", "пароль"],
            subject_user_id=999, speaker_user_id=999,
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION), share_scope="federated",
        )
        await mem.upsert_memory_item(
            chat_id=alice_id, family="atomic", kind="fact",
            statement="Личный секрет Алисы только для ЛС про Акихабару",
            associative_cues=["секрет", "Акихабара"],
            subject_user_id=alice_id, speaker_user_id=alice_id,
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION), share_scope="federated",
        )

        # In Alice's DM with extra_peer_chats=shared: recalls g_shared + alice_id, NEVER g_secret!
        s1_dm = await mem.recall_system1(
            chat_id=alice_id, query="Акихабара рамен", sender_id=alice_id,
            extra_peer_chats=shared,
        )
        dm_stmts = [x["statement"] for x in s1_dm.facts_situations]
        assert any("острый рамен" in s for s in dm_stmts)
        assert not any("пароль от сейфа" in s for s in dm_stmts)

        # memory_open allows opening g_shared item in DM, denies g_secret item
        open_ok = await mem.memory_open(chat_id=alice_id, ref=str(r_sh["id"]), extra_peer_chat_ids=[g_shared])
        assert open_ok["ok"] is True

        # Reverse direction: g_shared NEVER sees Alice's DM secret (DM items forced share_scope='local' & never federate)
        s1_grp = await mem.recall_system1(chat_id=g_shared, query="Акихабара секрет", sender_id=999)
        grp_stmts = [x["statement"] for x in s1_grp.facts_situations]
        assert not any("Личный секрет Алисы" in s for s in grp_stmts)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_proactive_send_dm_from_group_and_guards(tmp_path):
    invalidate_common_chats_cache()
    reset_peer_flood_cooldown()
    db = Database(tmp_path / "send_dm.db")
    await db.connect()
    try:
        group_id = -100777
        alice_id = 333001
        outsider_id = 444002
        bot_id = 999999
        await db.upsert_chat(group_id, title="Тестовая группа", chat_type="group")
        await db.update_chat(group_id, enabled=1)
        await db.save_message(group_id, 50, alice_id, "Алиса", "alice", None, "Скинь мне в лс пж", "", "", 0, time.time())

        # Live GetCommonChatsRequest only confirms Alice, including on subsequent turns.
        fake_client = AsyncMock(side_effect=lambda req: SimpleNamespace(
            chats=[PeerChat(-group_id)] if req.user_id == alice_id else [],
        ))
        fake_client.get_input_entity = AsyncMock(side_effect=lambda uid: uid)
        fake_client.get_me = AsyncMock(return_value=SimpleNamespace(id=bot_id))
        fake_client.get_entity = AsyncMock(return_value=SimpleNamespace(
            id=alice_id, first_name="Алиса", last_name="", username="alice", bot=False,
        ))
        fake_sender = SimpleNamespace(send_burst=AsyncMock(return_value=[7001]))
        ctx = SimpleNamespace(
            is_dm=False,
            chat_id=group_id,
            msg_id=50,
            sender_id=alice_id,
            sender_name="Алиса",
            sender_username="alice",
            chat={"chat_id": group_id, "title": "Тестовая группа"},
            db=db,
            client=fake_client,
            sender=fake_sender,
            settings=Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574),
            dm_sent_targets_in_turn=set(),
        )
        executor = SimpleNamespace(ctx=ctx)

        # 1. Successful proactive DM to group member
        res_ok = json.loads(await execute_send_dm(executor, {
            "user": "sender",
            "text": "Привет, держи файлик в личке!",
            "reason": "попросила скинуть в лс",
        }))
        assert res_ok["ok"] is True
        assert res_ok["target_user_id"] == alice_id
        assert res_ok["dm_msg_id"] == 7001

        # DM chat is provisioned & marked initiated by bot + outgoing message saved with source context
        dm_row = await db.get_chat(alice_id)
        assert dm_row["enabled"] == 1
        assert dm_row["dm_initiated_by_bot"] == 1
        assert dm_row["dm_source_chat_id"] == group_id
        dm_msgs = await db.get_recent_messages(alice_id, limit=5)
        assert len(dm_msgs) == 1
        assert dm_msgs[0]["is_bot"] == 1
        assert "Тестовая группа" in dm_msgs[0]["media_desc"]

        # 2. Duplicate in same turn blocked
        res_dup = json.loads(await execute_send_dm(executor, {
            "user": "sender", "text": "Ещё раз", "reason": "дубль",
        }))
        assert res_dup["ok"] is False and res_dup["error"] == "duplicate_dm_in_turn"

        # 3. Outsider not in this group blocked
        ctx.msg_id += 1
        ctx.dm_sent_targets_in_turn.clear()
        res_out = json.loads(await execute_send_dm(executor, {
            "user": str(outsider_id), "text": "Привет чужак", "reason": "тест",
        }))
        assert res_out["ok"] is False and res_out["error"] == "not_in_current_group"

        # 4. Unanswered streak guard (2nd DM succeeds on next turn, 3rd blocked until Alice replies)
        fake_sender.send_burst = AsyncMock(return_value=[7002])
        res_2 = json.loads(await execute_send_dm(executor, {
            "user": "sender", "text": "Второе сообщение", "reason": "уточнение",
        }))
        assert res_2["ok"] is True
        ctx.msg_id += 1
        ctx.dm_sent_targets_in_turn.clear()
        res_3 = json.loads(await execute_send_dm(executor, {
            "user": "sender", "text": "Третье без ответа", "reason": "спам",
        }))
        assert res_3["ok"] is False and res_3["error"] == "unanswered_dm_limit"

        # 5. UserPrivacyRestrictedError returns clean objective fact
        await db.save_message(alice_id, 7003, alice_id, "Алиса", "alice", None, "Ответила", "", "", 0, time.time() + 1)
        ctx.msg_id += 1
        ctx.dm_sent_targets_in_turn.clear()
        fake_sender.send_burst = AsyncMock(side_effect=UserPrivacyRestrictedError(request=None))
        res_priv = json.loads(await execute_send_dm(executor, {
            "user": "sender", "text": "Ещё раз", "reason": "тест приватности",
        }))
        assert res_priv["ok"] is False and res_priv["error"] == "privacy_restricted"
    finally:
        await db.close()
