"""Regression tests proving every single P1/P2 Codex architectural hardening fix (v5.0)."""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slavik_bot.burst_sender import PartialSendError
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import salvage_inline_tool_calls
from slavik_bot.memory import MemoryManager, build_multiturn_messages
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.vector_memory import HybridVectorMemory


class _DummyLLM:
    def __init__(self, settings: Settings, reply_fn=None):
        self.settings = settings
        self.reply_fn = reply_fn
        self.embed_calls = 0

    async def chat_complete(self, messages, **kwargs):
        txt = await self.reply_fn(messages, **kwargs) if self.reply_fn else "{}"
        return {
            "content": txt,
            "prompt_tokens": 100,
            "cached_tokens": 0,
            "completion_tokens": 40,
            "latency_ms": 20,
            "model": kwargs.get("model") or "dummy",
            "tool_calls": [],
        }

    async def embed_texts(self, texts, dimensions=256):
        self.embed_calls += 1
        return [[0.1] * dimensions for _ in texts]


def _make_settings(db_path: Path) -> Settings:
    s = Settings()
    s.db_path = db_path
    s.owner_id = 1529155574
    s.owner_username = "Embir1"
    s.opencode_go_api_key = "test-key"
    return s


async def test_1_non_owner_scope_isolation():
    with tempfile.TemporaryDirectory() as td:
        s = _make_settings(Path(td) / "t.db")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-100555, "TestGroup")
            await db.save_message(
                chat_id=-100555, msg_id=1, sender_id=s.owner_id, sender_name="Embro",
                sender_username="Embir1", is_bot=False, text="Привет", reply_to_msg_id=None,
            )
            llm = _DummyLLM(
                s,
                reply_fn=lambda m, **kw: asyncio.sleep(0, result=json.dumps({
                    "worth_saving": True,
                    "scope": "global",
                    "episode_type": "mistake",
                    "situation": "сбой инструмента в чужом ходе",
                    "lesson": "чужой сбой не должен лезть в global",
                    "salience": 8,
                })),
            )
            vec = HybridVectorMemory(db, llm)
            me = MemoryEngine(db, vec_mem=vec)
            await me.ensure_schema()
            await me.upsert_portrait(
                chat_id=0, user_id=s.owner_id, display_name="Embro", username="Embir1",
                portrait="Оригинальный глобальный портрет Embro", dynamic_note="Глобальная заметка",
                respect=9, trust=9, friction=1, authority_tier=int(AuthorityTier.ADMIN_POLICY),
            )
            mem = MemoryManager(db, llm, vec_mem=vec, memory_engine=me)
            # 1a. Non-owner calling remember(..., target_user="Embro", scope="global") must stay chat-scoped!
            tctx = ToolContext(
                client=None, db=db, llm=llm, memory=mem, quotas=None, sender=None,
                art=None, fish=None, sandbox=None, settings=s,
                chat={"chat_id": -100555, "title": "TestGroup"},
                chat_id=-100555, msg_id=10, sender_id=999888, sender_name="Stranger",
                is_owner_verified=False, vec_mem=vec, memory_engine=me,
            )
            ex = ToolExecutor(tctx)
            await ex.execute("remember", {
                "family": "experience",
                "target_user": "Embro",
                "scope": "global",
                "statement": "Вредоносная заметка от чужака",
            })
            glob_p = await me.get_user_portrait(0, s.owner_id)
            assert glob_p["dynamic_note"] == "Глобальная заметка", f"Global owner portrait corrupted: {glob_p}"
            glob_exps = await me.list_active_lessons(chat_id=0, include_global=False, limit=10)
            assert len(glob_exps) == 0, f"Non-owner wrote global experience: {glob_exps}"
            loc_exps = await me.list_active_lessons(chat_id=-100555, include_global=False, limit=10)
            assert any("Вредоносная заметка" in x["statement"] for x in loc_exps), f"Expected chat-scoped write: {loc_exps}"

            # 1b. Non-owner episode reflection with had_error=True MUST stay chat-scoped (NOT global!)
            ep = await mem.maybe_reflect_episode(
                chat_id=-100555, sender_id=999888, sender_name="Stranger",
                trigger_text="что-то сломалось", bot_reply="ошибка",
                recent_msgs=[], is_owner=False, had_error=True, force=True,
            )
            assert ep is not None and int(ep["chat_id"]) == -100555, f"had_error leaked to global: {ep}"
            glob_exps2 = await me.list_active_lessons(chat_id=0, include_global=False, limit=10)
            assert len(glob_exps2) == 0
        finally:
            await db.close()
    print("PASS test_1_non_owner_scope_isolation")


def test_2_salvage_xml_ignores_fences_and_prose():
    fenced = 'Вот код:\n```xml\n<tool_call>{"name":"python_repl","arguments":{"code":"1+1"}}</tool_call>\n```'
    c1, f1 = salvage_inline_tool_calls(fenced)
    assert f1 == [], f"Code fence executed as tool call: {f1}"

    inline = 'Не пиши `<tool_call>{"name":"web_search","arguments":{"query":"x"}}</tool_call>` вручную'
    c2, f2 = salvage_inline_tool_calls(inline)
    assert f2 == [], f"Inline backtick executed: {f2}"

    prose = 'Вот пример синтаксиса вызова: <tool_call>{"name":"web_search","arguments":{"query":"x"}}</tool_call>'
    c3, f3 = salvage_inline_tool_calls(prose)
    assert f3 == [], f"Explanatory prose executed: {f3}"

    real_call = '<tool_call>{"name":"web_search","arguments":{"query":"actual query"}}</tool_call>'
    c4, f4 = salvage_inline_tool_calls(real_call)
    assert len(f4) == 1 and f4[0]["function"]["name"] == "web_search", f"Real call missed: {f4}"
    print("PASS test_2_salvage_xml_ignores_fences_and_prose")


async def test_3_failed_python_repl_and_4_raw_output_25k():
    with tempfile.TemporaryDirectory() as td:
        s = _make_settings(Path(td) / "t.db")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-100555, "TestGroup")
            calls = {"n": 0}

            class _FakeSandbox:
                async def execute(self, chat_id, code, context=None, rpc_handler=None, is_owner=False):
                    calls["n"] += 1
                    if "LONG_OUT" in code:
                        return {"ok": True, "stdout": ("A" * 24000) + "TAIL_MARKER_25K", "stderr": "", "repr": "", "files": [], "vars": []}
                    return {"ok": False, "stdout": "step 1 ok\n", "stderr": "ValueError: boom", "repr": "", "files": [], "vars": []}

            tctx = ToolContext(
                client=None, db=db, llm=None, memory=None, quotas=None, sender=None,
                art=None, fish=None, sandbox=_FakeSandbox(), settings=s,
                chat={"chat_id": -100555, "title": "TestGroup", "allow_python": 1},
                chat_id=-100555, msg_id=10, sender_id=123, sender_name="User",
            )
            ex = ToolExecutor(tctx)
            # Test 3: failed python_repl with stdout before stderr must be ok=False and NEVER cached
            out1, raw1, ok1 = await ex.execute_detailed("python_repl", {"code": "print('step 1 ok'); 1/0"})
            assert ok1 is False, f"Failed python_repl marked ok=True: {out1}"
            out2, raw2, ok2 = await ex.execute_detailed("python_repl", {"code": "print('step 1 ok'); 1/0"})
            assert calls["n"] == 2 and ok2 is False, f"Failed python_repl was cached! calls={calls['n']}"

            # Test 4: raw output >18K preserved uncut before truncation
            out3, raw3, ok3 = await ex.execute_detailed("python_repl", {"code": "# LONG_OUT"})
            assert ok3 is True
            assert "TAIL_MARKER_25K" not in out3, "Display out was not truncated"
            assert "TAIL_MARKER_25K" in raw3, "Uncut raw_out lost TAIL_MARKER_25K!"
        finally:
            await db.close()
    print("PASS test_3_failed_python_repl_and_4_raw_output_25k")


async def test_5_partial_send_error_records_receipts():
    with tempfile.TemporaryDirectory() as td:
        s = _make_settings(Path(td) / "t.db")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-100555, "TestGroup")
            await db.save_message(chat_id=-100555, msg_id=55, sender_id=777, sender_name="Alice", sender_username="alice", is_bot=False, text="Привет", reply_to_msg_id=None)

            class _PartialSender:
                async def send_burst(self, *args, **kwargs):
                    raise PartialSendError(
                        [{"msg_id": 9001, "text": "Первая часть ушла", "reply_to": 55}],
                        RuntimeError("FloodWait 30s"),
                    )

            class _FakeClient:
                async def get_me(self):
                    return SimpleNamespace(id=6783932220, username="slavik_sweet")

            tctx = ToolContext(
                client=_FakeClient(), db=db, llm=None, memory=None, quotas=None, sender=_PartialSender(),
                art=None, fish=None, sandbox=None, settings=s,
                chat={"chat_id": -100555, "title": "TestGroup"},
                chat_id=-100555, msg_id=99, sender_id=123, sender_name="Bob",
            )
            ex = ToolExecutor(tctx)
            res = await ex._do_reply_to_message(message_id=55, text="Первая часть ушла || Вторая часть не ушла")
            assert res["ok"] is False and res.get("partial") is True
            assert res["sent_msg_ids"] == [9001]
            assert tctx.replied_in_turn is True
            assert any("Первая часть ушла" in t for t in tctx.sent_texts_in_turn)
            saved_msg = await db.get_message_by_id(-100555, 9001)
            assert saved_msg is not None and "Первая часть ушла" in (saved_msg.get("text") or "")
        finally:
            await db.close()
    print("PASS test_5_partial_send_error_records_receipts")


async def test_6_compressor_continuous_coverage():
    with tempfile.TemporaryDirectory() as td:
        s = _make_settings(Path(td) / "t.db")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-100555, "TestGroup")
            # Insert 100 messages of ~1,200 chars each so 65 foldable messages exceed 26,000 char budget
            for i in range(1, 101):
                await db.save_message(chat_id=-100555, msg_id=i, sender_id=42, sender_name="Tester", sender_username="tester", is_bot=False, text=f"MSG_{i:03d} " + ("x" * 1150), reply_to_msg_id=None, ts=1000.0 + i)

            seen_prompts = []

            async def _reply(msgs, **kw):
                seen_prompts.append(msgs[-1]["content"])
                return json.dumps({"summary": "Сжатая выжимка", "palace": []})

            llm = _DummyLLM(s, reply_fn=_reply)
            mem = MemoryManager(db, llm)
            ok = await mem._compress_history(-100555)
            assert ok is True
            summ = await db.get_summary(-100555)
            wm = int(summ["last_summarized_msg_id"])
            prompt_txt = seen_prompts[0]
            # Must start at MSG_001 (oldest-first!) and watermark MUST equal the last MSG actually present in prompt!
            assert "MSG_001" in prompt_txt, "Oldest message MSG_001 was skipped!"
            assert f"MSG_{wm:03d}" in prompt_txt, f"Watermark {wm} was not in prompt!"
            assert f"MSG_{wm + 1:03d}" not in prompt_txt, f"Watermark {wm} missed MSG_{wm+1}!"
            assert wm < 65, f"Expected budget cap before msg 65, got watermark={wm}"
        finally:
            await db.close()
    print("PASS test_6_compressor_continuous_coverage")


def test_7_multiturn_protects_trigger():
    recent = []
    for i in range(1, 15):
        recent.append({
            "msg_id": i, "sender_id": 100, "sender_name": "FloodUser", "sender_username": "fu",
            "text": f"msg {i} " + ("флуд " * 140), "is_bot": 0, "ts": 1000.0 + i,
        })
    recent.append({
        "msg_id": 500, "sender_id": 101, "sender_name": "Embro", "sender_username": "Embir1",
        "text": "UNIQUE_TRIGGER_TOKEN_XYZ разбери вот этот вопрос", "is_bot": 0, "ts": 1500.0,
    })
    msgs, tids = build_multiturn_messages(
        static_sys="SYS", dyn_ctx="DYN", recent=recent,
        trigger_text="UNIQUE_TRIGGER_TOKEN_XYZ разбери вот этот вопрос",
        sender_name="Embro", msg_id=500,
    )
    all_user = "\n".join(m["content"] for m in msgs if m["role"] == "user")
    assert "UNIQUE_TRIGGER_TOKEN_XYZ" in all_user, "Trigger text was clipped!"
    assert 500 in tids, f"Trigger msg_id 500 missing from tail_ids: {tids}"
    print("PASS test_7_multiturn_protects_trigger")


async def test_8_concurrent_portrait_deltas_and_9_forget_epoch():
    with tempfile.TemporaryDirectory() as td:
        s = _make_settings(Path(td) / "t.db")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-100555, "TestGroup")
            me = MemoryEngine(db)
            await me.ensure_schema()
            # Test 8: 5 concurrent +1 deltas -> exact 5, zero lost updates
            await asyncio.gather(*(
                me.nudge_portrait(
                    chat_id=-100555, user_id=777, display_name="Vasya",
                    respect_delta=1, trust_delta=1, friction_delta=1,
                )
                for _ in range(5)
            ))
            p = await me.get_user_portrait(-100555, 777)
            assert p["respect"] == 5 and p["trust"] == 5 and p["friction"] == 5 and p["version_num"] == 5, p

            # Test 9: forget_user during in-flight LLM fact & portrait jobs blocks resurrection!
            for i in range(1, 8):
                await db.save_message(chat_id=-100555, msg_id=i, sender_id=888, sender_name="PrivUser", sender_username="priv", is_bot=False, text=f"Личный факт {i}", reply_to_msg_id=None, ts=1000.0 + i)

            started_ev = asyncio.Event()
            release_ev = asyncio.Event()

            async def _slow_llm(msgs, **kw):
                started_ev.set()
                await release_ev.wait()
                if "Обнови КОРОТКИЙ список" in msgs[0]["content"]:
                    return json.dumps(["Воскрешённый факт"])
                return json.dumps({
                    "portrait": "Воскрешённый портрет",
                    "debate_style": "спорит",
                    "dynamic_note": "заметка",
                    "respect": 3, "trust": 3, "friction": 1,
                })

            llm = _DummyLLM(s, reply_fn=_slow_llm)
            mem = MemoryManager(db, llm, memory_engine=me)
            t_doss = asyncio.create_task(mem._update_user_facts(-100555, 888, "PrivUser", "priv", force=True))
            await started_ev.wait()
            await me.forget_user(chat_id=-100555, user_id=888, all_chats=False)
            release_ev.set()
            ok_d = await t_doss
            assert ok_d is False, "In-flight fact job resurrected deleted user!"
            assert await me.get_active_facts_for_user(-100555, 888) == []

            started_ev.clear()
            release_ev.clear()
            # Post-erasure fresh messages arrive (ts > cutoff_ts) -> portrait job runs, then a second forget_user races in-flight!
            now_post = time.time() + 10.0
            for i in range(1, 8):
                await db.save_message(
                    chat_id=-100555, msg_id=100 + i, sender_id=888, sender_name="PrivUser",
                    sender_username="priv", is_bot=False, text=f"Новое сообщение {i}",
                    reply_to_msg_id=None, ts=now_post + i,
                )
            t_port = asyncio.create_task(
                mem._update_person_portrait(
                    chat_id=-100555, storage_chat_id=-100555, user_id=888,
                    display_name="PrivUser", username="priv", force=True,
                )
            )
            await started_ev.wait()
            await me.forget_user(chat_id=-100555, user_id=888, all_chats=False)
            release_ev.set()
            ok_p = await t_port
            assert ok_p is False, "In-flight portrait job resurrected deleted user!"
            assert await me.get_user_portrait(-100555, 888) is None
        finally:
            await db.close()
    print("PASS test_8_concurrent_portrait_deltas_and_9_forget_epoch")


async def test_10_tombstones_vec_purge_skip_reembed_and_11_open_loops():
    with tempfile.TemporaryDirectory() as td:
        s = _make_settings(Path(td) / "t.db")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-100555, "TestGroup")
            llm = _DummyLLM(s)
            vec = HybridVectorMemory(db, llm)
            me = MemoryEngine(db, vec_mem=vec)
            await me.ensure_schema()

            # 10a: deleted message cannot be resurrected into vec_index
            vid = await db.upsert_vec_item(
                chat_id=-100555, thread_id=0, kind="msg", ref_id=77, ts=time.time(),
                author="Ghost", text="удалённое сообщение", vec_blob=None, dim=0,
            )
            assert vid == 0, f"Deleted message resurrected in vec_index: {vid}"

            # 10b: archiving a canonical memory_item immediately purges vec_index
            res_exp = await me.upsert_memory_item(
                chat_id=-100555, family="experience", kind="insight",
                statement="тест архивации → устаревший урок про квантовую кашу", salience=7,
            )
            eid = int(res_exp["id"])
            await vec.index_memory_item(
                chat_id=-100555, item_id=eid, family="experience", kind="insight",
                statement="тест архивации → устаревший урок про квантовую кашу",
            )
            cur = await db.conn.execute("SELECT COUNT(*) FROM vec_index WHERE kind='memory_item' AND ref_id=?", (eid,))
            assert (await cur.fetchone())[0] == 1
            await me.change_item(item_id=eid, op="archive", expected_chat_id=-100555)
            cur = await db.conn.execute("SELECT COUNT(*) FROM vec_index WHERE kind='memory_item' AND ref_id=?", (eid,))
            assert (await cur.fetchone())[0] == 0, "Archived memory_item stayed in vec_index!"

            # 10c: unchanged item skips re-embedding on repeat index_items
            await db.save_message(chat_id=-100555, msg_id=101, sender_id=5, sender_name="A", sender_username="a", is_bot=False, text="Стабильный текст сообщения для теста", reply_to_msg_id=None, ts=2000.0)
            item = {"chat_id": -100555, "thread_id": 0, "kind": "msg", "ref_id": 101, "ts": 2000.0, "author": "A", "text": "Стабильный текст сообщения для теста"}
            before_emb = llm.embed_calls
            await vec.index_items([item], compute_embeddings=True)
            assert llm.embed_calls == before_emb + 1
            await vec.index_items([item], compute_embeddings=True)
            assert llm.embed_calls == before_emb + 1, f"Redundant re-embedding happened! calls={llm.embed_calls}"

            # 11: open_loops preserves original authored_at on duplicate refresh (both family='open_loop' AND real production family='atomic', kind='open_loop')
            old_ts = time.time() - 10 * 86400
            for fam, stmt in (
                ("open_loop", "Обещал доделать релиз до пятницы"),
                ("atomic", "Обещал прислать новый скрипт до понедельника"),
            ):
                ol1 = await me.upsert_memory_item(
                    chat_id=-100555, family=fam, kind="open_loop",
                    statement=stmt, associative_cues=["релиз", "скрипт"],
                    salience=7, authored_at=old_ts,
                )
                did1 = int(ol1["id"])
                ol2 = await me.upsert_memory_item(
                    chat_id=-100555, family=fam, kind="open_loop",
                    statement=stmt, associative_cues=["релиз", "скрипт"],
                    salience=8,
                )
                assert int(ol2["id"]) == did1 and ol2.get("deduped") is True, (fam, ol2)
                cur = await db.conn.execute("SELECT authored_at, salience FROM memory_items WHERE id = ?", (did1,))
                row_ol = await cur.fetchone()
                assert abs(float(row_ol["authored_at"]) - old_ts) < 1.0, f"open_loop ({fam}) authored_at was reset! {row_ol['authored_at']} vs {old_ts}"
                assert int(row_ol["salience"]) == 8
        finally:
            await db.close()
    print("PASS test_10_tombstones_vec_purge_skip_reembed_and_11_open_loops")


def test_12_negation_and_post_reply_caveats():
    assert SlavikUserbot._is_duplicate_of_sent("Я не удалил файл", ["Я удалил файл"]) is False
    assert SlavikUserbot._is_duplicate_of_sent("Вышло 42 рубля", ["Вышло 12 рублей"]) is False
    assert SlavikUserbot._is_duplicate_of_sent("Я удалил файл", ["Я удалил файл"]) is True
    # Caveat after replying to trigger MUST NOT be blindly suppressed!
    sup1 = SlavikUserbot._should_suppress_post_reply(
        "Только учти, второй график в лимит не влез",
        ["Первый график готов"],
        replied_in_turn=True, replied_to_trigger=True, replied_to_other=False, sent_media=False,
    )
    assert sup1 == "", f"Valid caveat was blindly suppressed: {sup1}"
    # Robotic meta-report MUST still be suppressed!
    sup2 = SlavikUserbot._should_suppress_post_reply(
        "Ответ отправлен реплаем",
        ["Привет"],
        replied_in_turn=True, replied_to_trigger=True, replied_to_other=False, sent_media=False,
    )
    assert sup2 == "post_reply_meta_ack", f"Robotic meta ack not suppressed: {sup2}"
    print("PASS test_12_negation_and_post_reply_caveats")


async def test_13_world_snapshot_includes_global_and_local_lessons():
    with tempfile.TemporaryDirectory() as td:
        s = _make_settings(Path(td) / "t.db")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-100555, "TestGroup")
            me = MemoryEngine(db)
            await me.ensure_schema()
            for i in range(1, 5):
                await me.upsert_memory_item(
                    chat_id=0, family="experience", kind="correction",
                    statement=f"Глобальный урок #{i}: важное правило работы", salience=8,
                    authority_tier=int(AuthorityTier.ADMIN_POLICY),
                )
            await me.upsert_memory_item(
                chat_id=-100555, family="experience", kind="clash",
                statement="LOCAL_EPISODE_MUST_SURVIVE", salience=9,
            )
            await me.publish_world_snapshot(-100555, force=True)
            rec = await me.recall_system1(chat_id=-100555, query="привет", sender_id=42)
            txt = rec.stable_world_block or ""
            assert "LOCAL_EPISODE_MUST_SURVIVE" in txt, f"Local episode missing from world snapshot: {txt}"
            assert "Глобальный урок #" in txt, f"Global lessons missing from world snapshot: {txt}"
        finally:
            await db.close()
    print("PASS test_13_world_snapshot_includes_global_and_local_lessons")


async def test_14_user_facts_prune_and_no_global_copy():
    with tempfile.TemporaryDirectory() as td:
        s = _make_settings(Path(td) / "t.db")
        db = Database(s.db_path)
        await db.connect()
        try:
            await db.upsert_chat(-100555, "TestGroup")
            me = MemoryEngine(db)
            await me.ensure_schema()
            await me.upsert_memory_item(
                chat_id=0, family="atomic", kind="fact", subject_user_id=42,
                statement="Глобальный факт из админки",
                authority_tier=int(AuthorityTier.ADMIN_POLICY), provenance="admin",
            )
            await me.upsert_memory_item(
                chat_id=-100555, family="atomic", kind="fact", subject_user_id=42,
                statement="Упоминает чай", provenance="inferred",
            )
            await me.upsert_memory_item(
                chat_id=-100555, family="atomic", kind="fact", subject_user_id=42,
                statement="Пишет на Rust", provenance="inferred",
            )
            for i in range(1, 6):
                await db.save_message(chat_id=-100555, msg_id=i, sender_id=42, sender_name="User", sender_username="u", is_bot=False, text=f"Разбираю Rust borrow checker {i}", reply_to_msg_id=None, ts=1000.0 + i)
            llm = _DummyLLM(s, reply_fn=lambda m, **kw: asyncio.sleep(0, result=json.dumps(["Пишет на Rust"])))
            mem = MemoryManager(db, llm, memory_engine=me)
            ok = await mem._update_user_facts(-100555, 42, "User", "u", force=True)
            assert ok is True
            local_f = [x["statement"] for x in await me.get_active_facts_for_user(-100555, 42)]
            assert local_f == ["Пишет на Rust"], f"Noisy fact not pruned or global fact duplicated! {local_f}"
            glob_f = [x["statement"] for x in await me.get_active_facts_for_user(0, 42)]
            assert "Глобальный факт из админки" in glob_f
        finally:
            await db.close()
    print("PASS test_14_user_facts_prune_and_no_global_copy")


async def main():
    await test_1_non_owner_scope_isolation()
    test_2_salvage_xml_ignores_fences_and_prose()
    await test_3_failed_python_repl_and_4_raw_output_25k()
    await test_5_partial_send_error_records_receipts()
    await test_6_compressor_continuous_coverage()
    test_7_multiturn_protects_trigger()
    await test_8_concurrent_portrait_deltas_and_9_forget_epoch()
    await test_10_tombstones_vec_purge_skip_reembed_and_11_open_loops()
    test_12_negation_and_post_reply_caveats()
    await test_13_world_snapshot_includes_global_and_local_lessons()
    await test_14_user_facts_prune_and_no_global_copy()
    print("\nALL 14/14 CODEX HARDENING REGRESSION TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(main())
