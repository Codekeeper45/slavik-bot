"""Comprehensive test suite for v12.4.1 (Constitution Art. 2 compliant):
- Search 2.0 & Telethon technical fixes (Telethon TL/disconnect recovery, phonetic 'Годлоу'->'godlaw',
  empty-query author-timeline hint, local SQLite media_filter fallback, CJK EOS tail strip)
- Unified autobiography & objective personality state (self_note->self_evolution migration, dream NameError fix,
  pet_peeve/curiosity categories, SessionMoodTracker from reactions, MemeLifecycleTracker 48h decay,
  OpenLoopCallbackTracker 24h cooldown, RelationshipStage posture depth, Cross-domain curiosity associations,
  Voice Parity tuner, zero semantic regex classifiers guard, and Slavik Exam Case 21).
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import slavik_bot.personality_engine as pe_mod
import slavik_bot.style_coach as sc_mod
from slavik_bot.benchmark_suite import run_slavik_exam
from slavik_bot.db import Database
from slavik_bot.history_sync import ensure_tg_connected, is_tg_tl_or_disconnect_error, safe_fetch_tg_batch
from slavik_bot.memory_engine.associations import AssociationEngine
from slavik_bot.memory_engine.dream import run_chat_dream
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.memory_engine.evolution import (
    VALID_EVOLUTION_CATEGORIES,
    format_self_evolution_block,
    list_curiosity_bookmarks,
    list_evolution_entries,
    migrate_self_notes_to_evolution,
    upsert_evolution_entry,
)
from slavik_bot.memory_engine.relationships import get_relationship_brief
from slavik_bot.persona import DEFAULT_PERSONAS, build_dynamic_context_block, build_static_system_prompt
from slavik_bot.personality_engine import (
    MemeLifecycleTracker,
    OpenLoopCallbackTracker,
    SessionMoodTracker,
    build_voice_parity_block,
    compose_personality_guidance,
    is_fallback_voice_model,
)
from slavik_bot.search_notebook import (
    local_media_filter_ok,
    phonetic_lat,
    phonetic_match_score,
    record_search_finding,
)
from slavik_bot.style_coach import build_style_coach_context
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.chat_history_dispatch import dispatch_chat_history_tool


def test_phonetic_godlaw_and_anti_collisions() -> None:
    # Regression fix from S08: 'Годлоу' must resolve 'godlaw' on step 1 without breaking anti-collisions!
    assert phonetic_lat("godlaw") == "godlo"
    assert phonetic_match_score("Годлоу", "godlaw", "godlaw") >= 0.88
    assert phonetic_match_score("МрДилер", "MR Dealer", "Mystadealer") >= 0.88
    assert phonetic_match_score("Лика", "Виктор", "") == 0.0
    assert phonetic_match_score("Ника", "Никита", "") == 0.0
    assert phonetic_match_score("Марина", "Мария", "") == 0.0


def test_local_media_filter_ok() -> None:
    assert local_media_filter_ok("url", "", "глянь https://t.me/test/123") is True
    assert local_media_filter_ok("url", "", "просто текст без ссылки") is False
    assert local_media_filter_ok("document", "MessageMediaDocument", "таблица") is True
    assert local_media_filter_ok("document", "photo", "картинка") is False
    assert local_media_filter_ok("photo", "фото", "") is True


def test_constitution_art2_no_semantic_regex_and_cjk_tail_strip() -> None:
    # Constitution Art. 2: ZERO semantic regex classifiers in style_coach or personality_engine!
    for forbidden in ("detect_dynamic_level", "_HIGH_IMPACT_RE", "_STATIC_LOW_RE", "_STATIC_MULTI_RE"):
        assert not hasattr(sc_mod, forbidden), f"Semantic regex classifier leaked in style_coach: {forbidden}"
    for forbidden in (
        "analyze_room_atmosphere", "detect_conversational_postures", "RoomAtmosphere",
        "_CRISIS_RE", "_HOSTILE_RE", "_BANTER_RE", "_DEBATE_RE",
        "_SYCOPHANCY_PRESSURE_RE", "_FACTUAL_CORRECTION_RE", "_CURIOSITY_PERSONAL_RE", "_CLOSING_OR_TIRED_RE",
    ):
        assert not hasattr(pe_mod, forbidden), f"Semantic regex classifier leaked in personality_engine: {forbidden}"

    # Technical EOS protocol guard: strip spurious CJK garbage token leaks on Russian replies
    assert (
        SlavikUserbot._clean_final_text("Принял. Не вклиниваюсь, посижу тихо 国产成人", trigger_text="не лезь в разговор")
        == "Принял. Не вклиниваюсь, посижу тихо"
    )
    # Preserve legitimate CJK when user asked about Japanese/Chinese!
    assert (
        SlavikUserbot._clean_final_text("Это слово читается как 東京", trigger_text="как переводится 東京?")
        == "Это слово читается как 東京"
    )


@pytest.mark.asyncio
async def test_telethon_tl_error_reconnect_and_batch_recovery() -> None:
    assert is_tg_tl_or_disconnect_error(ValueError("Could not find a matching Constructor ID 1b97dd66")) is True
    assert is_tg_tl_or_disconnect_error(RuntimeError("Cannot send requests while disconnected")) is True
    assert is_tg_tl_or_disconnect_error(KeyError("unrelated")) is False

    class _FlakyClient:
        def __init__(self) -> None:
            self.connected = True
            self.reconnects = 0
            self.calls: list[int] = []

        def is_connected(self) -> bool:
            return self.connected

        async def disconnect(self) -> None:
            self.connected = False

        async def connect(self) -> None:
            self.reconnects += 1
            self.connected = True

        async def get_messages(self, chat_id: int, **kwargs: Any) -> list[Any]:
            lim = int(kwargs.get("limit") or 100)
            self.calls.append(lim)
            if lim > 50:
                self.connected = False
                raise ValueError("Could not find a matching Constructor ID 1b97dd66")
            return [SimpleNamespace(id=500)]

    cli = _FlakyClient()
    batch, skip_oid, fatal = await safe_fetch_tg_batch(cli, -1001, {"limit": 200, "offset_id": 600})
    assert fatal is False
    assert skip_oid is None
    assert len(batch) == 1 and batch[0].id == 500
    assert cli.reconnects >= 1
    assert cli.calls == [200, 25]
    assert await ensure_tg_connected(cli) is True


@pytest.mark.asyncio
async def test_chat_search_empty_sender_plus_query_gives_author_timeline_hint() -> None:
    class _FakeExec:
        ctx = SimpleNamespace(chat={"allow_tg_links": 1}, chat_id=-1001, thread_id=0)

        async def _do_chat_search(self, **kwargs: Any) -> tuple[list[Any], dict[str, Any]]:
            return [], {
                "resolved_sender": {"user_id": 42, "name": "Orbitum", "username": "member16"},
                "total_before_min_chars": 0,
            }

    out = await dispatch_chat_history_tool(
        _FakeExec(), "chat_search", {"query": "Orbitum", "sender": "Orbitum", "deep": True}
    )
    assert out is not None
    assert "min_chars=180, timeline=True" in out
    assert "БЕЗ `query`" in out


@pytest.mark.asyncio
async def test_unified_autobiography_migration_and_dream_no_nameerror(tmp_path: Path) -> None:
    db = Database(tmp_path / "evo_v124.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(-100999, "TosterChat", "toster", "supergroup")
        await db.upsert_lore(
            "self_note_abc123",
            "Игры с гачей",
            "гача, игры",
            "Красивая обёртка для казино (сам сказал 05.12.2026, чат -100999, #500) Раньше думал: Гача просто про арт",
            "",
            "global",
        )
        mig = await migrate_self_notes_to_evolution(db)
        assert mig["migrated"] == 1
        # Idempotent second run
        mig2 = await migrate_self_notes_to_evolution(db)
        assert mig2["migrated"] == 0

        entries = await list_evolution_entries(db, -100999, include_global=True)
        assert len(entries) == 1
        assert entries[0]["prev_statement"] == "Гача просто про арт"
        assert entries[0]["version_num"] >= 2
        rendered = format_self_evolution_block(entries)
        assert "v2" in rendered and "раньше: Гача просто про арт" in rendered

        # Test new pet_peeve & curiosity categories + list_curiosity_bookmarks
        assert "pet_peeve" in VALID_EVOLUTION_CATEGORIES
        assert "curiosity" in VALID_EVOLUTION_CATEGORIES
        await upsert_evolution_entry(
            db, scope_chat_id=0, topic="Релиз Factorio 2.0", statement="Интересная система логистики планет",
            category="curiosity", origin="finding", salience=8,
        )
        cur_marks = await list_curiosity_bookmarks(db, chat_id=-100999, limit=4)
        assert any(m["category"] == "curiosity" and "Factorio" in m["topic"] for m in cur_marks)

        # Verify dream.py runs end-to-end with verified discoveries + self_evolution (regression test for old lines.append NameError!)
        await db.set_setting("self_memory_since", "100.0")
        fid = await record_search_finding(
            db, chat_id=-100999, tool_name="web_extract", query_summary="https://example.com",
            compact_digest="Интересный разбор игрового дизайна", msg_ids=[11], full_payload="full text",
        )
        for mid, uid, name, is_bot, txt in (
            (10, 501, "Alice", False, "Смотри какая странная механика в новой инди-игре"),
            (11, 999, "Славик", True, "Ого, вот это реально меняет картину — честный дизайн без казино"),
            (12, 501, "Alice", False, "Да, реально крутая штука"),
            (13, 502, "Bob", False, "Поддерживаю, тоже зацепило"),
            (14, 501, "Alice", False, "Надо потом ещё разобрать"),
            (15, 502, "Bob", False, "Точно"),
            (16, 501, "Alice", False, "Окей"),
            (17, 502, "Bob", False, "Угу"),
        ):
            await db.save_message(-100999, mid, uid, name, "", None, txt, is_bot=is_bot)

        class _FakeDreamLLM:
            async def chat_complete(self, *a: Any, **kw: Any) -> dict[str, Any]:
                return {
                    "content": (
                        '{"questions":[],"insights":[],"portrait_diffs":[],"experiential_shifts":[],'
                        f'"discoveries":[{{"topic":"Инди-дизайн","statement":"Крутая честная механика","finding_id":{fid},"src_msg_id":11}}],'
                        f'"self_evolution":[{{"category":"curiosity","topic":"Инди-механики","statement":"Зацепил разбор честного дизайна","src":[11],"finding_id":{fid}}}],'
                        '"cleanup":{"resolved_loops":[],"duplicates":[],"cool_down":[]},'
                        '"self_notes":[{"topic":"Честный дизайн","quote":"Честный дизайн всегда лучше казино","keywords":"дизайн, казино","src":[11]}],'
                        '"self_day":{"did":"обсуждали игры","worked":"живой спор","didnt":"","think_of_chat":"бодро","src":[11]}}'
                    ),
                    "usage": {"prompt_tokens": 100, "completion_tokens": 50},
                }

        dres = await run_chat_dream(db, eng, _FakeDreamLLM(), -100999, force=True, min_messages=5)
        assert dres["ok"] is True
        assert dres["applied"]["discoveries"] == 1
        assert dres["applied"]["self_evolution"] == 1
        assert dres["applied"]["self_notes"] == 1
        # Verify self_note was mirrored into unified self_evolution too!
        all_evo = await list_evolution_entries(db, -100999, include_global=True, limit=20)
        assert any(e["topic"] == "Честный дизайн" for e in all_evo)
        assert any(e["category"] == "curiosity" and e["topic"] == "Инди-механики" for e in all_evo)

        # Cross-domain curiosity bridge in AssociationEngine
        assoc = AssociationEngine()
        ares = await assoc.surface_associations(
            db, eng, -100999, trigger_text="логистика планет в Factorio очень странная",
            include_self_lore=True, max_items=4,
        )
        assert "Factorio" in ares.block_text
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_relationship_posture_depth_and_personality_guidance(tmp_path: Path) -> None:
    db = Database(tmp_path / "rel_v124.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(-100777, "RoomChat", "", "supergroup")
        await eng.nudge_portrait(chat_id=-100777, user_id=77, respect_delta=4, trust_delta=4, dynamic_note="шарит в коде")
        brief = await get_relationship_brief(eng, -100777, 77)
        assert "общих эпизодов:" in brief
        assert "средний контекст" in brief or "свежее знакомство" in brief
        assert "подача:" not in brief  # v13: observations, never prescriptive posture commands!
    finally:
        await db.close()

    # Objective reaction mood momentum + meme decay + open-loop cooldown + voice parity (ZERO semantic regex!)
    mood = SessionMoodTracker()
    mood.update(-100777, reaction_cat="funny", now=99900.0)
    mood.update(-100777, reaction_cat="funny", now=99950.0)
    memes = MemeLifecycleTracker()
    loops = OpenLoopCallbackTracker()
    memes.record_use(-100777, "vault:10", now=5000.0)
    memes.record_use(-100777, "vault:10", now=5010.0)
    guid, ranked = compose_personality_guidance(
        chat_id=-100777,
        sender_id=77,
        active_model="gpt-6-luna",
        golden_replies=[{"text": "Точно, Саня. Память решила подставить Павла"}],
        meme_hits=[{"id": 10, "title": "Заезженный мем"}, {"id": 11, "title": "Новый мем"}],
        ripe_open_loops=[{"id": 5, "subject_user_id": 77, "salience": 7, "statement": "сдать курсач", "authored_at": 100.0}],
        mood_tracker=mood,
        meme_tracker=memes,
        loop_tracker=loops,
        now=100000.0,
    )
    assert ranked[0]["id"] == 11
    dyn_blk = guid.render_dyn_block()
    assert "Камертон голоса" in dyn_blk
    assert "Незакрытая личная ветка" in dyn_blk
    assert "Недавно уже использованные мемы сейфа" in dyn_blk
    assert "хорошо зашли на смех" in dyn_blk
    assert is_fallback_voice_model("gpt-6-luna") is True
    assert is_fallback_voice_model("gpt-6.1-terra") is False

    # StyleCoach context includes personality_hint cleanly
    sc_ctx = build_style_coach_context(personality_hint=guid.render_style_coach_snippet())
    assert "ЖИВАЯ КАЛИБРОВКА МОМЕНТА" in sc_ctx

    # Prompt & Schema invariants strictly preserved
    sp = build_static_system_prompt(DEFAULT_PERSONAS[0], {"chat_id": -100777, "title": "T", "allow_stickers": 1}, [])
    assert len(sp) <= 18500
    dyn_full = build_dynamic_context_block(
        {"chat_id": -100777, "title": "T"}, 1, "owner", 77, "User", "u", {}, [],
        personality_guidance_block=dyn_blk,
    )
    assert "ЖИВАЯ КАЛИБРОВКА МОМЕНТА" in dyn_full


@pytest.mark.asyncio
async def test_exam_suite_passes_all_21_cases() -> None:
    res = await run_slavik_exam(mode="deterministic", persist=False)
    assert res["total_cases"] == 21
    assert res["passed_cases"] == 21, f"Exam failed: {res['summary']}"
    assert res["overall_score"] == 100.0
