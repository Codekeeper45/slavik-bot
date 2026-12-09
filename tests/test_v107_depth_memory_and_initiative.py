"""Tests for v10.7 deep memory recall, multi-speaker portraits, relationship backfill,
semantic/2-hop/Toster associations, context-aware StyleCoach, expressive context_ai,
LivingEngine creative_itch, and full-agent proactive agenda turns."""
from __future__ import annotations

import json
import sqlite3
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.memory_engine.associations import AssociationEngine
from slavik_bot.persona import DEFAULT_PERSONAS, SLAVIK_DEEP_PROMPT, build_static_system_prompt
from slavik_bot.style_coach import (
    DEFAULT_CONTEXT_AI_CONDITION,
    DEFAULT_STYLE_COACH_PROMPT,
    build_style_coach_context,
    format_style_coach_tail_block,
)
from slavik_bot.tg_client import SlavikUserbot

CID = -100107001


@pytest.mark.asyncio
async def test_default_policy_enables_graph_dense_and_multi_speaker_portraits(tmp_path: Path):
    db = Database(tmp_path / "m.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(CID, "Depth Test", "supergroup")
        await db.update_chat(CID, enabled=1)

        pol = (await eng.get_effective_policy(CID))["effective"]
        assert pol["enable_graph"] is True
        assert pol["enable_local_dense"] is True
        assert pol["l3_portrait_char_budget"] >= 2000

        # Lite mode must still explicitly turn off graph & dense
        await eng.set_policy(CID, mode="lite")
        pol_lite = (await eng.get_effective_policy(CID))["effective"]
        assert pol_lite["enable_graph"] is False
        assert pol_lite["enable_local_dense"] is False

        # Back to pro default: seed 4 speakers with rich portraits -> ALL 4 must render (not truncated after speaker #1!)
        await eng.set_policy(CID, mode="pro")
        speakers = [
            (101, "Макс", "max_dev", "Любит спорить о видеокартах и постоянно обещает собрать сервер на выходных, но откладывает."),
            (102, "Аня", "anya_art", "Художница, рисует персонажей по ночам и вечно ловит чат на кривой перспективе."),
            (103, "Лев", "lev_gta", "Фанат серии GTA и ретро-игр, регулярно подкалывает всех про GTA X."),
            (104, "Дима", "dima_ops", "Сисадмин, который чинит деплои в три ночи и шутит чёрным юмором про прод."),
        ]
        for uid, nm, un, pt in speakers:
            await eng.upsert_portrait(
                chat_id=CID,
                user_id=uid,
                display_name=nm,
                username=un,
                portrait=pt,
                debate_style="Рубит прямо и любит подловить на мелочах",
                dynamic_note="Недавно спорили про игры",
                respect=3,
                trust=3,
                friction=1,
            )

        s1 = await eng.recall_system1(
            chat_id=CID,
            query="Макс Аня Лев Дима спорят про игры",
            sender_id=101,
            focused_user_ids=[101, 102, 103, 104],
        )
        assert len(s1.portraits) == 4
        for _, nm, _, _ in speakers:
            assert nm in s1.rendered_dynamic_block, f"Missing speaker {nm} in rendered portraits!"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_backfill_relationship_events_idempotent_and_respects_erasure(tmp_path: Path):
    db = Database(tmp_path / "bf.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(CID, "Backfill Test", "supergroup")

        await eng.upsert_memory_item(
            chat_id=CID,
            family="atomic",
            kind="event",
            subject_user_id=201,
            speaker_user_id=201,
            statement="Макс поставил себе смену на выходной и полчаса возмущался на график",
            salience=8,
            source_msg_id=501,
            authority_tier=int(AuthorityTier.PEER_ASSERTION),
        )
        await eng.upsert_memory_item(
            chat_id=CID,
            family="culture",
            kind="meme",
            subject_user_id=202,
            speaker_user_id=202,
            statement="Тариф «Морской бриз» от Антона стал локальным мемом вечера",
            salience=8,
            source_msg_id=502,
            authority_tier=int(AuthorityTier.PEER_ASSERTION),
        )
        # User 203 asks to be forgotten -> must NOT be backfilled
        await eng.upsert_memory_item(
            chat_id=CID,
            family="atomic",
            kind="event",
            subject_user_id=203,
            speaker_user_id=203,
            statement="Секретное событие забытого участника",
            salience=9,
            source_msg_id=503,
            authority_tier=int(AuthorityTier.PEER_ASSERTION),
        )
        await eng.forget_user(chat_id=CID, user_id=203, all_chats=False)

        r1 = await eng.backfill_relationship_events(chat_id=CID)
        assert r1["added"] == 2
        ev_201 = await eng.get_relationship_events(CID, 201, limit=5)
        ev_202 = await eng.get_relationship_events(CID, 202, limit=5)
        ev_203 = await eng.get_relationship_events(CID, 203, limit=5)
        assert len(ev_201) == 1 and ev_201[0]["msg_id"] == 501
        assert len(ev_202) == 1 and ev_202[0]["kind"] == "inside_joke"
        assert ev_203 == []

        # Second run must be idempotent (zero duplicates)
        r2 = await eng.backfill_relationship_events(chat_id=CID)
        assert r2["added"] == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_associations_semantic_dense_2hop_and_toster_archive(tmp_path: Path):
    db = Database(tmp_path / "assoc.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(CID, "Assoc Test", "supergroup")

        # Seed a 2-hop memory chain: m1 -> m2 -> m3
        m1 = await eng.upsert_memory_item(
            chat_id=CID, family="situation", kind="situation",
            statement="Спорили в чате про ночные смены на складе",
            associative_cues=["смена", "склад"], salience=8,
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        )
        m2 = await eng.upsert_memory_item(
            chat_id=CID, family="culture", kind="meme",
            statement="Мем про кофеварку которая взорвалась в полночь",
            associative_cues=["кофеварка", "полночь"], salience=8,
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        )
        m3 = await eng.upsert_memory_item(
            chat_id=CID, family="atomic", kind="event",
            statement="После этого Артём перешёл на энергетики и проспал созвон",
            associative_cues=["энергетики", "созвон"], salience=8,
            authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        )
        async with db._write_lock:
            now_e = time.time()
            await db.conn.execute(
                """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, created_at)
                   VALUES (?, ?, ?, 'causes', 'directed', 0.95, 'test', ?)""",
                (CID, m1["id"], m2["id"], now_e),
            )
            await db.conn.execute(
                """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, created_at)
                   VALUES (?, ?, ?, 'causes', 'directed', 0.95, 'test', ?)""",
                (CID, m2["id"], m3["id"], now_e),
            )
            await db.conn.commit()

        # Mini read-only Toster archive SQLite DB
        ta_db = tmp_path / "toster.db"
        conn = sqlite3.connect(str(ta_db))
        conn.executescript(
            """
            CREATE TABLE videos (
                video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT,
                duration_sec REAL, stage TEXT, fmt TEXT, roster_json TEXT, n_utterances INTEGER
            );
            CREATE TABLE passages (
                id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL,
                speakers TEXT, text TEXT, vec BLOB
            );
            CREATE TABLE utterances (
                id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL,
                speaker TEXT, source TEXT, text TEXT
            );
            CREATE VIRTUAL TABLE utterances_fts USING fts5(utt_id UNINDEXED, text);
            INSERT INTO videos VALUES ('vid12345678', 'Нейромафия про смены', '2026-11-01', 1200, 'done', 'mafia', '[]', 1);
            INSERT INTO passages VALUES (1, 'vid12345678', 10, 55, 'Гигачат', 'Гигачат уверяет что ночная смена это план мафии', NULL);
            INSERT INTO utterances VALUES (1, 'vid12345678', 12, 18, 'Гигачат', 'bubble', 'Я клянусь что ночная смена на складе это чистый план мафии');
            INSERT INTO utterances_fts(utt_id, text) VALUES (1, 'Я клянусь что ночная смена на складе это чистый план мафии');
            """
        )
        conn.commit()
        conn.close()

        assoc = AssociationEngine()
        assoc.observe_message(CID, "Опять ночная смена на складе")
        res = await assoc.surface_associations(
            db,
            eng,
            CID,
            trigger_text="Опять ночная смена на складе",
            already_shown_ids={int(m1["id"])},
            toster_archive_path=str(ta_db),
            max_items=4,
            max_chars=700,
        )
        assert res.block_text
        # Must reach m2 (1-hop) and/or m3 (2-hop) and the Toster show quote!
        assert ("кофеварк" in res.block_text.lower()) or ("энергетик" in res.block_text.lower())
        assert "из шоу Тостера" in res.block_text

        # Applying cooldown prevents repeating the same associations right away
        assoc.mark_used(CID, res)
        res2 = await assoc.surface_associations(
            db,
            eng,
            CID,
            trigger_text="Опять ночная смена на складе",
            already_shown_ids={int(m1["id"])},
            toster_archive_path=str(ta_db),
            max_items=4,
            max_chars=700,
        )
        assert not (set(res.surfaced_keys) & set(res2.surfaced_keys))
    finally:
        await db.close()


def test_style_coach_context_prompt_budgets_and_expressive_protocol():
    p = DEFAULT_PERSONAS[0]
    st = [{"doc_id": i, "alt_emoji": "🔥", "pack_short": f"p{i}", "description": "x" * 85} for i in range(1, 13)]
    sfw = build_static_system_prompt(p, {"allow_stickers": 1}, st)
    nsfw = build_static_system_prompt(p, {"allow_stickers": 1, "allow_nsfw": 1}, st)
    assert len(sfw) <= 18500
    assert len(nsfw) <= 18500
    assert "Чистый подкол — без тулов" not in sfw
    assert "чёрную шутку" in SLAVIK_DEEP_PROMPT
    assert "6 человеческих регистров" in DEFAULT_STYLE_COACH_PROMPT
    assert "чёрную шутку" in DEFAULT_CONTEXT_AI_CONDITION

    sc_ctx = build_style_coach_context(
        recalled_memory="• Макс обещал поднять сервер до пятницы",
        associations_text="• (мем чата) Тариф Морской бриз",
        matched_stickers=[{"doc_id": 777, "alt_emoji": "🤡", "description": "клоун в очках"}],
        capabilities_hint="стикеры (`send_sticker`), карикатура/арт (`generate_art`)",
    )
    assert "ВСПОМНИЛОСЬ ИЗ ПАМЯТИ ЧАТА" in sc_ctx
    assert "ВСПЛЫЛО В ГОЛОВЕ" in sc_ctx
    assert "ДОСТУПНЫЕ СТИКЕРЫ И GIF" in sc_ctx and "id=777" in sc_ctx
    assert "Доступные спонтанные ходы" in sc_ctx
    tail = format_style_coach_tail_block("Кинь стикер или чёрную шутку", intensity="sharp")
    assert "дерзкий градус" in tail and "формулируй САМ" in tail

    # Expressive tools pass Decision-1 protocol immediately; bare ungrounded fact guess still nudges
    chk = SlavikUserbot._context_ai_check_missing
    for tool_name in ("send_sticker", "media_vault", "generate_art", "python_repl", "telegram_poll", "toster_archive"):
        assert chk("context_ai", "Погнали", {tool_name}, already_retried=False, last_step=False) == ""
    assert "ПРОТОКОЛ" in chk("context_ai", "Это же Opus", set(), already_retried=False, last_step=False)


@pytest.mark.asyncio
async def test_living_engine_creative_itch_and_proactive_full_agent_turn(tmp_path: Path):
    db = Database(tmp_path / "proact.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(CID, "Proactive Test", "supergroup")
        await db.update_chat(CID, enabled=1, allow_stickers=1, allow_art=1, allow_sandbox=0, allow_proactive=1)
        await db.save_message(CID, 10, 301, "Макс", "max", None, "Скоро допишу бота, клянусь", ts=time.time() - 600)

        class _FakeLivingLLM:
            async def chat_complete(self, messages, **kw):
                return {
                    "content": json.dumps(
                        {
                            "vibe": "игривый цинизм",
                            "blocks": [{"from_hour": 0, "to_hour": 24, "activity": "ловлю смешные замесы в сети", "mood": "бодрый"}],
                            "topics": ["Очередной релиз игры сломал сохранения на старте"],
                            "events": ["Релиз сломал сейвы"],
                            "creative_itch": "подловить хвастуна цифрами чата или кинуть карикатуру",
                            "wants": ["поспорить с чатом"],
                        },
                        ensure_ascii=False,
                    )
                }

        liv = LivingEngine(db, _FakeLivingLLM(), tmp_path, "test-aux")
        dl = await liv.get_or_generate_daily_life()
        assert "creative_itch" in dl and "карикатуру" in dl["creative_itch"]
        hint = liv.format_daily_life_hint(dl)
        assert "Творческий зуд дня" in hint
        assert "Интересные темы/факты" in hint

        # Full-agent proactive turn must pass persona + SLAVIK_SELF_CORE + chat history + allowed tool subset
        captured: dict = {}

        class _FakeProactiveLLM:
            async def chat_complete(self, messages, **kw):
                captured["messages"] = messages
                captured["tools"] = [t["function"]["name"] for t in (kw.get("tools") or [])]
                return {"content": "Ну чё, Макс, как там бот — уже ожил или всё ещё «скоро»?"}

        bot = object.__new__(SlavikUserbot)
        bot.db = db
        bot.memory_engine = eng
        bot.living = liv
        bot.llm = _FakeProactiveLLM()
        bot.settings = Settings(db_path=tmp_path / "proact.db", owner_id=1000000001)
        bot.client = None
        bot.memory = types.SimpleNamespace()
        bot.quotas = types.SimpleNamespace()
        bot.sender = types.SimpleNamespace()
        bot.art = types.SimpleNamespace()
        bot.fish = types.SimpleNamespace()
        bot.sandbox = types.SimpleNamespace()
        bot.media_gate = types.SimpleNamespace()
        bot.vec_mem = None
        bot.ref_engine = None
        bot.games = types.SimpleNamespace()
        bot.skills_forge = types.SimpleNamespace()
        bot.sticker_pack = None

        chat_row = await db.get_chat(CID)
        txt, sent_via_tools = await bot._run_proactive_agenda_turn(
            chat_row,
            {"target_user": "Макс", "about": "Ненавязчиво поинтересоваться, чем закончилось: допишу бота", "thread_id": 0},
            is_explicit=False,
        )
        assert "Макс" in txt and sent_via_tools is False
        assert "Ты — Славик" in captured["messages"][0]["content"]
        assert "КТО ТЫ В СВОЁМ МИРЕ" in captured["messages"][1]["content"]
        assert "Скоро допишу бота" in captured["messages"][1]["content"]
        assert "send_sticker" in captured["tools"]
        assert "generate_art" in captured["tools"]
        assert "python_repl" not in captured["tools"]  # allow_sandbox=0 strictly respected!
    finally:
        await db.close()
