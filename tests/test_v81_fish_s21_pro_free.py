from __future__ import annotations

import json
import types
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.fish_voice import DEFAULT_FISH_VOICE_ID, FishVoiceCatalog, is_fish_voice_id
from slavik_bot.llm import LLMClient
from slavik_bot.persona import DEFAULT_PERSONAS, SLAVIK_DEEP_PROMPT, build_static_system_prompt
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from slavik_bot.web_panel import create_app


def test_1_fish_defaults_tag_prep_and_budgets():
    s = Settings(fish_audio_api_key="test-key")
    assert s.default_tts_provider == "fish"
    assert s.fish_audio_model == "s3-pro-free"
    assert is_fish_voice_id(s.default_tts_voice)

    for p in DEFAULT_PERSONAS:
        assert p["tts_provider"] == "fish"
        assert is_fish_voice_id(p["voice_id"]), f"Persona {p['id']} missing valid Fish ID"

    txt, spd = LLMClient._prepare_fish_s21_text("[смеётся] Привет **мир** || [шёпотом] тихо", style="", pace="быстрый")
    assert "[laugh]" in txt and "[whisper]" in txt and "**" not in txt and "||" not in txt
    assert spd > 1.0

    txt2, spd2 = LLMClient._prepare_fish_s21_text("Я вдыхаю этот воздух", style="напевно, рок", pace="медленный")
    assert txt2.startswith("[singing] ") and spd2 < 1.0

    raw_schemas = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(raw_schemas) < 33000, f"TOOL_SCHEMAS={len(raw_schemas)}"
    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    max_stickers = [{"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "pk", "description": "x" * 90} for i in range(12)]
    assert len(build_static_system_prompt(p_slavik, {"allow_stickers": 1}, max_stickers)) <= 18500


@pytest.mark.asyncio
async def test_2_llm_synthesize_fish_s21_pro_free_native_opus():
    s = Settings(fish_audio_api_key="fake-fish-key", fish_audio_model="s2.1-pro-free", google_genai_api_keys=())
    llm = LLMClient(s)
    captured = {}
    # Use a decodable native Opus sample. A short placeholder triggers the
    # truncated-response safeguard and accidentally calls an external provider.
    import subprocess
    fixture = subprocess.check_output(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
        "anullsrc=r=48000:cl=mono", "-t", "0.1", "-c:a", "libopus", "-f", "ogg", "pipe:1"])

    async def _fake_post(url, *, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = dict(headers or {})
        captured["json"] = dict(json or {})
        return types.SimpleNamespace(
            status_code=200,
            content=fixture,
            raise_for_status=lambda: None,
        )

    llm._http.post = _fake_post  # type: ignore[method-assign]
    try:
        ogg = await llm.synthesize_voice_ogg(
            "[усмехается] Привет Embro",
            provider="fish",
            voice="f7f78502700846d0b26a4188d2ffb0d8",
        )
        assert ogg == fixture and ogg.startswith(b"OggS")
        assert captured["url"] == "https://api.fish.audio/v1/tts"
        assert captured["headers"].get("model") == "s2.1-pro-free"
        assert captured["json"]["format"] == "opus"
        assert captured["json"]["opus_bitrate"] == 48000
        assert captured["json"]["reference_id"] == "f7f78502700846d0b26a4188d2ffb0d8"
        assert "[chuckle]" in captured["json"]["text"]
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_3_fish_catalog_global_fallback_and_tool_auto_lookup(tmp_path: Path):
    cat = FishVoiceCatalog("fake-key")
    calls = []

    async def _fake_fetch(query: str, language: str, limit: int):
        calls.append((query, language))
        if language == "ru":
            return []
        return [{"voice_id": "f7f78502700846d0b26a4188d2ffb0d8", "title": "Шаман", "description": "вокал", "languages": ["ru"], "likes": 100, "uses": 5983}]

    cat._fetch = _fake_fetch  # type: ignore[method-assign]
    hits = await cat.search(query="Шаман", language="ru", limit=5)
    assert len(hits) == 1 and hits[0]["voice_id"] == "f7f78502700846d0b26a4188d2ffb0d8"
    assert calls == [("Шаман", "ru"), ("Шаман", "")]

    # Tool integration: voice_settings(action="search") + send_voice(voice_id="Шаман") auto-resolves Fish ID!
    db = Database(tmp_path / "fish.db")
    await db.connect()
    try:
        cid = -1008101
        await db.upsert_chat(cid, "Omni AI", "group")
        synth_calls = []

        class _FakeLLM:
            gemini_tts = types.SimpleNamespace(available=True, keys=["k"], models=["gemini-3.8-flash-tts"])
            async def synthesize_voice_ogg(self, text, **kw):
                synth_calls.append((text, kw))
                return b"OggS\x00\x02AUDIO"

        sender = types.SimpleNamespace(
            send_file_safe=AsyncMock(return_value=555),
            is_own_message=lambda _c, _m: False,
        )
        st = Settings(fish_audio_api_key="fake-key", fish_audio_model="s2.1-pro-free", owner_id=1529155574)
        ctx = ToolContext(
            client=None,  # type: ignore[arg-type]
            db=db,
            llm=_FakeLLM(),  # type: ignore[arg-type]
            memory=None,  # type: ignore[arg-type]
            quotas=None,  # type: ignore[arg-type]
            sender=sender,  # type: ignore[arg-type]
            art=None,  # type: ignore[arg-type]
            fish=cat,
            sandbox=None,  # type: ignore[arg-type]
            settings=st,
            chat={"chat_id": cid, "title": "Omni AI", "allow_voice": 1},
            chat_id=cid,
            msg_id=10,
            sender_id=1529155574,
            sender_name="Embro",
            sender_username="Embir1",
        )
        tex = ToolExecutor(ctx)
        tex._record_bot_media = AsyncMock()  # type: ignore[method-assign]

        out_search = await tex.execute("voice_settings", {"action": "search", "query": "Шаман"})
        assert "f7f78502700846d0b26a4188d2ffb0d8" in out_search and "s2.1-pro-free" in out_search

        out_voice = await tex.execute("send_voice", {"text": "Тест голосом Шамана", "voice_id": "Шаман"})
        assert "Fish Audio s2.1-pro-free" in out_voice and "Шаман" in out_voice
        assert len(synth_calls) == 1
        assert synth_calls[0][1]["provider"] == "fish"
        assert synth_calls[0][1]["voice"] == "f7f78502700846d0b26a4188d2ffb0d8"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_4_web_panel_fish_manual_id_and_live_search_only(tmp_path: Path):
    st = Settings(
        db_path=tmp_path / "p.db",
        session_path=tmp_path / "p.session",
        web_panel_token="tok-v81",
        fish_audio_api_key="fake-fish-key",
        fish_audio_model="s2.1-pro-free",
    )
    db = Database(st.db_path)
    await db.connect()
    try:
        class _DummyLLM:
            gemini_tts = types.SimpleNamespace(available=True, keys=["k"], models=["gemini-3.8-flash-tts"])
            async def list_models(self):
                return ["opencode-go/deepseek-v4.1-flash", "gpt-image-2.6"]

        bot = SlavikUserbot(st, db, _DummyLLM())  # type: ignore[arg-type]
        await bot.bootstrap_defaults()
        await bot.memory_engine.ensure_schema()
        app = create_app(settings=st, db=db, llm=_DummyLLM(), bot=bot)  # type: ignore[arg-type]
        headers = {"Authorization": "Bearer tok-v81"}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8790") as client:
            r_mod = await client.get("/api/models", headers=headers)
            assert r_mod.status_code == 200
            # Fish Audio MUST NOT be a hardcoded dropdown list in /api/models!
            assert "fish" not in (r_mod.json().get("voices") or {})

            r_st = await client.get("/api/status", headers=headers)
            assert r_st.status_code == 200
            tts_st = r_st.json()["tts_status"]
            assert tts_st["fish_available"] is True and tts_st["fish_model"] == "s2.1-pro-free"

            r_ui = await client.get("/")
            assert r_ui.status_code == 200
            html = r_ui.text
            for frag in (
                'id="setTtsVoiceFish"',
                'id="pVoiceFish"',
                'id="cvov_fish_${cid}"',
                'id="fishPickerDialog"',
                "openFishPicker(",
                "runFishModalSearch()",
                "Fish Audio (s3-pro-free)",
                "Fish Audio ID (вручную / поиск)…",
            ):
                assert frag in html, f"Missing v8.1 Fish UI fragment: {frag}"
    finally:
        await db.close()
