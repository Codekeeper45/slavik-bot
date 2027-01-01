"""v37.6: Direct official Google GenAI primary routing for `gemini-decision-2` (`v1beta/decisions`)
and `gemini-embedding-2` across the 13-key Free Tier pool, plus multimodal conversion and $0 pricing."""
from __future__ import annotations

import json
import pytest
import httpx

from slavik_bot.config import Settings
from slavik_bot.llm import (
    GOOGLE_DECISIONS_URL,
    LLMClient,
    _format_google_decision_input,
    _format_google_decision_questions,
)
from slavik_bot.pricing import estimate_usage_cost
from slavik_bot import visual_fragments as vf


def test_format_google_decision_input_and_questions():
    # Multimodal OpenAI image_url -> Google native image block
    inp = _format_google_decision_input([
        {"type": "text", "text": "check frame"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
    ])
    assert inp == [
        {"type": "text", "text": "check frame"},
        {"type": "image", "data": "AAAA", "mime_type": "image/png"},
    ]
    # Dict state -> JSON string
    assert json.loads(_format_google_decision_input({"trigger": "hi"})) == {"trigger": "hi"}

    # Questions: noul folds criteria dict into instructions; choice keeps criteria dict; score converts to list
    qs = _format_google_decision_questions({
        "reply": {
            "type": "noul",
            "instructions": "Should reply?",
            "criteria": {"true": "Active fun", "false": "Quiet"},
        },
        "mood": {
            "type": "choice",
            "instructions": "Pick mood",
            "criteria": {"happy": "smiling", "sad": "crying"},
        },
        "quality": {
            "type": "score",
            "instructions": "Rate quality",
            "criteria": {"1": "bad", "2": "ok", "3": "great"},
        },
    })
    assert qs["reply"]["type"] == "noul"
    assert "criteria" not in qs["reply"]
    assert "true: Active fun" in qs["reply"]["instructions"]
    assert "false: Quiet" in qs["reply"]["instructions"]
    assert qs["mood"]["criteria"] == {"happy": "smiling", "sad": "crying"}
    assert qs["quality"]["criteria"] == ["1: bad", "2: ok", "3: great"]


@pytest.mark.asyncio
async def test_google_decisions_primary_rotation_and_cost():
    seen: list[tuple[str, str, dict]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append((str(req.url), req.headers.get("x-goog-api-key", ""), body))
        if len(seen) == 1:
            return httpx.Response(429, text="quota exceeded")
        return httpx.Response(
            200,
            json={
                "answers": {"q1": {"type": "noul", "noul": 0.91, "confidence": 0.91}},
                "usage": {"total_input_tokens": 123, "total_output_tokens": 0},
            },
        )

    st = Settings(
        google_genai_api_keys=("g_key_1", "g_key_2", "g_key_3"),
        opencode_go_api_key="oc_backup",
        openrouter_api_key="or_backup",
    )
    llm = LLMClient(st)
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        res = await llm.decision_evaluate(
            "Живой чат с шуткой",
            {"q1": {"type": "noul", "instructions": "Шутка?", "criteria": {"true": "да", "false": "нет"}}},
            session_key="ctx_reply_1",
            timeout=10.0,
        )
        assert res["model"] == "google/gemini-decision-2"
        assert res["answers"]["q1"]["noul"] == pytest.approx(0.91)
        assert res["usage"]["input_tokens"] == 123
        assert len(seen) == 2
        assert all(u == GOOGLE_DECISIONS_URL for u, _, _ in seen)
        assert seen[0][1] != seen[1][1]
        assert seen[1][2]["model"] == "gemini-decision-2"
        assert "criteria" not in seen[1][2]["questions"]["q1"]
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_google_decisions_safety_400_falls_back_to_scaledown():
    seen_urls: list[str] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        seen_urls.append(url)
        if "v1beta/decisions" in url:
            return httpx.Response(400, json={"error": {"message": "PROHIBITED_CONTENT: safety blocked"}})
        if "alpha/decisions" in url:
            return httpx.Response(
                200,
                json={"answers": {"q1": {"noul": 0.82}}, "usage": {"input_tokens": 77}},
            )
        return httpx.Response(500, text="unexpected")

    st = Settings(
        google_genai_api_keys=("g1", "g2"),
        opencode_go_api_key="oc1",
        openrouter_api_key="or1",
    )
    llm = LLMClient(st)
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        res = await llm.decision_evaluate(
            "острый текст",
            {"q1": {"type": "noul", "instructions": "оценка?"}},
            allow_nsfw=True,
            timeout=10.0,
        )
        assert res["model"] == "openrouter/scaledown/classify-1"
        assert res["answers"]["q1"]["noul"] == pytest.approx(0.82)
        assert len(seen_urls) == 2
        assert "v1beta/decisions" in seen_urls[0]
        assert "alpha/decisions" in seen_urls[1]
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_google_embeddings_primary_with_opencode_fallback():
    seen: list[tuple[str, str]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        seen.append((str(req.url), req.headers.get("x-goog-api-key", "")))
        if "generativelanguage.googleapis.com" in str(req.url):
            if req.headers.get("x-goog-api-key") == "g1":
                return httpx.Response(429, text="rate limit")
            return httpx.Response(
                200,
                json={"embeddings": [{"values": [0.1] * 8}, {"values": [0.2] * 8}]},
            )
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.9] * 8}], "usage": {"prompt_tokens": 5}},
        )

    st = Settings(google_genai_api_keys=("g1", "g2"), opencode_go_api_key="oc1")
    llm = LLMClient(st)
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        vecs = await llm.embed_texts(["раз", "два"], dimensions=8)
        assert len(vecs) == 2 and vecs[0][0] == pytest.approx(0.1)
        assert all("models/gemini-embedding-2:batchEmbedContents" in u for u, _ in seen)
        assert [k for _, k in seen] == ["g1", "g2"]

        # Cool remaining key -> cleanly falls back to OpenCode Go
        llm._cool_google_key(1, "gemini-embedding-2", 429)
        vecs_fb = await llm.embed_texts(["три"], dimensions=8)
        assert vecs_fb == [[0.9] * 8]
        assert "opencode.ai" in seen[-1][0]
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_image_safety_uses_google_decision_2_without_opencode():
    seen_bodies: list[dict] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        assert str(req.url) == GOOGLE_DECISIONS_URL
        seen_bodies.append(json.loads(req.content))
        return httpx.Response(
            200,
            json={
                "answers": {
                    "nsfw_sexual": {"noul": 0.01},
                    "gore_violence": {"noul": 0.01},
                    "shock_illegal": {"noul": 0.01},
                    "hate_extremism": {"noul": 0.01},
                },
                "usage": {"total_input_tokens": 300},
            },
        )

    st = Settings(google_genai_api_keys=("g_img",), opencode_go_api_key="")
    llm = LLMClient(st)
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        png_1x1 = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        verdict = await llm.check_image_safety(png_1x1, mime_type="image/png", allow_nsfw=False)
        assert verdict["safe"] is True
        assert verdict["model"] == "google/gemini-decision-2"
        assert seen_bodies[0]["model"] == "gemini-decision-2"
        assert seen_bodies[0]["input"][0]["type"] == "image"
        assert seen_bodies[0]["input"][0]["mime_type"] == "image/png"
    finally:
        await llm.close()


def test_pricing_free_tier_google_models_zero_usd():
    for m in (
        "google/gemini-decision-2",
        "google/gemini-decision-1",
        "google/gemini-embedding-2",
        "google-direct/gemini-3.5-flash-lite",
        "google/gemini-3.8-flash-tts",
    ):
        usd, _ = estimate_usage_cost(model=m, input_tokens=1_000_000, output_tokens=100_000)
        assert usd == 0.0, f"{m} should be $0.00 free tier, got {usd}"


@pytest.mark.asyncio
async def test_art_review_can_redo_false_never_asks_for_redo_or_leaks_fix_as_caption(tmp_path):
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock
    from slavik_bot.db import Database
    from slavik_bot.art_review import ask_slavik_about_art

    db = Database(tmp_path / "art_review_v376.db")
    await db.connect()
    try:
        await db.upsert_chat(-100777, "Тест")
        seen_prompts: list[str] = []

        async def _fake_chat(messages, **kw):
            parts = messages[1]["content"]
            seen_prompts.append("\n".join(p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"))
            return {"content": '{"do": "send", "say": "", "original": false}'}

        call = await ask_slavik_about_art(
            db=db, llm=NS(chat_complete=_fake_chat), settings=Settings(),
            chat=await db.get_chat(-100777), author="Снежана",
            order="Посади меня на ёлку", full_order="Добавь Снежану на ветку",
            remark="Пропал золотой шар || FIX: restore gold ball",
            image_part=None, original_part={"type": "text", "text": "orig"},
            can_redo=False, can_say=True, redone=True,
        )
        assert call.available is True and call.redo is False and call.say == ""
        prompt = seen_prompts[0]
        assert "выбирай redo" not in prompt
        assert "только если картинка реально чистая" not in prompt
        assert "НЕ пиши в `say` команды художнику" in prompt

        # If a model still returns matching fix & say when can_redo=False, say is cleared
        call_dup = await ask_slavik_about_art(
            db=db,
            llm=NS(chat_complete=AsyncMock(return_value={"content": '{"do": "redo", "fix": "Верни шар", "say": "Верни шар"}'})),
            settings=Settings(),
            chat=await db.get_chat(-100777), author="Снежана",
            order="Посади меня на ёлку", full_order="Добавь Снежану на ветку",
            remark="Пропал шар", image_part=None, can_redo=False, can_say=True, redone=True,
        )
        assert call_dup.available is True and call_dup.redo is False and call_dup.say == ""
    finally:
        await db.close()


def test_build_vision_fallback_chain_adds_google_flash_lite_and_sol_luna():
    from slavik_bot.image_utils import build_vision_fallback_chain

    # Without google keys -> never adds gemini (keeps Antigravity untouched), still adds sol & luna
    st_no_g = Settings(cliproxy_api_key="cp", openrouter_api_key="or", google_genai_api_keys=())
    ch_no_g = build_vision_fallback_chain("gpt-6.1-terra", settings=st_no_g)
    assert ch_no_g[:3] == ["gpt-6.1-terra", "gpt-6.2-sol", "gpt-6-luna"]
    assert not any("gemini" in m for m in ch_no_g)

    # With official google keys the free flash-lite stays as the wide safety net, behind the strong CLIProxy trio:
    # on the picture exam of 01.01 it noticed 2 bad renders of 5, gpt-6.1-terra all 5.
    st_g = Settings(cliproxy_api_key="cp", openrouter_api_key="or", google_genai_api_keys=("g1", "g2"))
    ch_sfw = build_vision_fallback_chain("gpt-6.1-terra", aux_model="gemini-3.5-flash-lite", allow_nsfw=False, settings=st_g)
    assert ch_sfw[:4] == ["gpt-6.1-terra", "gpt-6.2-sol", "gpt-6-luna", "gemini-3.5-flash-lite"]

    ch_nsfw = build_vision_fallback_chain("gpt-6.1-terra", allow_nsfw=True, settings=st_g)
    assert ch_nsfw[:3] == ["gpt-6.1-terra", "gpt-6.2-sol", "gpt-6-luna"]
    assert "gemini-3.5-flash-lite" in ch_nsfw


@pytest.mark.asyncio
async def test_vision_describe_and_ocr_use_google_flash_lite_pool():
    seen: list[tuple[str, str, dict]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        seen.append((str(req.url), req.headers.get("authorization", ""), body))
        if len(seen) == 1:
            return httpx.Response(429, text="quota")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Рыжий кот сидит на окне"}, "finish_reason": "stop"}]},
        )

    st = Settings(google_genai_api_keys=("gk1", "gk2"), cliproxy_api_key="cp")
    llm = LLMClient(st)
    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    try:
        desc = await llm.vision_describe(b"\xff\xd8\xff" + b"0" * 120, mime_type="image/jpeg")
        assert desc == "Рыжий кот сидит на окне"
        assert len(seen) == 2
        assert all("generativelanguage.googleapis.com" in u for u, _, _ in seen)
        assert seen[0][1] != seen[1][1]
        assert seen[1][2]["model"] == "gemini-3.5-flash-lite"

        ocr = await llm.ocr_image(b"\xff\xd8\xff" + b"0" * 120, mime_type="image/jpeg")
        assert ocr == "Рыжий кот сидит на окне"
        assert seen[-1][2]["model"] == "gemini-3.5-flash-lite"
    finally:
        await llm.close()

    usd, _ = estimate_usage_cost(model="gemini-3.5-flash-lite", input_tokens=1_000_000, output_tokens=200_000)
    assert usd == 0.0
