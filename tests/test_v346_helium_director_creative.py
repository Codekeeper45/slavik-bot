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
    assert res["model"] == "opencode-go/glm-5.3-flash"
    assert res["fallback_used"] is True
    assert calls[0]["model"] == "custom/gemini-4-helium"
    assert calls[0]["reasoning_effort"] == "minimal"
    assert calls[0]["timeout"] <= 6.0
    assert calls[1]["model"] == "opencode-go/glm-5.3-flash"


@pytest.mark.asyncio
async def test_style_coach_cooldown_skips_slow_primary_immediately_on_next_turn():
    calls: list[str] = []

    async def _cc(**kw):
        calls.append(kw["model"])
        if kw["model"] == "custom/glm-5.3-flash":
            raise asyncio.TimeoutError("ikhdev stalled")
        return {"content": "Живой подкол", "model": kw["model"]}

    llm = _fake_llm(chat_complete=_cc)
    r1 = await sc.generate_style_coach_hint(
        llm, chat_id=-100703, chat_title="C", sender_name="А", trigger_text="привет",
        recent_msgs=[], model="custom/glm-5.3-flash", timeout=12.0,
    )
    assert r1["ok"] and r1["model"] == "opencode-go/glm-5.3-flash" and r1["fallback_used"] is True
    assert calls == ["custom/glm-5.3-flash", "opencode-go/glm-5.3-flash"]

    # Second turn MUST skip cooled primary in 0ms directly to fallback!
    calls.clear()
    r2 = await sc.generate_style_coach_hint(
        llm, chat_id=-100703, chat_title="C", sender_name="А", trigger_text="как дела",
        recent_msgs=[], model="custom/glm-5.3-flash", timeout=12.0,
    )
    assert r2["ok"] and r2["model"] == "opencode-go/glm-5.3-flash"
    assert r2["primary_error"] == "style_cooldown_skip"
    assert calls == ["opencode-go/glm-5.3-flash"]


@pytest.mark.asyncio
async def test_multi_entity_ref_resolution_and_canon_sighting_ranking(tmp_path):
    from slavik_bot.memory_engine import MemoryEngine
    from slavik_bot.ref_engine import RefEngine
    from slavik_bot import visual_identity as vi

    db = Database(tmp_path / "refs_v3461.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        cid = -100704
        await db.upsert_chat(cid, "TosterTest", "tostertest")
        # Seed messages for 4 distinct characters, including clean round Gemma (older) + humanized fanart Gemma (newer!)
        await db.save_message(cid, 10, 5, "User", "", None, "", media_type="фото", media_desc="чистый круглый кадр")
        await db.save_message(cid, 11, 5, "User", "", None, "", media_type="стикер", media_desc="аниме-девушка в облачке текста")
        await db.save_message(cid, 12, 5, "User", "", None, "", media_type="фото", media_desc="фиолетовый шар Солар")
        await db.save_message(cid, 13, 5, "User", "", None, "", media_type="фото", media_desc="радужный Гемини и чёрный Грок")

        # Older clean canon sighting of Gemma
        await vi.record(db, cid, 10, [
            {"name": "Гемма", "kind": "label", "look": "круглый голубой шар с большими глазами", "where": "центр", "evidence": "Гемма"}
        ], caption="")
        # Newer noisy humanized anime-girl sticker of Gemma (must rank BELOW clean round canon!)
        await vi.record(db, cid, 11, [
            {"name": "Гемма", "kind": "label", "look": "аниме-девушка в пиджаке с облачком текста", "where": "центр", "evidence": "Гемма"}
        ], caption="")
        # Solar + Gemini + Grok
        await vi.record(db, cid, 12, [
            {"name": "Солар", "kind": "label", "look": "круглый шар фиолетового градиента", "where": "центр", "evidence": "Солар"}
        ], caption="")
        await vi.record(db, cid, 13, [
            {"name": "Гемини", "kind": "label", "look": "радужный круглый шар", "where": "слева", "evidence": "Гемини"},
            {"name": "Грок", "kind": "label", "look": "чёрный круглый шар в шляпе", "where": "справа", "evidence": "Грок"},
        ], caption="")

        ref = RefEngine(db, SimpleNamespace())
        ents = await ref.resolve_visual_entities(cid, "Гемини Гемма Солар Грок", prefer_canon=True)
        names = [e["name"] for e in ents]
        assert set(names) == {"Гемини", "Гемма", "Солар", "Грок"}

        # Gemma's #1 observation MUST be the clean round ball (#10), NOT the newer anime-girl sticker (#11)!
        gemma = next(e for e in ents if e["name"] == "Гемма")
        assert gemma["observations"][0]["msg_id"] == 10
        b_txt = vi.brief(gemma["observations"])
        assert "[фанарт/костюм" in b_txt
    finally:
        await db.close()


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
