"""Tests for v34.4 improvements: 402 cooldown, resilient archive title fallback, Dream storylines + zero-use hygiene, golden15 preset, voice rhythm."""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.memory_engine.dream import verify_dream_output, run_chat_dream
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.tool_domains.toster_archive import TosterArchive
from slavik_bot.tool_domains.archive_find import find as archive_find
from slavik_bot import style_coach as sc
from scripts import run_ablation_exam


def test_openrouter_402_triggers_long_cooldown():
    llm = LLMClient(Settings())
    try:
        assert llm._cooldown_remaining("openrouter/meta/muse-ember-1.1") == 0.0
        llm._mark_model_cooldown("openrouter/meta/muse-ember-1.1", 402, '{"error":{"message":"Insufficient credits"}}')
        rem = llm._cooldown_remaining("openrouter/meta/muse-ember-1.1")
        assert rem >= 3500.0
    finally:
        pass


def test_archive_find_cross_video_fallback_on_wrong_title(tmp_path):
    dbp = tmp_path / "toster.db"
    with sqlite3.connect(dbp) as conn:
        conn.executescript("""
            CREATE TABLE videos (video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT, fmt TEXT, roster_json TEXT, n_utterances INTEGER);
            CREATE TABLE utterances (id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT, source TEXT, confidence REAL, text TEXT);
            CREATE VIRTUAL TABLE utterances_fts USING fts5(text, utt_id UNINDEXED);
            CREATE TABLE words (video_id TEXT, idx INTEGER, start REAL, end REAL, text TEXT);
        """)
        conn.execute("INSERT INTO videos VALUES ('v1', 'Ситком Семейка', '20261201', 1800, 'done', 'sitcom', '[\"Зая\"]', 1)")
        conn.execute("INSERT INTO utterances VALUES (1, 'v1', 100.0, 105.0, 'Зая', 'asr', 0.9, 'У меня всё под контролем, мужчины')")
        conn.execute("INSERT INTO utterances_fts VALUES ('У меня всё под контролем, мужчины', 1)")
        conn.commit()
    arch = TosterArchive(str(dbp))
    res = archive_find(arch, "мужчина", speaker="Зая", video="Усатый шпион")
    assert res["total_lines"] == 0
    assert "video_filter_note" in res
    fb = res["fallback_other_videos"]
    assert fb["total_lines"] == 1
    assert fb["rows"][0]["video"] == "Ситком Семейка"
    assert "мужчины" in fb["rows"][0]["text"]


def test_dream_storylines_verification_and_snapshot_hygiene():
    msgs = {
        10: {"msg_id": 10, "sender_id": 1, "is_bot": 0, "ts": 1000.0, "text": "Опять бан в Claude"},
        11: {"msg_id": 11, "sender_id": 1, "is_bot": 0, "ts": 1010.0, "text": "Четвертая подписка улетела"},
    }
    verified, stats = verify_dream_output(
        {
            "storylines": [
                {"topic": "Эпопея с банами Claude", "summary": "Участник потерял 4 подписки и ждёт возврата.", "state": "active", "src": [10, 11]},
                {"topic": "Фейковая арка", "summary": "Выдумано без опоры", "state": "active", "src": [99999]},
            ]
        },
        msg_rows_by_id=msgs,
        active_items_by_id={},
    )
    assert len(verified["storylines"]) == 1
    assert verified["storylines"][0]["topic"] == "Эпопея с банами Claude"
    assert stats["kept"] == 1 and stats["dropped"] == 1


@pytest.mark.asyncio
async def test_dream_applies_storylines_and_cools_stale_zero_use_items(tmp_path):
    db = Database(tmp_path / "dream_v344.db")
    await db.connect()
    try:
        await db.upsert_chat(-777, "StoryChat", "story")
        await db.conn.execute("UPDATE chats SET enabled=1, dream_enabled=1 WHERE chat_id=-777")
        now = time.time()
        await db.save_message(-777, 501, 42, "Макс", "", None, "Четвертая подписка Claude улетела в бан")
        await db.save_message(-777, 502, 42, "Макс", "", None, "Поддержка молчит уже неделю")
        engine = MemoryEngine(db)
        await engine.ensure_schema()

        # Insert 2 old (>25d) low-salience atomic items: one with 0 uses (should cool), one with 2 verified uses (protected!)
        old_ts = now - 25.0 * 86400.0
        r_stale = await engine.upsert_memory_item(
            chat_id=-777, statement="Кто-то когда-то упомянул бутерброд",
            family="atomic", kind="fact", salience=4, authority_tier=0, authored_at=old_ts,
        )
        r_used = await engine.upsert_memory_item(
            chat_id=-777, statement="Важный проверенный локальный факт",
            family="atomic", kind="fact", salience=4, authority_tier=0, authored_at=old_ts,
        )
        await db.conn.execute("UPDATE memory_items SET verified_use_count=2 WHERE id=?", (r_used["id"],))
        await db.conn.commit()

        class FakeDreamLLM:
            async def chat_complete(self, *a, **kw):
                return {
                    "model": "fake",
                    "content": '{"storylines": [{"topic": "Баны Claude", "summary": "Макс потерял 4 подписки Claude и ждёт ответа поддержки.", "state": "active", "src": [501, 502]}]}',
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10},
                }

        res = await run_chat_dream(db, engine, FakeDreamLLM(), -777, force=True)
        assert res["ok"]
        assert res["applied"]["storylines"] == 1
        # v34.4.1: zero-use auto-cooling is dry-run only until `used_in_reply` telemetry is verified live.
        assert res["applied"]["stale_zero_use_cooled"] == 0
        assert res["applied"]["stale_zero_use_candidates"] == 1

        st_stale = (await (await db.conn.execute("SELECT status FROM memory_items WHERE id=?", (r_stale["id"],))).fetchone())[0]
        st_used = (await (await db.conn.execute("SELECT status FROM memory_items WHERE id=?", (r_used["id"],))).fetchone())[0]
        assert st_stale == "active"
        assert st_used == "active"

        snap = await (await db.conn.execute("SELECT world_text FROM memory_snapshots WHERE chat_id=-777")).fetchone()
        assert snap and "Баны Claude" in snap[0]

        # Now resolve the storyline in Dream and verify publish_world_snapshot NEVER resurrects it!
        class FakeResolveLLM:
            async def chat_complete(self, *a, **kw):
                return {
                    "model": "fake",
                    "content": '{"storylines": [{"topic": "Баны Claude", "summary": "Поддержка разбанила аккаунт.", "state": "resolved", "src": [501, 502]}]}',
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10},
                }

        res2 = await run_chat_dream(db, engine, FakeResolveLLM(), -777, force=True)
        assert res2["ok"]
        assert res2["applied"]["storylines"] == 1
        await engine.publish_world_snapshot(-777, force=True)
        sit_row = await (await db.conn.execute(
            "SELECT m.status, s.stage, s.heat FROM memory_items m JOIN situation_details s ON s.item_version_id=m.id WHERE m.scope_chat_id=-777 AND m.family='situation'"
        )).fetchone()
        assert sit_row is not None and sit_row[0] == "archived" and sit_row[1] == "archived" and float(sit_row[2]) == 0.0
        snap2 = await (await db.conn.execute("SELECT world_text FROM memory_snapshots WHERE chat_id=-777")).fetchone()
        assert not snap2 or "Баны Claude" not in snap2[0]
    finally:
        await db.close()


def test_golden15_preset_and_voice_rhythm():
    assert len(run_ablation_exam.PRESETS["golden15"]) == 15
    assert len(set(run_ablation_exam.PRESETS["golden15"])) == 15
    assert "не приклеивай дежурный вопрос" in sc.CHAT_RHYTHM
    assert "можно сольно, без текста" in sc.CHAT_RHYTHM
    assert "«" not in sc.CHAT_RHYTHM and "»" not in sc.CHAT_RHYTHM
