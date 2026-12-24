from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from slavik_bot import art_evidence
from slavik_bot.art_pipeline import ArtPipeline, _build_qa_zoom_crops
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.image_utils import resolve_art_director_model, resolve_vision_model
from slavik_bot.style_coach import DEFAULT_CREATIVE_ADVISOR_MODEL, DEFAULT_STYLE_COACH_MODEL


def _png_bytes(w: int, h: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (90, 120, 150)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_resolve_art_director_model_decouples_from_vision_model(tmp_path: Path):
    db = Database(tmp_path / "art_models.db")
    await db.connect()
    try:
        st = Settings(db_path=tmp_path / "art_models.db", default_aux_model="custom/deepseek-v4.1-flash-1017")
        await db.set_setting("vision_model", "custom/muse-ember-1.1")

        # When art_director_model is empty -> falls back to vision_model (100% backward compat)
        assert await resolve_vision_model(db, {}, st) == "custom/muse-ember-1.1"
        assert await resolve_art_director_model(db, {}, st) == "custom/muse-ember-1.1"

        # When art_director_model is set -> Art Director/QA uses it while media vision stays on muse-ember-1.1
        await db.set_setting("art_director_model", "gpt-6.1-terra")
        assert await resolve_vision_model(db, {}, st) == "custom/muse-ember-1.1"
        assert await resolve_art_director_model(db, {}, st) == "gpt-6.1-terra"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_concepts_uses_helium_and_falls_back_gracefully(tmp_path: Path):
    db = Database(tmp_path / "concepts.db")
    await db.connect()
    calls: list[dict] = []

    class _FakeLLM:
        custom_base_url = "https://api.ikhdev.net/v1"
        custom_api_key = "sk-test"
        custom_models = ["gemini-4-helium", "glm-5.3-flash"]

        def __init__(self, fail_helium: bool = False):
            self.fail_helium = fail_helium

        async def chat_complete(self, messages, **kw):
            calls.append({"model": kw.get("model"), "effort": kw.get("reasoning_effort"), "messages": messages})
            if self.fail_helium and "gemini" in str(kw.get("model") or ""):
                raise RuntimeError("safety block")
            return {"content": "1. Яркий кадр с косым светом и живой мимикой."}

    try:
        # Auto-selects Gemini 4 Helium when available on custom provider, even in DM (chat_id > 0)
        res_dm = await art_evidence.concepts(db, _FakeLLM(), {"chat_id": 1529155574}, "рыцарь и демоница в баре")
        assert "Яркий кадр" in res_dm
        assert calls[-1]["model"] == DEFAULT_CREATIVE_ADVISOR_MODEL
        assert calls[-1]["effort"] == "minimal"

        # Fail-open fallback to GLM if Helium fails/refuses (e.g. strict safety on 18+ phrasing)
        calls.clear()
        res_fb = await art_evidence.concepts(db, _FakeLLM(fail_helium=True), {"chat_id": -100123}, "грубый заказ 18+")
        assert "Яркий кадр" in res_fb
        assert [c["model"] for c in calls] == [DEFAULT_CREATIVE_ADVISOR_MODEL, DEFAULT_STYLE_COACH_MODEL]

        # Explicit setting override works
        calls.clear()
        await db.set_setting("art_concepts_model", "custom/gemini-4-helium")
        res_cfg = await art_evidence.concepts(db, _FakeLLM(), {"chat_id": -100123}, "кот в космосе")
        assert "Яркий кадр" in res_cfg
        assert calls[0]["model"] == "custom/gemini-4-helium"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_prompt_master_uses_art_director_model_and_first_shot_hand_rules(tmp_path: Path):
    db = Database(tmp_path / "pm_duet.db")
    await db.connect()
    seen: list[dict] = []

    class _FakeLLM:
        async def chat_complete(self, messages, **kw):
            seen.append({"model": kw.get("model"), "sys": messages[0]["content"], "usr": messages[1]["content"]})
            return {
                "content": json.dumps({
                    "intent": "дружеская сцена в баре",
                    "idea": "демоница толкает кружку рыцарю",
                    "style": "clean anime cel shading",
                    "aspect_ratio": "16:9",
                    "cast": ["Famm Sul: look from Image 1"],
                    "staging": ["Фам Суль слева, ближняя правая на столе, дальняя левая толкает кружку"],
                    "prompt": "Scene & Framing: Gothic bar.\nSubjects & Action: Her far left hand pushes the mug, thumb on camera-near side.",
                    "checklist": ["Кисти анатомически чистые"],
                })
            }

    try:
        await db.upsert_chat(-100288, "Sharys")
        await db.set_setting("vision_model", "custom/muse-ember-1.1")
        await db.set_setting("art_director_model", "gpt-6.1-terra")
        st = Settings(db_path=tmp_path / "pm_duet.db", cliproxy_api_key="cp-key")
        pipe = ArtPipeline(settings=st, db=db, llm=_FakeLLM(), sender=None, quotas=None)
        plan = await pipe.run_prompt_master(
            "нарисуй сцену в баре",
            {"chat_id": -100288, "allow_nsfw": 1},
            "Isaac",
            [],
            ref_images=[(_png_bytes(128, 128), "image/png")],
            ref_image_labels=["Image 1: Famm Sul"],
            creative_ideas="1. Кадр через стол с тёплой свечой и ярким розовым окном.",
            creative_source="Gemini",
        )
        assert plan["aspect_ratio"] == "16:9"
        assert seen[0]["model"] == "gpt-6.1-terra"
        assert "С ПЕРВОГО РАЗА" in seen[0]["sys"]
        assert "окклюзии" in seen[0]["sys"].lower()
        assert "положение большого пальца" in seen[0]["sys"]
        usr_txt = seen[0]["usr"][0]["text"] if isinstance(seen[0]["usr"], list) else seen[0]["usr"]
        assert "КРЕАТИВНЫЕ ИДЕИ СЦЕНЫ ОТ СОВЕТНИКА (Gemini)" in usr_txt
    finally:
        await db.close()


def test_qa_zoom_crops_supports_wide_16_9_and_keeps_4_3_empty():
    # Wide 16:9 gets 2 horizontal overlapping crops so hands/center details are magnified
    wide_crops = _build_qa_zoom_crops(_png_bytes(1536, 896))
    assert len(wide_crops) == 2
    assert "левая и центральная" in wide_crops[0][0]
    assert "правая и центральная" in wide_crops[1][0]

    # Tall 9:16 still gets 2 vertical overlapping crops
    tall_crops = _build_qa_zoom_crops(_png_bytes(768, 1344))
    assert len(tall_crops) == 2
    assert "верх" in tall_crops[0][0]
    assert "низ" in tall_crops[1][0]

    # Standard 4:3 and 1:1 stay empty (no wasted vision tokens)
    assert _build_qa_zoom_crops(_png_bytes(800, 600)) == []
    assert _build_qa_zoom_crops(_png_bytes(1024, 1024)) == []
