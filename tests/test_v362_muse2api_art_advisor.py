"""Regression tests for v36.2 Variant A: free local muse2api (`muse-chat`) as default group art advisor."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from slavik_bot import art_evidence
from slavik_bot.db import Database
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS


def test_tool_schemas_muse_default_and_budget():
    raw = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(raw) <= 30850, f"TOOL_SCHEMAS exceeded 30850 budget: {len(raw)}"
    gen_art = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "generate_art")
    desc = gen_art["function"]["parameters"]["properties"]["composition"]["description"]
    assert "muse=" in desc and "умолч" in desc


@pytest.mark.asyncio
async def test_group_default_uses_free_local_muse_first_and_dm_uses_helium(tmp_path):
    db = Database(tmp_path / "v362.db")
    await db.connect()
    try:
        await db.set_setting("art_concepts_enabled", "1")
        events: list[tuple[str, str]] = []

        class FakeLLM:
            settings = SimpleNamespace(muse_image_api_key="local-key")
            custom_base_url = "https://ikhdev.local"
            custom_api_key = "paid-key"
            custom_models = ("gemini-4-helium", "glm-5.3-flash")

            async def muse_idea(self, brief: str, *, timeout: float = 16, system_prompt: str = "") -> str:
                events.append(("muse", system_prompt[:40]))
                return "Мимо вцепился в штурвал, волна крутит колесо вместе с ним. Грубая гуашь и зерно бумаги."

            async def chat_complete(self, messages, **kw):
                events.append(("llm", kw.get("model", "")))
                return {"content": "1. Идея от Helium.", "model": kw.get("model", "")}

        llm = FakeLLM()
        meta_grp: dict = {}
        out_grp = await art_evidence.concepts(db, llm, {"chat_id": -100256}, "пираты в шторм", meta_out=meta_grp)
        assert "штурвал" in out_grp
        assert meta_grp == {"model": "muse-chat", "label": "Muse"}
        assert events[0][0] == "muse" and "художественный режиссёр" in events[0][1]

        # DM must NEVER touch local muse2api (privacy) -> goes straight to Helium
        events.clear()
        meta_dm: dict = {}
        out_dm = await art_evidence.concepts(db, llm, {"chat_id": 1529155574}, "портрет", meta_out=meta_dm)
        assert "Helium" in out_dm
        assert meta_dm["label"] == "Gemini"
        assert events == [("llm", "custom/gemini-4-helium")]

        # Explicit composition="creative" in group uses Helium directly
        events.clear()
        meta_cr: dict = {}
        out_cr = await art_evidence.concepts(
            db, llm, {"chat_id": -100256}, "пираты", composition="creative", meta_out=meta_cr
        )
        assert "Helium" in out_cr
        assert meta_cr["label"] == "Gemini"
        assert events == [("llm", "custom/gemini-4-helium")]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_muse_failure_falls_back_cleanly_to_helium_then_custom_glm(tmp_path):
    db = Database(tmp_path / "v362_fb.db")
    await db.connect()
    try:
        await db.set_setting("art_concepts_enabled", "1")
        await db.set_setting("style_coach_model", "custom/glm-5.3-flash")
        order_called: list[str] = []

        class FailingMuseLLM:
            settings = SimpleNamespace(muse_image_api_key="local-key")
            custom_base_url = "https://ikhdev.local"
            custom_api_key = "paid-key"
            custom_models = ("gemini-4-helium", "glm-5.3-flash")

            async def muse_idea(self, brief: str, *, timeout: float = 16, system_prompt: str = "") -> str:
                order_called.append("muse-chat")
                return ""  # simulate local gateway down

            async def chat_complete(self, messages, **kw):
                m = kw.get("model", "")
                order_called.append(m)
                if "gemini" in m:
                    raise TimeoutError("helium timeout")
                return {"content": "1. Идея от custom GLM.", "model": m}

        meta: dict = {}
        out = await art_evidence.concepts(db, FailingMuseLLM(), {"chat_id": -100256}, "комикс", meta_out=meta)
        assert out == "1. Идея от custom GLM."
        assert order_called == ["muse-chat", "custom/gemini-4-helium", "custom/glm-5.3-flash"]
        assert meta["label"] == "GLM"
    finally:
        await db.close()


def test_limbless_kolobok_canon_rule_in_director_and_advisors():
    import inspect
    from slavik_bot.art_pipeline import ArtPipeline

    pm_src = inspect.getsource(ArtPipeline.run_prompt_master)
    assert "нет рук и ног" in pm_src and "НЕ дорисовывай конечности" in pm_src
    assert "Колобкам, шарам и существам без конечностей НЕ придумывай руки" in art_evidence.MUSE_ART_SYS_PROMPT
    ev_src = inspect.getsource(art_evidence.concepts)
    assert "Колобкам, шарам и существам без конечностей НЕ придумывай руки" in ev_src
