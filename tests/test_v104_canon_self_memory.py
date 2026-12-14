"""Phase 1 of the memory/personality plan (06.12.2026): Slavik's canon and self-memory.

- The canon core leads the dynamic block (byte-stable, so the cached prefix grows; the 18 500 static limit is untouched).
- `self_*` lore is searched separately from community lore and shown as «О СЕБЕ» (background, not recital).
- Compression may save what Slavik said about himself as global `self_note_*` lore, but only from his own messages written
  after the canon went live (before that he was an impersonal bot); a changed opinion keeps «Раньше думал».
"""
from __future__ import annotations

from pathlib import Path

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager
from slavik_bot.persona import (
    DEFAULT_PERSONAS,
    SELF_LORE,
    SLAVIK_DEEP_PROMPT,
    SLAVIK_SELF_CORE,
    build_dynamic_context_block,
    build_static_system_prompt,
)


def test_core_leads_dynamic_block_and_static_prompt_keeps_its_budget():
    dyn = build_dynamic_context_block(
        chat={"chat_id": -1001, "title": "T"}, owner_id=1, owner_username="o", sender_id=2, sender_name="Вася",
        sender_username="", summary_row={}, matched_lore=[{"title": "Тостер", "content": "шоу"}],
        self_lore=[{"title": "Игры", "content": "Любит Factorio"}],
    )
    assert dyn.startswith(SLAVIK_SELF_CORE)
    assert "### О СЕБЕ" in dyn and "Любит Factorio" in dyn
    assert dyn.index("БАЗА ЗНАНИЙ И ЛОР СООБЩЕСТВА") < dyn.index("### О СЕБЕ")
    assert "Ты бот по природе и живой по характеру" in SLAVIK_DEEP_PROMPT
    p = next(x for x in DEFAULT_PERSONAS if x["id"] == "slavik")
    st = [{"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "p", "description": "x" * 90} for i in range(12)]
    assert len(build_static_system_prompt(p, {"allow_stickers": 1}, st)) <= 18500
    assert len(SLAVIK_SELF_CORE) < 1400
    assert len(SELF_LORE) == 17 and all(x["slug"].startswith("self_") for x in SELF_LORE)
    assert all("—" not in x["content"] for x in SELF_LORE)


async def _db(tmp_path: Path) -> Database:
    s = Settings()
    s.db_path = tmp_path / "c.db"
    db = Database(s.db_path)
    await db.connect()
    return db


async def test_lore_search_splits_self_from_community(tmp_path):
    db = await _db(tmp_path)
    try:
        for it in SELF_LORE:
            await db.upsert_lore(it["slug"], it["title"], it["aliases"], it["content"], "", "global")
        await db.upsert_lore("toster_chat", "Тостер Скрипт и Нейромафия", "тостер, нейромафия", "шоу", "", "global")
        q = "Славик, а в нейромафию за кого болеешь и какие игры любишь?"
        comm = await db.search_lore(q, limit=4, chat_id=-1001, kind="community")
        mine = await db.search_lore(q, limit=2, chat_id=-1001, kind="self")
        assert [r["slug"] for r in comm] == ["toster_chat"]
        assert mine and all(r["slug"].startswith("self_") for r in mine)
        assert {r["slug"] for r in mine} <= {"self_games", "self_mafia"}
        assert len(await db.search_lore(q, limit=10, chat_id=-1001)) >= 3   # default "all" unchanged
    finally:
        await db.close()


async def test_self_note_only_from_own_messages_after_canon_and_keeps_old_opinion(tmp_path):
    db = await _db(tmp_path)
    try:
        await db.set_setting("self_memory_since", "1000")
        mm = MemoryManager(db, llm=None)
        fold = {
            10: {"msg_id": 10, "sender_id": 7000000001, "is_bot": 1, "ts": 2000.0, "text": "Factorio мне уже не заходит"},
            11: {"msg_id": 11, "sender_id": 1000000001, "is_bot": 0, "ts": 2001.0, "sender_name": "Owner (с аккаунта Славика)",
                 "text": "я люблю гачу"},
            12: {"msg_id": 12, "sender_id": 7000000001, "is_bot": 1, "ts": 500.0, "text": "старое безличное"},
            13: {"msg_id": 13, "sender_id": 7000000001, "is_bot": 1, "ts": 3000.0, "text": "Factorio снова лучшая"},
        }
        it = {"hall": "self", "topic": "Factorio", "quote": "Factorio ему надоела", "keywords": "factorio заводы", "src": [10]}
        slug = await mm._save_self_note(-1001, it, fold)
        assert slug.startswith("self_note_")
        assert await mm._save_self_note(-1001, dict(it, src=[11]), fold) == ""     # Owner typing from Slavik's account
        assert await mm._save_self_note(-1001, dict(it, src=[12]), fold) == ""     # before the canon: impersonal bot
        again = await mm._save_self_note(-1001, dict(it, quote="Factorio снова его любимая", src=[13]), fold)
        assert again == slug
        row = next(r for r in await db.list_lore() if r["slug"] == slug)
        assert "Factorio снова его любимая" in row["content"] and "Раньше думал: Factorio ему надоела" in row["content"]
        assert "#13" in row["content"]
        hits = await db.search_lore("а как тебе factorio?", limit=2, chat_id=-5, kind="self")
        assert [h["slug"] for h in hits] == [slug]
    finally:
        await db.close()


def test_palace_sanitizer_keeps_self_hall_and_topic():
    items = MemoryManager._sanitize_palace_items(
        [{"hall": "self", "topic": "  Пицца  с ананасами ", "quote": "Он за пиццу с ананасами, назло", "src": ["#5"]}]
    )
    assert items and items[0]["hall"] == "self" and items[0]["topic"] == "Пицца с ананасами" and items[0]["src"] == [5]
