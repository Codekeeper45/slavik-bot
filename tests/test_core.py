from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from slavik_bot.burst_sender import split_into_burst
from slavik_bot.config import settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient, is_nsfw_prompt
from slavik_bot.persona import (
    SLAVIK_DEEP_PROMPT,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from slavik_bot.quotas import QuotaManager
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.web_panel import create_app


def test_burst_nsfw_privacy_and_cache_split():
    parts = split_into_burst("Та ладно. || Ща гляну. || По факту всё проще.")
    assert parts == ["Та ладно", "Ща гляну", "По факту всё проще"], parts

    code = "Вот код:\n```python\nprint('hi')\n```"
    assert split_into_burst(code) == [code]

    assert is_nsfw_prompt("draw naked anime girl")
    assert is_nsfw_prompt("нарисуй эротику с фетишем")
    assert not is_nsfw_prompt("нарисуй кота в худи с видеокартой GTX 1050")

    # Ironclad privacy guard: no personal secrets/locations/medical/fetish in system prompt
    low_p = SLAVIK_DEEP_PROMPT.lower()
    for forbidden in ("ворзел", "буча", "мариупол", "киев", "общаг", "интисар", "васил", "психиатр", "надув", "груш", "стопы"):
        assert forbidden not in low_p, f"Forbidden private word leaked into prompt: {forbidden}"

    # Prompt-caching static prefix stability check
    persona_stub = {"system_prompt": SLAVIK_DEEP_PROMPT, "burst_enabled": 1}
    chat_stub = {"chat_id": -1001, "title": "Omni AI", "chat_type": "group", "allow_stickers": 1}
    s1 = build_static_system_prompt(persona_stub, chat_stub, [])
    s2 = build_static_system_prompt(persona_stub, chat_stub, [])
    assert s1 == s2 and len(s1) > 800
    dyn = build_dynamic_context_block(
        chat=chat_stub,
        owner_id=settings.owner_id,
        owner_username=settings.owner_username,
        sender_id=101,
        sender_name="Вася",
        sender_username="vasya",
        summary_row={"rolling_summary": "Обсуждали нейронки"},
        matched_lore=[],
    )
    assert "Omni AI" in dyn and "Вася" in dyn and "Обсуждали нейронки" in dyn
    print("[PASS] burst + NSFW + privacy guard + static/dynamic cache split")


async def test_db_quotas_dynamic_cooldown_llm_tts_and_panel():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "test.db")
        await db.connect()

        qm = QuotaManager(db, owner_id=settings.owner_id)
        await db.upsert_chat(-1001, title="TestChat", chat_type="group")
        await db.update_chat(
            -1001,
            enabled=1,
            daily_msg_limit=100,
            daily_art_limit=10,
            user_daily_msg_limit=8,
            user_daily_art_limit=2,
            art_cooldown_sec=30,
            dynamic_limits_enabled=1,
            dynamic_active_users_threshold=4,
            dynamic_chat_budget_pct=75,
        )

        # Free user has 5h window cap = max(4, (8 * 6) // 10) = 4 out of daily cap = 8
        for i in range(4):
            dec = await qm.check_and_consume(-1001, 4242, kind="msg")
            assert dec.allowed, f"msg {i} should be allowed"
        dec_blocked_1 = await qm.check_and_consume(-1001, 4242, kind="msg")
        assert not dec_blocked_1.allowed and dec_blocked_1.should_warn, "1st block must warn once"
        dec_blocked_2 = await qm.check_and_consume(-1001, 4242, kind="msg")
        assert not dec_blocked_2.allowed and not dec_blocked_2.should_warn, "2nd block must stay silent!"

        # Owner always allowed
        dec_owner = await qm.check_and_consume(-1001, settings.owner_id, kind="msg")
        assert dec_owner.allowed and dec_owner.tier == "owner"

        # Upgrade user 4242 to PRO -> allowed in quiet chat (only 1 active user in 5h)
        await db.set_subscription(-1001, 4242, "pro")
        dec_pro = await qm.check_and_consume(-1001, 4242, kind="msg")
        assert dec_pro.allowed and dec_pro.tier == "pro" and not dec_pro.dynamic_throttled

        # Trigger dynamic limits by adding 3 more distinct active users (total 4 >= threshold)
        for uid in (5001, 5002, 5003):
            d = await qm.check_and_consume(-1001, uid, kind="msg")
            assert d.allowed
        # Now PRO user 4242 (who already used 6 msgs >= free 5h cap 5) must be dynamically throttled!
        dec_dyn = await qm.check_and_consume(-1001, 4242, kind="msg")
        assert not dec_dyn.allowed and dec_dyn.dynamic_throttled, f"Expected dynamic throttle, got {dec_dyn}"

        # Art cooldown test: first art allowed, immediate second art blocked by chat_art_cooldown
        art1 = await qm.check_and_consume(-1001, 5001, kind="art")
        assert art1.allowed, f"first art must succeed: {art1}"
        art2 = await qm.check_and_consume(-1001, 5002, kind="art")
        assert not art2.allowed and art2.reason == "chat_art_cooldown", f"expected cooldown, got {art2}"

        # Chat history search test
        await db.save_message(-1001, 10, 5001, "Вася", "vasya", None, "Помнишь мы обсуждали GTX 1050 вчера?")
        hits = await db.search_messages(-1001, "GTX 1050", limit=5)
        assert len(hits) == 1 and "GTX 1050" in hits[0]["text"]
        print("[PASS] DB & QuotaManager (5h, silent cutoff, PRO, dynamic limits, art cooldown, history search)")

        # Live LLM & Sandbox Slavik persona check + FastAPI Web Panel offline test
        llm = LLMClient(settings)
        try:
            bot = SlavikUserbot(settings, db, llm)
            await bot.bootstrap_defaults()

            # FastAPI Web Panel auth, activity management, cache stats & zero-secret check (100% offline!)
            import httpx
            if not settings.web_panel_token:
                settings.web_panel_token = "tok_test_core"
            app = create_app(settings, db, llm, bot)
            hdrs = {"Authorization": f"Bearer {settings.web_panel_token}"}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as tc:
                assert (await tc.get("/api/status")).status_code == 401
                r_ok = await tc.get("/api/status", headers=hdrs)
                assert r_ok.status_code == 200
                j_st = r_ok.json()
                assert "art_jobs" in j_st and "cache_hit_pct" in j_st["stats"]
                body_txt = r_ok.text
                if settings.telegram_api_hash:
                    assert settings.telegram_api_hash not in body_txt
                if settings.cliproxy_api_key:
                    assert settings.cliproxy_api_key not in body_txt
                if settings.opencode_go_api_key:
                    assert settings.opencode_go_api_key not in body_txt
                if settings.web_panel_token:
                    assert settings.web_panel_token not in body_txt

                # Activity table GET + POST add/set/reset
                r_act = await tc.get("/api/chats/-1001/activity", headers=hdrs)
                assert r_act.status_code == 200 and r_act.json()["dynamic_active"] is True
                r_set = await tc.post("/api/chats/-1001/activity", headers=hdrs, json={"user_id": 4242, "action": "set", "value": 30})
                assert r_set.status_code == 200
                sub_after = await db.get_subscription(-1001, 4242)
                cap_after, _, _ = qm.compute_user_caps(await db.get_chat(-1001), "pro", sub_after["bonus_msg"], sub_after["bonus_art"], True)
                assert cap_after == 30, f"Expected cap 30 after set, got {cap_after}"
                r_rst = await tc.post("/api/chats/-1001/activity", headers=hdrs, json={"user_id": 5001, "action": "reset", "value": 0})
                assert r_rst.status_code == 200
            print("[PASS] Web Panel v1.1 API (auth, zero-secret, cache stats, art_jobs, activity set/reset)")

            if not (settings.opencode_go_api_key or settings.cliproxy_api_key):
                import pytest
                pytest.skip("live LLM API keys unavailable in local checkout (DB, Quota & Web Panel checks passed)")

            models = await llm.list_models()
            assert len(models) > 5, f"Expected models, got {models}"
            print(f"[PASS] Providers reachable ({len(models)} models)")

            sim = await bot.simulate_reply(
                "Славик ку, ты тут? Че думаешь про новые нейронки, опять хайп или рил годнота?",
                as_owner=True,
                persona_id="slavik",
            )
            assert sim["chunks"], "Empty reply from Slavik"
            print(f"[PASS] Live Slavik reply ({sim['model']}, {sim['latency_ms']}ms):")
            for ch in sim["chunks"]:
                print(f"    Slavik: {ch}")

            # Live TTS OGG Opus synthesis test
            ogg = await llm.synthesize_voice_ogg("Та ладно, проверка связи, всё работает", provider="edge")
            assert ogg[:4] == b"OggS" and len(ogg) > 1000, f"Invalid OGG voice bytes: len={len(ogg)}"
            print(f"[PASS] Voice OGG Opus synthesis ({len(ogg)} bytes)")
        finally:
            await llm.close()
            await db.close()


if __name__ == "__main__":
    test_burst_nsfw_privacy_and_cache_split()
    asyncio.run(test_db_quotas_dynamic_cooldown_llm_tts_and_panel())
    print("ALL TESTS PASSED!")
