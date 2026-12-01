"""v5.1 Verification Suite: Clean Harness, Zero Hidden Auto-Sends, Cache-Preserving Assembler,
Pair Privacy Epochs, Honest Cache Telemetry & Recall Workbench v1.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.harness import (
    ToolOutcome,
    TurnLedger,
    begin_call_scratch,
    default_before_tool_registry,
    end_call_scratch,
    set_call_ok,
    set_call_raw_out,
)
from slavik_bot.llm import LLMClient, extract_cached_tokens, extract_cached_tokens_opt
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from slavik_bot.web_panel import create_app


async def test_1_parallel_tool_outcome_no_race():
    """Concurrent execute_outcome() calls MUST NOT clobber each other's raw_out or ok flags."""
    with tempfile.TemporaryDirectory() as td:
        s = Settings(db_path=Path(td) / "t.db", owner_id=1, owner_username="Embir1")
        db = Database(s.db_path)
        await db.connect()
        try:
            ctx = ToolContext(
                settings=s,
                db=db,
                llm=SimpleNamespace(),
                client=SimpleNamespace(),
                sender=SimpleNamespace(),
                memory=SimpleNamespace(),
                quotas=SimpleNamespace(),
                art=SimpleNamespace(),
                fish=SimpleNamespace(),
                sandbox=SimpleNamespace(),
                chat={"chat_id": -1001, "title": "T"},
                chat_id=-1001,
                msg_id=10,
                sender_id=1,
                sender_name="Embro",
            )
            exe = ToolExecutor(ctx)

            async def _fake_inner(name: str, args: dict):
                tag = args["tag"]
                set_call_raw_out(f"RAW_{tag}_" + ("x" * 100))
                set_call_ok(tag != "FAIL")
                await asyncio.sleep(0.03 if tag == "SLOW" else 0.005)
                return f"OUT_{tag}" if tag != "FAIL" else "Ошибка: boom"

            exe._execute_inner = _fake_inner  # type: ignore[method-assign]
            o1, o2, o3 = await asyncio.gather(
                exe.execute_outcome("chat_search", {"tag": "SLOW"}, call_id="c1"),
                exe.execute_outcome("chat_search", {"tag": "FAST"}, call_id="c2"),
                exe.execute_outcome("chat_search", {"tag": "FAIL"}, call_id="c3"),
            )
            assert o1.ok is True and o1.raw_out.startswith("RAW_SLOW_") and o1.display_out == "OUT_SLOW"
            assert o2.ok is True and o2.raw_out.startswith("RAW_FAST_") and o2.display_out == "OUT_FAST"
            assert o3.ok is False and o3.raw_out.startswith("RAW_FAIL_")
            assert len(ctx.ledger.outcomes) == 3
        finally:
            await db.close()


def test_2_turn_ledger_react_and_read_before_write_hook():
    """react_to_message authorizes empty final answer; Read-Before-Write blocks blind supersede."""
    ledger = TurnLedger(turn_id="t1")
    assert ledger.has_user_facing_action() is False
    ledger.record_outcome(
        ToolOutcome(
            tool="react_to_message",
            call_id="r1",
            ok=True,
            display_out="ok",
            raw_out="ok",
            side_effects={"reactions": [(123, "🔥")]},
        )
    )
    assert ledger.has_reaction() is True
    assert ledger.has_user_facing_action() is True

    hooks = default_before_tool_registry()
    # Blind supersede without reading or expected_version -> refused!
    ref = hooks.check("memory_change", {"ref": "mem_42", "op": "supersede", "statement": "new"}, ledger)
    assert ref and "Read-Before-Write" in ref
    # With expected_version -> allowed!
    assert hooks.check("memory_change", {"ref": "mem_42", "op": "supersede", "expected_version": 3}, ledger) is None
    # After reading ref -> allowed!
    ledger.read_refs.add("mem_42")
    assert hooks.check("memory_change", {"ref": "mem_42", "op": "supersede"}, ledger) is None


def test_3_cache_preserving_prompt_layout():
    """Changing volatile dyn_ctx MUST NOT change prefix_hash or any prior history message bytes."""
    recent = [
        {"msg_id": 100, "ts": 1700000000, "sender_id": 2, "sender_name": "Маша", "is_bot": 0, "text": "Привет"},
        {"msg_id": 101, "ts": 1700000010, "sender_id": 999, "sender_name": "Славик", "is_bot": 1, "text": "Здарова"},
        {"msg_id": 102, "ts": 1700000020, "sender_id": 1, "sender_name": "Embro", "is_bot": 0, "text": "Что с турниром?"},
    ]
    a1 = assemble_chat_messages(
        static_sys="STATIC_SYS",
        dyn_ctx="Сейчас: 10:01\nRecall A",
        recent_msgs=recent,
        sender_name="Embro",
        msg_id=102,
        trigger_text="Что с турниром?",
        owner_id=1,
        stable_world_block="L3 Culture: дружелюбный тех-чат\nS-1 · Турнир · перенос",
    )
    a2 = assemble_chat_messages(
        static_sys="STATIC_SYS",
        dyn_ctx="Сейчас: 10:09\nRecall B completely different",
        recent_msgs=recent,
        sender_name="Embro",
        msg_id=102,
        trigger_text="Что с турниром?",
        owner_id=1,
        stable_world_block="L3 Culture: дружелюбный тех-чат\nS-1 · Турнир · перенос",
    )
    assert a1.prefix_hash == a2.prefix_hash
    assert a1.dynamic_hash != a2.dynamic_hash
    # All messages prior to the final volatile user tail are byte-identical!
    assert a1.messages[:-1] == a2.messages[:-1]
    assert "Сейчас: 10:01" not in a1.messages[1]["content"]
    assert "Сейчас: 10:01" in a1.messages[-1]["content"]


def test_4_polish_voice_protects_quotes_and_honest_cache_telemetry():
    """_polish_slavik_voice must never alter quoted strings; extract_cached_tokens_opt distinguishes None vs 0."""
    q = 'Он написал «Привет — это — цитата)))» и ушёл'
    res = SlavikUserbot._polish_slavik_voice(q)
    assert "«Привет — это — цитата)))»" in res

    assert extract_cached_tokens_opt({}) is None
    assert extract_cached_tokens_opt({"prompt_tokens_details": {"cached_tokens": 0}}) == 0
    assert extract_cached_tokens_opt({"prompt_cache_hit_tokens": 4096}) == 4096
    assert extract_cached_tokens({}) == 0
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31500


async def test_5_pair_memory_epochs_never_masked():
    """Local forget_me MUST change epoch pair even when global_epoch > chat_epoch."""
    from slavik_bot.memory_engine import MemoryEngine

    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "ep.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            # Bump global epoch twice -> (2, 0)
            await eng.forget_user(chat_id=-1001, user_id=42, all_chats=True)
            await eng.forget_user(chat_id=-1001, user_id=42, all_chats=True)
            ep_before = await eng.get_memory_epoch(-1001, 42)
            assert ep_before == (2, 0)
            # Local forget_me -> chat_epoch becomes 1 -> (2, 1) != (2, 0)! (Old MAX() stayed 2!)
            await eng.forget_user(chat_id=-1001, user_id=42, all_chats=False)
            ep_after = await eng.get_memory_epoch(-1001, 42)
            assert ep_after == (2, 1)
            assert ep_after != ep_before
        finally:
            await db.close()


def test_6_sandbox_show_is_strictly_local_no_autosend():
    """Verify sandbox_worker.show() does NOT invoke send_photo RPC (Zero Hidden Auto-Send)."""
    src = Path("slavik_bot/sandbox_worker.py").read_text(encoding="utf-8")
    i_show = src.find("def show(")
    i_next = src.find("def ocr_boxes(", i_show)
    body = src[i_show:i_next]
    assert "self.send_photo" not in body
    assert "self.save_image" in body
    assert "def help_api(self, topic: str = \"\")" in src
    assert "def env_info(self)" in src
    assert "def ocr_boxes(" in src
    assert "def inpaint_region(" in src
    assert "def find_fonts(" in src
    assert "def make_contact_sheet(" in src


async def test_7_workbench_v1_preview_zero_side_effects():
    """POST /api/v2/recall/preview must return prompt stats & rendered blocks with 0 DB mutations."""
    from slavik_bot.memory_engine import AuthorityTier, MemoryEngine

    with tempfile.TemporaryDirectory() as td:
        s = Settings(db_path=Path(td) / "wb.db", web_panel_token="secret123", owner_id=1, owner_username="Embir1")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-10077, "Test Chat", "group", "")
            eng = MemoryEngine(db)
            up = await eng.upsert_memory_item(
                chat_id=-10077, family="experience", kind="lesson",
                statement="Урок теста: проверять факты", authority_tier=int(AuthorityTier.ADMIN_POLICY),
            )
            iid = int(up["id"])
            llm = LLMClient(s)
            bot = SimpleNamespace(sandbox=SimpleNamespace(list_sessions=lambda: []), memory_engine=eng)
            app = create_app(s, db, llm, bot)
            client = TestClient(app)
            hdr = {"Authorization": "Bearer secret123"}
            r = client.post("/api/v2/recall/preview", json={"chat_id": -10077, "query": "тест факты"}, headers=hdr)
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["ok"] is True
            assert data["side_effects"] == 0
            assert data["prompt_stats"]["prefix_hash"]
            # Verified-use counter MUST remain 0 after preview!
            cur = await db.conn.execute("SELECT verified_use_count FROM memory_items WHERE id = ?", (iid,))
            row = await cur.fetchone()
            assert int(row["verified_use_count"] or 0) == 0
            await llm.close()
        finally:
            await db.close()
