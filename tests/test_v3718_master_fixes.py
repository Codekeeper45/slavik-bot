"""v37.18 master plan regression & contract tests (Blocks A, B, C, D)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from slavik_bot import analysis_jobs as jobs
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.dm_bridge import ensure_dm_chat_provisioned, execute_shared_group_messages
from slavik_bot.llm import LLMClient, is_usable_vision_desc
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.sticker_gif_engine import pick_expressive_reaction_pool
from slavik_bot.style_coach import CHAT_RHYTHM, CONSULT_ONLY_VOICE_ANCHOR
from slavik_bot.telemetry_analytics import compute_benchmark_payload
from slavik_bot.tool_domains.primitives import parse_attachment_bytes

pytestmark = pytest.mark.asyncio


async def test_block_a_ram_caches_and_bg_ro_pool(tmp_path):
    db = Database(tmp_path / "v3718.db")
    await db.connect()
    try:
        assert len(db._bg_ro_pool) == Database.BG_RO_POOL_SIZE
        assert db.bg_ro_conn is not None

        await db.upsert_sticker(
            doc_id=1101, access_hash=1, file_reference_b64="AA==",
            pack_short="catpack", pack_title="Cats", alt_emoji="😸",
            description="кот смеётся и машет лапой", mood_tags="смех кот радость",
            approved=1, vision_done=1,
        )
        await db.upsert_saved_gif(
            doc_id=2201, access_hash=2, file_reference_b64="BB==",
            chat_scope=0, source="account", description="кот кивает одобрительно",
            mood_tags="ок одобрение кот", approved=1, vision_done=1,
        )

        # Warm caches
        st1 = await db.search_stickers(query="кот", chat_id=-10)
        gf1 = await db.search_saved_gifs(query="кот", chat_id=-10)
        assert [s["doc_id"] for s in st1] == [1101]
        assert [g["doc_id"] for g in gf1] == [2201]

        # Second calls must hit RAM cache with 0 SQLite queries on ro_conn!
        orig_ro = db._ro_pool
        db._ro_pool = []
        db._ro_conn = None
        orig_conn = db.conn
        db.conn = None
        try:
            st2 = await db.search_stickers(query="кот", chat_id=-10)
            gf2 = await db.search_saved_gifs(query="кот", chat_id=-10)
            assert [s["doc_id"] for s in st2] == [1101]
            assert [g["doc_id"] for g in gf2] == [2201]
        finally:
            db._ro_pool = orig_ro
            db._ro_conn = orig_ro[0] if orig_ro else None
            db.conn = orig_conn

        # Cooldown mutation invalidates saved_gifs cache immediately
        await db.mark_saved_gif_ref_failure(2201, "expired")
        gf3 = await db.search_saved_gifs(query="кот", chat_id=-10)
        assert gf3 == []
    finally:
        await db.close()


async def test_block_a_analysis_jobs_o1_counters_limit_and_purge(tmp_path):
    db = Database(tmp_path / "aj.db")
    await db.connect()
    try:
        await db.upsert_chat(-100, "Test")
        await jobs.write(db, "UPDATE chats SET enabled=1")
        ctx = NS(
            db=db, llm=None, chat_id=-100, sender_id=42, msg_id=100,
            trigger_text="Разбери всё", delivery_topic=0, delivery_reply=100,
            is_dm=False, is_owner=False, sender_username="u", jobs_enabled=True, trigger_kind="direct",
        )
        # Public limit cap (> 30_000) returns factual JSON without creating job
        over = json.loads(await jobs.command(ctx, {"action": "start", "limit": 500_000}))
        assert over["ok"] is False and over["max_limit"] == jobs.MAX_PUBLIC_ANALYSIS_LIMIT
        assert over["requested_limit"] == 500_000
        assert await jobs.rows(db, "SELECT id FROM analysis_jobs") == []

        # Owner has no ceiling
        ctx.is_owner = True
        ok_owner = json.loads(await jobs.command(ctx, {"action": "start", "limit": 50_000}))
        jid = ok_owner["id"]
        assert jid > 0

        # Checkpoint updates collected_count & processed_count O(1) for pending_brief
        job_row = (await jobs.rows(db, "SELECT * FROM analysis_jobs WHERE id=?", jid))[0]
        await jobs.checkpoint(
            db, job_row, "map",
            inserts=[("INSERT INTO analysis_rows VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)", [(jid, 1, 1.0, 42, "u", "u", None, "hi", "", "", 0, 0)])],
            collected_delta=1,
        )
        brief = await jobs.pending_brief(db, -100, 42)
        assert f"#{jid}" in brief and "собрано 1, обработано 0" in brief

        # Cancel immediately purges analysis_rows and analysis_notes
        await jobs.command(ctx, {"action": "cancel", "job_id": jid})
        assert await jobs.rows(db, "SELECT * FROM analysis_rows WHERE job_id=?", jid) == []

        # purge_stale_completed_rows cleans old done jobs
        await jobs.write(
            db,
            """INSERT INTO analysis_jobs(id,fingerprint,chat_id,actor,trigger,spec,cursor,stage,updated)
            VALUES(99,'fp99',-100,42,101,'{}',1,'done',?)""",
            time.time() - 90000.0,
        )
        await jobs.write(
            db,
            "INSERT INTO analysis_rows(job_id,msg_id,ts,sender_id) VALUES(99,5,1.0,42)",
        )
        purged = await jobs.purge_stale_completed_rows(db, max_age_sec=86400.0)
        assert purged == 1
        assert await jobs.rows(db, "SELECT * FROM analysis_rows WHERE job_id=99") == []
    finally:
        await db.close()


async def test_block_a_vision_markdown_stub_and_google_429_403():
    # #8433 markdown stub must be rejected!
    assert is_usable_vision_desc("- **Видео:** не прикреплено (приложена только звуковая дорожка).") is False
    assert is_usable_vision_desc("**Видео:** отсутствует или не загружено в запрос.") is False
    # Real visual descriptions stay accepted!
    assert is_usable_vision_desc("На видео парень бежит по улице под дождём, на фоне жёлтый автобус.") is True

    client = LLMClient(Settings(
        google_genai_api_keys=("k0", "k1"),
        custom_llm_base_url="https://custom.test/v1",
        custom_llm_api_key="ck",
    ))
    try:
        # Transient QPS 429 cools key for ~8s, not 90s
        client._cool_google_key(0, "gemini-decision-2", 429, body_text='{"error":{"status":"RESOURCE_EXHAUSTED","message":"Rate limit per minute"}}')
        rem0 = client.health.google_keys[(0, "gemini-decision-2")] - time.monotonic()
        assert 4.0 < rem0 <= 9.0

        # Daily quota 429 keeps 90s cooldown
        client._cool_google_key(1, "gemini-decision-2", 429, body_text="PerDay quota exceeded")
        rem1 = client.health.google_keys[(1, "gemini-decision-2")] - time.monotonic()
        assert 85.0 < rem1 <= 91.0

        # HTTP 403 generic gets 1h cooldown, frozen/denied gets 6h; muse/* 503 gets 30m
        client._mark_model_cooldown("custom/gemini-4-helium", 403, "permission_denied")
        assert client._cooldown_remaining("custom/gemini-4-helium") > 21500
        client._mark_model_cooldown("custom/some-model", 403, "forbidden")
        assert 3500 < client._cooldown_remaining("custom/some-model") <= 3605
        client._mark_model_cooldown("muse/image", 503, "no usable account in pool")
        assert 1750 < client._cooldown_remaining("muse/image") <= 1805
    finally:
        await client.close()


async def test_block_a_recall_s1_local_only_no_network_wait(tmp_path):
    db = Database(tmp_path / "s1.db")
    await db.connect()
    try:
        await db.upsert_chat(-10, "Chat")
        engine = MemoryEngine(db)
        await engine.ensure_schema()
        called_remote = False

        async def _slow_embed(_q):
            nonlocal called_remote
            called_remote = True
            await asyncio.sleep(0.5)
            return None

        engine.vec_mem = NS(_get_query_vector=_slow_embed, _query_embed_cache={}, llm=None)
        res = await engine.recall_system1(chat_id=-10, query="новая тема без кэша", sender_id=1, dry_run=True)
        assert not called_remote
        assert res.elapsed_ms < 200.0
        assert res.trace["vec_sem_stats"].get("skipped_reason") == "deferred_async"
    finally:
        await db.close()


async def test_block_b_expressive_media_pool_and_voice_anchor():
    assert "«" not in CHAT_RHYTHM and "»" not in CHAT_RHYTHM
    assert "шарящим" in CONSULT_ONLY_VOICE_ANCHOR and "[sticker: id]" in CONSULT_ONLY_VOICE_ANCHOR

    all_st = [
        {"doc_id": i, "pack_short": f"p{i}", "approved": 1, "vision_done": 1,
         "description": f"выразительный кот реакция номер {i}", "mood_tags": "реакция",
         "alt_emoji": "😼", "likes_count": i % 3, "use_count": 0, "chat_scope": 0}
        for i in range(1, 10)
    ]
    all_gf = [
        {"doc_id": 900 + i, "approved": 1, "vision_done": 1,
         "description": f"крутая живая гифка реакция номер {i}", "mood_tags": "смех",
         "likes_count": i, "use_count": 0, "chat_scope": 0}
        for i in range(1, 5)
    ]
    st_out, gf_out = pick_expressive_reaction_pool(
        all_st, all_gf, existing_stickers=[], existing_gifs=[],
        exclude_doc_ids={1, 901}, allow_nsfw=False, target_stickers=4, target_gifs=2, seed_key="Красава",
    )
    assert len(st_out) == 4 and all(s["doc_id"] != 1 for s in st_out)
    assert len({s["pack_short"] for s in st_out}) == 4
    assert len(gf_out) == 2 and all(g["doc_id"] != 901 for g in gf_out)


async def test_block_c_art_repair_model_filter_refs_and_soft_archive(tmp_path):
    db = Database(tmp_path / "art.db")
    await db.connect()
    try:
        settings = Settings(db_path=tmp_path / "art.db", cache_dir=tmp_path / "cache", muse_image_api_key="muse-key")
        pipe = ArtPipeline(db=db, llm=None, sender=None, settings=settings)
        pipe.vault_dir = tmp_path / "vault"

        # Default surgical in_place skips muse/image and uses fallback_model (gpt-image-2.6)
        chosen = await pipe._repair_model_for(use_in_place=True, as_sticker=False, fallback_model="gpt-image-2.6")
        assert chosen == "gpt-image-2.6"

        # Unused/ignored ref slot excluded from public caption (#26)
        refs = [
            {"kind": "avatar", "name": "Slavik", "username": "slavik", "slot": 1},
            {"kind": "avatar", "name": "RandomSender", "username": "rnd", "slot": 2},
        ]
        filtered = pipe._filter_used_ref_entries(
            refs,
            scene_prompt="References & Roles:\nImage 1: TAKE: face and outfit of Slavik\nImage 2: IGNORE completely, unused avatar",
        )
        assert [r["name"] for r in filtered] == ["Slavik"]

        # purge_art_originals soft-archives to art_originals_deleted instead of losing forensic evidence
        odir = pipe._art_orig_cache_dir()
        odir.mkdir(parents=True, exist_ok=True)
        src = odir / "-10_777.png"
        src.write_bytes(b"\x89PNG\r\n\x1a\nfakebytes")
        removed = pipe.purge_art_originals(-10, [777])
        assert removed == 1
        assert not src.exists()
        archived = list(pipe._art_deleted_archive_dir().glob("*-10_777.png"))
        assert len(archived) == 1
    finally:
        await db.close()


async def test_block_d_dm_upgrade_batch_search_attachment_slicing_and_telemetry(tmp_path):
    db = Database(tmp_path / "d.db")
    await db.connect()
    try:
        # 1. Stale enabled DM stuck on 8/2/1 upgrades cleanly to DM base (24/12/1 or current base)
        await db.upsert_chat(777, "StayWex", "staywex", chat_type="dm")
        await db.update_chat(777, enabled=1, user_daily_msg_limit=8, user_daily_art_limit=2, user_daily_music_limit=1)
        upgraded = await ensure_dm_chat_provisioned(db, 777)
        assert int(upgraded["user_daily_msg_limit"]) >= 24
        assert int(upgraded["user_daily_art_limit"]) >= 6

        # 2. Batched shared_group_messages across 2 groups + multi-query + unauthorized denial
        await db.upsert_chat(-201, "Alpha")
        await db.upsert_chat(-202, "Beta")
        await db.save_message(-201, 10, 777, "StayWex", "staywex", None, "купил новые наушники Ardor")
        await db.save_message(-202, 20, 777, "StayWex", "staywex", None, "вышел патч STALKER 2")
        c = NS(
            is_dm=True, is_owner=False, db=db, client=None, sender_id=777, chat_id=777, chat=upgraded,
            shared_groups=[{"chat_id": -201, "title": "Alpha"}, {"chat_id": -202, "title": "Beta"}],
        )
        out_batch = await execute_shared_group_messages(
            c, {"chat_ids": [-201, -202, -999], "action": "search", "queries": ["Ardor", "STALKER"]}
        )
        assert "Alpha" in out_batch and "Ardor" in out_batch
        assert "Beta" in out_batch and "STALKER" in out_batch
        assert "-999" in out_batch and "Отказано" in out_batch

        # 3. inspect_attachment tail_lines / offset_line / grep slicing
        log_lines = [f"2026-12-28 INFO line {i}" for i in range(1, 201)]
        log_lines[149] = "2026-12-28 ERROR Incompatible mod version sodium"
        log_lines[198] = "2026-12-28 FATAL SIGSEGV crash at exit"
        raw_log = ("\n".join(log_lines)).encode("utf-8")

        out_tail = parse_attachment_bytes(raw_log, "latest.log", "text/plain", tail_lines=5)
        assert "L199: 2026-12-28 FATAL SIGSEGV" in out_tail and "L200:" in out_tail and "L1:" not in out_tail

        out_grep = parse_attachment_bytes(raw_log, "latest.log", "text/plain", grep="SIGSEGV|Incompatible")
        assert "L150:" in out_grep and "L199:" in out_grep and "matched_lines=2" in out_grep

        out_off = parse_attachment_bytes(raw_log, "latest.log", "text/plain", offset_line=150, max_chars=250)
        assert "L150:" in out_off and "L149:" not in out_off

        # 4. Telemetry excludes synthetic art_* traces from interactive p50/p95
        await db.save_turn_trace(
            chat_id=-201, user_id=777, trigger_msg_id=1, model="gpt-6.1-terra",
            steps=[], prompt_tokens=1000, cached_tokens=500, completion_tokens=50,
            total_ms=3000, turn_id="t-real", trigger_kind="direct",
        )
        await db.save_turn_trace(
            chat_id=-201, user_id=777, trigger_msg_id=2, model="art_bg_delivery",
            steps=[], prompt_tokens=0, cached_tokens=0, completion_tokens=0,
            total_ms=95000, turn_id="art-deadbeef", trigger_kind="direct",
        )
        bench = await compute_benchmark_payload(db, hours=24)
        core = next(c["metrics"] for c in bench["subsystems"] if c["key"] == "core_llm")
        assert core["turns"] == 1 and core["p95_ms"] == 3000.0

        # 5. refund_silent_turn_message refunds even when strict_hard_limits=1
        await db.update_chat(-201, enabled=1, strict_hard_limits=1, user_daily_msg_limit=5)
        day = "2026-12-28"
        await db.conn.execute(
            "INSERT INTO usage_daily(day, chat_id, user_id, msg_used) VALUES(?, ?, ?, 1)", (day, -201, 777)
        )
        await db.conn.execute(
            "INSERT INTO chat_budget_daily(day, chat_id, msg_used) VALUES(?, ?, 1)", (day, -201)
        )
        cur = await db.conn.execute(
            "INSERT INTO usage_window(chat_id, user_id, kind, ts) VALUES(?, ?, 'msg', ?)", (-201, 777, time.time())
        )
        wid = cur.lastrowid
        await db.conn.commit()
        ok_ref = await db.refund_silent_turn_message(day, -201, 777, wid)
        assert ok_ref is True
        cur2 = await db.ro_conn.execute(
            "SELECT msg_used FROM usage_daily WHERE day=? AND chat_id=? AND user_id=?", (day, -201, 777)
        )
        assert int((await cur2.fetchone())[0]) == 0
    finally:
        await db.close()
