"""Focused tests for v34.6: Gemini 4 Helium creative advisor (`style_consult(mode='creative')`)
and occasional StyleCoach director handoff (`pick_style_coach_model` + Helium fallback).
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import style_coach as sc
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.tools import ToolContext, ToolExecutor


def _fake_llm(*, custom_models=("glm-5.3-flash", "gemini-4-helium"), has_oc=True, chat_complete=None):
    return SimpleNamespace(
        custom_base_url="https://api.ikhdev.net/v1",
        custom_api_key="ck",
        custom_models=list(custom_models),
        settings=SimpleNamespace(opencode_go_api_key=("oc" if has_oc else "")),
        is_opencode_go_cooled=lambda: False,
        chat_complete=chat_complete or AsyncMock(),
    )


def test_pick_style_coach_model_rotates_to_helium_and_respects_guards():
    llm = _fake_llm()
    # Roll below ratio -> switches to Gemini 4 Helium
    assert sc.pick_style_coach_model("custom/glm-5.3-flash", llm, helium_ratio=0.30, roll=0.15) == "custom/gemini-4-helium"
    # Roll above ratio -> keeps GLM
    assert sc.pick_style_coach_model("custom/glm-5.3-flash", llm, helium_ratio=0.30, roll=0.45) == "custom/glm-5.3-flash"
    # Guards: per-chat override, NSFW chat, shadow run, or missing Helium in custom_models -> always keeps primary!
    assert sc.pick_style_coach_model("custom/glm-5.3-flash", llm, helium_ratio=1.0, has_chat_override=True, roll=0.0) == "custom/glm-5.3-flash"
    assert sc.pick_style_coach_model("custom/glm-5.3-flash", llm, helium_ratio=1.0, allow_nsfw=True, roll=0.0) == "custom/glm-5.3-flash"
    assert sc.pick_style_coach_model("custom/glm-5.3-flash", llm, helium_ratio=1.0, is_shadow=True, roll=0.0) == "custom/glm-5.3-flash"
    llm_no_h = _fake_llm(custom_models=("glm-5.3-flash",))
    assert sc.pick_style_coach_model("custom/glm-5.3-flash", llm_no_h, helium_ratio=1.0, roll=0.0) == "custom/glm-5.3-flash"


@pytest.mark.asyncio
async def test_helium_director_uses_minimal_reasoning_and_falls_back_to_glm():
    calls: list[dict] = []

    async def _cc(**kw):
        calls.append({"model": kw["model"], "reasoning_effort": kw["reasoning_effort"], "timeout": kw["timeout"]})
        if kw["model"] == "custom/gemini-4-helium":
            raise asyncio.TimeoutError("slow helium")
        return {"content": "Подколи коротко без воды", "model": kw["model"]}

    llm = _fake_llm(chat_complete=_cc)
    res = await sc.generate_style_coach_hint(
        llm,
        chat_id=-100701,
        chat_title="Chat",
        sender_name="Макс",
        trigger_text="славик как дела",
        recent_msgs=[],
        model="custom/gemini-4-helium",
        timeout=15.0,
    )
    assert res["ok"] is True
    assert res["model"] == "custom/glm-5.3-flash"
    assert res["fallback_used"] is True
    assert calls[0]["model"] == "custom/gemini-4-helium"
    assert calls[0]["reasoning_effort"] == "minimal"
    assert calls[0]["timeout"] <= 4.5
    assert calls[1]["model"] == "custom/glm-5.3-flash"


@pytest.mark.asyncio
async def test_style_consult_creative_mode_calls_gemini_4_helium_and_wraps_untrusted(tmp_path):
    db = Database(tmp_path / "creative_consult.db")
    await db.connect()
    try:
        cid = -100702
        await db.upsert_chat(cid, "CreativeChat", "cchat")
        await db.set_setting("style_coach_enabled", "1")
        await db.set_setting("creative_consult_model", "custom/gemini-4-helium")
        seen: list[dict] = []

        async def _cc(**kw):
            seen.append({"model": kw["model"], "reasoning_effort": kw["reasoning_effort"]})
            return {"content": "1. Склей раздевалку с админским мутом на 24 часа.", "model": kw["model"]}

        llm = _fake_llm(chat_complete=_cc)
        tctx = ToolContext(
            db=db,
            llm=llm,
            client=None,
            sender=SimpleNamespace(),
            memory=SimpleNamespace(),
            quotas=SimpleNamespace(),
            fish=SimpleNamespace(),
            sandbox=SimpleNamespace(),
            settings=Settings(db_path=db.path, owner_id=1),
            art=SimpleNamespace(),
            chat=await db.get_chat(cid),
            chat_id=cid,
            sender_id=42,
            sender_name="Костя",
            msg_id=10,
            trigger_text="придумай необычный заход",
            is_owner_verified=False,
        )
        ex = ToolExecutor(tctx)
        out = await ex.execute(
            "style_consult",
            {"mode": "creative", "goal": "нужен неожиданный абсурдный поворот", "facts": "спор про раздевалку и бота"},
        )
        assert "Творческий совет (custom/gemini-4-helium)" in out
        assert "админским мутом" in out
        assert seen == [{"model": "custom/gemini-4-helium", "reasoning_effort": "low"}]
    finally:
        await db.close()
