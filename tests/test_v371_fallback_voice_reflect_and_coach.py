"""v37.1 regression tests for #819520 review fixes:
1. Dialogue fallback keeps CliProxy gpt-6.1-terra BEFORE weak custom/glm-5.3-flash on ikhdev 402/503.
2. Vision safety & vision_describe(allow_fallback=False) respect cooldowns without 402/429 retry storms.
3. Single-speaker Fish send_voice unwraps to real voice_id/name (never 'multi(1)') and hints [SILENT].
4. Leaked history echo `[отправил голосовое: ...]` is suppressed without touching _clean_final_text.
5. maybe_reflect_episode receives actual delivered tool actions so it never hallucinates non-delivery.
6. StyleCoach cools down 404/403/402 models and walks a 3-step failover chain.
"""
from __future__ import annotations

import base64
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from slavik_bot import llm as llm_mod
from slavik_bot import style_coach as sc
from slavik_bot.config import Settings
from slavik_bot.llm import LLMClient
from slavik_bot.memory import MemoryManager
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import ToolContext, ToolExecutor

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


@pytest.mark.asyncio
async def test_ikhdev_402_falls_back_to_cliproxy_terra_before_glm_flash():
    st = Settings(
        cliproxy_base_url="https://cliproxy.test/v1",
        cliproxy_api_key="cp-key",
        opencode_go_api_key="oc-key",
        custom_llm_base_url="https://ikhdev.test/v1",
        custom_llm_api_key="ik-key",
        default_chat_model="custom/gpt-6.1-terra",
    )
    llm = LLMClient(st)
    seen: list[tuple[str, str]] = []

    async def fake_post(url, **kw):
        body = kw.get("json") or {}
        mdl = str(body.get("model") or "")
        seen.append((url, mdl))
        if "ikhdev.test" in url:
            return httpx.Response(
                402,
                json={"error": {"code": "insufficient_balance", "message": "Insufficient balance"}},
                request=httpx.Request("POST", url),
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "живой ответ с CliProxy Terra"}, "finish_reason": "stop"}], "usage": {}},
            request=httpx.Request("POST", url),
        )

    llm._http.post = fake_post  # type: ignore[method-assign]
    try:
        res = await llm.chat_complete(
            [{"role": "user", "content": "привет"}],
            model="custom/gpt-6.1-terra",
            session_key="chat_-1002567687026",
        )
        assert res["model"] == "gpt-6.1-terra"
        assert res["content"] == "живой ответ с CliProxy Terra"
        assert seen == [
            ("https://ikhdev.test/v1/chat/completions", "gpt-6.1-terra"),
            ("https://cliproxy.test/v1/chat/completions", "gpt-6.1-terra"),
        ]
        # After 402 cooldown on custom/gpt-6.1-terra, effective_dialogue_route immediately predicts CliProxy Terra
        assert llm.effective_dialogue_route("custom/gpt-6.1-terra") == "gpt-6.1-terra"
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_check_image_safety_and_vision_no_fallback_respect_cooldowns(monkeypatch):
    monkeypatch.setattr(llm_mod, "_OPENCODE_429_UNTIL", 0.0)
    st = Settings(
        cliproxy_base_url="https://cliproxy.test/v1",
        cliproxy_api_key="cp-key",
        opencode_go_api_key="oc-key",
        openrouter_api_key="or-key",
        custom_llm_base_url="https://ikhdev.test/v1",
        custom_llm_api_key="ik-key",
        default_aux_model="custom/deepseek-v4.1-flash-1017",
        default_chat_model="custom/gpt-6.1-terra",
    )
    llm = LLMClient(st)
    # Mark dead/empty-balance models cooled as in live prod
    llm._mark_model_cooldown("custom/muse-ember-1.1", 402, "insufficient_balance")
    llm._mark_model_cooldown("custom/gpt-6.1-terra", 402, "insufficient_balance")
    llm._mark_model_cooldown("custom/deepseek-v4.1-flash-1017", 503, "capacity")
    llm._mark_model_cooldown("opencode-go/muse-ember-1.1", 429, "GoUsageLimitError")
    llm._openrouter_402_until = time.monotonic() + 3600.0
    llm._opencode_429_until = time.monotonic() + 3600.0

    called_models: list[str] = []

    async def fake_vision(raw, *, mime_type="image/jpeg", prompt="", model=None, allow_fallback=True, **kw):
        called_models.append(str(model))
        return '{"safe": true, "category": "safe", "reason": "Безопасно"}'

    llm.vision_describe = fake_vision  # type: ignore[method-assign]
    try:
        # Force Tier-2 safety backup path by disabling decisions model
        llm._decisions_402_until = time.monotonic() + 3600.0
        verdict = await llm.check_image_safety(_TINY_PNG, mime_type="image/png", vision_model="custom/muse-ember-1.1")
        assert verdict["safe"] is True
        # Should jump straight to healthy CliProxy gpt-6.1-terra without touching any of the 4 cooled models!
        assert called_models == ["gpt-6.1-terra"]
    finally:
        await llm.close()

    # Also verify vision_describe(..., allow_fallback=False) does NOT expand custom/muse-ember-1.1 into opencode-go/openrouter
    llm2 = LLMClient(st)
    seen_chat: list[str] = []

    async def fake_chat(msgs, *, model=None, **kw):
        seen_chat.append(str(model))
        raise RuntimeError(f"402 on {model}")

    llm2.chat_complete = fake_chat  # type: ignore[method-assign]
    try:
        with pytest.raises(RuntimeError):
            await llm2.vision_describe(_TINY_PNG, mime_type="image/png", model="custom/muse-ember-1.1", allow_fallback=False)
        assert seen_chat == ["custom/muse-ember-1.1"]
    finally:
        await llm2.close()


@pytest.mark.asyncio
async def test_single_speaker_send_voice_unwraps_no_multi1_and_hints_silent():
    gemma_vid = "2debab36c7a64d47aa84cfa0b41175fa"
    st = Settings(fish_audio_api_key="fish-key")
    llm = LLMClient(st)
    fish_bodies: list[dict] = []

    async def fake_post(url, **kw):
        fish_bodies.append(dict(kw.get("json") or {}))
        return httpx.Response(200, content=b"OggS" + b"\x00" * 120, request=httpx.Request("POST", url))

    llm._http.post = fake_post  # type: ignore[method-assign]
    try:
        meta: dict[str, str] = {}
        ogg = await llm.synthesize_voice_ogg(
            "Гемма: Жила-была в чате компания.",
            provider="fish",
            voice=gemma_vid,
            speakers=[{"name": "Гемма", "voice": gemma_vid}],
            meta_out=meta,
        )
        assert ogg.startswith(b"OggS")
        assert meta["voice"] == gemma_vid
        assert "multi(" not in meta["voice"]
        assert fish_bodies[0]["reference_id"] == gemma_vid
        assert not fish_bodies[0]["text"].startswith("Гемма:")
    finally:
        await llm.close()

    # Also test ToolExecutor._do_send_voice unwraps 1-speaker list cleanly and hints [SILENT]
    recorded_media: list[tuple] = []
    synth_calls: list[dict] = []

    async def fake_synth(txt, **kw):
        synth_calls.append({"txt": txt, **kw})
        if isinstance(kw.get("meta_out"), dict):
            kw["meta_out"].update({"provider": "fish", "model": "s3-pro-free", "voice": gemma_vid})
        return b"OggS" + b"\x00" * 100

    ctx = ToolContext(
        client=SimpleNamespace(),
        db=SimpleNamespace(get_setting=AsyncMock(return_value="fish"), save_message=AsyncMock()),
        llm=SimpleNamespace(
            synthesize_voice_ogg=fake_synth,
            gemini_tts=SimpleNamespace(available=False),
        ),
        memory=SimpleNamespace(),
        quotas=SimpleNamespace(),
        sender=SimpleNamespace(send_file_safe=AsyncMock(return_value=819518)),
        art=SimpleNamespace(),
        fish=SimpleNamespace(available=True),
        sandbox=SimpleNamespace(),
        settings=st,
        chat={"chat_id": -1002567687026, "allow_voice": 1},
        chat_id=-1002567687026,
        msg_id=819515,
        sender_id=1529155574,
        sender_name="Embro",
        persona={"id": "slavik"},
        trigger_text="не шепотом со смехом",
    )
    ex = ToolExecutor(ctx)
    ex._record_bot_media = AsyncMock(side_effect=lambda *a, **kw: recorded_media.append(a))  # type: ignore[method-assign]
    out = await ex._do_send_voice(
        "Жила-была сказка [laugh]",
        voice_id=gemma_vid,
        speakers=[{"name": "Гемма", "voice": gemma_vid}],
    )
    assert synth_calls[0]["speakers"] is None
    assert "multi(1)" not in out
    assert "[SILENT]" in out
    assert recorded_media and "multi(1)" not in recorded_media[0][2]


def test_leaked_media_history_echo_detector():
    # Exact leak from #819520
    leak_819520 = (
        "[отправил голосовое: Голосовое (Fish Audio s3-pro-free, multi(1) (multi(1)) | стиль: "
        "Женский голос Геммы, звонкий и ласковый, с живым смехом и иронией, storyteller): [chuckle] Жила-была]"
    )
    assert SlavikUserbot._is_leaked_media_history_echo(leak_819520) is True
    assert SlavikUserbot._is_leaked_media_history_echo("[#819518] [отправил голосовое: тест") is True
    assert SlavikUserbot._is_leaked_media_history_echo("[отправил стикер]") is True
    assert SlavikUserbot._is_leaked_media_history_echo("Голосовое отправлено (msg_id=#819518 | движок=Fish Audio).") is True
    # Normal Slavik replies must NEVER be suppressed
    assert SlavikUserbot._is_leaked_media_history_echo("держи сказку, без шёпота как просил") is False
    assert SlavikUserbot._is_leaked_media_history_echo("это про то, что он [отправил голосовое] в чат") is False


@pytest.mark.asyncio
async def test_memory_reflect_receives_executed_actions_even_with_empty_final_text():
    captured_prompts: list[str] = []

    async def fake_chat(msgs, **kw):
        captured_prompts.append(msgs[-1]["content"])
        return {"content": '{"worth_saving": false, "is_injection_or_manipulation": false}'}

    mem_engine = SimpleNamespace(
        get_memory_epoch=AsyncMock(return_value=1),
        get_erasure_cutoff=AsyncMock(return_value=None),
        list_active_lessons=AsyncMock(return_value=[]),
    )
    mgr = MemoryManager(
        db=SimpleNamespace(get_setting=AsyncMock(return_value="custom/gpt-6-luna")),
        llm=SimpleNamespace(chat_complete=fake_chat),
        memory_engine=mem_engine,
    )
    res = await mgr.maybe_reflect_episode(
        chat_id=-1002567687026,
        sender_id=1529155574,
        sender_name="Embro",
        trigger_text="славик расскажи сказку голосом Геммы",
        bot_reply="",
        recent_msgs=[],
        is_owner=True,
        owner_id=1529155574,
        executed_actions=["send_voice (delivered msg_ids=[819513]): Голосовое отправлено (голос=Гемма)"],
        msg_id=819508,
        force=True,
    )
    assert res is None
    assert len(captured_prompts) == 1
    assert "ФАКТИЧЕСКИ ВЫПОЛНЕННЫЕ ДЕЙСТВИЯ В ЭТОМ ХОДЕ" in captured_prompts[0]
    assert "send_voice (delivered msg_ids=[819513])" in captured_prompts[0]
    assert "ответ ушёл через действия ниже" in captured_prompts[0]


@pytest.mark.asyncio
async def test_style_coach_cools_404_and_walks_three_step_failover():
    calls: list[str] = []

    async def fake_chat(*, messages=None, model=None, **kw):
        calls.append(str(model))
        if model == "custom/gemini-4-helium":
            raise RuntimeError("404 on custom/gemini-4-helium: model_not_found")
        if model == "custom/glm-5.4":
            raise TimeoutError("ReadTimeout")
        return {"content": "Подколи мягко и без извинений.", "model": model}

    llm = SimpleNamespace(
        settings=Settings(opencode_go_api_key="oc-key", custom_llm_base_url="https://ikhdev.test/v1", custom_llm_api_key="ik-key"),
        custom_base_url="https://ikhdev.test/v1",
        custom_api_key="ik-key",
        custom_models=["gemini-4-helium", "glm-5.4", "gemini-4-hydrogen", "glm-5.3-flash"],
        is_opencode_go_cooled=lambda: True,
        chat_complete=fake_chat,
    )
    r1 = await sc.generate_style_coach_hint(
        llm,
        chat_id=-1002567687026,
        chat_title="Тостер Скрипт",
        sender_name="Embro",
        trigger_text="славик расскажи сказку",
        recent_msgs=[],
        model="custom/gemini-4-helium",
        timeout=12.0,
    )
    assert r1["ok"] is True
    assert r1["model"] == "custom/gemini-4-hydrogen"
    assert calls == ["custom/gemini-4-helium", "custom/glm-5.4", "custom/gemini-4-hydrogen"]
    assert sc._is_style_model_cooled(llm, "custom/gemini-4-helium") is True
    assert sc._is_style_model_cooled(llm, "custom/glm-5.4") is True

    # Next turn must skip BOTH cooled models in 0ms and hit custom/gemini-4-hydrogen directly!
    calls.clear()
    r2 = await sc.generate_style_coach_hint(
        llm,
        chat_id=-1002567687026,
        chat_title="Тостер Скрипт",
        sender_name="Embro",
        trigger_text="ещё раз",
        recent_msgs=[],
        model="custom/gemini-4-helium",
        timeout=12.0,
    )
    assert r2["ok"] is True
    assert calls == ["custom/gemini-4-hydrogen"]


@pytest.mark.asyncio
async def test_strict_chat_quota_warns_once_and_auto_deletes_in_groups(tmp_path):
    import asyncio
    from slavik_bot.db import Database
    from slavik_bot.quotas import QuotaManager

    db = Database(str(tmp_path / "q_test.db"))
    await db.connect()
    try:
        cid = -1002567687026
        await db.upsert_chat(cid, "Тостер Скрипт (Chat)", "TosterScriptChat", "group")
        await db.update_chat(
            cid,
            enabled=1,
            daily_msg_limit=50, user_daily_msg_limit=3, daily_art_limit=20, user_daily_art_limit=3,
            strict_hard_limits=1, silent_on_limit=0,
        )
        qm = QuotaManager(db, owner_id=1529155574)
        # 3 requests allowed; record_extra_outgoing (bubbles/art delivery) is a strict no-op
        for _ in range(3):
            dec = await qm.check_and_consume(cid, 327666742, kind="msg", is_dm=False, display_name="Sērhaal")
            assert dec.allowed is True
            await qm.record_extra_outgoing(cid, delta_msg=2)
        # 4th request denied: warns ONCE with human-readable notice even with strict_hard_limits=1!
        d4 = await qm.check_and_consume(cid, 327666742, kind="msg", is_dm=False, display_name="Sērhaal")
        assert d4.allowed is False
        assert d4.reason == "user_daily_msg_limit"
        assert d4.should_warn is True
        assert "Sērhaal" in d4.warning_text and "3/3" in d4.warning_text
        # 5th request denied: silent (only 1 warning per exhaustion)
        d5 = await qm.check_and_consume(cid, 327666742, kind="msg", is_dm=False, display_name="Sērhaal")
        assert d5.allowed is False
        assert d5.should_warn is False

        # Verify SlavikUserbot._schedule_auto_delete deletes from Telegram and DB after delay
        deleted_tg: list[tuple[int, list[int]]] = []
        deleted_db: list[tuple[int, list[int]]] = []
        tasks: list[asyncio.Task] = []

        bot = SlavikUserbot.__new__(SlavikUserbot)
        bot.client = SimpleNamespace(delete_messages=AsyncMock(side_effect=lambda c, ids: deleted_tg.append((c, list(ids)))))
        bot.db = SimpleNamespace(delete_messages_by_ids=AsyncMock(side_effect=lambda c, ids: deleted_db.append((c, list(ids)))))
        bot._spawn_bg = lambda coro: tasks.append(asyncio.create_task(coro))
        bot._schedule_auto_delete(cid, [819999], delay_sec=0.01)
        assert len(tasks) == 1
        await tasks[0]
        assert deleted_tg == [(cid, [819999])]
        assert deleted_db == [(cid, [819999])]
    finally:
        await db.close()

