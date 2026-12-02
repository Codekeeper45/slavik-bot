"""v8.7 Full-Stack Observability, Decision Log, Memory/Graph Telemetry & Behavioral Feedback Tests."""
from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.diagnostics import DiagnosticsMonitor
from slavik_bot.llm import LLMClient
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.telemetry import SlavikTelemetry, emit_event, get_telemetry, init_telemetry, telemetry_scope
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.vector_memory import HybridVectorMemory
from slavik_bot.web_panel import create_app


def _make_settings(tmp_path) -> Settings:
    return Settings(
        telegram_api_id=12345,
        telegram_api_hash="testhash",
        telegram_phone="",
        owner_id=1000000001,
        owner_username="owner",
        bot_name="Славик",
        cliproxy_base_url="http://127.0.0.1:9/v1",
        cliproxy_api_key="test-key",
        opencode_go_api_key="",
        db_path=tmp_path / "slavik_test.db",
        web_panel_token="secret_panel_password",
    )


async def test_telemetry_scope_propagation_gzip_rotation_and_query(tmp_path):
    tel = init_telemetry(tmp_path, max_bytes=900, backup_count=3)

    # Emit nested events inside telemetry_scope across asyncio.gather
    async def _child(label: str) -> None:
        await asyncio.sleep(0.01)
        emit_event(
            "memory_write",
            ok=True,
            echo_info=False,
            max_str=2200,
            data={
                "label": label,
                "secret": "Bearer sk-1234567890abcdefghijklmnop",
                "big_payload": "X" * 1600,
            },
        )

    with telemetry_scope(turn_id="turn_abc123", chat_id=-100999, user_id=42, msg_id=777):
        await asyncio.gather(_child("a"), _child("b"), _child("c"))

    # Verify turn_id/chat_id/user_id/msg_id auto-propagation, redaction & max_str > 800
    ev_list = tel.recent(limit=20, turn_id="turn_abc123")
    assert len(ev_list) == 3
    for rec in ev_list:
        assert rec["turn_id"] == "turn_abc123"
        assert rec["chat_id"] == -100999
        assert rec["user_id"] == 42
        assert rec["msg_id"] == 777
        assert "REDACTED" in rec["data"]["secret"]
        assert len(rec["data"]["big_payload"]) == 1600  # preserved thanks to max_str=2200!

    # Check gzip rotation happened (max_bytes=900, 3 records > 1600 bytes each)
    gz_files = list((tmp_path / "logs").glob("slavik_events.jsonl.*.gz"))
    assert len(gz_files) >= 1
    with gzip.open(gz_files[0], "rt", encoding="utf-8") as gf:
        first_line = gf.readline().strip()
        assert json.loads(first_line)["turn_id"] == "turn_abc123"

    # query_jsonl with include_rotated=True must recover ALL 3 events chronologically
    all_q = tel.query_jsonl(turn_id="turn_abc123", include_rotated=True, chronological=True)
    assert len(all_q) == 3
    assert {r["data"]["label"] for r in all_q} == {"a", "b", "c"}


async def test_db_telemetry_tables_migrations_summary_and_forget_erasure(tmp_path):
    db_path = tmp_path / "obs.db"
    db = Database(str(db_path))
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()

        dec_id = await db.log_decision(
            subsystem="context_ai",
            decision="reply",
            chat_id=-1001,
            thread_id=0,
            msg_id=501,
            user_id=777,
            score=0.81,
            threshold=0.68,
            model="gemini-decision-1",
            latency_ms=145,
            reason="score=0.810 >= threshold=0.68",
            input_state="[НОВОЕ СООБЩЕНИЕ] UserA: тест",
            meta={"recent_msg_ids": [499, 500]},
        )
        assert dec_id > 0
        await db.link_decision_turn(dec_id, "t_live_1")

        # Another user's decision in the same chat (must survive forget_user of 777!)
        await db.log_decision(
            subsystem="context_ai",
            decision="skip",
            chat_id=-1001,
            msg_id=502,
            user_id=888,
            score=0.22,
            threshold=0.68,
            model="gemini-decision-1",
            latency_ms=110,
            reason="score=0.220 < threshold=0.68",
            input_state="[НОВОЕ СООБЩЕНИЕ] UserB: ок",
        )

        diag = DiagnosticsMonitor(db, owner_id=1000000001)
        await diag.record_turn_trace(
            chat_id=-1001,
            user_id=777,
            trigger_msg_id=501,
            model="opencode-go/deepseek-v4.1-flash",
            steps=[{"step": 1, "tool": "final_answer", "ms": 400, "ok": True}],
            prompt_tokens=1000,
            cached_tokens=800,
            completion_tokens=60,
            total_ms=420,
            turn_id="t_live_1",
            trigger_kind="context_ai",
            trigger_text="тест",
            final_text="ответ славика",
            sent_msg_ids=[600, 601],
            recall_summary={"admitted_ids": [11, 12], "elapsed_ms": 8.4},
            decision_score=0.81,
            reasoning_preview="думаю ответить по делу",
        )

        found = await db.find_turn_by_sent_msg_id(-1001, 601)
        assert found is not None
        assert found["turn_id"] == "t_live_1"
        assert found["trigger_kind"] == "context_ai"
        assert found["sent_msg_ids"] == [600, 601]
        assert found["recall"]["admitted_ids"] == [11, 12]

        await db.log_chat_feedback(
            chat_id=-1001,
            turn_id="t_live_1",
            trigger_kind="context_ai",
            bot_msg_id=600,
            actor_user_id=777,
            actor_name="UserA",
            feedback_kind="reaction",
            emoji="🔥",
            sentiment="positive",
            delay_sec=12.5,
        )
        await db.log_chat_feedback(
            chat_id=-1001,
            turn_id="t_live_1",
            trigger_kind="context_ai",
            bot_msg_id=600,
            actor_user_id=888,
            actor_name="UserB",
            feedback_kind="reply_to_bot",
            sentiment="engaged",
            delay_sec=19.0,
            preview="красава",
        )

        summary = await db.get_behavior_summary(chat_id=-1001, hours=24.0)
        assert summary["total_turns"] == 1
        assert summary["by_trigger"]["context_ai"]["turns"] == 1
        assert summary["decisions"]["context_ai"]["reply"]["count"] == 1
        assert summary["decisions"]["context_ai"]["skip"]["count"] == 1
        assert summary["feedback_by_kind"]["reaction"] == 1
        assert summary["feedback_by_kind"]["reply_to_bot"] == 1
        assert summary["autonomous_engagement"]["autonomous_turns"] == 1
        assert summary["autonomous_engagement"]["engaged_turns"] == 1

        # GDPR forget_user must erase user 777's decision_log & chat_feedback while keeping user 888 intact!
        await eng.forget_user(chat_id=-1001, user_id=777, all_chats=False)
        decs_after = await db.list_decisions(chat_id=-1001, limit=50)
        assert all(d["user_id"] != 777 for d in decs_after)
        assert any(d["user_id"] == 888 for d in decs_after)
        fb_after = await db.list_chat_feedback(chat_id=-1001, limit=50)
        assert all(f["actor_user_id"] != 777 for f in fb_after)
        assert any(f["actor_user_id"] == 888 for f in fb_after)
    finally:
        await db.close()


async def test_memory_engine_and_vector_emit_structured_telemetry(tmp_path):
    tel = init_telemetry(tmp_path)
    db = Database(str(tmp_path / "mem.db"))
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(-10050, title="ObsChat", chat_type="group")

        with telemetry_scope(turn_id="t_mem_99", chat_id=-10050, user_id=101, msg_id=9):
            w1 = await eng.upsert_memory_item(
                chat_id=-10050,
                family="atomic",
                kind="fact",
                subject_user_id=101,
                speaker_user_id=101,
                statement="Аргон работает над компилятором Rust для микроконтроллеров",
                associative_cues=["аргон", "rust", "компилятор"],
                authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
                provenance="self_confirmed",
            )
            w2 = await eng.upsert_memory_item(
                chat_id=-10050,
                family="situation",
                kind="situation",
                statement="В чате обсуждают компилятор Rust и бенчмарки Аргона",
                associative_cues=["аргон", "rust", "компилятор"],
                title="Спор про Rust компилятор",
                authority_tier=int(AuthorityTier.PEER_ASSERTION),
                provenance="inferred",
            )
            await eng.upsert_portrait(
                chat_id=-10050,
                user_id=101,
                display_name="Аргон",
                portrait="Разработчик на Rust",
                respect=3,
                trust=2,
                friction=1,
            )
            await eng.nudge_portrait(
                chat_id=-10050,
                user_id=101,
                respect_delta=2,
                dynamic_note="Помог с бенчмарком",
            )
            cons = await eng.consolidate_chat_system2(-10050)
            assert cons["elaborates_added"] >= 1

            await eng.set_policy(-10050, mode="ultra")
            s1 = await eng.recall_system1(
                chat_id=-10050,
                query="Что там Аргон пилит на Rust компилятор?",
                sender_id=101,
            )
            assert len(s1.facts_situations) >= 1
            await eng.record_verified_use(turn_id="t_mem_99", item_version_id=int(w1["id"]), use_kind="cited_and_delivered")
            await eng.change_item(item_id=int(w1["id"]), op="pin", authority_tier=int(AuthorityTier.ADMIN_POLICY))

            # HybridVectorMemory search + index telemetry
            await db.save_message(
                chat_id=-10050,
                msg_id=55,
                sender_id=101,
                sender_name="Аргон",
                sender_username="argon",
                reply_to_msg_id=None,
                text="Компилятор Rust собрался без единого ворнинга",
            )
            llm_stub = LLMClient(_make_settings(tmp_path))
            vm = HybridVectorMemory(db, llm_stub)
            await vm.index_items([{
                "chat_id": -10050,
                "thread_id": 0,
                "kind": "msg",
                "ref_id": 55,
                "ts": time.time(),
                "author": "Аргон",
                "text": "Компилятор Rust собрался без единого ворнинга",
            }], compute_embeddings=False)
            vh = await vm.hybrid_search(-10050, "компилятор Rust", use_rerank=False)
            assert len(vh["hits"]) >= 1
            await llm_stub.close()

        evs = tel.recent(limit=100, turn_id="t_mem_99")
        ev_names = {e["event"] for e in evs}
        for required in (
            "memory_write",
            "portrait_write",
            "memory_system2_consolidate",
            "world_snapshot_publish",
            "memory_recall",
            "memory_verified_use",
            "memory_mutate",
            "vector_index",
            "vector_search",
        ):
            assert required in ev_names, f"Missing telemetry event: {required} (got {ev_names})"

        nudge_ev = next(e for e in evs if e["event"] == "portrait_write" and e["data"].get("action") == "nudge_in_place")
        assert nudge_ev["data"]["before_vec"]["r"] == 3
        assert nudge_ev["data"]["after_vec"]["r"] == 5

        recall_ev = next(e for e in evs if e["event"] == "memory_recall")
        assert len(recall_ev["data"]["admitted"]) >= 1
        assert recall_ev["data"]["mode"] == "ultra"
    finally:
        await db.close()


async def test_llm_reasoning_capture_and_fallback_event(tmp_path):
    tel = init_telemetry(tmp_path)
    settings = _make_settings(tmp_path)
    llm = LLMClient(settings)
    calls: list[str] = []

    async def _fake_post(url, headers=None, json=None, timeout=None):
        mdl = (json or {}).get("model")
        calls.append(str(mdl))
        req = httpx.Request("POST", url)
        if len(calls) == 1:
            return httpx.Response(503, text="upstream overloaded", request=req)
        return httpx.Response(
            200,
            json={
                "choices": [{
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "reasoning_content": "Сначала проверю факты, потом отвечу кратко.",
                        "content": "Всё чётко, проверил!",
                    },
                }],
                "usage": {"prompt_tokens": 120, "completion_tokens": 25},
            },
            request=req,
        )

    llm._http.post = _fake_post  # type: ignore[method-assign]
    try:
        with telemetry_scope(turn_id="t_llm_1", chat_id=-1007):
            res = await llm.chat_complete(
                [{"role": "user", "content": "привет"}],
                model="opencode-go/deepseek-v4.1-flash",
                allow_fallback=True,
            )
        assert res["content"] == "Всё чётко, проверил!"
        assert "Сначала проверю факты" in res["reasoning"]
        fb_evs = [e for e in tel.recent(limit=20, turn_id="t_llm_1") if e["event"] == "llm_fallback"]
        assert len(fb_evs) == 1
        assert fb_evs[0]["data"]["from_model"] == "opencode-go/deepseek-v4.1-flash"
        assert "503" in fb_evs[0]["data"]["reason"]
    finally:
        await llm.close()


async def test_decision_context_logging_and_behavioral_feedback_correlation(tmp_path):
    tel = init_telemetry(tmp_path)
    db = Database(str(tmp_path / "bot.db"))
    await db.connect()
    try:
        await db.upsert_chat(-10088, title="TestGroup", chat_type="group")
        await db.update_chat(-10088, enabled=1, allow_context_ai=1, context_reply_threshold=0.65, context_reply_cooldown_sec=20)
        await db.save_message(
            chat_id=-10088, msg_id=10, sender_id=501, sender_name="Вася",
            sender_username="vtaya", reply_to_msg_id=None,
            text="Ребята, а кто пробовал новый движок?",
        )

        bot = SlavikUserbot.__new__(SlavikUserbot)
        bot.settings = _make_settings(tmp_path)
        bot.db = db
        bot.living = LivingEngine(db, AsyncMock(), tmp_path, "opencode-go/deepseek-v4.1-flash")
        bot.me = SimpleNamespace(id=7000000001, username="slavik_userbot")
        bot.sender = SimpleNamespace(is_own_message=lambda cid, mid: (cid == -10088 and mid == 20))
        bot.llm = SimpleNamespace(
            decision_evaluate=AsyncMock(return_value={
                "model": "gemini-decision-1",
                "answers": {"should_reply": {"noul": 0.84}},
                "usage": {"input_tokens": 115},
            })
        )

        ev = SimpleNamespace(
            chat_id=-10088,
            id=11,
            sender_id=502,
            message=SimpleNamespace(media=None, reply_to=None),
            get_sender=AsyncMock(return_value=SimpleNamespace(id=502, bot=False, first_name="Петя", last_name="", username="petya")),
        )
        chat = await db.get_chat(-10088)
        ok = await bot._decide_context_reply(ev, "Мне кажется Rust тут вообще избыточен", chat)
        assert ok is True

        # Check decision_log persisted FULL input_state + score + meta
        decs = await db.list_decisions(chat_id=-10088, subsystem="context_ai", limit=10)
        assert len(decs) == 1
        assert decs[0]["decision"] == "reply"
        assert decs[0]["score"] == pytest.approx(0.84, abs=0.001)
        assert "[НОВОЕ СООБЩЕНИЕ] Петя: Мне кажется Rust тут вообще избыточен" in decs[0]["input_state"]
        assert "Вася: Ребята, а кто пробовал новый движок?" in decs[0]["input_state"]

        # Check JSONL also contains full input_state
        ctx_evs = [e for e in tel.recent(limit=20, chat_id=-10088) if e["event"] == "context_decision"]
        assert len(ctx_evs) == 1
        assert "Мне кажется Rust тут вообще избыточен" in ctx_evs[0]["data"]["input_state"]

        # Second immediate message hits cooldown and emits context_decision_skip!
        ev2 = SimpleNamespace(
            chat_id=-10088,
            id=12,
            sender_id=502,
            message=SimpleNamespace(media=None, reply_to=None),
            get_sender=AsyncMock(return_value=SimpleNamespace(id=502, bot=False, first_name="Петя", last_name="", username="petya")),
        )
        ok2 = await bot._decide_context_reply(ev2, "А ещё C++ круче", chat)
        assert ok2 is False
        skip_evs = [e for e in tel.recent(limit=20, chat_id=-10088) if e["event"] == "context_decision_skip"]
        assert any(e["data"].get("reason") == "cooldown" for e in skip_evs)

        # Register Slavik's autonomous bot reply (#20) and test reaction + direct reply + post-autonomous follow-up correlation
        bot._register_bot_turn(
            chat_id=-10088,
            bot_msg_ids=[20],
            turn_id="t_auto_20",
            trigger_kind="context_ai",
            trigger_msg_id=11,
            thread_id=0,
        )
        upd = SimpleNamespace(
            peer=SimpleNamespace(channel_id=10088),
            msg_id=20,
            reactions=SimpleNamespace(
                recent_reactions=[
                    SimpleNamespace(
                        peer_id=SimpleNamespace(user_id=501),
                        reaction=SimpleNamespace(emoticon="🔥"),
                    )
                ]
            ),
        )
        # Patch tl_utils.get_peer_id cleanly via channel_id=-10088? Instead pass PeerChannel(-10088) or monkeypatch
        from slavik_bot import tg_client as tg_mod
        orig_gpid = tg_mod.tl_utils.get_peer_id
        tg_mod.tl_utils.get_peer_id = lambda p: -10088
        try:
            await bot._handle_reaction_update(upd)
        finally:
            tg_mod.tl_utils.get_peer_id = orig_gpid

        await bot._correlate_incoming_followup(
            chat_id=-10088, thread_id=0, msg_id=21, reply_to_id=20,
            sender_id=502, sender_name="Петя", text="Согласен, дельный аргумент",
        )
        await bot._correlate_incoming_followup(
            chat_id=-10088, thread_id=0, msg_id=22, reply_to_id=None,
            sender_id=503, sender_name="Оля", text="Ого, интересный поворот",
        )

        fbs = await db.list_chat_feedback(turn_id="t_auto_20", limit=10)
        kinds = {f["feedback_kind"] for f in fbs}
        assert kinds == {"reaction", "reply_to_bot", "post_autonomous_followup"}
        react_row = next(f for f in fbs if f["feedback_kind"] == "reaction")
        assert react_row["emoji"] == "🔥"
        assert react_row["sentiment"] == "positive"
        assert react_row["trigger_kind"] == "context_ai"
    finally:
        await db.close()


async def test_panel_v2_telemetry_api_and_cli_report(tmp_path):
    tel = init_telemetry(tmp_path)
    log_file = tel.log_path
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.connect()
    try:
        await db.upsert_chat(-10077, title="PanelChat", chat_type="group")
        dec_id = await db.log_decision(
            subsystem="context_ai",
            decision="reply",
            chat_id=-10077,
            msg_id=300,
            user_id=900,
            turn_id="turn_panel_1",
            score=0.79,
            threshold=0.68,
            model="gemini-decision-1",
            latency_ms=120,
            reason="score=0.790 >= threshold=0.68",
            input_state="[НОВОЕ СООБЩЕНИЕ] Tester: обсудим граф",
        )
        assert dec_id > 0
        await db.save_turn_trace(
            chat_id=-10077,
            user_id=900,
            trigger_msg_id=300,
            model="opencode-go/deepseek-v4.1-flash",
            steps=[{"step": 1, "tool": "memory_open", "ok": True, "ms": 22}],
            prompt_tokens=900,
            cached_tokens=600,
            completion_tokens=45,
            total_ms=310,
            turn_id="turn_panel_1",
            trigger_kind="context_ai",
            trigger_text="обсудим граф",
            final_text="Граф живой и чистый",
            sent_msg_ids=[301],
            recall_summary={"admitted_ids": [5], "graph_pointer_ids": [9]},
            decision_score=0.79,
            reasoning_preview="Проверяю память по графу",
        )
        await db.log_chat_feedback(
            chat_id=-10077,
            turn_id="turn_panel_1",
            trigger_kind="context_ai",
            bot_msg_id=301,
            actor_user_id=900,
            actor_name="Tester",
            feedback_kind="reaction",
            emoji="👍",
            sentiment="positive",
            delay_sec=5.0,
        )
        with telemetry_scope(turn_id="turn_panel_1", chat_id=-10077, user_id=900, msg_id=300):
            emit_event("memory_recall", ok=True, echo_info=False, data={"admitted": [{"id": 5}], "rejected_sample": []})
            emit_event("tool_exec", ok=True, ms=22, echo_info=False, data={"tool": "memory_open", "args": {"ref": "M-5"}})

        fake_bot = SimpleNamespace(
            connected=True,
            authorized=True,
            me=SimpleNamespace(id=7000000001, username="slavik_userbot", first_name="Славик"),
            memory_engine=MemoryEngine(db),
            diag=DiagnosticsMonitor(db, owner_id=settings.owner_id),
            quotas=None,
            living=None,
            llm=None,
        )
        llm_stub = LLMClient(settings)
        app = create_app(settings, db, llm_stub, fake_bot)
        client = TestClient(app)

        # Unauthenticated must be rejected (401)
        r_unauth = client.get("/api/v2/telemetry/summary")
        assert r_unauth.status_code == 401

        auth_h = {"Authorization": f"Bearer {settings.web_panel_token}"}

        r_sum = client.get("/api/v2/telemetry/summary?chat_id=-10077&hours=24", headers=auth_h)
        assert r_sum.status_code == 200
        d_sum = r_sum.json()
        assert d_sum["total_turns"] == 1
        assert d_sum["storage"]["enabled"] is True

        r_turns = client.get("/api/v2/telemetry/turns?chat_id=-10077&trigger_kind=context_ai", headers=auth_h)
        assert r_turns.status_code == 200
        turns_data = r_turns.json()["turns"]
        assert len(turns_data) == 1
        assert turns_data[0]["turn_id"] == "turn_panel_1"
        assert len(turns_data[0]["feedback"]) == 1

        r_dos = client.get("/api/v2/telemetry/turn/turn_panel_1", headers=auth_h)
        assert r_dos.status_code == 200
        dos = r_dos.json()
        assert dos["trace"]["turn_id"] == "turn_panel_1"
        assert len(dos["decisions"]) == 1
        assert len(dos["feedback"]) == 1
        assert {e["event"] for e in dos["events"]} >= {"memory_recall", "tool_exec"}

        r_decs = client.get("/api/v2/telemetry/decisions?chat_id=-10077&decision=reply", headers=auth_h)
        assert r_decs.status_code == 200
        assert len(r_decs.json()["decisions"]) == 1

        r_fb = client.get("/api/v2/telemetry/feedback?turn_id=turn_panel_1", headers=auth_h)
        assert r_fb.status_code == 200
        assert len(r_fb.json()["feedback"]) == 1

        r_ev = client.get("/api/v2/telemetry/events?turn_id=turn_panel_1&source=jsonl", headers=auth_h)
        assert r_ev.status_code == 200
        assert r_ev.json()["count"] >= 2

        r_bench = client.get("/api/v2/telemetry/benchmark?chat_id=-10077&hours=24", headers=auth_h)
        assert r_bench.status_code == 200
        bench = r_bench.json()
        assert bench["overall_index"] is not None
        assert 0.0 <= bench["overall_index"] <= 100.0
        assert bench["grade"] in ("S", "A", "B", "C", "D")
        assert len(bench["subsystems"]) == 6
        assert len(bench["timeline"]) == 12
        assert any(t["tool"] == "memory_open" for t in bench["top_tools"])

        # Offline CLI report script check
        import importlib.util
        spec = importlib.util.spec_from_file_location("analyze_behavior", "scripts/analyze_behavior.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # type: ignore[union-attr]
        rep = mod.build_report(tmp_path / "slavik_test.db", log_file, chat_id=-10077, hours=24.0)
        assert rep["turns_total"] == 1
        assert "Decision-1" in rep["markdown"]
        dos_cli = mod.build_report(tmp_path / "slavik_test.db", log_file, turn_id="turn_panel_1")
        assert "turn_panel_1" in dos_cli["markdown"]
        assert "memory_recall" in dos_cli["markdown"]
        await llm_stub.close()
    finally:
        await db.close()


def test_art_reference_map_no_longer_self_triggers_nsfw_explicit_filter():
    from slavik_bot.llm import is_nsfw_prompt

    benign_with_ref_header = (
        "ATTACHED REFERENCE MAP (NEW SCENE — take ONLY character identity/design from refs "
        "unless EXPLICIT REFERENCE USAGE DIRECTIVES specify otherwise)\n"
        "DIRECT REFERENCE USAGE INSTRUCTIONS: С рефа #646 беру только композицию стола.\n"
        "Горизонтальная сцена 16:9, восемь колобков за круглым столом в ванной."
    )
    assert is_nsfw_prompt(benign_with_ref_header) is False
    # Genuine sexually explicit prompts MUST still be caught in SFW chats
    assert is_nsfw_prompt("draw sexually explicit scene") is True
    assert is_nsfw_prompt("нарисуй порно арт") is True

