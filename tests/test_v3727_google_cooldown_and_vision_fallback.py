"""Tests for v37.27.4 Google API key cooldowns & strong OpenCode Go Vision/OCR fallback."""
from __future__ import annotations

import io
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot.config import Settings
from slavik_bot.image_utils import build_vision_fallback_chain
from slavik_bot.llm import LLMClient


def _sample_png() -> bytes:
    im = Image.new("RGB", (64, 64), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_cool_google_key_no_nameerror_and_accurate_windows():
    settings = Settings(google_genai_api_keys=("k1", "k2"), opencode_go_api_key="oc_sk_test")
    llm = LLMClient(settings)

    # 1. Previously crashed with NameError on 401/400 due to undefined `key`
    llm._cool_google_key(0, "gemini-3.5-flash-lite", 401, "API key expired")
    llm._cool_google_key(0, "gemini-decision-2", 400, "Bad request")

    # 2. Key 1 still ready -> pool cooldown remaining is 0.0
    assert llm.has_google_keys_for("gemini-3.5-flash-lite") is True
    assert llm._cooldown_remaining("gemini-3.5-flash-lite") == 0.0

    # 3. Cool key 1 with 429 minute limit -> whole pool now cooled (~70s), instant skip!
    llm._cool_google_key(1, "gemini-3.5-flash-lite", 429, "RESOURCE_EXHAUSTED per_minute")
    assert llm.has_google_keys_for("gemini-3.5-flash-lite") is False
    rem_min = llm._cooldown_remaining("gemini-3.5-flash-lite")
    assert 50.0 <= rem_min <= 75.0

    # 4. Daily quota 429 cools for 30 min (1800s) and never gets shortened by a shorter 503
    llm._cool_google_key(0, "gemini-embedding-2", 429, "Quota exceeded for metric RequestsPerDay")
    llm._cool_google_key(1, "gemini-embedding-2", 429, "Quota exceeded for metric PerDay")
    llm._cool_google_key(1, "gemini-embedding-2", 503, "high demand")
    assert llm.has_google_embeddings() is False
    rem_day = llm.google_keys_cooldown_remaining("gemini-embedding-2")
    assert 1700.0 <= rem_day <= 1810.0


def test_build_vision_fallback_chain_strong_opencode_before_deepseek_and_skips_cooled_google():
    settings = Settings(
        google_genai_api_keys=("k1",),
        opencode_go_api_key="oc_sk_test",
        cliproxy_api_key="cp_test",
    )
    llm = LLMClient(settings)

    # Normal state: Google primary -> qwen3.8-flash -> muse-ember-1.1 -> gpt-6.1-terra -> deepseek tail
    chain = build_vision_fallback_chain(
        "gemini-3.5-flash-lite",
        aux_model="custom/deepseek-v4.1-flash-1017",
        settings=settings,
        llm=llm,
    )
    assert chain[0] == "gemini-3.5-flash-lite"
    assert chain.index("opencode-go/qwen3.8-flash") < chain.index("custom/deepseek-v4.1-flash-1017")
    assert chain.index("opencode-go/muse-ember-1.1") < chain.index("custom/deepseek-v4.1-flash-1017")
    assert chain.index("gpt-6.1-terra") < chain.index("custom/deepseek-v4.1-flash-1017")

    # When Google key cools down (503/429), gemini-3.5-flash-lite is skipped immediately -> opencode-go/qwen3.8-flash first!
    llm._cool_google_key(0, "gemini-3.5-flash-lite", 503, "high demand")
    cooled_chain = build_vision_fallback_chain(
        "gemini-3.5-flash-lite",
        aux_model="custom/deepseek-v4.1-flash-1017",
        settings=settings,
        llm=llm,
    )
    assert cooled_chain[0] == "opencode-go/qwen3.8-flash"
    assert "gemini-3.5-flash-lite" not in cooled_chain


@pytest.mark.asyncio
async def test_ocr_image_routes_directly_to_opencode_when_google_keys_cooled():
    settings = Settings(
        google_genai_api_keys=("k1",),
        opencode_go_api_key="oc_sk_test",
    )
    llm = LLMClient(settings)
    llm._cool_google_key(0, "gemini-3.5-flash-lite", 429, "Quota exceeded for metric PerDay")
    captured = {}

    async def fake_vision(raw, **kw):
        captured.update(kw)
        return "JOB APPLICATION FORM"

    llm.vision_describe = AsyncMock(side_effect=fake_vision)
    txt = await llm.ocr_image(_sample_png(), mime_type="image/png", allow_nsfw=False)
    assert txt == "JOB APPLICATION FORM"
    assert captured["model"] == "opencode-go/qwen3.8-flash"
    assert "opencode-go/muse-ember-1.1" in (captured.get("fallback_models") or [])
