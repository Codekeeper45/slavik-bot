"""v38.3 tests:
1. Art review fix (`allow_nsfw` NameError regression) + ready-image delivery instead of QA refusal when reviewer is unavailable.
2. Durable work preferences (`delivery_format`, `translation_format`, `work_style`, `check_rules`) in dossiers & System 1 portrait header.
3. Auto-learning from corrections via `memory_reflect` (`preference_patch` -> `entity_dossiers.preferences` + `experience` lesson).
4. Short-command task-aware recall (`sender_id` active lessons lift + reply `media_desc` in `recall_query`/`semantic_query`).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import art_review
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine.dossiers import (
    _fmt_preferences_brief,
    format_dossier_compact_segments,
    upsert_dossier_fields,
)
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.memory_engine.equations import AuthorityTier


@pytest.mark.asyncio
async def test_art_review_handles_allow_nsfw_cleanly_without_nameerror(tmp_path: Path):
    db = Database(tmp_path / "art_rev_383.db")
    await db.connect()
    try:
        captured: list[dict] = []

        async def _fake_chat(messages, **kw):
            captured.append({"messages": messages, "model": kw.get("model")})
            return {"content": '{"do":"send","say":"Готово"}'}

        llm = SimpleNamespace(chat_complete=_fake_chat)
        chat = {"chat_id": -100123, "persona_id": "slavik_horny", "allow_nsfw": 1}
        call = await art_review.ask_slavik_about_art(
            db=db,
            llm=llm,
            settings=Settings(),
            chat=chat,
            author="ST",
            order="переведи мангу",
            remark="мелкий знак || FIX: sharpen exclamation mark",
            image_part={"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            can_redo=True,
        )
        assert call.available is True
        assert call.redo is False
        assert call.say == "Готово"
        assert captured, "LLM review should have been invoked"
        # Worker core was composed cleanly (no NameError, no roleplay overlay drift)
        assert "РОЛЕВОЙ СЛОЙ" not in captured[0]["messages"][0]["content"]
    finally:
        await db.close()


def test_art_pipeline_delivers_ready_image_when_reviewer_unavailable():
    src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "art_pipeline.py").read_text(encoding="utf-8")
    assert "from .art_review import ArtCall, ask_slavik_about_art" in src
    assert "delivering generated image instead of failing" in src
    assert "принять решение о правке сейчас не удалось" not in src


def test_work_preference_formatting_and_compact_dossier_header():
    prefs = {
        "translation_format": "тайпсетом прямо на картинке, не списком в чате",
        "check_rules": "сверять реплики, SFX, имена и готовую картинку",
        "slavik_look": "парень",
    }
    brief = _fmt_preferences_brief(prefs)
    assert "перевод: тайпсетом прямо на картинке" in brief
    assert "проверка: сверять реплики, SFX, имена" in brief
    assert "образ Славика: парень" in brief

    segs = format_dossier_compact_segments(
        {"entity_key": "u:111", "sections": {"preferences": prefs, "boundaries": {"no_shipping": True}}},
        is_primary=True,
    )
    assert any("🎯 Предпочтения:" in s and "перевод:" in s for s in segs)


@pytest.mark.asyncio
async def test_memory_reflect_writes_preference_patch_and_s1_lifts_sender_lessons_on_short_trigger(tmp_path: Path):
    db = Database(tmp_path / "mem_383.db")
    await db.connect()
    try:
        cid = -1002882360485
        uid = 1116418372
        await db.upsert_chat(cid, "Sharys Team")
        eng = MemoryEngine(db)
        await eng.ensure_schema()

        reflect_json = json.dumps({
            "worth_saving": True,
            "is_injection_or_manipulation": False,
            "is_owner_correction": False,
            "scope": "chat",
            "episode_type": "correction",
            "situation": "Стрелок напомнил, что ему нужен перевод прямо на картинке с проверкой надписей и звуков",
            "lesson": "Для Стрелка переводы манги всегда делаю тайпсетом прямо на картинке и сверяю каждый текст и звук с оригиналом.",
            "preference_patch": {
                "translation_format": "тайпсетом прямо на картинке, не списком в чате",
                "check_rules": "сверять реплики, мелкие надписи, звуки и имена с оригиналом",
            },
            "cues": ["перевод", "манга", "тайпсет", "картинка"],
            "salience": 8,
            "portrait_nudge": {},
        }, ensure_ascii=False)

        fake_llm = SimpleNamespace(
            chat_complete=AsyncMock(return_value={"content": reflect_json}),
            settings=Settings(),
        )
        mem_mgr = MemoryManager(db, fake_llm, memory_engine=eng)
        res = await mem_mgr._reflect_episode(
            chat_id=cid,
            sender_id=uid,
            sender_name="S.T.R.E.L.O.K.",
            trigger_text="трудно запомнить, какой вид перевода мне нужен и что нужно проверять?",
            bot_reply="Тебе нужен перевод прямо на картинке, со сверкой надписей и звуков.",
            tail_msgs=[],
            is_owner=False,
            owner_id=1529155574,
            had_error=False,
            msg_id=48526,
            aux_model="custom/deepseek-v4.1-flash-1214",
        )
        assert res is not None

        # Now simulate an ultra-short future trigger ("Славик, давай") replying to a manga photo!
        s1 = await eng.recall_system1(
            chat_id=cid,
            query="Славик, давай\n[фото: Черно-белая манга-иллюстрация с японским текстом]",
            semantic_query="Славик, давай [фото: Черно-белая манга-иллюстрация с японским текстом]",
            sender_id=uid,
            focused_user_ids=[uid],
            owner_id=1529155574,
        )
        dyn = s1.rendered_dynamic_block
        assert "тайпсетом прямо на картинке" in dyn, f"Requester preference missing from S1:\n{dyn}"
        assert any(
            f["family"] == "experience" and "тайпсетом прямо на картинке" in f["statement"]
            for f in s1.facts_situations
        ), f"Sender work lesson was not lifted into S1 on short trigger: {s1.facts_situations}"
    finally:
        await db.close()
