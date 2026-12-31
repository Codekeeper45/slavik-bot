"""W1.2. Real SQLite, ToolExecutor, SDK, RPC budget and workspace. Offline transport."""
import asyncio
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot import sandbox_worker
from slavik_bot.background_tasks import BackgroundTaskManager
from slavik_bot.capabilities import is_parallel_safe_rpc, list_python_capabilities
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.multimodal_turn import MultimodalTurn, ObservationStore
from slavik_bot.sandbox_repl import SandboxManager, _ExecRPC
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS, WORK_PLAN
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.turn_epilogue import bind_work_proposals
from slavik_bot.work_projection import context_work_facts, load_work_state, render_work_facts
from slavik_bot.work_state import WorkScope
from slavik_bot.work_store import WorkStore


@pytest.fixture
async def db():
    database = Database(":memory:")
    await database.connect()
    try:
        yield database
    finally:
        await database.close()


def executor(db, sandbox=None, *, actor=77, topic=1, chat=-42, reply=None):
    return ToolExecutor(ToolContext(
        client=None, db=db, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
        sandbox=sandbox, settings=Settings(owner_id=99), chat={}, chat_id=chat, msg_id=90,
        thread_id=topic, reply_to_id=reply, sender_id=actor, sender_name=str(actor), turn_id="turn-1"))


async def tool(ex, action, ok=True, **params):
    out = await ex.execute_outcome("work_plan", dict(action=action, **params))
    assert out.ok == ok, out
    assert out.read_only == (action == "read")
    result = json.loads(out.raw_out)
    assert result["ok"] == ok
    return result


def test_dynamic_schema_and_rpc_contract():
    assert WORK_PLAN not in TOOL_SCHEMAS
    assert len(TOOL_SCHEMAS) == 56 and len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) <= 30464
    for action in ("create", "update", "suspend", "close", "resume", "read", ""):
        assert ToolExecutor.is_read_only_call("work_plan", dict(action=action)) == (action == "read")
    assert "work_plan" not in list_python_capabilities()
    for name in ("batch_create", "batch_record", "batch_record_many", "batch_status"):
        assert name in list_python_capabilities() and is_parallel_safe_rpc(name) == (name == "batch_status")
    assert WORK_PLAN in BackgroundTaskManager()._worker_tools(SimpleNamespace())


async def test_lifecycle_patch_proposal_no_automatic_activation(db):
    ex = executor(db)
    plan = await tool(ex, "create", goal="Две версии архива", next_reasoning_effort="low",
                      items=[dict(id="a", title="Исходник", status="done", refs=["msg:90"]),
                             dict(id="b", title="Архив", expected_count=2)])
    pid = plan["plan_id"]
    assert pid.startswith("W-") and plan["revision"] == 1
    assert (await tool(ex, "read", plan_id=pid))["next_reasoning_effort"] == "low"
    patch = dict(plan_id=pid, expected_revision=1, items=[dict(id="a", status="in_progress")])
    updated = await tool(ex, "update", **patch)
    assert updated["items"] == [dict(plan["items"][0], status="in_progress"), plan["items"][1]]
    assert "revision_conflict" in (await tool(ex, "update", ok=False, **patch))["error"]
    await tool(ex, "update", ok=False, plan_id=pid)
    assert (await tool(ex, "read", plan_id=pid))["revision"] == 2
    for action, revision, state in (("suspend", 2, "suspended"), ("resume", 3, "active")):
        assert (await tool(ex, action, plan_id=pid, expected_revision=revision))["state"] == state
    await tool(ex, "update", plan_id=pid, expected_revision=4, state="awaiting_confirmation", resume_effort="high")
    ts = SimpleNamespace(tctx=ex.ctx, sent_receipts=[dict(msg_id=9261), dict(msg_id=9262)], delivery_thread=1)
    await bind_work_proposals(ts)
    other = executor(db, reply=9262)
    other.ctx.work_state = await load_work_state(db, other.ctx)
    facts = context_work_facts(other.ctx)
    assert all(s in facts for s in (pid, "v6", "proposal=#9262", "age=", "direct_reply_to_proposal=true",
                                     "state=awaiting_confirmation", "active=1 pending=1"))
    other.ctx.reply_to_id = None
    other.ctx.trigger_text = "А кто сегодня выиграл?"
    assert "direct_reply" not in context_work_facts(other.ctx)
    await bind_work_proposals(SimpleNamespace(tctx=other.ctx, sent_receipts=[dict(msg_id=9300)], delivery_thread=1))
    same = await tool(other, "read", plan_id=pid)
    assert same["proposal_msg_id"] == 9262 and same["state"] == "awaiting_confirmation" and same["resume_effort"] == "high"
    closed = await tool(other, "close", plan_id=pid, expected_revision=6)
    assert closed["state"] == "completed" and closed["items"][1]["status"] == "pending"
    assert not context_work_facts(other.ctx) and not (await load_work_state(db, other.ctx)).plans


@pytest.mark.parametrize("fields", [
    dict(next_reasoning_effort="auto"), dict(resume_effort="max"), dict(state="running"),
    dict(items=[dict(id="a", title="x", status="completed")]), dict(actor_id=78),
    dict(items=[dict(id="a", title="x"), dict(id="a", title="y")]),
])
async def test_protocol_rejection(db, fields):
    ex = executor(db)
    await tool(ex, "create", ok=False, goal="Архив", **fields)
    assert not (await load_work_state(db, ex.ctx)).plans


async def test_concurrent_revision_and_stale_epilogue(db):
    first, second = executor(db), executor(db)
    pid = (await tool(first, "create", goal="Версии", state="awaiting_confirmation"))["plan_id"]
    race = await asyncio.gather(*(e.execute_outcome("work_plan", dict(
        action="update", plan_id=pid, expected_revision=1, goal=g)) for e, g in [(first,"A"), (second,"B")]))
    assert sum(o.ok for o in race) == 1
    stale = second if race[0].ok else first
    assert not await WorkStore(db, WorkScope.of(stale.ctx)).bind_proposal(pid, 1, 500)
    assert (await tool(first, "read", plan_id=pid))["proposal_msg_id"] is None


@pytest.mark.parametrize("override", [dict(actor=78), dict(actor=99), dict(topic=2), dict(chat=-43)])
async def test_isolation_even_with_known_ids(db, tmp_path, override):
    sandbox = SandboxManager(tmp_path, Path(sandbox_worker.__file__))
    alice, other = executor(db, sandbox), executor(db, sandbox, **override)
    pid = (await tool(alice, "create", goal="Две версии"))["plan_id"]
    for parent in (pid, ""):
        batch = await alice._sandbox_rpc("batch_create", dict(items=["x"], plan_id=parent))
        with pytest.raises(ValueError, match="batch_not_found"):
            await other._sandbox_rpc("batch_status", dict(batch_id=batch["batch_id"]))
        with pytest.raises(ValueError, match="batch_not_found"):
            await other._sandbox_rpc("batch_record", dict(batch_id=batch["batch_id"], item_id="x", status="failed"))
    with pytest.raises(ValueError, match="plan_not_found"):
        await other._sandbox_rpc("batch_create", dict(items=["y"], plan_id=pid))
    await tool(other, "read", ok=False, plan_id=pid)
    await tool(other, "resume", ok=False, plan_id=pid, expected_revision=1)
    state = await load_work_state(db, other.ctx)
    assert not state.plans and not state.batches
    assert not render_work_facts(alice.ctx.work_state, state.scope)


@pytest.mark.parametrize("assignment", ["privacy_scope_json='{}'", "expires_at=1"])
async def test_privacy_and_ttl_guard_even_on_linked_batch(db, tmp_path, assignment):
    ex = executor(db, SandboxManager(tmp_path, Path(sandbox_worker.__file__)))
    pid = (await tool(ex, "create", goal="Задача"))["plan_id"]
    batch = await ex._sandbox_rpc("batch_create", dict(items=[1], plan_id=pid))
    await db.conn.execute(f"UPDATE work_plans SET {assignment}")
    await db.conn.commit()
    await tool(ex, "read", ok=False, plan_id=pid)
    assert not (await load_work_state(db, ex.ctx)).batches
    with pytest.raises(ValueError, match="batch_not_found"):
        await ex._sandbox_rpc("batch_status", dict(batch_id=batch["id"]))


@pytest.mark.parametrize("n", [12, 100])
async def test_sdk_one_rpc_manifest_compaction_and_recheck(db, tmp_path, monkeypatch, n):
    ex = executor(db, SandboxManager(tmp_path, Path(sandbox_worker.__file__)))
    root = ex._ws_root()
    pid = (await tool(ex, "create", goal="Собери архив", items=[dict(id="1", title="Файлы")]))["plan_id"]
    api = sandbox_worker.SlavikSandboxAPI()
    rpc = _ExecRPC(ex._sandbox_rpc, time.monotonic() + 30)
    loop = asyncio.get_running_loop()

    def send(frame):
        frame = json.loads(json.dumps(frame))
        row = asyncio.run_coroutine_threadsafe(rpc.invoke(frame["method"], frame["args"]), loop).result(10)
        reply = dict(type="rpc_res", req_id=frame["req_id"], **row)
        monkeypatch.setattr(sandbox_worker, "PROTO_IN", io.StringIO(json.dumps(reply) + "\n"))

    monkeypatch.setattr(sandbox_worker, "_require_active_exec_token", lambda: "test")
    monkeypatch.setattr(sandbox_worker, "_send", send)
    created = await asyncio.to_thread(api.batch_create, range(1, n+1), "Файлы", pid)
    bid = created["batch_id"]
    assert bid.startswith("B-") and created["missing_indices"] == list(range(1, n+1))
    records = []
    for i in range(1, n+1):
        if i == 8:
            records.append(dict(item_id=i, status="failed", error_code="decode"))
        else:
            (root / str(i)).write_bytes(b"x" * i)
            records.append(dict(item_id=i, status="completed", output_refs=[f"/workspace/{i}"], metrics=dict(bytes=9999)))
    summary = await asyncio.to_thread(api.batch_record_many, bid, records)
    assert [e["method"] for e in rpc.ledger] == ["batch_create", "batch_record_many"]
    assert summary["verified_files"] == summary["completed"] == n-1
    assert summary["host_verified_files"]["/workspace/1"] == 1
    assert summary["failed"] == [8] and summary["missing_indices"] == []
    turn = MultimodalTurn(ObservationStore())
    try:
        facts = context_work_facts(ex.ctx)
        assert "failed=[8]" in facts and f"completed={n-1}/{n}" in facts
        msgs = [dict(role="tool", tool_call_id="old", content="a"*140000 + facts + "z"*140000),
                dict(role="tool", tool_call_id="new", content="ok" + facts)]
        turn.add_tool("old", 1)
        turn.add_tool("new", 2)
        assert turn.compact(msgs, {}, {})
        assert pid not in msgs[0]["content"] and facts in msgs[1]["content"]
        ex.ctx.work_state = await load_work_state(db, ex.ctx)
        assert "failed=[8]" in context_work_facts(ex.ctx)
    finally:
        turn.close()
    (root / "1").unlink()
    status = await asyncio.to_thread(api.batch_status, bid)
    assert status["revision"] == 2 and status["verified_files"] == n-2 and status["completed"] == n-1
    assert status["missing_files"] == ["/workspace/1"]
    assert status["items"][7]["error_code"] == "decode"
    outside = tmp_path / "outside"
    outside.write_text("private")
    (root / "link").symlink_to(outside)
    bad = ["/workspace/link", "/workspace/../../outside", "/workspace/absent"]
    result = await asyncio.to_thread(api.batch_record, bid, 8, "completed", bad)
    assert result["completed"] == n and result["failed"] == [] and result["verified_files"] == n-2
    assert set(bad) <= set(result["missing_files"])
    reads = await rpc.batch([dict(method="batch_status", args=dict(batch_id=bid))]*2, 2)
    assert all(r["result"]["revision"] == 3 and r["result"]["items"][7]["attempt"] == 2 for r in reads)


async def test_batch_atomic_invalid_and_spoofed_facts(db, tmp_path):
    ex = executor(db, SandboxManager(tmp_path, Path(sandbox_worker.__file__)))
    batch = await ex._sandbox_rpc("batch_create", dict(items=[1, 2]))
    bid = batch["batch_id"]
    for bad in [dict(item_id=3, status="failed"), dict(item_id=2, status="completed", host_verified_files=["x"])]:
        with pytest.raises(ValueError):
            await ex._sandbox_rpc("batch_record_many", dict(batch_id=bid, records=[
                dict(item_id=1, status="completed"), bad]))
    status = await ex._sandbox_rpc("batch_status", dict(batch_id=bid))
    assert status["revision"] == 1 and status["missing_indices"] == [1, 2]


async def test_shadow_loop_prompt_tool_round_delivery_and_next_actor(tmp_path):
    from tests.test_v82_live_progress_feedback import _fake_client, _init_db, _make_light_bot
    db, settings, chat = await _init_db(tmp_path)
    requests, sent = [], []
    try:
        await db.set_setting("style_coach_enabled", "0")

        async def complete(messages, **kw):
            base = dict(model=settings.default_chat_model, prompt_tokens=25, completion_tokens=5, latency_ms=3)
            requests.append((json.dumps(messages, ensure_ascii=False), kw.get("tools")))
            if len(requests) == 1:
                args = dict(action="create", goal="Тестовая цель А77", state="awaiting_confirmation",
                            items=[dict(id="1", title="Варианты")])
                calls = [dict(id="plan", type="function", function=dict(name="work_plan", arguments=json.dumps(
                    args, ensure_ascii=False)))]
                return dict(base, content="", tool_calls=calls,
                            raw_message=dict(role="assistant", content="", tool_calls=calls))
            return dict(base, content="Обе версии?" if not sent else "Сейчас посмотрю", tool_calls=[])

        async def burst(client, chat_id, text, **kw):
            sent.append(text)
            return [dict(msg_id=600+len(sent), text=text, clean_text=text)]

        bot = _make_light_bot(db, llm=SimpleNamespace(chat_complete=complete),
                              sender=SimpleNamespace(send_burst=burst), client=_fake_client(), settings=settings)
        bot.diag.record_turn_trace = db.save_turn_trace
        for mid, actor, text, reply in [(301, 77, "Соберёшь архив?", None), (602, 78, "Давай обе", 601),
                                        (604, 77, "А кто сегодня выиграл?", None), (606, 77, "Окей, попробуй", 601)]:
            await db.save_message(-1009982, mid, actor, str(actor), "", None, text)
            await bot._generate_and_send_reply(chat, -1009982, mid, actor, str(actor), "", text, False,
                                               reply_to_id=reply, trigger_reason="shadow_bench:work")
        assert len(sent) == 4 and len(requests) == 5
        assert all(tools.count(WORK_PLAN) == 1 for _, tools in requests)
        assert "pending=1" in requests[1][0]
        assert len(await db.list_turn_traces(chat_id=-1009982)) == 4
        plan, = await db.ro_conn.execute_fetchall("SELECT * FROM work_plans")
        assert plan["proposal_msg_id"] == 601 and plan["revision"] == 2
        assert plan["plan_id"] not in requests[2][0] and "Тестовая цель А77" not in requests[2][0]
        assert "proposal=#601" in requests[3][0] and "direct_reply_to_proposal" not in requests[3][0]
        assert "direct_reply_to_proposal=true" in requests[4][0]
    finally:
        await db.close()


async def test_restored_worker_keeps_source_topic_and_tool(tmp_path):
    from slavik_bot.project_runtime import ProjectRuntime
    db = Database(tmp_path / "shadow.db")
    await db.connect()
    try:
        await db.upsert_chat(-42, "Форум")
        pid = (await tool(executor(db), "create", goal="Собери архив", state="delegated"))["plan_id"]
        await db.close()
        db = Database(tmp_path / "shadow.db")
        await db.connect()
        manager = BackgroundTaskManager(SimpleNamespace(db=db, settings=Settings(owner_id=99)))
        contexts = []

        def spawn(ctx, **kw):
            contexts.append(ctx)
            return dict(ok=False)

        manager.spawn = spawn
        spec = dict(is_dm=False, source_topic=1, reply_to_id=None, reply=90, task="Архив", focus="auto",
                    deliverables=[])
        await manager.restore(dict(project_id="proj", spec_json=json.dumps(spec), chat_id=-42, requester_id=77,
                                   thread_id=2, trigger_msg_id=90, root_op_id="turn"))
        ctx, = contexts
        assert manager._worker_tools(ctx).count(WORK_PLAN) == 1 and ctx.delivery_topic == 2
        runtime = ProjectRuntime(manager, ctx, SimpleNamespace(chat_id=-42, sender_id=77, job_id="proj"), manager.store)
        assert pid in (await runtime.load_work_state()).plans
    finally:
        await db.close()


async def test_scoped_refs_and_workspace_read_does_not_create_directories(db, tmp_path):
    sandbox = SandboxManager(tmp_path, Path(sandbox_worker.__file__))
    alice, boris = executor(db, sandbox), executor(db, sandbox, actor=88)
    bid = (await alice._sandbox_rpc("batch_create", dict(items=["x"])))["batch_id"]
    await alice._sandbox_rpc("batch_status", dict(batch_id=bid))
    assert not sandbox.workspace_location(-42).exists()
    args = dict(items=[dict(id="1", title="Варианты", refs=[bid])])
    await tool(alice, "create", **args)
    assert "refs=" in context_work_facts(alice.ctx)
    await tool(boris, "create", ok=False, **args)


async def test_expiry_and_actor_forget_clean_both_tables(db, tmp_path):
    from slavik_bot.memory_engine.engine import MemoryEngine
    engine = MemoryEngine(db)
    await engine.ensure_schema()
    await db.upsert_chat(-42, "Форум")
    sandbox = SandboxManager(tmp_path, Path(sandbox_worker.__file__))
    for actor in (77, 78, 79):
        ex = executor(db, sandbox, actor=actor)
        pid = (await tool(ex, "create", goal="Архив"))["plan_id"]
        await ex._sandbox_rpc("batch_create", dict(items=[1], plan_id=pid))
        await ex._sandbox_rpc("batch_create", dict(items=[2]))
    await db.conn.execute("UPDATE work_plans SET expires_at=1 WHERE actor_id=79")
    await db.conn.execute("UPDATE work_batches SET updated_at=1 WHERE actor_id=79 AND plan_id=''")
    await db.conn.commit()
    await db.prune_old_records()
    await engine.forget_user(chat_id=-42, user_id=77)
    for table, count in [("work_plans", 1), ("work_batches", 2)]:
        rows = await db.ro_conn.execute_fetchall(f"SELECT actor_id FROM {table}")
        assert [row[0] for row in rows] == [78]*count
