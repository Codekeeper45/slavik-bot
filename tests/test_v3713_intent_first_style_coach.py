"""Tests for v37.13: intent-first 2-step StyleCoach (`Смысл` + `Подача`),
DeepSeek fast reliable fallback in StyleCoach & `style_consult(mode='intent')`,
and warm emotion cue clarity (anti-sarcasm misfire).
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from slavik_bot import style_coach as sc
from slavik_bot.personality_facets import EMOTIONS


def test_intent_first_style_coach_prompt_preserves_invariants_and_adds_pragmatic_step():
    p = sc.DEFAULT_STYLE_COACH_PROMPT
    assert "Смысл:" in p and "Подача:" in p
    assert "сарказм" in p.lower()
    assert "6 человеческих регистров" in p
    assert sc.CHAT_RHYTHM in p
    assert sc.FACT_FOCUS in p
    assert "не саркастичный подкол" in EMOTIONS["warm"].cue.lower()


def test_style_coach_chain_includes_fast_deepseek_fallback():
    llm = SimpleNamespace(
        custom_base_url="https://api.ikhdev.net/v1",
        custom_api_key="ck",
        custom_models=["glm-5.3-flash", "deepseek-v4.1-flash-1017", "glm-5.3", "gemini-4-helium"],
        settings=SimpleNamespace(opencode_go_api_key="", cliproxy_api_key="cpk"),
        is_opencode_go_cooled=lambda: True,
    )
    chain_glm = sc._style_coach_fallback_chain("custom/glm-5.3-flash", llm)
    assert chain_glm[0] == "custom/deepseek-v4.1-flash-1017"

    chain_ds = sc._style_coach_fallback_chain("custom/deepseek-v4.1-flash-1017", llm)
    assert "custom/glm-5.3-flash" in chain_ds
    assert "custom/deepseek-v4.1-flash-1017" not in chain_ds


def test_advisor_intent_mode_prefers_deepseek_over_qwen_while_world_keeps_qwen():
    llm = SimpleNamespace(
        custom_base_url="https://api.ikhdev.net/v1",
        custom_api_key="ck",
        custom_models=["gemini-4-helium", "deepseek-v4.1-flash-1017", "qwen4-max", "glm-5.3-flash"],
        settings=SimpleNamespace(google_genai_api_keys=("AIzaFake1",), opencode_go_api_key="", cliproxy_api_key="cpk"),
        is_opencode_go_cooled=lambda: True,
    )
    sc._mark_style_model_cooled(llm, "custom/gemini-4-helium", sec=1800.0)

    intent_chain = sc._build_advisor_candidate_chain(
        llm, mode="intent", primary_model="custom/gemini-4-helium", has_audio=False, has_image=False,
    )
    assert intent_chain[0] == "custom/deepseek-v4.1-flash-1017"
    assert all(not m.startswith("gemini-") for m in intent_chain)

    world_chain = sc._build_advisor_candidate_chain(
        llm, mode="world", primary_model="custom/gemini-4-helium", has_audio=False, has_image=False,
    )
    assert world_chain[0] == "custom/qwen4-max"
    assert all(not m.startswith("gemini-") for m in world_chain)


@pytest.mark.asyncio
async def test_style_coach_fails_over_from_503_glm_to_deepseek_or_luna():
    calls: list[str] = []

    async def _cc(**kw):
        calls.append(kw["model"])
        if kw["model"] == "custom/glm-5.3-flash":
            raise RuntimeError("HTTP 503 capacity")
        return {"content": "Смысл: это сарказм.\nПодача: коротко отшутись.", "model": kw["model"]}

    llm = SimpleNamespace(
        custom_base_url="https://api.ikhdev.net/v1",
        custom_api_key="ck",
        custom_models=["glm-5.3-flash", "deepseek-v4.1-flash-1017", "glm-5.3"],
        settings=SimpleNamespace(opencode_go_api_key="", cliproxy_api_key=""),
        is_opencode_go_cooled=lambda: True,
        chat_complete=_cc,
    )
    res = await sc.generate_style_coach_hint(
        llm,
        chat_id=-1001,
        chat_title="Chat",
        sender_name="Embro",
        trigger_text="Ладно вырезать субтитры слишком сложная задача",
        recent_msgs=[],
        model="custom/glm-5.3-flash",
        timeout=10.0,
    )
    assert res["ok"] is True
    assert res["model"] == "custom/deepseek-v4.1-flash-1017"
    assert "Смысл:" in res["hint"]
    assert calls == ["custom/glm-5.3-flash", "custom/deepseek-v4.1-flash-1017"]
