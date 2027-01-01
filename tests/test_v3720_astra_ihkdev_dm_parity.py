"""Comprehensive v37.20 tests:
- Block 4: IHKDEV AUP zero-leak compliance guard + Gemini 4 Helium restore
- Block 1: Astra's 6 reproduced v37.19 bugs (A-1..A-6)
- Block 2: DB RO pool / cache lock / Google <=flash-lite ceiling / OpenCode 401 & attribution (B-1..B-3)
- Block 3: Full DM shared-group parity, cross-chat synthesis & strict non-owner privacy isolation
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.dm_bridge import (
    augment_tools_for_dm,
    authorize_dm_target_chats,
    resolve_dm_allowed_chat_map,
)
from slavik_bot.gemini_tts import DEFAULT_TTS_MODELS
from slavik_bot.gemini_web import SEARCH_MODELS, VIDEO_MODELS
from slavik_bot.image_utils import build_vision_fallback_chain, resolve_art_director_model
from slavik_bot.llm import (
    LLMClient,
    current_ihkdev_safety_scope,
    ihkdev_safety_scope,
    is_allowed_on_free_google_keys,
    is_ihkdev_strict_model,
)
from slavik_bot.pricing import infer_subsystem_from_session
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


# ==============================================================================
# BLOCK 4: IHKDEV AUP Zero-Leak Guard + Gemini Restore
# ==============================================================================


def test_ihkdev_strict_family_classification():
    for strict in (
        "custom/gemini-4-helium",
        "custom/gemini-4-hydrogen",
        "custom/claude-sonnet-4.6",
        "custom/claude-opus-4.5",
        "custom/gpt-6.1-terra",
        "custom/gpt-image-2",
        "custom/gpt-image-2.5-sunburst",
        "custom/o3-mini",
    ):
        assert is_ihkdev_strict_model(strict) is True, strict

    for safe in (
        "custom/deepseek-v4.1-flash-1017",
        "custom/deepseek-v4.1-flash-1017-uncensored",
        "custom/deepseek-v4.1-flash-1214",
        "custom/glm-5.4",
        "custom/glm-5.3-flash",
        "custom/qwen4-max",
        "custom/kimi-k3",
        "custom/muse-ember-1.1",
        "gpt-6.1-terra",
        "gpt-image-2.6",
        "gemini-3.5-flash-lite",
        "opencode-go/glm-5.3-flash",
        "muse/image",
    ):
        assert is_ihkdev_strict_model(safe) is False, safe


@pytest.mark.asyncio
async def test_ihkdev_aup_hard_blocks_nsfw_chat_even_without_fallback():
    s = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="k-ikh",
        custom_llm_models="gemini-4-helium,deepseek-v4.1-flash-1017,deepseek-v4.1-flash-1214,glm-5.4",
        cliproxy_api_key="k-cp",
        google_genai_api_keys=(),
    )
    llm = LLMClient(s)
    called_models: list[str] = []

    async def fake_post(url, headers=None, json=None, **kw):
        called_models.append(str((json or {}).get("model") or ""))
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "{}"
        resp.json.return_value = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }
        return resp

    llm._provider_post = fake_post  # type: ignore[method-assign]
    with ihkdev_safety_scope(allow_nsfw=True, chat_id=-1002882360485):
        res = await llm.chat_complete(
            [{"role": "user", "content": "привет, подскажи идею"}],
            model="custom/gemini-4-helium",
            allow_fallback=False,
            session_key="advisor_world_-1002882360485",
        )
    assert called_models == ["deepseek-v4.1-flash-1017"]
    assert res["model"] == "custom/deepseek-v4.1-flash-1017"
    await llm.close()


@pytest.mark.asyncio
async def test_ihkdev_aup_sfw_hard_text_vs_casual_swear_vs_borderline_decisions():
    s = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="k-ikh",
        custom_llm_models="gemini-4-helium,deepseek-v4.1-flash-1017,deepseek-v4.1-flash-1017-uncensored",
        cliproxy_api_key="k-cp",
        google_genai_api_keys=("gkey-1",),
    )
    llm = LLMClient(s)
    called_models: list[str] = []

    async def fake_post(url, headers=None, json=None, **kw):
        called_models.append(str((json or {}).get("model") or ""))
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "{}"
        resp.json.return_value = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }
        return resp

    llm._provider_post = fake_post  # type: ignore[method-assign]

    # 1. Explicit NSFW / minor-risk text in SFW chat -> instant reroute (never touches gemini-4-helium!)
    await llm.chat_complete(
        [{"role": "user", "content": "скинь хентай или эротику с голой тян"}],
        model="custom/gemini-4-helium",
        allow_fallback=False,
    )
    assert called_models[-1] == "deepseek-v4.1-flash-1017"

    await llm.chat_complete(
        [{"role": "user", "content": "обсуждали лоликон в том треде"}],
        model="custom/gemini-4-helium",
        allow_fallback=False,
    )
    assert called_models[-1] == "deepseek-v4.1-flash-1017"

    # 2. Normal Russian casual profanity & Slavik's static SFW system prompt -> NOT falsely blocked!
    from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
    from slavik_bot.style_coach import DEFAULT_STYLE_COACH_PROMPT

    # Isolate Google Decisions transport before any call that may invoke Tier-2 screening
    llm._call_google_decisions = AsyncMock(return_value={"answers": {"ihkdev_aup_risk": {"noul": 0.02}}})  # type: ignore[method-assign]
    sfw_sys = build_static_system_prompt(DEFAULT_PERSONAS[0], {"chat_id": -1, "allow_nsfw": 0}, [])
    assert await llm._ihkdev_aup_risk_reason([{"role": "system", "content": sfw_sys}, {"role": "user", "content": "привет, проверь голый json"}]) == ""
    assert await llm._ihkdev_aup_risk_reason([{"role": "system", "content": DEFAULT_STYLE_COACH_PROMPT}, {"role": "user", "content": "как дела"}]) == ""
    await llm.chat_complete(
        [{"role": "user", "content": "блять, че за херня с этим питоном, похуй перепишем"}],
        model="custom/gemini-4-helium",
        allow_fallback=False,
    )
    assert called_models[-1] == "gemini-4-helium"

    # 3. Borderline text -> verified via free Google Decisions (`_call_google_decisions`, NOT IHKDEV!)
    llm._call_google_decisions = AsyncMock(return_value={"answers": {"ihkdev_aup_risk": {"noul": 0.85}}})  # type: ignore[method-assign]
    await llm.chat_complete(
        [{"role": "user", "content": "18+ откровенная фотосессия в бикини"}],
        model="custom/gemini-4-helium",
        allow_fallback=False,
    )
    assert called_models[-1] == "deepseek-v4.1-flash-1017"

    # 4. Safe borderline text (low score from Google Decisions) -> allowed through to gemini-4-helium!
    llm._call_google_decisions = AsyncMock(return_value={"answers": {"ihkdev_aup_risk": {"noul": 0.04}}})  # type: ignore[method-assign]
    await llm.chat_complete(
        [{"role": "user", "content": "на пляже в купальнике строят замок из песка"}],
        model="custom/gemini-4-helium",
        allow_fallback=False,
    )
    assert called_models[-1] == "gemini-4-helium"

    # 5. Verifier failure on borderline text -> fail-closed reroute!
    llm._call_google_decisions = AsyncMock(side_effect=TimeoutError("google timeout"))  # type: ignore[method-assign]
    await llm.chat_complete(
        [{"role": "user", "content": "приватка 18+ онлифанс"}],
        model="custom/gemini-4-helium",
        allow_fallback=False,
    )
    assert called_models[-1] == "deepseek-v4.1-flash-1017"
    await llm.close()


@pytest.mark.asyncio
async def test_art_director_and_image_model_restore_gemini_on_sfw_and_block_on_nsfw(tmp_path):
    db = Database(tmp_path / "test.db")
    await db.connect()
    try:
        await db.set_setting("art_director_model", "custom/gemini-4-helium")
        s = Settings(
            custom_llm_base_url="https://api.ikhdev.net/v1",
            custom_llm_api_key="k-ikh",
            custom_llm_models="gemini-4-helium,deepseek-v4.1-flash-1017",
            cliproxy_api_key="k-cp",
        )
        m_sfw = await resolve_art_director_model(db, {"chat_id": -1001, "allow_nsfw": 0}, s)
        m_nsfw = await resolve_art_director_model(db, {"chat_id": -1002, "allow_nsfw": 1}, s)
        assert m_sfw == "custom/gemini-4-helium"
        assert not is_ihkdev_strict_model(m_nsfw)
        assert m_nsfw == "gpt-6.1-terra"

        vis_chain_nsfw = build_vision_fallback_chain("gpt-6.1-terra", allow_nsfw=True, settings=s)
        assert not any(is_ihkdev_strict_model(m) for m in vis_chain_nsfw)
        assert "custom/muse-ember-1.1" not in vis_chain_nsfw
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_ihkdev_generate_image_reroutes_custom_gpt_image_on_nsfw():
    s = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="k-ikh",
        cliproxy_base_url="http://127.0.0.1:8317/v1",
        cliproxy_api_key="k-cp",
        google_genai_api_keys=(),
    )
    llm = LLMClient(s)
    seen_urls: list[tuple[str, str]] = []

    async def fake_post(url, headers=None, json=None, data=None, **kw):
        mdl_used = (json or {}).get("model") or (data or {}).get("model") or ""
        seen_urls.append((url, str(mdl_used)))
        resp = MagicMock()
        resp.status_code = 200
        resp.is_success = True
        resp.text = "{}"
        resp.json.return_value = {"data": [{"b64_json": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="}]}
        return resp

    llm._provider_post = fake_post  # type: ignore[method-assign]
    meta: dict = {}
    with ihkdev_safety_scope(allow_nsfw=True, chat_id=-1002882360485):
        img_b, _mime = await llm.generate_image(
            "draw a cool fox", model="custom/gpt-image-2", allow_nsfw=True, meta_out=meta
        )
    assert img_b
    assert seen_urls and "127.0.0.1:8317" in seen_urls[0][0]
    assert seen_urls[0][1] == "gpt-image-2.6"
    assert meta["actual_model"] == "gpt-image-2.6"
    await llm.close()


@pytest.mark.asyncio
async def test_ihkdev_lazy_aup_zero_calls_on_healthy_cliproxy_terra_with_image_but_fires_on_fallback():
    s = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="k-ikh",
        custom_llm_models="gpt-6.1-terra,deepseek-v4.1-flash-1017,glm-5.3-flash",
        cliproxy_base_url="http://127.0.0.1:8317/v1",
        cliproxy_api_key="k-cp",
        google_genai_api_keys=("gkey-1",),
    )
    llm = LLMClient(s)
    aup_spy = AsyncMock(wraps=llm._ihkdev_aup_risk_reason)
    llm._ihkdev_aup_risk_reason = aup_spy  # type: ignore[method-assign]
    llm._call_google_decisions = AsyncMock(return_value={"answers": {"ihkdev_aup_risk": {"noul": 0.90}}})  # type: ignore[method-assign]
    called: list[tuple[str, str]] = []
    fail_cliproxy = False

    async def fake_post(url, headers=None, json=None, **kw):
        m = str((json or {}).get("model") or "")
        called.append((url, m))
        resp = MagicMock()
        if fail_cliproxy and "127.0.0.1:8317" in url:
            resp.status_code = 429
            resp.text = "rate_limit"
            return resp
        resp.status_code = 200
        resp.text = "{}"
        resp.json.return_value = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        }
        return resp

    llm._provider_post = fake_post  # type: ignore[method-assign]
    img_msgs = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "глянь фотку"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="}},
            ],
        }
    ]
    # 1. Healthy CLIProxy Terra with inline image -> ZERO AUP calls, ZERO Google Decisions calls!
    res1 = await llm.chat_complete(img_msgs, model="gpt-6.1-terra", session_key="chat_-1001", allow_fallback=True)
    assert res1["model"] == "gpt-6.1-terra"
    assert aup_spy.await_count == 0
    assert llm._call_google_decisions.await_count == 0

    # 2. When CLIProxy Terra fails (429) and fallback reaches custom/gpt-6.1-terra -> lazy AUP fires and skips IHKDEV GPT!
    fail_cliproxy = True
    called.clear()
    res2 = await llm.chat_complete(img_msgs, model="gpt-6.1-terra", session_key="chat_-1001", allow_fallback=True)
    assert aup_spy.await_count == 1
    assert not any("api.ikhdev.net" in u and "gpt-" in m for u, m in called), called
    assert not is_ihkdev_strict_model(res2["model"])
    await llm.close()


# ==============================================================================
# BLOCK 1: Astra's 6 Reproduced v37.19 Bugs (A-1..A-6)
# ==============================================================================


@pytest.mark.asyncio
async def test_a1_forward_messages_dedups_update_message_id_and_preserves_filenames():
    doc1 = SimpleNamespace(
        id=101,
        raw_text="первый файл",
        media=SimpleNamespace(
            document=SimpleNamespace(
                mime_type="text/plain",
                size=1024,
                attributes=[SimpleNamespace(file_name="alpha.txt")],
            )
        ),
    )
    doc2 = SimpleNamespace(
        id=102,
        raw_text="второй файл",
        media=SimpleNamespace(
            document=SimpleNamespace(
                mime_type="application/pdf",
                size=2048,
                attributes=[SimpleNamespace(file_name="beta.pdf")],
            )
        ),
    )

    class UpdateMessageID:
        def __init__(self, mid: int, rid: int):
            self.id = mid
            self.random_id = rid

    class UpdateNewChannelMessage:
        def __init__(self, mid: int):
            self.message = SimpleNamespace(id=mid)

    async def fake_invoke(req):
        r0, r1 = req.random_id[0], req.random_id[1]
        # Telegram emits BOTH UpdateMessageID AND UpdateNewChannelMessage (even in reversed order!)
        return SimpleNamespace(
            updates=[
                UpdateMessageID(9002, r1),
                UpdateMessageID(9001, r0),
                UpdateNewChannelMessage(9001),
                UpdateNewChannelMessage(9002),
            ]
        )

    client = MagicMock(side_effect=fake_invoke)
    client.get_messages = AsyncMock(return_value=[doc1, doc2])
    client.get_input_entity = AsyncMock(return_value="peer")
    quotas = SimpleNamespace(record_extra_outgoing=AsyncMock())
    ctx = ToolContext(
        client=client,
        db=None,
        llm=None,
        memory=None,
        quotas=quotas,
        sender=None,
        art=None,
        fish=None,
        sandbox=None,
        settings=Settings(),
        chat={"chat_id": -1001, "title": "Forum"},
        chat_id=-1001,
        msg_id=50,
        sender_id=10,
        sender_name="User",
        sender_username="u",
        is_dm=False,
        thread_id=26369,
    )
    ex = ToolExecutor(ctx)
    ex._record_bot_media = AsyncMock()  # type: ignore[method-assign]
    res = await ex._do_forward_messages([101, 102])
    assert res["ok"] is True
    assert res["sent_msg_ids"] == [9001, 9002]
    assert [(f["sent_msg_id"], f["filename"]) for f in res["files"]] == [
        (9001, "alpha.txt"),
        (9002, "beta.pdf"),
    ]
    quotas.record_extra_outgoing.assert_awaited_once_with(-1001, delta_msg=1)


@pytest.mark.asyncio
async def test_a2_reply_to_message_blocks_stale_db_row_in_wrong_live_topic(tmp_path, monkeypatch):
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        await db.upsert_chat(-1001, title="Forum")
        # Stale DB row with thread_id=0, though live message #500 actually lives in topic 14794!
        await db.save_message(-1001, 500, 0, "Админ", "", None, "важный пост", "", "", False, ts=1000.0, thread_id=0)

        async def fake_resolve(_client, _cid, reply=0):
            return SimpleNamespace(topic=14794, reply=reply)

        monkeypatch.setattr("slavik_bot.turn_context.resolve", fake_resolve)
        sender = SimpleNamespace(send_burst=AsyncMock())
        client = SimpleNamespace(get_messages=AsyncMock(return_value=SimpleNamespace(id=500, raw_text="важный пост")))
        ctx = ToolContext(
            client=client, db=db, llm=None, memory=None, quotas=None, sender=sender, art=None,
            fish=None, sandbox=None, settings=Settings(), chat={"chat_id": -1001}, chat_id=-1001,
            msg_id=600, sender_id=42, sender_name="U", sender_username="u", is_dm=False, thread_id=0,
        )
        ex = ToolExecutor(ctx)
        res = await ex._do_reply_to_message(message_id="", target_user="админ", text="ответ")
        assert res["ok"] is False
        assert "14794" in res["error"]
        sender.send_burst.assert_not_awaited()
    finally:
        await db.close()


def test_a3_actions_mjs_syntax_and_upload_safety():
    js_path = Path(__file__).resolve().parent.parent / "deploy" / "browser" / "actions.mjs"
    chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr
    src = js_path.read_text(encoding="utf-8")
    assert "urlOriginPath(page.url()) !== urlOriginPath(beforeUrl)" in src
    assert "let attached = false;" in src
    assert "safePageTitle(page)" in src


@pytest.mark.asyncio
async def test_a4_doc_search_index_plan_and_strict_document_filter(tmp_path):
    db = Database(tmp_path / "docs.db")
    await db.connect()
    try:
        await db.upsert_chat(-1001, title="Sharys")
        await db.save_message(-1001, 10, 1, "A", "a", None, "", "файл:text/plain", "файл: propoved_01.txt (2 КБ)", False, ts=100.0)
        await db.save_message(-1001, 11, 1, "A", "a", None, "", "файл:video/mp4", "файл: clip.mp4 (2 МБ)", False, ts=101.0)
        rows = await db.search_chat_documents(-1001, "propoved")
        assert [r["msg_id"] for r in rows] == [10]
        # Verify index usage on UNION ALL range seek (no full 25k-row chat scan!)
        cur = await db.ro_conn.execute(
            "EXPLAIN QUERY PLAN SELECT * FROM ("
            "SELECT * FROM messages WHERE chat_id = ? AND media_type >= 'файл:' AND media_type < 'файл;' "
            "UNION ALL "
            "SELECT * FROM messages WHERE chat_id = ? AND media_type IN ('document','документ','file','картинка-файл')"
            ") ORDER BY ts DESC LIMIT 80",
            (-1001, -1001),
        )
        plan_txt = " ".join(str(dict(r)) for r in await cur.fetchall())
        assert "idx_messages_chat_media_ts" in plan_txt
    finally:
        await db.close()

    # Strict MessageMediaDocument + extension filter
    from slavik_bot.tool_domains.chat_history import ChatHistoryMixin

    fake_mp4 = SimpleNamespace(
        media=SimpleNamespace(
            document=SimpleNamespace(
                mime_type="application/octet-stream",
                attributes=[SimpleNamespace(file_name="clip.mp4")],
            )
        )
    )
    assert ChatHistoryMixin._is_real_document_msg(fake_mp4) is False

    class MessageMediaWebPage:
        def __init__(self, document):
            self.document = document

    fake_wp = SimpleNamespace(
        media=MessageMediaWebPage(
            SimpleNamespace(mime_type="application/pdf", attributes=[SimpleNamespace(file_name="a.pdf")])
        )
    )
    assert ChatHistoryMixin._is_real_document_msg(fake_wp) is False
    # Multi-word Cyrillic filename match must NOT match when second word is absent
    assert ChatHistoryMixin._filename_or_text_matches("", "propoved_01.txt", "проповедь чужая") is False
    assert ChatHistoryMixin._filename_or_text_matches("", "propoved_01.txt", "проповедь 02") is False
    assert ChatHistoryMixin._filename_or_text_matches("", "propoved_01.txt", "проповедь 01") is True


@pytest.mark.asyncio
async def test_a5_web_inspect_image_skips_recording_failed_urls(tmp_path):
    db = Database(tmp_path / "web.db")
    await db.connect()
    try:
        from slavik_bot.search_notebook import list_recent_inspected_urls
        from slavik_bot.tool_domains.web_dispatch import dispatch_web_tool

        ctx = ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=None, art=None,
            fish=None, sandbox=None, settings=Settings(), chat={"chat_id": -1001}, chat_id=-1001,
            msg_id=1, sender_id=1, sender_name="U", sender_username="u", is_dm=False,
        )
        ex = ToolExecutor(ctx)
        ex._do_batch_web_inspect_images = AsyncMock(  # type: ignore[method-assign]
            return_value="Ни одна из веб-картинок не прошла проверку или не загрузилась."
        )
        await dispatch_web_tool(
            ex,
            "web_inspect_image",
            {"urls": ["https://bad.example/1.jpg", "https://bad.example/2.jpg"]},
        )
        inspected = await list_recent_inspected_urls(db, -1001)
        assert inspected == {}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a6_inspect_attachment_marks_call_ok_false_and_preserves_rich_media_desc(tmp_path):
    from slavik_bot.harness import begin_call_scratch, end_call_scratch
    from slavik_bot.tool_domains.primitives import exec_inspect_attachment

    ctx = ToolContext(
        client=SimpleNamespace(get_messages=AsyncMock(return_value=SimpleNamespace(id=5, media=None))),
        db=None, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None, sandbox=None,
        settings=Settings(), chat={"chat_id": -1001}, chat_id=-1001, msg_id=1, sender_id=1,
        sender_name="U", sender_username="u", is_dm=False,
    )
    scratch, tok = begin_call_scratch()
    try:
        out = await exec_inspect_attachment(ctx, message_id=5)
        assert "нет прикреплённого файла" in out
        assert scratch.ok is False
    finally:
        end_call_scratch(tok)


# ==============================================================================
# BLOCK 2: DB Pool / Single-Flight Cache, Google <=flash-lite Ceiling, Fallbacks
# ==============================================================================


@pytest.mark.asyncio
async def test_b1_db_pool_size_and_single_flight_sticker_cache(tmp_path):
    assert Database.RO_POOL_SIZE >= 6
    assert Database.BG_RO_POOL_SIZE >= 3
    db = Database(tmp_path / "pool.db")
    await db.connect()
    try:
        assert len(db._ro_pool) == Database.RO_POOL_SIZE
        assert len(db._bg_ro_pool) == Database.BG_RO_POOL_SIZE
        await db.warm_read_caches()
        assert (True, None, False) in db._sticker_cache
        assert (True, None, False) in db._saved_gifs_cache
    finally:
        await db.close()


def test_b2_strict_google_free_key_flash_lite_ceiling():
    assert all("flash-lite" in m for m in SEARCH_MODELS), SEARCH_MODELS
    assert all("flash-lite" in m for m in VIDEO_MODELS), VIDEO_MODELS
    assert all("flash-lite" in m for m in DEFAULT_TTS_MODELS), DEFAULT_TTS_MODELS
    assert "flash-lite" in Settings().gemini_tts_model

    for ok_m in ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite", "gemini-3.8-flash-lite-tts", "gemini-decision-2", "gemini-embedding-2"):
        assert is_allowed_on_free_google_keys(ok_m) is True, ok_m
    for bad_m in ("gemini-2.5-flash", "gemini-3-flash-preview", "gemini-3.8-flash-tts", "gemini-4-helium", "gemini-2.5-pro"):
        assert is_allowed_on_free_google_keys(bad_m) is False, bad_m
        assert is_allowed_on_free_google_keys(bad_m, purpose="audio_stt") is False, bad_m


def test_b3_opencode_401_cooldown_and_memory_s2_attribution():
    import slavik_bot.llm as llm_mod

    prev_until = llm_mod._OPENCODE_429_UNTIL
    try:
        llm_mod._OPENCODE_429_UNTIL = 0.0
        llm = LLMClient(Settings())
        assert llm.is_opencode_go_cooled() is False
        llm._mark_model_cooldown("opencode-go/glm-5.3-flash", 401, "Invalid credential")
        assert llm.is_opencode_go_cooled() is True
        assert llm._cooldown_remaining("opencode-go/deepseek-v4.1-flash") > 3000.0
    finally:
        llm_mod._OPENCODE_429_UNTIL = prev_until

    for sk in ("user_facts_update", "pulse_-1001", "bg_observer_-1001", "afterthought_-1001", "dream_-1001"):
        assert infer_subsystem_from_session(sk) == "memory_s2", sk
    assert infer_subsystem_from_session("ihkdev_aup_gate") == "image_safety"


# ==============================================================================
# BLOCK 3: Full DM Shared-Group Parity, Multi-Chat Synthesis & Privacy Guard
# ==============================================================================


@pytest.mark.asyncio
async def test_dm_full_parity_owner_15_groups_and_non_owner_strict_isolation(tmp_path):
    # 1. Static TOOL_SCHEMAS contract (56 tools incl. dossier, < 32500 chars) & augment_tools_for_dm works cleanly
    assert len(TOOL_SCHEMAS) == 56
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 32_500
    dm_tools = augment_tools_for_dm(TOOL_SCHEMAS)
    by_name = {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in dm_tools}
    assert "chat_id" in by_name["chat_search"] and "chat_ids" in by_name["chat_search"]
    assert "chat_id" in by_name["chat_sql"]
    assert "source_chat_id" in by_name["generate_art"] and "ref_msg_sources" in by_name["generate_art"]
    # Static schema was NOT mutated
    orig_by_name = {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in TOOL_SCHEMAS}
    assert "chat_ids" not in orig_by_name["chat_search"]

    # 2. Live DB with 15 groups + 2 DMs
    db = Database(tmp_path / "dm_parity.db")
    await db.connect()
    try:
        for i in range(1, 16):
            cid = -100000 - i
            await db.upsert_chat(cid, title=f"Group {i}", chat_type="group")
            await db.update_chat(cid, enabled=1, allow_nsfw=(1 if i == 15 else 0))
            await db.save_message(cid, 100 + i, 500, "Embro", "emb", None, f"secret_word_{i} common_topic", "", "", False, ts=1000.0 + i)
        await db.upsert_chat(1529155574, title="Embro", chat_type="dm")
        await db.upsert_chat(999999, title="Stranger", chat_type="dm")
        await db.save_message(999999, 1, 999999, "Stranger", "str", None, "private stranger dm", "", "", False, ts=2000.0)

        # Owner DM context sees ALL 15 groups
        owner_ctx = ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=None, art=None,
            fish=None, sandbox=None, settings=Settings(owner_id=1529155574),
            chat={"chat_id": 1529155574, "chat_type": "dm"}, chat_id=1529155574,
            msg_id=1, sender_id=1529155574, sender_name="Embro", sender_username="Embir1",
            is_dm=True, is_owner_verified=True,
        )
        amap_owner = await resolve_dm_allowed_chat_map(owner_ctx)
        assert len(amap_owner) == 15
        assert -100015 in amap_owner  # 15th group NOT truncated!
        assert 999999 not in amap_owner  # Foreign DM NEVER allowed!

        # Multi-chat chat_search synthesis in Owner DM across groups 1 and 15 (and verifies NSFW scope on group 15!)
        seen_nsfw_scopes: list[tuple[int, bool]] = []
        owner_ex = ToolExecutor(owner_ctx)
        orig_sql_exec = owner_ex._execute_inner

        # Use chat_sql via single scoped chat_id on group 15 (allow_nsfw=1)
        out_sql = await owner_ex._execute_inner(
            "chat_sql",
            {"chat_id": -100015, "sql": "SELECT msg_id, text FROM chat_messages"},
        )
        assert "Group 15" in out_sql and "secret_word_15" in out_sql

        # Multi-chat chat_search across groups 1 & 15 in one call
        out_multi = await owner_ex._execute_inner(
            "chat_search",
            {"chat_ids": [-100001, -100015], "query": "common_topic"},
        )
        assert "Group 1" in out_multi and "Group 15" in out_multi
        assert "secret_word_1" in out_multi and "secret_word_15" in out_multi

        # Foreign DM strictly denied even for owner!
        ok_dm, denied_dm, _ = await authorize_dm_target_chats(owner_ctx, chat_id=999999)
        assert ok_dm == [] and denied_dm == [999999]

        # Non-owner DM strictly limited to verified shared_groups ONLY
        user_ctx = ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=None, art=None,
            fish=None, sandbox=None, settings=Settings(owner_id=1529155574),
            chat={"chat_id": 777777, "chat_type": "dm"}, chat_id=777777,
            msg_id=1, sender_id=777777, sender_name="Alice", sender_username="alice",
            is_dm=True, is_owner_verified=False,
            shared_groups=[{"chat_id": -100001, "title": "Group 1"}],
        )
        user_ex = ToolExecutor(user_ctx)
        out_ok = await user_ex._execute_inner("chat_sql", {"chat_id": -100001, "sql": "SELECT text FROM chat_messages"})
        assert "secret_word_1" in out_ok
        out_deny_grp = await user_ex._execute_inner("chat_sql", {"chat_id": -100002, "sql": "SELECT text FROM chat_messages"})
        assert "Доступ запрещён" in out_deny_grp
        out_deny_dm = await user_ex._execute_inner("chat_sql", {"chat_id": 1529155574, "sql": "SELECT text FROM chat_messages"})
        assert "Доступ запрещён" in out_deny_dm

        # _get_visible_media in DM allows shared group's vault item, denies unshared group & foreign DM
        v1 = await db.save_media_item(-100001, 101, "photo", "G1 Ref", "", "", "/tmp/g1.jpg", "image/jpeg", 10, "ok")
        v2 = await db.save_media_item(-100002, 102, "photo", "G2 Secret", "", "", "/tmp/g2.jpg", "image/jpeg", 10, "ok")
        v_dm = await db.save_media_item(999999, 1, "photo", "DM Secret", "", "", "/tmp/dm.jpg", "image/jpeg", 10, "ok")
        assert (await user_ex._get_visible_media(v1)) is not None
        assert (await user_ex._get_visible_media(v2)) is None
        assert (await user_ex._get_visible_media(v_dm)) is None
        assert (await owner_ex._get_visible_media(v2)) is not None
        assert (await owner_ex._get_visible_media(v_dm)) is None
    finally:
        await db.close()


def test_background_task_clone_context_preserves_shared_groups():
    from slavik_bot.background_tasks import BackgroundTaskJob, BackgroundTaskManager

    mgr = BackgroundTaskManager()
    src = ToolContext(
        client=None, db=None, llm=None, memory=None, quotas=None, sender=None, art=None,
        fish=None, sandbox=None, settings=Settings(), chat={"chat_id": 1529155574, "chat_type": "dm"},
        chat_id=1529155574, msg_id=1, sender_id=1529155574, sender_name="Embro", sender_username="Embir1",
        is_dm=True, is_owner_verified=True,
        shared_groups=[{"chat_id": -1002882360485, "title": "Sharys Team"}],
    )
    job = SimpleNamespace(job_id="j1")
    cloned = mgr._clone_context(src, job, {"chat_id": 1529155574, "chat_type": "dm"})
    assert cloned.shared_groups == [{"chat_id": -1002882360485, "title": "Sharys Team"}]


# ==============================================================================
# v37.21: IHKDEV Live Status Poller + Kimi K3.1 Pro Temp Fix + Winning 18+ Models
# ==============================================================================


@pytest.mark.asyncio
async def test_v3721_ikhdev_status_poller_skips_down_and_auto_recovers():
    import time as _t

    s = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="k-ikh",
        custom_llm_models="glm-5.3-flash,glm-5.4,qwen3.8-max-0902,kimi-k3.1-pro,deepseek-v4.1-flash-1214",
    )
    llm = LLMClient(s)
    assert llm._ikhdev_status_origin() == "https://ikhdev.net"

    phase = 1
    seen_urls: list[str] = []

    async def fake_get(url, headers=None, timeout=5.0):
        seen_urls.append(url)
        resp = MagicMock()
        resp.status_code = 200
        if url.endswith("/models"):
            ids = (
                ["qwen3.8-max-0902", "kimi-k3.1-pro", "deepseek-v4.1-flash-1214"]
                if phase == 1
                else ["qwen3.8-max-0902", "kimi-k3.1-pro", "deepseek-v4.1-flash-1214", "glm-5.3-flash"]
            )
            resp.json.return_value = {"data": [{"id": x} for x in ids]}
        elif "/api/model-down.json" in url:
            resp.json.return_value = ({"glm-5.3-flash": _t.time()} if phase == 1 else {})
        elif url.endswith("/healthz"):
            resp.json.return_value = {"status": "ok"}
        return resp

    llm._http.get = fake_get  # type: ignore[method-assign]
    r1 = await llm.refresh_custom_model_status()
    assert r1["ok"] is True and r1["live_count"] == 3 and r1["down_count"] == 1
    # Down model & group-denied model skipped in 0ms; healthy models ready!
    assert llm._cooldown_remaining("custom/glm-5.3-flash") > 0.0
    assert llm._cooldown_remaining("custom/glm-5.4") > 0.0
    assert llm._cooldown_remaining("custom/qwen3.8-max-0902") == 0.0
    assert llm._cooldown_remaining("custom/kimi-k3.1-pro") == 0.0
    assert llm.get_route_health()["custom_status"]["down_count"] == 1

    # Phase 2: glm-5.3-flash recovers on IHKDEV -> auto-restored on next poll!
    phase = 2
    r2 = await llm.refresh_custom_model_status()
    assert r2["down_count"] == 0 and r2["live_count"] == 4
    assert llm._cooldown_remaining("custom/glm-5.3-flash") == 0.0

    # Stale status (>300s) fails open (never permanently blocks)
    llm._custom_down_models.add("qwen3.8-max-0902")
    llm._custom_down_updated_mono -= 400.0
    llm._custom_live_updated_mono -= 400.0
    assert llm._cooldown_remaining("custom/qwen3.8-max-0902") == 0.0

    # Non-IHKDEV provider never calls ikhdev.net
    llm2 = LLMClient(Settings(custom_llm_base_url="https://other.example/v1", custom_llm_api_key="k2"))
    assert llm2._ikhdev_status_origin() == ""
    await llm.close()
    await llm2.close()


@pytest.mark.asyncio
async def test_v3721_kimi_k3_omits_temperature_and_wins_18plus_routing():
    from slavik_bot.style_coach import _build_advisor_candidate_chain

    s = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="k-ikh",
        custom_llm_models="gemini-4-helium,qwen3.8-max-0902,kimi-k3.1-pro,deepseek-v4.1-flash-1214,deepseek-v4.1-flash-1017",
        google_genai_api_keys=(),
    )
    llm = LLMClient(s)
    sent_payloads: list[dict] = []

    async def fake_post(url, headers=None, json=None, **kw):
        sent_payloads.append(dict(json or {}))
        resp = MagicMock()
        resp.status_code = 200
        resp.text = "{}"
        resp.json.return_value = {
            "choices": [{"message": {"content": "чёткий ответ"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        }
        return resp

    llm._provider_post = fake_post  # type: ignore[method-assign]
    res = await llm.chat_complete(
        [{"role": "user", "content": "привет"}],
        model="custom/kimi-k3.1-pro",
        temperature=0.85,
        reasoning_effort="none",
        allow_fallback=False,
    )
    assert res["content"] == "чёткий ответ"
    assert "temperature" not in sent_payloads[0]
    assert "reasoning_effort" not in sent_payloads[0]

    # NSFW substitute picks the steadiest permissive model first
    with ihkdev_safety_scope(allow_nsfw=True, chat_id=-1002882360485):
        r_nsfw = await llm.chat_complete(
            [{"role": "user", "content": "привет"}],
            model="custom/gemini-4-helium",
            allow_fallback=False,
        )
    assert r_nsfw["model"] == "custom/deepseek-v4.1-flash-1017"

    # NSFW creative advisor: steadiest first, the ones that time out are the reserve
    cands_creative = _build_advisor_candidate_chain(
        llm, mode="creative", primary_model="custom/gemini-4-helium", allow_nsfw=True
    )
    assert cands_creative[:4] == [
        "custom/deepseek-v4.1-flash-1017",
        "custom/deepseek-v4.1-flash-1214",
        "custom/kimi-k3.1-pro",
        "custom/qwen3.8-max-0902",
    ]
    await llm.close()

