"""v34.0: Group A upgrades — ro_conn pool + lore warmup, clean MemoryEngine recall, and error/quota hygiene."""
from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.knowledge_base import _article_vector, warmup_lore_cache
from slavik_bot.llm import LLMClient
from slavik_bot.memory_engine.engine import (
    MemoryEngine,
    _dedup_admitted_facts,
    _fts_content_terms,
    clean_recall_query,
)
from slavik_bot.pricing import evaluate_turn_anomalies


@pytest.mark.asyncio
async def test_ro_conn_round_robin_pool_and_clean_close(tmp_path: Path):
    db = Database(tmp_path / "pool.db")
    await db.connect()
    try:
        assert len(db._ro_pool) == Database.RO_POOL_SIZE
        assert db._ro_conn is db._ro_pool[0]
        seen = [db.ro_conn for _ in range(Database.RO_POOL_SIZE * 2)]
        assert len({id(c) for c in seen}) == Database.RO_POOL_SIZE
        # Parallel queries execute concurrently across the pool
        await db.upsert_lore("t1", "Тест", "тест", "описание", "", "global")
        res = await asyncio.gather(*(db.ro_conn.execute("SELECT count(*) FROM lore") for _ in range(6)))
        rows = [await c.fetchone() for c in res]
        assert all(r[0] == 1 for r in rows)
    finally:
        await db.close()
    assert db._ro_pool == [] and db._ro_conn is None


@pytest.mark.asyncio
async def test_warmup_lore_cache_preloads_rows_and_vectors(tmp_path: Path):
    db = Database(tmp_path / "warm.db")
    await db.connect()
    try:
        await db.upsert_lore("r1", "Рудольф", "картонный", "Картонный Рудольф на банкете", "", "global")
        await db.upsert_lore("r2", "Тостер", "мафия", "Нейромафия на канале Тостера", "", "global")
        _article_vector.cache_clear()
        n = await warmup_lore_cache(db)
        assert n == 2
        assert db._lore_cache is not None and len(db._lore_cache) == 2
        assert _article_vector.cache_info().currsize >= 2
    finally:
        await db.close()


def test_clean_recall_query_and_fts_terms_drop_forward_boilerplate():
    fwd = (
        "[переслано (цитата, оригинал из канала «Steam Community» (@SteamNetwork), от 22.12 14:40, 2.3k просм.)] "
        "В Госдуме обсудили пенсионеров и крутки ради Царицы https://t.me/SteamNetwork/123 #42619"
    )
    cleaned = clean_recall_query(fwd)
    assert "переслано" not in cleaned.lower()
    assert "steamnetwork" not in cleaned.lower()
    assert "госдуме" in cleaned.lower() and "царицы" in cleaned.lower()

    terms = _fts_content_terms(fwd)
    assert not any(bad in terms for bad in ("переслано", "цитата", "оригинал", "канала", "просм"))
    assert any(t.startswith("госдум") for t in terms)
    assert any(t.startswith("пенсионер") for t in terms)
    assert any(t.startswith("цариц") for t in terms)


def test_dedup_admitted_facts_collapses_near_duplicates_per_family():
    facts = [
        {"id": 1, "family": "atomic", "statement": "Макс пересылает арты из канала UMAart228 с подписями"},
        {"id": 2, "family": "atomic", "statement": "Макс ВамНезнать регулярно пересылает арты из канала UMAart228 с подписями"},
        {"id": 3, "family": "atomic", "statement": "Алексей настраивал мод карты России для дальнобойщиков"},
        {"id": 4, "family": "situation", "statement": "Макс пересылает арты из канала UMAart228 с подписями"},
    ]
    out = _dedup_admitted_facts(facts)
    ids = [x["id"] for x in out]
    assert 1 in ids and 2 not in ids, f"Expected near-duplicate #2 dropped, got {ids}"
    assert 3 in ids and 4 in ids


@pytest.mark.asyncio
async def test_memory_engine_ignores_forward_header_noise_and_dedups(tmp_path: Path):
    db = Database(tmp_path / "mem_clean.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    cid = -100340
    await db.upsert_chat(cid, "Тест")
    try:
        # Store noisy forward-related facts (duplicated) + one real topic fact
        await eng.upsert_memory_item(
            chat_id=cid, family="atomic", kind="fact", subject_user_id=10,
            statement="Макс пересылает арты из канала UMAart228 с подписями",
            associative_cues=["макс", "umaart228", "арты"], salience=6,
        )
        await eng.upsert_memory_item(
            chat_id=cid, family="atomic", kind="fact", subject_user_id=10,
            statement="Макс регулярно пересылает арты из канала UMAart228 с подписями",
            associative_cues=["макс", "umaart228", "арты"], salience=6,
        )
        await eng.upsert_memory_item(
            chat_id=cid, family="atomic", kind="fact", subject_user_id=10,
            statement="В чате шутили про крутки ради Царицы в Геншине и сюжет РЕН ТВ",
            associative_cues=["царица", "крутки", "геншин", "рен"], salience=7,
        )
        fwd_q = (
            "[переслано (цитата, оригинал из канала «Steam Community» (@SteamNetwork), от 22.12 14:40, 2.3k просм.)] "
            "Пенсионеры потратили всё на крутки ради Царицы в Геншине"
        )
        res = await eng.recall_system1(chat_id=cid, query=fwd_q, sender_id=10, dry_run=True)
        stmts = [x["statement"] for x in res.facts_situations]
        assert any("Царицы" in s for s in stmts), f"Real topic fact missed: {stmts}"
        assert not any("UMAart228" in s for s in stmts), f"Forward header noise leaked UMAart228: {stmts}"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_scaledown_402_sets_six_hour_cooldown():
    llm = LLMClient(Settings(openrouter_api_key="or-key", opencode_go_api_key=""))

    async def post_402(url, **kw):
        return httpx.Response(402, text="Insufficient credits", request=httpx.Request("POST", url))

    llm._http.post = post_402  # type: ignore[method-assign]
    try:
        t0 = time.monotonic()
        with pytest.raises(RuntimeError, match="пауза на 6 ч"):
            await llm._call_openrouter_decisions(
                "state", {"q": {"type": "noul", "question": "ok?"}}, model="scaledown/classify-1"
            )
        rem = llm._decisions_402_until - t0
        assert 21000 <= rem <= 22000
    finally:
        await llm.close()


def test_slow_turn_ignores_background_art_and_flags_slow_interactive():
    bg_flags, _, _ = evaluate_turn_anomalies(
        prompt_tokens=1000, cached_tokens=500, completion_tokens=50,
        total_ms=95_000, trigger_kind="art_bg",
    )
    assert "slow_turn" not in bg_flags

    bg_task_flags, _, _ = evaluate_turn_anomalies(
        prompt_tokens=1000, cached_tokens=500, completion_tokens=50,
        total_ms=65_000, trigger_kind="bg_task",
    )
    assert "slow_turn" not in bg_task_flags

    chat_flags, _, _ = evaluate_turn_anomalies(
        prompt_tokens=1000, cached_tokens=500, completion_tokens=50,
        total_ms=25_000, trigger_kind="direct",
    )
    assert "slow_turn" in chat_flags


@pytest.mark.asyncio
async def test_write_blocked_persists_across_restart(tmp_path: Path):
    from telethon.errors import ChatWriteForbiddenError
    from slavik_bot.tg_client import SlavikUserbot

    db = Database(tmp_path / "wb.db")
    await db.connect()
    cid = -1002008269986
    await db.upsert_chat(cid, "База Бубра")
    try:
        st = Settings(db_path=tmp_path / "wb.db", telegram_api_id=0, telegram_api_hash="")
        llm = LLMClient(st)
        bot = SlavikUserbot(st, db, llm)

        async def _no_alert(_msg: str) -> None:
            pass

        bot._send_owner_alert = _no_alert  # type: ignore[method-assign]
        await bot._handle_chat_access_error(cid, "База Бубра", ChatWriteForbiddenError(request=None))
        assert bot._is_write_blocked(cid)
        stored = await db.get_setting(f"write_blocked_until:{cid}", "")
        assert float(stored) > time.time()

        # Simulate fresh process boot hydrating persisted mute backoff
        bot2 = SlavikUserbot(st, db, llm)
        await bot2.start()
        assert bot2._is_write_blocked(cid)
        await llm.close()
    finally:
        await db.close()
