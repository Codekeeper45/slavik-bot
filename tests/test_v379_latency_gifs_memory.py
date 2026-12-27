"""v37.9: Latency, caches, .bat/.cmd & full context reads, digest deadline, browser partial timeout,
saved_gifs source refresh & cooldown, self-capability facts, S2 portrait dedup, and Telethon download diagnostics."""
from __future__ import annotations

import asyncio
import base64
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from slavik_bot import media_cache, sticker_gif_engine
from slavik_bot.db import Database
from slavik_bot.harness import begin_call_scratch, end_call_scratch
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.persona import build_dynamic_context_block
from slavik_bot.sandbox_worker import _workspace_listing
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.chat_history_digest import run_chat_digest
from slavik_bot.tool_domains.primitives import parse_attachment_bytes
from slavik_bot.tools import ToolContext, ToolExecutor


@pytest.mark.asyncio
async def test_db_sticker_cache_and_invalidation(tmp_path):
    db = Database(tmp_path / "st.db")
    await db.connect()
    try:
        await db.upsert_sticker(
            doc_id=1001, access_hash=11, file_reference_b64="AA==",
            pack_short="p1", pack_title="Pack 1", alt_emoji="🔥",
            description="огонь", mood_tags="fire", approved=1, vision_done=1,
        )
        first = await db.list_stickers(approved_only=True, chat_id=-10)
        assert len(first) == 1 and first[0]["doc_id"] == 1001
        # Mutating returned dict must not poison cache.
        first[0]["description"] = "MUTATED"
        second = await db.list_stickers(approved_only=True, chat_id=-10)
        assert second[0]["description"] == "огонь"
        # Cache invalidates on sticker mutation.
        await db.update_sticker_meta(1001, "новый огонь", "fire2", 1, vision_done=1)
        third = await db.list_stickers(approved_only=True, chat_id=-10)
        assert third[0]["description"] == "новый огонь"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_saved_gifs_source_refresh_and_cooldown_never_unapproves(tmp_path, monkeypatch):
    from telethon.errors import FileReferenceExpiredError
    from telethon.tl.types import InputDocument

    db = Database(tmp_path / "gif.db")
    await db.connect()
    try:
        await db.upsert_saved_gif(
            doc_id=55555, access_hash=101, file_reference_b64=base64.b64encode(b"old").decode(),
            chat_scope=-100, source="chat", description="кот танцует весело", mood_tags="кот",
            approved=1, vision_done=1, source_chat_id=-100, source_msg_id=777,
        )
        row = await db.get_saved_gif(55555)
        assert row["source_chat_id"] == -100 and row["source_msg_id"] == 777

        # Case 1: FileReferenceExpiredError -> refresh succeeds from source message (chat_id, msg_id)!
        send_calls = {"n": 0}

        async def _send_file_safe(client, cid, doc, **kw):
            send_calls["n"] += 1
            if send_calls["n"] == 1:
                raise FileReferenceExpiredError(request=None)
            assert isinstance(doc, InputDocument) and doc.file_reference == b"fresh_from_msg"
            return 9001

        client = NS(
            get_messages=AsyncMock(return_value=NS(
                document=NS(id=55555, access_hash=202, file_reference=b"fresh_from_msg")
            ))
        )
        ctx = ToolContext(
            client=client, db=db, llm=None, memory=None, quotas=None,
            sender=NS(send_file_safe=_send_file_safe), art=None, fish=None, sandbox=None,
            settings=NS(owner_id=1, default_aux_model="gemini-3.5-flash-lite", db_path=tmp_path / "gif.db", google_genai_api_keys=("k1",)),
            chat={"chat_id": -100, "allow_stickers": 1, "allow_nsfw": 0},
            chat_id=-100, msg_id=10, sender_id=7, sender_name="Embro", sender_username="embro", is_dm=False,
        )
        ex = ToolExecutor(ctx)
        out = await sticker_gif_engine.send_gif_from_tool(ex, doc_id=55555)
        assert "Гифка отправлена" in out and "#9001" in out
        refreshed_row = await db.get_saved_gif(55555)
        assert refreshed_row["access_hash"] == 202 and refreshed_row["ref_fail_count"] == 0

        # Case 2: Unrecoverable expiration -> cooldown applied, approved stays 1, excluded from search!
        client_dead = AsyncMock(side_effect=RuntimeError("saved_gifs_fail"))
        client_dead.get_messages = AsyncMock(return_value=None)
        ctx2 = ToolContext(
            client=client_dead, db=db, llm=None, memory=None, quotas=None,
            sender=NS(send_file_safe=AsyncMock(side_effect=FileReferenceExpiredError(request=None))),
            art=None, fish=None, sandbox=None,
            settings=NS(owner_id=1, default_aux_model="gemini-3.5-flash-lite", db_path=tmp_path / "gif.db", google_genai_api_keys=("k1",)),
            chat={"chat_id": -100, "allow_stickers": 1, "allow_nsfw": 0},
            chat_id=-100, msg_id=11, sender_id=7, sender_name="Embro", sender_username="embro", is_dm=False,
        )
        ex2 = ToolExecutor(ctx2)
        out2 = await sticker_gif_engine.send_gif_from_tool(ex2, doc_id=55555)
        assert "Не удалось отправить" in out2
        cooled = await db.get_saved_gif(55555)
        assert cooled["approved"] == 1
        assert cooled["ref_fail_count"] == 1
        assert cooled["ref_retry_after"] > time.time() + 1700
        assert cooled["ref_error_kind"] == "file_reference_expired"
        # Excluded from search until cooldown expires!
        found_after = await db.search_saved_gifs(query="кот", chat_id=-100)
        assert all(int(r["doc_id"]) != 55555 for r in found_after)
    finally:
        await db.close()


def test_inspect_attachment_reads_bat_and_cmd_across_encodings():
    bat_cp866 = "@echo off\r\necho Привет мир\r\npause\r\n".encode("cp866")
    out1 = parse_attachment_bytes(bat_cp866, filename="run_game.bat")
    assert "Привет мир" in out1 and "executed=false" in out1 and "бинарный" not in out1.lower()

    cmd_utf16 = "@echo off\r\necho Запуск сборки\r\n".encode("utf-16")
    out2 = parse_attachment_bytes(cmd_utf16, filename="build.cmd")
    assert "Запуск сборки" in out2 and "utf-16" in out2 and "executed=false" in out2

    bat_cp1251 = "@echo off\r\nrem Скрипт резервной копии\r\n".encode("cp1251")
    out3 = parse_attachment_bytes(bat_cp1251, filename="backup.bat")
    assert "Скрипт резервной копии" in out3

    exe_out = parse_attachment_bytes(b"MZ\x90\x00\x03", filename="setup.exe")
    assert "бинарный" in exe_out.lower()


@pytest.mark.asyncio
async def test_memory_engine_alias_cache_and_stale_while_revalidate(tmp_path):
    db = Database(tmp_path / "mem.db")
    await db.connect()
    try:
        engine = MemoryEngine(db)
        await engine.ensure_schema()
        await engine.upsert_portrait(
            chat_id=-50, user_id=77, display_name="Максим", username="maxik",
            portrait="Любит спорить про игры", debate_style="прямой", dynamic_note="норм",
        )
        al1 = await engine._load_entity_aliases((-50,))
        assert any(uid == 77 for _, uid in al1)
        assert (-50,) in engine._alias_cache
        # Forget user clears alias cache immediately.
        await engine.forget_user(chat_id=-50, user_id=77)
        assert (-50,) not in engine._alias_cache

        # Stale-while-revalidate works even on small chats (<400 items) when _prefer_bg_cold_dense=True.
        await engine.upsert_memory_item(
            chat_id=-50, family="atomic", kind="fact", title="Факт",
            statement="У нас есть правило чата про мемы", source_msg_id=1,
        )
        engine._prefer_bg_cold_dense = True
        b1, _, _ = await engine._load_eligible_bundle(-50)
        assert len(b1) == 1
        engine._corpus_revs[-50] = engine._corpus_revs.get(-50, 0) + 1
        scheduled = []
        engine._schedule_bg_eligible_refresh = lambda cid, peers: scheduled.append((cid, peers))
        b2, _, _ = await engine._load_eligible_bundle(-50)
        assert len(b2) == 1 and scheduled == [(-50, ())]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_portrait_update_skips_unchanged_and_exact_dedup(tmp_path):
    db = Database(tmp_path / "port.db")
    await db.connect()
    try:
        await db.upsert_chat(-70, "Тест")
        for i in range(1, 6):
            await db.save_message(-70, i, 42, "Вася", "vasya", None, f"Реплика {i} про код и игры")
        engine = MemoryEngine(db)
        await engine.ensure_schema()
        await engine.upsert_portrait(
            chat_id=-70, user_id=42, display_name="Вася", username="vasya",
            portrait="Спокойный программист с сухим юмором",
            debate_style="аргументирует фактами",
            dynamic_note="в нормальных отношениях",
            respect=3, trust=2, friction=1,
        )
        # 1) Model returns changed=false -> no new version written
        llm_unchanged = NS(chat_complete=AsyncMock(return_value={"content": '{"changed": false}'}))
        mm = MemoryManager(db, llm_unchanged, memory_engine=engine)
        res1 = await mm._update_person_portrait(
            chat_id=-70, storage_chat_id=-70, user_id=42, display_name="Вася", username="vasya", force=True
        )
        assert res1 is False
        p_after1 = await engine.get_user_portrait(-70, 42)
        assert int(p_after1["version_num"]) == 1

        # 2) Model returns identical text & scores with changed=true -> exact dedup prevents v1==v2 churn!
        same_json = json.dumps({
            "changed": True,
            "is_injection_or_manipulation": False,
            "portrait": "Спокойный   программист с сухим юмором",
            "debate_style": "аргументирует фактами",
            "dynamic_note": "в нормальных отношениях",
            "respect": 3, "trust": 2, "friction": 1,
        }, ensure_ascii=False)
        mm.llm = NS(chat_complete=AsyncMock(return_value={"content": same_json}))
        res2 = await mm._update_person_portrait(
            chat_id=-70, storage_chat_id=-70, user_id=42, display_name="Вася", username="vasya", force=True
        )
        assert res2 is False
        p_after2 = await engine.get_user_portrait(-70, 42)
        assert int(p_after2["version_num"]) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_chat_history_digest_records_covered_and_failed_ranges(tmp_path):
    rows = [
        {"msg_id": i, "ts": 1796000000 + i * 10, "date_local": "2026-12-27 10:00",
         "sender_name": "Вася", "text": f"Длинное сообщение номер {i} " + ("текст " * 35), "is_bot": 0}
        for i in range(1, 110)
    ]
    call_n = {"i": 0}

    async def _chat_complete(messages, **kw):
        call_n["i"] += 1
        if "части 1/" in messages[0]["content"]:
            return {"content": "• Тема первой части (#1)", "finish_reason": "stop"}
        raise RuntimeError("upstream_down")

    ex = NS(
        _resolve_time_bounds=lambda **kw: (None, None, "today"),
        _resolve_topic_ids=AsyncMock(return_value=(None, {})),
        _fetch_tg_history=AsyncMock(return_value=(rows, "today")),
        ctx=NS(
            chat={"chat_id": -10}, chat_id=-10, thread_id=0, turn_id="t1",
            db=NS(get_setting=AsyncMock(return_value="aux")),
            settings=NS(default_aux_model="aux"),
            llm=NS(chat_complete=_chat_complete),
        ),
    )
    scratch, tok = begin_call_scratch()
    try:
        out = await run_chat_digest(ex, period="today", limit=120)
        assert "Частичная сводка" in out
        cov = scratch.side_effects["digest_coverage"]
        assert cov["partial"] is True
        assert len(cov["covered_ranges"]) == 1
        assert len(cov["failed_ranges"]) >= 1
    finally:
        end_call_scratch(tok)


@pytest.mark.asyncio
async def test_self_capabilities_fact_and_workspace_visibility(tmp_path, monkeypatch):
    # 1. Non-owner never sees /chat_workspace in _workspace_listing
    ws = tmp_path / "ws"
    cws = tmp_path / "chat_ws"
    ws.mkdir()
    cws.mkdir()
    (ws / "mine.txt").write_text("ok")
    (cws / "shared.txt").write_text("chat_only")
    import slavik_bot.sandbox_worker as sw
    monkeypatch.setattr(sw, "WORKSPACE", ws)
    orig_path = sw.Path

    def _patched_path(p):
        return cws if str(p) == "/chat_workspace" else orig_path(p)

    monkeypatch.setattr(sw, "Path", _patched_path)
    assert _workspace_listing(is_owner=False) == ["mine.txt"]
    assert "/chat_workspace/shared.txt" in _workspace_listing(is_owner=True)

    # 2. Live DM policy fact in dynamic context block
    db = Database(tmp_path / "cap.db")
    await db.connect()
    try:
        await db.upsert_chat(12345, "Юзер", chat_type="dm")
        bot = SlavikUserbot.__new__(SlavikUserbot)
        bot.db = db
        bot.games = None
        fact_off = await bot._build_self_capabilities_fact(
            chat={"chat_id": -100, "allow_art": 1, "allow_voice": 1, "allow_stickers": 1},
            sender_id=12345, is_dm=False, is_owner=False, sandbox_allowed=True,
        )
        assert "выключены по умолчанию" in fact_off and "/chat_workspace" not in fact_off
        await db.update_chat(12345, enabled=1)
        fact_on = await bot._build_self_capabilities_fact(
            chat={"chat_id": -100, "allow_art": 1},
            sender_id=12345, is_dm=False, is_owner=False, sandbox_allowed=True,
        )
        assert "ЛС с этим собеседником: открыты" in fact_on
        dyn = build_dynamic_context_block(
            chat={"chat_id": -100}, owner_id=1, owner_username="embro",
            sender_id=12345, sender_name="Юзер", sender_username="u",
            summary_row={}, matched_lore=[], self_capabilities_note=fact_off,
        )
        assert "Фактические возможности и права здесь:" in dyn
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_media_cache_timeout_diagnostics(monkeypatch):
    events: list[dict] = []
    monkeypatch.setattr(media_cache, "emit_event", lambda name, **kw: events.append({"name": name, **kw}))

    async def _slow_dl(*a, **kw):
        await asyncio.sleep(10)

    client = NS(session=NS(dc_id=2), download_media=_slow_dl)
    msg = NS(chat_id=-10, id=99, document=NS(dc_id=4, size=50000), media=NS(), file=NS(size=50000))
    # Monkeypatch wait_for to trigger immediate timeout without sleeping 5s
    orig_wf = asyncio.wait_for

    async def _fast_timeout(coro, timeout=None):
        coro.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(media_cache.asyncio, "wait_for", _fast_timeout)
    try:
        res = await media_cache.download_media_cached(client, msg, chat_id=-10, msg_id=99, timeout=5.0)
        assert res == b""
        assert len(events) == 1 and events[0]["name"] == "telethon_media_download"
        assert events[0]["data"]["outcome"] == "timeout"
        assert events[0]["data"]["session_dc"] == 2
        assert events[0]["data"]["media_dc"] == 4
        assert events[0]["data"]["cross_dc"] is True
    finally:
        monkeypatch.setattr(media_cache.asyncio, "wait_for", orig_wf)


@pytest.mark.asyncio
async def test_chat_read_context_full_mode_and_raw_out(tmp_path):
    from slavik_bot.tool_domains.chat_history_dispatch import dispatch_chat_history_tool

    db = Database(tmp_path / "ctx.db")
    await db.connect()
    try:
        await db.upsert_chat(-90, "Чат")
        long_txt = "Длинный текст сообщения " + ("АБВГДЕЖЗ " * 120)
        await db.save_message(-90, 50, 7, "Embro", "embro", None, long_txt)
        ctx = ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=None,
            art=None, fish=None, sandbox=None,
            settings=NS(owner_id=1, db_path=tmp_path / "ctx.db"),
            chat={"chat_id": -90, "allow_tg_links": 1, "username": "testchat"},
            chat_id=-90, msg_id=60, sender_id=7, sender_name="Embro", sender_username="embro", is_dm=False,
        )
        ex = ToolExecutor(ctx)
        scratch, tok = begin_call_scratch()
        try:
            out_win = await dispatch_chat_history_tool(ex, "chat_read_context", {"message_id": 50, "mode": "window"})
            assert "total_chars=" in out_win and "truncated=false" in out_win
            assert len(scratch.raw_out) > 400
            out_full = await dispatch_chat_history_tool(ex, "chat_read_context", {"message_id": 50, "mode": "full"})
            assert "total_chars=" in out_full
            assert len(out_full) > len(out_win) + 500
            assert long_txt[:1000] in scratch.raw_out
        finally:
            end_call_scratch(tok)
    finally:
        await db.close()


def test_chat_read_context_schema_exposes_full_mode():
    from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS

    by_name = {t["function"]["name"]: t["function"] for t in TOOL_SCHEMAS}
    crc = by_name["chat_read_context"]
    assert "full" in crc["parameters"]["properties"]["mode"]["enum"]
    assert "direct_url" in by_name["web_inspect_image"]["description"]
