"""Regression suite for v4.7 & v4.8: Prompt Diet, Epistemic Hygiene, Canon Checks, Memory & Dialogue Continuity."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory import MemoryManager, format_history_lines
from slavik_bot.persona import (
    AUTONOMOUS_SKILLS_RULES,
    DEFAULT_PERSONAS,
    SLAVIK_DEEP_PROMPT,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


def test_1_prompt_diet_and_schema_budget() -> None:
    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    assert p_slavik["temperature"] == 1.0, f"Expected default temperature 1.0, got {p_slavik['temperature']}"
    assert "Если не понял контекст или чего-то не хватает — коротко переспроси" not in SLAVIK_DEEP_PROMPT
    assert "НИКОГДА не говори «хз / не знаю / не помню" in SLAVIK_DEEP_PROMPT
    assert "АНТИСЛОП" in AUTONOMOUS_SKILLS_RULES and "chat_update" in AUTONOMOUS_SKILLS_RULES
    stickers = [{"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "pk", "description": f"sticker desc {i}"} for i in range(35)]
    static_sys = build_static_system_prompt(p_slavik, {"allow_stickers": 1}, stickers)
    assert len(static_sys) <= 18500, f"static_sys too large: {len(static_sys)}"
    assert static_sys.count("  - id=") == 12, f"Expected top-12 stickers, got {static_sys.count('  - id=')}"
    schema_len = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert schema_len < 31500, f"TOOL_SCHEMAS exceeded 31500: {schema_len}"
    print(f"[PASS 1] Prompt diet ({len(static_sys)} chars, 12 stickers, temp=1.0) & TOOL_SCHEMAS ({schema_len} < 31500)")


def test_2_lazy_shrug_gate() -> None:
    assert SlavikUserbot._detect_lazy_shrug("Славик ответьпро дотс снова", "Бро, я хз что за дотс", set()) != ""
    assert SlavikUserbot._detect_lazy_shrug("Помнишь что вчера было?", "Не помню честно, мы про это не говорили", set(), has_reply=True) != ""
    assert SlavikUserbot._detect_lazy_shrug("Славик ответьпро дотс снова", "Бро, я хз что за дотс", {"chat_search"}) == ""
    assert SlavikUserbot._detect_lazy_shrug("Что это за модель?", "Не знаю что за модель", {"web_search"}) == ""
    assert SlavikUserbot._detect_lazy_shrug("Славик привет как дела", "Я хз вообще", set()) == ""
    assert SlavikUserbot._detect_lazy_shrug("Славик, а я вообще сдам сессию?", "Я хз, чел, от тебя зависит", set()) == ""
    assert SlavikUserbot._detect_lazy_shrug("Славик ответьпро дотс снова", "По дотсам на Plus ситуация такая...", set()) == ""
    print("[PASS 2] Anti-Shrug epistemic gate catches unverified shrugs without false positives")


def test_3_general_pre_art_canon_gate() -> None:
    assert ToolExecutor._needs_art_canon_check('Нарисуй мне кота "сюся"', "Милый котёнок", False) is True
    assert ToolExecutor._needs_art_canon_check("Нарисуй Миту из MiSide", "Anime girl", False) is True
    assert ToolExecutor._needs_art_canon_check("Нарисуй Гемму и Мистраля", "Два героя", False) is True
    assert ToolExecutor._needs_art_canon_check("Сделай стикер с котом", "Кот", True) is True
    assert ToolExecutor._needs_art_canon_check("О нарисуй мне кота рыжего", "Рыжий полосатый кот", False) is False
    assert ToolExecutor._needs_art_canon_check("Нарисуй чашку кофе на столе", "Чашка горячего кофе у окна", False) is False
    assert ToolExecutor._needs_art_canon_check("нарисуй неонового кота под дождём", "Neon Cyberpunk Cat in Rain, Tokyo Rooftop", False) is False
    assert ToolExecutor._needs_art_canon_check('нарисуй кота с табличкой "привет"', "Cat holding sign привет", False) is False
    assert ToolExecutor._needs_art_canon_check("", "Нарисуй Миту Заводчанку из MiSide на заводе", False) is True
    print("[PASS 3] General Pre-Art Canon Gate catches quoted memes & named characters, allows generic scenes")


async def test_4_lore_stemming_and_prompt_master_canon() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            await db.upsert_lore("mita_card", "Мита (MiSide)", "мита, miside", "Тёмно-синие хвостики, красный свитер с синей юбкой", "", "chat_-1001")
            await db.upsert_lore("gemma_card", "Гемма", "гемма", "Чёрные волосы, зелёные глаза, стиль Нейромафии", "", "chat_-1001")
            await db.upsert_lore("secret_dm", "Секрет", "мита", "Секретный ЛС канон", "", "chat_9999")
            hits_m = await db.search_lore("нарисуй Миту в кафе", chat_id=-1001)
            assert any(h["slug"] == "mita_card" for h in hits_m), f"Stemmed 'Миту' missed mita_card: {hits_m}"
            assert not any(h["slug"] == "secret_dm" for h in hits_m), "Cross-chat lore leak!"
            hits_g = await db.search_lore("покажи Гемму и Мистраля", chat_id=-1001)
            assert any(h["slug"] == "gemma_card" for h in hits_g), f"Stemmed 'Гемму' missed gemma_card: {hits_g}"

            captured_prompts: list[str] = []

            class _MockLLM:
                async def chat_complete(self, messages, **kw):
                    captured_prompts.append(messages[-1]["content"])
                    return {"content": '{"prompt": "Mita with dark-blue twin-tails", "include_sender_avatar": false, "participant_names": [], "fandom_queries": [], "web_ref_query": ""}'}

            settings = Settings(db_path=Path(td) / "t.db", cache_dir=Path(td) / "cache")
            ap = ArtPipeline(settings=settings, db=db, llm=_MockLLM(), sender=None)
            plan = await ap.run_prompt_master(
                "нарисуй Миту", {"allow_nsfw": 0}, "Embro", ["Мита (MiSide)"],
                lore_context=["Мита (MiSide): Тёмно-синие хвостики, красный свитер"],
            )
            assert "Тёмно-синие хвостики" in captured_prompts[0], f"lore_context missing in prompt_master: {captured_prompts[0]}"
            assert "Mita" in plan["prompt"]
        finally:
            await db.close()
    print("[PASS 4] db.search_lore Russian case stemming + chat isolation + ArtPipeline lore_context injection")


async def test_5_dialogue_hydration_and_bot_anchor() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            cid = -100555
            now = time.time()
            # Old trigger msg #100 (outside recent window)
            await db.save_message(cid, 100, 10, "Антон", "anton", None, "Подскажите, есть ли dots на Plus?", ts=now - 7200, thread_id=42)
            # Slavik's reply #101 to #100
            await db.save_message(cid, 101, 999, "Славик", "slavik", 100, "Официально dots только на Pro и Business", is_bot=True, ts=now - 7100, thread_id=42)
            # Other topic reply #102 (must stay isolated from thread 42!)
            await db.save_message(cid, 102, 999, "Славик", "slavik", None, "Чужой топик", is_bot=True, ts=now - 7000, thread_id=99)
            # Recent message #500 replying to old #100
            recent_msg = {"msg_id": 500, "sender_id": 20, "sender_name": "Bertos", "sender_username": "", "reply_to_msg_id": 100, "text": "Уже есть в большинстве стран", "is_bot": 0, "ts": now - 60}

            extra = await db.get_messages_by_ids(cid, [100])
            lines = format_history_lines([recent_msg], owner_id=1529155574, extra_reply_targets=extra)
            assert len(lines) == 1 and "от Антон: «Подскажите, есть ли dots на Plus?»" in lines[0], f"Reply hydration failed: {lines}"

            # Bot interactions anchor respects thread_id and enriches trigger text
            bot_turns = await db.get_recent_bot_interactions(cid, limit=6, thread_id=42)
            assert len(bot_turns) == 1 and bot_turns[0]["msg_id"] == 101
            assert bot_turns[0]["trigger_sender"] == "Антон" and "dots" in bot_turns[0]["trigger_text"]

            dyn = build_dynamic_context_block(
                chat={"chat_id": cid, "title": "Test", "chat_type": "group", "allow_tg_links": 1},
                owner_id=1529155574, owner_username="Embir1",
                sender_id=1529155574, sender_name="Embro", sender_username="Embir1",
                summary_row={}, dossiers=[], matched_lore=[],
                recent_bot_turns=bot_turns,
            )
            assert "ТВОИ ПОСЛЕДНИЕ ВЗАИМОДЕЙСТВИЯ В ЭТОМ ЧАТЕ" in dyn
            assert "Официально dots только на Pro" in dyn and "Чужой топик" not in dyn
        finally:
            await db.close()
    print("[PASS 5] Out-of-window reply hydration + thread-scoped Slavik interaction anchor")


def test_6_compress_response_hardening() -> None:
    # Truncated JSON with ```json fence (exact Socrate Store bug!)
    broken_trunc = '```json\n{\n  "summary": "Чат обсуждает тарифы Gemini и Claude Plus.",\n  "palace": [\n    {"hall": "facts", "quote": "Gemini Plus 6 мес стоит 189 рублей", "keywords": "gemini, цена", "salience": 6},\n    {"hall": "memes", "quote": "обрезанный кусок...'
    s, pal = MemoryManager._parse_compress_response(broken_trunc)
    assert s == "Чат обсуждает тарифы Gemini и Claude Plus.", f"Failed to salvage truncated summary: {s!r}"
    assert len(pal) == 1 and pal[0]["hall"] == "facts", f"Failed to salvage complete palace item: {pal}"

    # Completely broken JSON without closed summary string -> must return ("", []) instead of raw JSON!
    broken_unclosed = '```json\n{\n  "summary": "Обрезано без закрывающей кавычки'
    s2, pal2 = MemoryManager._parse_compress_response(broken_unclosed)
    assert s2 == "" and pal2 == [], f"Must not save broken JSON as summary: {s2!r}"
    print("[PASS 6] _parse_compress_response salvages truncated JSON and never saves raw JSON fences")


async def test_7_open_loops_ttl() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            cid = -100777
            id_fresh = await db.add_palace_drawer(cid, "open_loops", "r_fresh", "Embro ждёт свежий график активности", keywords="график, активность", salience=7)
            id_stale = await db.add_palace_drawer(cid, "open_loops", "r_stale", "Давний тест Квантовый Мандарин 77", keywords="мандарин, квантовый", salience=9)
            # Backdate stale open_loop by 96 hours
            await db.conn.execute("UPDATE memory_palace SET created_at = ? WHERE id = ?", (time.time() - 96 * 3600, id_stale))
            await db.conn.commit()

            le = LivingEngine(db=db, llm=None, data_dir=Path(td), aux_model_default="mock")
            # Unrelated message -> fresh surfaces, stale does NOT!
            hits_unrel = await le.recall_palace(cid, "как погода сегодня", limit=5)
            ids_unrel = {h["id"] for h in hits_unrel}
            assert id_fresh in ids_unrel, f"Fresh open_loop should surface: {hits_unrel}"
            assert id_stale not in ids_unrel, f"Stale (>72h) open_loop must NOT auto-surface: {hits_unrel}"

            # Keyword-matched message -> stale DOES surface!
            hits_match = await le.recall_palace(cid, "что там с квантовым мандарином", limit=5)
            assert any(h["id"] == id_stale for h in hits_match), f"Stale open_loop should surface on keyword match: {hits_match}"
        finally:
            await db.close()
    print("[PASS 7] LivingEngine.recall_palace enforces 72h TTL on background open_loops while preserving keyword recall")


async def test_8_record_bot_media_thread_and_vec_and_chat_search_hint() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            indexed: list[dict] = []

            class _MockVec:
                async def index_single_message(self, **kw):
                    indexed.append(kw)

            class _MockClient:
                async def get_me(self):
                    return SimpleNamespace(id=999, username="slavik_sweet")

            settings = Settings(db_path=Path(td) / "t.db", cache_dir=Path(td) / "cache")
            tctx = ToolContext(
                client=_MockClient(), db=db, llm=None, memory=None, quotas=None, sender=None,
                art=None, fish=None, sandbox=None, settings=settings,
                chat={"chat_id": -100888, "allow_tg_links": 1},
                chat_id=-100888, msg_id=10, sender_id=1, sender_name="Embro", sender_username="Embir1",
                is_dm=False, vec_mem=_MockVec(), thread_id=77,
            )
            ex = ToolExecutor(tctx)
            await ex._record_bot_media(505, "voice", "Голосовое (Puck): тест топика", caption="")
            await asyncio.sleep(0.05)
            row = await db.get_message_by_id(-100888, 505)
            assert row is not None and int(row["thread_id"]) == 77, f"thread_id not saved: {row}"
            assert indexed and indexed[0]["thread_id"] == 77 and indexed[0]["msg_id"] == 505, f"vec_mem not indexed: {indexed}"

            # chat_search 0-hit returns clean agentic hint (no hidden auto-mixing)
            async def _empty_search(**kw):
                return [], {}
            ex._do_chat_search = _empty_search
            out_cs = await ex.execute("chat_search", {"query": "несуществующий_термин_xyz"})
            assert "hybrid_search" in out_cs and "web_search" in out_cs, f"Expected agentic 0-hit hint: {out_cs}"
        finally:
            await db.close()
    print("[PASS 8] _record_bot_media preserves thread_id + vec_mem; chat_search 0-hit returns clean agentic hint")


async def test_9_passive_other_bot_logging_never_triggers() -> None:
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            cid = -100999
            await db.upsert_chat(cid, title="BotTestChat", username="bottest", chat_type="group")
            await db.update_chat(cid, enabled=1)
            settings = Settings(db_path=Path(td) / "t.db", cache_dir=Path(td) / "cache")
            bot = SlavikUserbot(settings=settings, db=db, llm=None)
            bot.me = SimpleNamespace(id=6783932220, username="slavik_sweet")
            triggered_calls: list[int] = []
            indexed_msgs: list[dict] = []

            async def _fake_vec(**kw):
                indexed_msgs.append(kw)
            bot.vec_mem = SimpleNamespace(index_single_message=_fake_vec)

            async def _fail_if_triggered(*a, **kw):
                triggered_calls.append(1)
                return True
            bot._is_triggered = _fail_if_triggered

            fake_sender = SimpleNamespace(id=888000, first_name="Нявка", last_name="", username="nyawka_bot", bot=True)
            fake_chat = SimpleNamespace(title="BotTestChat", username="bottest")
            fake_msg = SimpleNamespace(id=7001, from_id=None, post_author=None, reply_to=None, fwd_from=None, media=None)

            class _FakeEvent:
                chat_id = cid
                id = 7001
                is_private = False
                is_channel = False
                is_group = True
                raw_text = "Славик, вот мем сюся!"
                media = None
                reply_to = None
                message = fake_msg

                async def get_chat(self):
                    return fake_chat

                async def get_sender(self):
                    return fake_sender

            await bot._handle_incoming(_FakeEvent())
            await asyncio.sleep(0.05)
            saved = await db.get_message_by_id(cid, 7001)
            assert saved is not None, "Other bot message was not passively saved!"
            assert "[бот]" in saved["sender_name"] and "Нявка" in saved["sender_name"], f"Bad bot label: {saved}"
            assert not triggered_calls, "CRITICAL: Slavik must NEVER trigger on other bots!"
            assert indexed_msgs and indexed_msgs[0]["msg_id"] == 7001, "Bot msg should be indexed in vec_mem!"
        finally:
            await db.close()
    print("[PASS 9] Passive other-bot logging saves [бот] messages to DB+vec_mem and NEVER triggers replies")


async def main() -> None:
    test_1_prompt_diet_and_schema_budget()
    test_2_lazy_shrug_gate()
    test_3_general_pre_art_canon_gate()
    await test_4_lore_stemming_and_prompt_master_canon()
    await test_5_dialogue_hydration_and_bot_anchor()
    test_6_compress_response_hardening()
    await test_7_open_loops_ttl()
    await test_8_record_bot_media_thread_and_vec_and_chat_search_hint()
    await test_9_passive_other_bot_logging_never_triggers()
    print("\nALL 9/9 v4.7 & v4.8 TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
