"""Regression tests for v36.0.2 comic cast & camera direction fixes (Sharys #44729 & A/B #781142)."""
from __future__ import annotations

import inspect
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from slavik_bot import art_evidence
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.db import Database
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS


def test_tool_schemas_active_cast_and_size_budget():
    raw = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(raw) <= 30850, f"TOOL_SCHEMAS exceeded 30850 budget: {len(raw)}"
    gen_art = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "generate_art")
    props = gen_art["function"]["parameters"]["properties"]
    assert "действующих" in props["participant_names"]["description"]
    assert "кадре" in props["include_sender_avatar"]["description"]


def test_art_director_prompt_forbids_cardboard_extras_and_static_comic_camera():
    src = inspect.getsource(ArtPipeline.run_prompt_master)
    # Preserve v33.7 comic staging invariants
    assert "строка на КАДР, а не на героя" in src and "в комиксе строка на кадр" in src
    assert "даже если на рефе другой момент истории" in src
    # New v36.0.2 rules: active panel cast, varied shot sizes, no spoiler labels on disguised characters
    assert "картонных наблюдателей" in src
    assert "не клонируй одного бездействующего героя" in src
    assert "Чередуй планы и ракурсы камеры между панелями" in src
    assert "спойлерные бейджи" in src


def test_avatar_checklist_allows_per_panel_appearance_in_comics():
    from tests._source_sets import read_source_set
    src = read_source_set("art_pipeline")
    assert "На картинке есть и узнаётся КАЖДЫЙ человек с аватарок" in src
    assert "не клонируя статистом в каждый кадр" in src


@pytest.mark.asyncio
async def test_art_concepts_prompt_guides_comic_camera_and_active_panel_cast(tmp_path):
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        await db.set_setting("art_concepts_enabled", "1")
        captured: dict[str, str] = {}

        class FakeLLM:
            async def chat_complete(self, messages, **kwargs):
                captured["system"] = messages[0]["content"]
                return {"content": "1. Общий план комнаты\n2. Крупный план", "model": "custom/gemini-4-helium"}

            def has_custom_model(self, name: str) -> bool:
                return True

        out = await art_evidence.concepts(
            db, FakeLLM(), {"chat_id": -1001}, "3-панельный комикс в архиве", composition="creative"
        )
        assert out
        assert "чередуй планы и ракурсы" in captured["system"]
        assert "без картонных наблюдателей" in captured["system"]
    finally:
        await db.close()


def test_art_skill_documents_active_cast_and_comic_camera():
    skill = (Path(__file__).resolve().parent.parent / "skills" / "art_and_references.md").read_text(encoding="utf-8")
    assert "Активный каст" in skill
    assert "картонных наблюдателей" in skill
    assert "чередуя планы и ракурсы камеры" in skill
    assert "спойлерные бейджи" in skill
