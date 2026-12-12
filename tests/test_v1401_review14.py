"""v14.0.1: technical slips found in review #14 (turns 4121–4362, 11–12 December), on a real Database.

Each test names the turn it comes from. The code only hands Slavik facts and keeps the books straight;
what to do with them stays his decision.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from slavik_bot.art_pipeline import ArtJob, _refund_job_quota
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.quotas import QuotaManager, today_str
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor

OWNER = 1529155574
CHAT = -1002882360485
USER = 6000567477


async def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "r14.db")
    await db.connect()
    await db.upsert_chat(CHAT, title="Sharys", chat_type="supergroup")
    await db.update_chat(CHAT, enabled=1, daily_art_limit=2, user_daily_art_limit=3)
    return db


# ---------------------------------------------------------------- T4153/T4154: a failed picture ate the chat's day
@pytest.mark.asyncio
async def test_a_picture_that_never_came_gives_the_limit_back(tmp_path):
    db = await _db(tmp_path)
    try:
        qm = QuotaManager(db, owner_id=OWNER)
        q = await qm.check_and_consume(CHAT, USER, kind="art")
        assert q.allowed and q.charged == "user" and q.charged_day == today_str()
        day = today_str()
        assert (await db.get_user_daily_usage(day, CHAT, USER))["art_used"] == 1
        assert (await db.get_chat_budget_daily(day, CHAT))["art_used"] == 1

        job = ArtJob(job_id="0527e367", chat_id=CHAT, user_id=USER, user_name="MrUwU", raw_request="милота")
        job.quota_refund = lambda: qm.refund_art(CHAT, USER, q)
        await _refund_job_quota(job)
        await _refund_job_quota(job)  # a second failure path must not give back twice
        assert job.refunded
        assert (await db.get_user_daily_usage(day, CHAT, USER))["art_used"] == 0
        assert (await db.get_chat_budget_daily(day, CHAT))["art_used"] == 0

        # a delivered picture keeps its charge
        q2 = await qm.check_and_consume(CHAT, USER, kind="art", skip_cooldown=True)
        done = ArtJob(job_id="a7aca546", chat_id=CHAT, user_id=USER, user_name="Avele", raw_request="карта", delivered=True)
        done.quota_refund = lambda: qm.refund_art(CHAT, USER, q2)
        await _refund_job_quota(done)
        assert not done.refunded and (await db.get_chat_budget_daily(day, CHAT))["art_used"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_owner_in_a_strict_chat_gets_the_chat_charge_back(tmp_path):
    db = await _db(tmp_path)
    try:
        await db.update_chat(CHAT, strict_hard_limits=1)
        qm = QuotaManager(db, owner_id=OWNER)
        q = await qm.check_and_consume(CHAT, OWNER, kind="art")
        assert q.allowed and q.charged == "chat"
        assert await qm.refund_art(CHAT, OWNER, q)
        assert (await db.get_chat_budget_daily(today_str(), CHAT))["art_used"] == 0
        free = await qm.check_and_consume(CHAT, OWNER, kind="art", is_dm=True)
        assert free.charged == "" and not await qm.refund_art(CHAT, OWNER, free), "nothing charged, nothing to give back"
    finally:
        await db.close()


# ---------------------------------------------------------------- T4150: «Готово», but the picture stayed in the sandbox
def _ctx(tmp_path: Path, execute) -> ToolContext:
    return ToolContext(
        client=SimpleNamespace(), db=SimpleNamespace(log_audit=AsyncMock()), llm=SimpleNamespace(), memory=SimpleNamespace(),
        quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
        sandbox=SimpleNamespace(execute=execute), settings=Settings(db_path=tmp_path / "s.db", owner_id=OWNER),
        chat={"chat_id": CHAT, "enabled": 1, "allow_sandbox": 1, "sandbox_owner_only": 0},
        chat_id=CHAT, msg_id=216925, sender_id=USER, sender_name="- -", is_owner_verified=False,
    )


@pytest.mark.asyncio
async def test_the_sandbox_says_plainly_that_nothing_reached_the_chat(tmp_path):
    async def _execute(chat_id, code, **kw):
        return {"ok": True, "stdout": "31990", "stderr": "", "files": ["ai_meme.png"]}

    ex = ToolExecutor(_ctx(tmp_path, _execute))
    out = await ex.execute("python_repl", {"code": "print(1)"})
    assert "ai_meme.png" in out and "В ЧАТ В ЭТОМ ХОДЕ НИЧЕГО НЕ ОТПРАВЛЕНО" in out

    async def _no_files(chat_id, code, **kw):
        return {"ok": True, "stdout": "2", "stderr": "", "files": []}

    assert "НИЧЕГО НЕ ОТПРАВЛЕНО" not in await ToolExecutor(_ctx(tmp_path, _no_files)).execute("python_repl", {"code": "print(2)"})


# ---------------------------------------------------------------- T4321: the mashup waited 25 s per clip on a hung model
@pytest.mark.asyncio
async def test_a_speech_model_that_timed_out_sits_out_the_next_clips():
    from slavik_bot.llm import LLMClient

    posts: list[str] = []

    class _Http:
        async def post(self, url, **kw):
            posts.append(url.split("/models/")[1].split(":")[0])
            if "gemini-3-flash-preview" in url:
                return SimpleNamespace(status_code=200, text="", json=lambda: {
                    "candidates": [{"content": {"parts": [{"text": "мяу мяу"}]}}], "usageMetadata": {}})
            raise httpx.ReadTimeout("hung")

    llm = LLMClient.__new__(LLMClient)
    llm.settings = SimpleNamespace(google_genai_api_keys=("k1",))
    llm._http = _Http()
    llm._stt_key_idx = 0
    llm._dispatch_usage = lambda **kw: None
    assert await llm._transcribe_gemini_direct(b"clip-1", "audio/wav") == "мяу мяу"
    assert posts == ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-3-flash-preview"]
    posts.clear()
    assert await llm._transcribe_gemini_direct(b"clip-2", "audio/wav") == "мяу мяу"
    assert posts == ["gemini-3-flash-preview"], "the hung models wait, the next clip goes straight to the one that answers"


# ---------------------------------------------------------------- T4278: «my avatar» was the asker's
def test_the_art_tool_says_whose_avatar_is_whose():
    art = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "generate_art")["function"]["parameters"]["properties"]
    assert "не твой" in art["include_sender_avatar"]["description"]
    assert "«Славик»" in art["participant_names"]["description"]
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31_100


# ---------------------------------------------------------------- T4161–T4184: the Kind Mita voice sat 770 turns back
@pytest.mark.asyncio
async def test_old_turns_are_found_by_message_id_and_by_word(tmp_path):
    db = await _db(tmp_path)
    try:
        async def _trace(trigger_msg_id: int, sent: list[int], final: str, steps: list | None = None) -> None:
            await db.save_turn_trace(
                chat_id=CHAT, user_id=USER, trigger_msg_id=trigger_msg_id, model="gpt-6.1-terra", steps=steps or [],
                prompt_tokens=0, cached_tokens=0, completion_tokens=0, total_ms=1, final_text=final,
                trigger_text="озвучь", sent_msg_ids=sent,
            )

        await _trace(27270, [27276], "", [{"tool": "send_voice", "args": {"voice_id": "303b89e345f04bf4b3755e0ddf1b41c4"},
                                           "out": "Голосовое отправлено: Добрая Мита"}])
        for i in range(5):
            await _trace(30000 + i, [30100 + i], f"болтовня {i}")
        newest = await db.list_turn_traces(limit=3, chat_id=CHAT)
        oldest_seen = min(t["id"] for t in newest)
        by_id = await db.search_turn_traces(CHAT, before_id=oldest_seen, msg_id=27276)
        assert [t["trigger_msg_id"] for t in by_id] == [27270]
        by_word = await db.search_turn_traces(CHAT, before_id=oldest_seen, words=["добрая"])
        assert by_word and "303b89e345f04bf4b3755e0ddf1b41c4" in json.dumps(by_word[0]["steps"], ensure_ascii=False)
        assert await db.search_turn_traces(CHAT, before_id=oldest_seen) == []
    finally:
        await db.close()


# ---------------------------------------------------------------- T4170: remember gave id 12434, «E-12434» was not found
@pytest.mark.asyncio
async def test_remember_hands_back_the_ref_memory_open_takes(tmp_path):
    from slavik_bot.memory_engine import MemoryEngine
    from slavik_bot.tool_domains.memory_agency import handle_memory_tool
    from tests.test_v1230_search2_notebook_evolution import _make_ctx

    db = await _db(tmp_path)
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        ex = ToolExecutor(_make_ctx(db, eng, CHAT, msg_id=32300, client=None))
        rem = json.loads(await handle_memory_tool(
            ex, "remember",
            {"statement": "Голосовое #27276 сделано голосом Доброй Миты", "family": "atomic", "kind": "fact", "scope": "chat"},
            wrap_untrusted=lambda label, body: body,
        ))
        assert rem["ok"] and rem["ref"] == f"#{rem['id']}"
        opened = json.loads(await handle_memory_tool(ex, "memory_open", {"ref": rem["ref"]}, wrap_untrusted=lambda label, body: body))
        assert opened["ok"]
        wrong = json.loads(await handle_memory_tool(ex, "memory_open", {"ref": f"E-{rem['id']}"}, wrap_untrusted=lambda label, body: body))
        assert wrong["ok"] and f"#{rem['id']}" in wrong["note"], "the wrong prefix still opens the record and says which it is"
    finally:
        await db.close()
