"""Tests for v37.11:
1. Hard free Google API key ceiling (<= flash-lite + decision/embedding/STT; NEVER gemini-4-* or heavy flash/pro).
2. Multimodal world / intent / creative advisor inside `style_consult` (images, audio/songs, videos + text-only 0-Google-key routing).
3. StyleCoach cleaned-up hot fallback chain (no dead 403 glm-5.4 / hydrogen / carbon; fast glm-5.3-flash -> gpt-6-luna -> glm-5.3).
4. TOOL_SCHEMAS budget strictly < 31,100 chars and telemetry subsystem inference.
"""
from __future__ import annotations

import io
import json
import math
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from slavik_bot import style_coach as sc
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import GOOGLE_OPENAI_URL, LLMClient, is_allowed_on_free_google_keys
from slavik_bot.pricing import infer_subsystem_from_session
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_jpeg_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (30, 140, 220)).save(buf, format="JPEG")
    return buf.getvalue()


def _make_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        frames = [int(10000 * math.sin(2 * math.pi * 440.0 * t / 16000)) for t in range(4000)]
        wf.writeframes(struct.pack("<" + "h" * len(frames), *frames))
    return buf.getvalue()


def test_google_free_key_ceiling_enforces_flash_lite_cap():
    # Allowed core & <= flash-lite models
    for allowed in (
        "gemini-decision-2",
        "gemini-embedding-2",
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash-lite",
        "gemini-3.1-flash-lite-preview",
        "gemini-3.8-flash-lite-tts",
        "gemini-3.5-transcribe",
    ):
        assert is_allowed_on_free_google_keys(allowed) is True, allowed

    # v37.20: Strict <= flash-lite ceiling — gemini-2.5-flash and non-lite TTS are blocked even for audio_stt
    assert is_allowed_on_free_google_keys("gemini-2.5-flash", purpose="audio_stt") is False
    assert is_allowed_on_free_google_keys("gemini-2.5-flash") is False
    assert is_allowed_on_free_google_keys("gemini-3.8-flash-tts") is False

    # Heavy Gemini models MUST be blocked on free Google keys
    for blocked in (
        "gemini-4-helium",
        "gemini-4-helium-high",
        "gemini-4-hydrogen",
        "gemini-4-carbon",
        "gemini-4-neon",
        "gemini-3.8-flash",
        "gemini-3.5-flash",
        "gemini-3-flash-preview",
        "gemini-2.5-pro",
    ):
        assert is_allowed_on_free_google_keys(blocked) is False, blocked


@pytest.mark.asyncio
async def test_llm_client_blocks_heavy_gemini_on_free_keys_and_routes_custom_helium_to_ikhdev(tmp_path: Path):
    st = Settings(
        db_path=tmp_path / "gcap.db",
        owner_id=1,
        google_genai_api_keys=("AIzaFakeKey1", "AIzaFakeKey2"),
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="ikh_key",
        custom_llm_models=("gemini-4-helium", "qwen4-max"),
    )
    llm = LLMClient(st)
    try:
        # 1) Bare gemini-4-helium MUST NOT receive a Google API key
        idx_bad, hdr_bad = llm._pick_google_key("gemini-4-helium")
        assert idx_bad == -1 and not hdr_bad.get("Authorization")

        # 2) gemini-3.5-flash-lite IS allowed
        idx_ok, hdr_ok = llm._pick_google_key("gemini-3.5-flash-lite")
        assert idx_ok >= 0 and hdr_ok.get("Authorization", "").startswith("Bearer AIzaFakeKey")

        # 3) custom/gemini-4-helium routes strictly to ikhdev, NEVER to GOOGLE_OPENAI_URL
        base_u, hdr_c, wire_c = llm._resolve_endpoint("custom/gemini-4-helium")
        assert base_u == "https://api.ikhdev.net/v1"
        assert base_u != GOOGLE_OPENAI_URL
        assert wire_c == "gemini-4-helium"
        assert hdr_c.get("Authorization") == "Bearer ikh_key"

        # 4) gemini_multimodal_generate rejects heavy model BEFORE any HTTP call
        llm._http.post = AsyncMock()
        res_block = await llm.gemini_multimodal_generate(
            user_text="hi", model="gemini-4-helium",
        )
        assert res_block["ok"] is False
        assert "google_key_ceiling_blocked" in res_block["error"]
        assert llm._http.post.await_count == 0

        # 5) gemini_multimodal_generate succeeds on gemini-3.5-flash-lite with inlineData audio+image
        llm._http.post = AsyncMock(return_value=httpx.Response(
            200,
            json={
                "candidates": [{"content": {"parts": [
                    {"text": "hidden thought", "thought": True},
                    {"text": "Это OST из Hollow Knight — Greenpath."},
                ]}}],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 25},
            },
            request=httpx.Request("POST", "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"),
        ))
        res_ok = await llm.gemini_multimodal_generate(
            system_prompt="Identify song",
            user_text="Что за трек?",
            attachments=[
                {"kind": "audio", "mime": "audio/wav", "data": _make_wav_bytes()},
                {"kind": "image", "mime": "image/jpeg", "data": _make_jpeg_bytes()},
            ],
            model="gemini-3.5-flash-lite",
        )
        assert res_ok["ok"] is True
        assert res_ok["content"] == "Это OST из Hollow Knight — Greenpath."
        assert "hidden thought" not in res_ok["content"]
        sent_payload = llm._http.post.await_args.kwargs["json"]
        parts = sent_payload["contents"][0]["parts"]
        assert len(parts) == 3
        assert parts[1]["inlineData"]["mimeType"] == "audio/wav"
        assert parts[2]["inlineData"]["mimeType"] == "image/jpeg"
    finally:
        await llm.close()


def test_style_consult_schema_budget_and_subsystems():
    assert len(TOOL_SCHEMAS) == 55
    raw_len = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert raw_len < 31100, f"TOOL_SCHEMAS={raw_len} >= 31100"

    sc_schema = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "style_consult")["function"]
    props = sc_schema["parameters"]["properties"]
    assert set(props["mode"]["enum"]) == {"style", "theory", "creative", "world", "intent", "muse"}
    assert "message_id" in props and "media_id" in props and "file_path" in props

    assert infer_subsystem_from_session("advisor_world_-1001") == "advisor_world"
    assert infer_subsystem_from_session("advisor_intent_-1001") == "advisor_intent"
    assert infer_subsystem_from_session("creative_consult_-1001") == "creative_consult"
    assert infer_subsystem_from_session("style_post_-1001") == "style_coach"


def test_style_coach_chain_drops_dead_403_models_and_keeps_live_fast_fallbacks():
    llm = SimpleNamespace(
        custom_base_url="https://api.ikhdev.net/v1",
        custom_api_key="ck",
        custom_models=["glm-5.3-flash", "glm-5.3", "glm-5.4", "gemini-4-helium", "gemini-4-hydrogen", "gemini-4-carbon"],
        settings=SimpleNamespace(opencode_go_api_key="", cliproxy_api_key="cpk"),
        is_opencode_go_cooled=lambda: True,
    )
    chain = sc._style_coach_fallback_chain("custom/glm-5.3-flash", llm)
    assert "custom/gemini-4-helium" in chain
    assert "custom/glm-5.3" not in chain
    assert "custom/glm-5.4" not in chain
    assert "custom/gemini-4-hydrogen" not in chain
    assert "custom/gemini-4-carbon" not in chain


@pytest.mark.asyncio
async def test_multimodal_advisor_routing_media_vs_text_and_tool_dispatch(tmp_path: Path):
    db = Database(tmp_path / "advisor_v3711.db")
    await db.connect()
    try:
        cid = -1009901
        await db.upsert_chat(cid, "AdvisorTest", "advtest")
        # Deliberately keep style_coach_enabled = 0 to prove world/intent stay available while style respects gate!
        await db.set_setting("style_coach_enabled", "0")
        await db.set_setting("creative_consult_model", "custom/gemini-4-helium")

        ws_dir = tmp_path / "ws"
        ws_dir.mkdir()
        img_file = ws_dir / "game_boss.jpg"
        img_file.write_bytes(_make_jpeg_bytes())
        aud_file = ws_dir / "song_clip.wav"
        aud_file.write_bytes(_make_wav_bytes())

        chat_calls: list[dict] = []
        google_calls: list[dict] = []

        async def _fake_chat_complete(**kw):
            chat_calls.append({"model": kw["model"], "session_key": kw["session_key"]})
            if kw["model"] == "custom/gemini-4-helium":
                raise RuntimeError("HTTP 403 model_access_frozen")
            return {"content": "Пользователь иронизирует и на деле просит короткий пример кода.", "model": kw["model"]}

        async def _fake_google_mm(**kw):
            google_calls.append({
                "model": kw["model"],
                "session_key": kw["session_key"],
                "kinds": [a["kind"] for a in kw.get("attachments") or ()],
                "mimes": [a["mime"] for a in kw.get("attachments") or ()],
            })
            return {"ok": True, "content": "Это трек Megalovania из Undertale (уверенность: высокая).", "model": kw["model"]}

        llm = SimpleNamespace(
            custom_base_url="https://api.ikhdev.net/v1",
            custom_api_key="ck",
            custom_models=["gemini-4-helium", "deepseek-v4.1-flash-1017", "qwen4-max", "kimi-k3.1-pro", "glm-5.3-flash", "muse-ember-1.1"],
            settings=SimpleNamespace(
                google_genai_api_keys=("AIzaFake1",),
                opencode_go_api_key="",
                cliproxy_api_key="cpk",
            ),
            is_opencode_go_cooled=lambda: True,
            chat_complete=_fake_chat_complete,
            gemini_multimodal_generate=_fake_google_mm,
        )

        tctx = ToolContext(
            db=db,
            llm=llm,
            client=None,
            sender=SimpleNamespace(),
            memory=SimpleNamespace(),
            quotas=SimpleNamespace(),
            fish=SimpleNamespace(),
            sandbox=SimpleNamespace(workspace_dir=str(ws_dir)),
            settings=Settings(db_path=db.path, owner_id=1),
            art=SimpleNamespace(),
            chat=await db.get_chat(cid),
            chat_id=cid,
            sender_id=42,
            sender_name="Макс",
            msg_id=100,
            trigger_text="ну конечно, сделай мне просто «нормально»",
            is_owner_verified=False,
        )
        ex = ToolExecutor(tctx)
        ex._read_ws_file = lambda p, max_bytes=25_000_000: (ws_dir / p, (ws_dir / p).read_bytes())

        # 1) mode='style' still gated when style_coach_enabled='0'
        out_gated = await ex.execute("style_consult", {"mode": "style", "goal": "подкол"})
        assert "ОТКАЗ" in out_gated

        # 2) mode='world' with real WAV audio -> tries custom/gemini-4-helium (403 -> cooled), then gemini-3.5-flash-lite with audio bytes!
        out_audio = await ex.execute("style_consult", {"mode": "world", "file_path": "song_clip.wav"})
        assert "Советник по миру (gemini-3.5-flash-lite)" in out_audio
        assert "Megalovania" in out_audio
        assert len(google_calls) == 1
        assert google_calls[0]["model"] == "gemini-3.5-flash-lite"
        assert google_calls[0]["kinds"] == ["audio"]
        assert google_calls[0]["mimes"] == ["audio/wav"]

        # 3) mode='intent' (text-only!) -> skips cooled custom/gemini-4-helium in 0ms, hits blind-proven custom/deepseek-v4.1-flash-1017, ZERO Google key calls!
        chat_calls.clear()
        google_calls.clear()
        out_intent = await ex.execute("style_consult", {"mode": "intent", "goal": "что он реально имеет в виду?"})
        assert "Разбор намерения и подтекста (custom/deepseek-v4.1-flash-1017)" in out_intent
        assert "иронизирует" in out_intent
        assert chat_calls == [{"model": "custom/deepseek-v4.1-flash-1017", "session_key": f"advisor_intent_{cid}"}]
        assert google_calls == []

        # 4) mode='world' with real JPEG image -> skips cooled helium in 0ms, sends real image bytes to gemini-3.5-flash-lite!
        out_img = await ex.execute("style_consult", {"mode": "world", "file_path": "game_boss.jpg", "goal": "что за игра?"})
        assert "Советник по миру (gemini-3.5-flash-lite)" in out_img
        assert len(google_calls) == 1
        assert google_calls[0]["kinds"] == ["image"]
        assert google_calls[0]["mimes"] == ["image/jpeg"]
    finally:
        await db.close()
