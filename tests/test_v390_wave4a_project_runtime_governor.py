"""File-backed project runtime. Telegram, Docker and model I/O stay local doubles."""
import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.background_tasks import BackgroundTaskManager, execute_tool
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.operation_registry import OperationRegistry
from slavik_bot.project_runtime import ManagedStep, ProjectMailbox
from slavik_bot.project_store import ProjectStore
from slavik_bot.resource_governor import GIB, ResourceGovernor, STEP_RESOURCE_PROFILES, MIN_MEM_AVAILABLE_BYTES
from slavik_bot.sandbox_repl import SandboxManager, SandboxScope, ReplSession
from slavik_bot.tools import ToolContext, ToolExecutor

CID = -55


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "project.db")
    await database.connect()
    try:
        await database.upsert_chat(CID)
        await database.update_chat(CID, enabled=1, allow_sandbox=1, sandbox_owner_only=0)
        yield database
    finally:
        await database.close()


async def project(store, **kw):
    pid = await store.create_run(CID, 7, subjects=[11], trigger_msg_id=51, **kw)
    fence = await store.acquire_lease(pid, "A")
    assert await store.commit_checkpoint(fence, {"applied_revision": 1})
    return pid, fence


async def test_lease_takeover_and_revision_fences(db):
    now = [100.]
    store = ProjectStore(db, clock=lambda: now[0])
    pid, a = await project(store)
    a = await store.start_step(a, "old")
    note = await store.append_note(pid, "с подписью", source_msg_id=12)
    assert note["note_seq"] == 1
    duplicate = await store.append_note(pid, "с подписью", source_msg_id=12)
    assert duplicate["duplicate"]
    before = await store.get(pid)
    now[0] += 1
    assert await store.heartbeat(pid, "A", 1)
    after = await store.get(pid)
    assert {k for k in after if before[k] != after[k]} == {"lease_until", "heartbeat_at"}
    assert not await store.acquire_lease(pid, "B")
    now[0] += 61
    b = await store.acquire_lease(pid, "B")
    assert b.lease_generation == 2
    assert not await store.heartbeat(pid, "A", 1)
    assert not await store.start_step(b, "new")
    assert await store.commit_checkpoint(b, {"applied_revision": 2})
    b = await store.start_step(b, "old")
    assert not await store.commit_step_result(a, {"status": "late"})
    assert not await store.commit_checkpoint(a, {})
    assert not await store.commit_step_result(replace(b, active_attempt=1), {})
    assert await store.commit_step_result(b, {"status": "ok"})
    assert not await store.commit_step_result(b, {})
    assert (await store.get(pid))["last_consumed_note_seq"] == 1
    with pytest.raises(ValueError):
        await store.commit_checkpoint(b, {"origin": {"is_owner": True}})


async def test_crash_during_send_never_replays(db):
    now = [1.]
    store = ProjectStore(db, clock=lambda: now[0])
    pid, fence = await project(store)
    for state in ("prepared", "sending"):
        assert await store.delivery_intent(fence, "file", state)
    now[0] += 61
    mgr = BackgroundTaskManager()
    mgr.store = ProjectStore(db, clock=lambda: now[0])
    mgr.restore = AsyncMock()
    await mgr.recover()
    await mgr.recover()
    mgr.restore.assert_not_called()
    row = await store.get(pid)
    assert row["state"] == json.loads(row["delivery_json"])["delivery_intent"]["state"] == "uncertain"
    assert not await store.acquire_lease(pid, "B")
    assert not await store.delivery_intent(fence, "file", "confirmed", [40])


@pytest.mark.parametrize("scope", [0, CID])
async def test_epoch_pair_and_note_checked_again_after_prepare(db, scope):
    store = ProjectStore(db)
    pid, fence = await project(store)
    assert await store.delivery_intent(fence, "file", "prepared")
    await db.conn.execute("INSERT INTO memory_epochs VALUES(?,11,1,1)", (scope,))
    await db.conn.commit()
    assert not await store.delivery_intent(fence, "file", "sending")
    pid, fence = await project(store)
    assert await store.delivery_intent(fence, "other", "prepared")
    await store.append_note(pid, "измени", source_msg_id=88)
    assert not await store.delivery_intent(fence, "other", "sending")
    assert await store.request_cancel(pid)
    assert not await store.commit_checkpoint(fence, {"applied_revision": 2})


@pytest.fixture
def sandbox(tmp_path):
    manager = SandboxManager(tmp_path, tmp_path / "worker.py")
    manager.governor = ResourceGovernor(lambda: 11 * GIB)
    manager._docker = AsyncMock(return_value=(0, ""))
    return manager


async def test_parallel_repls_disjoint_sessions_mounts_and_locks(sandbox, monkeypatch):
    project_scope = SandboxScope(CID, 7, True, "project", "p1")
    interactive = SandboxScope(CID)
    commands = []
    started, gate = asyncio.Event(), asyncio.Event()

    async def spawn(*cmd, **kwargs):
        commands.append(cmd)
        stdout = asyncio.StreamReader()
        stdout.feed_data(b'{"type":"ready"}\n')
        return SimpleNamespace(stdout=stdout, stderr=None, returncode=None, wait=AsyncMock())

    async def run(sess, *args):
        if sess.attempt:
            (sess.workspace_dir / "secret").write_text("x")
            started.set()
            await gate.wait()
        return {"ok": True}

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(sandbox, "_execute_locked", run)
    kw = dict(code="pass", context={}, rpc_handler=AsyncMock())
    task = asyncio.create_task(sandbox.execute(chat_id=project_scope, attempt=5, **kw))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert (await asyncio.wait_for(sandbox.execute(chat_id=interactive, **kw), 1))["ok"]
        assert not task.done()
        assert sandbox._sessions[project_scope].lock.locked()
        assert sandbox._sessions[(CID, False)].lock is not sandbox._sessions[project_scope].lock
        assert sandbox.workspace_for(interactive) == sandbox.root_dir / "chat_-55"
        assert len(sandbox._spawn_locks) == 2
        assert not sandbox.resolve_workspace_path(CID, "secret").exists()
        with pytest.raises(ValueError):
            sandbox.resolve_workspace_read(CID, "../projects/p1/workspace/secret")
        assert not any("projects/" in v for v in commands[1])
        assert not any("/chat_workspace" in v for v in commands[0])
        assert {"slavik.scope_mode=project", "slavik.project_id=p1", "slavik.attempt=5", "--network=none",
                "--read-only", "--cap-drop=ALL", "--memory=1024m", "--memory-swap=1024m",
                "--pids-limit=96", "--security-opt=no-new-privileges"} <= set(commands[0])
        with pytest.raises(ValueError):
            SandboxScope(CID, 7, False, "project", "../bad")
    finally:
        gate.set()
        await task
        await sandbox.stop_all()


async def test_governor_atomic_admission_limits_and_finally():
    from slavik_bot.resource_governor import MIB, MAX_HEAVY_CONTAINERS
    assert MIN_MEM_AVAILABLE_BYTES == 900 * MIB
    assert MAX_HEAVY_CONTAINERS == 3
    # At 1.35 GiB (900 MiB floor + 320 MiB = 1220 MiB), only 1 of 2 concurrent 320 MiB claims fits simultaneously
    ram_mb = [1350]
    governor = ResourceGovernor(lambda: int(ram_mb[0] * MIB))
    tokens = await asyncio.gather(*(governor.acquire("project_repl", wait=False) for _ in range(2)))
    assert tokens.count(None) == 1
    token = next(t for t in tokens if t)
    await governor.materialize(token, "live")
    async with governor.reserve("interactive_repl", wait=False) as second:
        assert second  # no double subtraction
        ram_mb[0] = 11 * 1024
        async with governor.reserve("project_repl", wait=False) as third:
            assert third
            assert not await governor.acquire("project_repl", wait=False)  # 3/3 docker slots full
    await governor.release(token)
    governor.drop_resident("live")
    # Kubik real-world regression check: at 2.56 GiB MemAvailable, 2 concurrent project_repl containers fit!
    ram_mb[0] = 2620
    async with governor.reserve("project_repl", wait=False) as p1, governor.reserve("project_repl", wait=False) as p2:
        assert p1 is not None and p2 is not None
    # Below floor + claim (1100 MiB < 1220 MiB) rejects cleanly AND respects timeout_sec without hanging
    ram_mb[0] = 1100
    assert not await governor.acquire("interactive_repl", wait=False)
    assert await governor.acquire("project_repl", wait=True, timeout_sec=0.05) is None
    ram_mb[0] = 11 * 1024
    with pytest.raises(ValueError):
        async with governor.reserve("media_render_ffmpeg"):
            assert not await governor.acquire("media_render_ffmpeg", wait=False)
            raise ValueError()
    assert not governor.active
    for profile in ("remote_api_wait", "waiting_child"):
        claim = STEP_RESOURCE_PROFILES[profile]
        assert not any((claim.cpu_units, claim.ram_bytes, claim.render_slots, claim.docker_slots))


async def test_soft_eviction_keeps_workspace_and_respects_runtime(sandbox, monkeypatch):
    from slavik_bot.resource_governor import MIB
    scope = SandboxScope(CID, 7, False, "project", "resident")
    ws = sandbox.workspace_for(scope)
    (ws / "saved").write_text("ok")
    proc = SimpleNamespace(returncode=None, wait=AsyncMock())
    sess = ReplSession(CID, "live", ws, proc)
    monkeypatch.setattr(sandbox, "_spawn_container_proc", AsyncMock(return_value=sess))
    await sandbox._get_or_spawn(scope, runtime_state_required=True)
    try:
        gov = sandbox.governor
        gov.memory = lambda: int(1100 * MIB)
        assert await gov.acquire("interactive_repl", wait=False) is None
        assert sess.alive
        next(iter(gov.residents.values())).runtime_state_required = False
        await gov.acquire("interactive_repl", wait=False)
        assert not sess.alive and (ws / "saved").read_text() == "ok"
    finally:
        await sandbox.stop_all()


async def test_mailbox_completion_precedence_stale_note_and_escalation():
    mailbox = ProjectMailbox()
    clean = AsyncMock()
    step = ManagedStep("new", asyncio.sleep(0, result="real"), cleanup=clean)
    mailbox.post(dict(delivery_timing="interrupt_current_step", expected_step_id="new"))
    assert await step.run(mailbox) == "real"
    clean.assert_not_called()
    events = []
    gate = asyncio.Event()

    async def stuck():
        try:
            await gate.wait()
        except asyncio.CancelledError:
            events.append("cooperative")
            await gate.wait()
        finally:
            events.append("exited")

    async def mark(name):
        events.append(name)

    step = ManagedStep("next", stuck(), cleanup=lambda: mark("cleanup"), terminate=lambda: mark("term"),
                       force=lambda: mark("force"), cooperative_sec=0, terminate_sec=0)
    mailbox.post(dict(delivery_timing="interrupt_current_step", expected_step_id="old"))
    waiter = asyncio.create_task(step.run(mailbox))
    await asyncio.sleep(0)
    assert not step.result_task.done()
    mailbox.post(dict(delivery_timing="interrupt_current_step", expected_step_id="next"))
    assert await waiter is None
    assert events == ["cooperative", "term", "force", "exited", "cleanup"]


@pytest.fixture
async def scene(db, sandbox):
    lock = asyncio.Lock()
    sender = SimpleNamespace(send_burst=AsyncMock(return_value=[{"msg_id": 909}]))
    llm = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "итог"}))
    bot = SimpleNamespace(db=db, sandbox=sandbox, ops=OperationRegistry(), sender=sender, client=object(),
        settings=SimpleNamespace(owner_id=88, db_path=db.path), llm=llm, _chat_lock=lambda cid: lock,
        finalize_completed_work=AsyncMock(return_value="готово"))
    db.operation_registry = bot.ops
    mgr = BackgroundTaskManager(bot)
    mgr.governor = sandbox.governor
    ctx = ToolContext(bot.client, db, llm, None, None, sender, None, None, sandbox, bot.settings,
                      await db.get_chat(CID), CID, 51, 7, "автор", thread_id=5, turn_id="orig",
                      bg_tasks=mgr, bg_tasks_enabled=True, project_subjects=(11,))
    try:
        yield bot, ctx
    finally:
        tasks = [j._asyncio_task for j in mgr._jobs.values() if j._asyncio_task]
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def start(ctx):
    out = await ToolExecutor(ctx).execute_outcome("project_control", dict(action="start", task="Собери отчёт"))
    assert out.ok, out.display_out
    return ctx.bg_tasks._jobs[json.loads(out.display_out)["job_id"]]


async def control(ctx, job, action, **params):
    return json.loads(await execute_tool(ctx, dict(action=action, job_id=job.job_id, **params)))


async def test_running_worker_interrupts_and_pairs_entire_batch(scene, monkeypatch):
    bot, ctx = scene
    entered, stopped = asyncio.Event(), asyncio.Event()
    history = []
    calls = [dict(id=cid, type="function", function=dict(name="python_repl", arguments='{"code":"pass"}'))
             for cid in ("a", "b", "c")]

    async def model(messages, **kw):
        if not entered.is_set():
            return dict(content="", tool_calls=calls)
        history.extend(messages)
        return dict(content="готово")

    async def execute(**kwargs):
        (ctx.sandbox.workspace_for(kwargs["chat_id"]) / "partial").write_text("incomplete")
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    bot.llm.chat_complete = model
    monkeypatch.setattr(ctx.sandbox, "execute", execute)
    job = await start(ctx)
    await asyncio.wait_for(entered.wait(), 3)
    step_id = job.runtime.fence.active_step_id
    assert step_id in bot.ops.format_volatile_fact_block(CID)
    stage = ctx.sandbox.staging_for(job.runtime.scope, step_id)
    (stage / "tmp").write_text("x")
    ctx.msg_id += 1
    result = await control(ctx, job, "note", note="добавь дату", delivery_timing="interrupt_current_step",
                           expected_step_id="old")
    assert result["active_step_id"] == step_id and not result["interrupt"]
    assert not stopped.is_set()
    ctx.msg_id += 1
    result = await control(ctx, job, "note", note="смени формат", delivery_timing="interrupt_current_step",
                           expected_step_id=step_id)
    assert result["interrupt"]
    await asyncio.wait_for(job._asyncio_task, 5)
    assert stopped.is_set() and not stage.exists()
    assert not (ctx.sandbox.workspace_for(job.runtime.scope) / "partial").exists()
    assert not list((stage.parent.parent / "artifacts").iterdir())
    tools = [msg for msg in history if msg["role"] == "tool"]
    assert [msg["tool_call_id"] for msg in tools] == ["a", "b", "c"]
    assert "interrupted" in tools[0]["content"]
    assert all("not_started" in msg["content"] for msg in tools[1:])
    assert all(st in str(history) for st in ("добавь дату", "смени формат"))
    row = await ctx.bg_tasks.store.get(job.job_id)
    assert row["state"] == "completed" and row["requested_revision"] == row["applied_revision"] == 3
    assert not ctx.bg_tasks.governor.active


async def test_finalizer_lock_free_late_note_replans_and_receipts(scene):
    bot, ctx = scene
    entered, release = asyncio.Event(), asyncio.Event()

    async def finalize(**kwargs):
        assert not bot._chat_lock(CID).locked()
        if not entered.is_set():
            entered.set()
            await release.wait()
            return "старое"
        return "новое"

    bot.finalize_completed_work = finalize
    job = await start(ctx)
    await asyncio.wait_for(entered.wait(), 3)
    async with bot._chat_lock(CID):
        ctx.msg_id += 1
        assert (await control(ctx, job, "note", note="в рублях"))["ok"]
    release.set()
    await asyncio.wait_for(job._asyncio_task, 4)
    assert job.delivered and bot.llm.chat_complete.await_count == 2
    assert bot.sender.send_burst.await_count == 1
    assert bot.sender.send_burst.await_args.args[2] == "новое"
    row = await ctx.bg_tasks.store.get(job.job_id)
    assert json.loads(row["delivery_json"])["delivery_intent"]["state"] == "confirmed"
    receipt = await (await ctx.db.conn.execute(
        "SELECT operation_id,delivery_revision,target_thread FROM delivery_receipts WHERE msg_id=909")).fetchone()
    assert tuple(receipt) == (job.job_id, 2, 5)


@pytest.mark.parametrize("uid", [7, 11])
async def test_forget_in_finalizer_never_sends_and_removes_project(scene, uid):
    bot, ctx = scene
    entered = asyncio.Event()
    cleanup = []

    async def finalize(**kw):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.append(ctx.db._write_lock.locked())

    bot.finalize_completed_work = finalize
    job = await start(ctx)
    await asyncio.wait_for(entered.wait(), 3)
    root = ctx.sandbox.project_root(job.runtime.scope)
    (root / "artifacts" / "private").write_bytes(b"secret")
    engine = MemoryEngine(ctx.db)
    result = await asyncio.wait_for(engine.forget_user(chat_id=CID, user_id=uid), 5)
    assert result["erased_projects"] == 1 and cleanup == [False]
    assert not root.exists() and not await ctx.bg_tasks.store.get(job.job_id)
    assert not await ctx.bg_tasks.store.delivery_intent(job.runtime.fence, "late", "prepared")
    assert job.job_id not in ctx.bg_tasks._jobs
    bot.sender.send_burst.assert_not_called()


@pytest.mark.parametrize("failure", [TimeoutError(), RuntimeError("private diagnostic")])
async def test_timeout_and_failure_use_slavik_finalizer(scene, failure):
    bot, ctx = scene
    bot.llm.chat_complete.side_effect = failure
    job = await start(ctx)
    await asyncio.wait_for(job._asyncio_task, 4)
    bot.finalize_completed_work.assert_awaited_once()
    facts = bot.finalize_completed_work.await_args.kwargs
    assert facts["timed_out"] or "RuntimeError" in facts["worker_telemetry_note"]
    assert bot.sender.send_burst.await_args.args[2] == "готово"


async def test_pause_restore_rechecks_rights_and_cancel_without_llm(scene):
    bot, ctx = scene
    entered = asyncio.Event()

    async def wait(messages, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    bot.llm.chat_complete = wait
    job = await start(ctx)
    await asyncio.wait_for(entered.wait(), 3)
    assert (await control(ctx, job, "pause"))["status"] == "paused"
    await ctx.db.update_chat(CID, allow_sandbox=0)
    entered.clear()
    assert (await control(ctx, job, "resume"))["ok"]
    await asyncio.wait_for(entered.wait(), 3)
    restored = ctx.bg_tasks._jobs[job.job_id]
    assert restored.runtime.fence.lease_generation > job.runtime.fence.lease_generation
    assert not restored.runtime.context.is_owner
    assert "python_repl" not in [t["function"]["name"] for t in restored.runtime.context.bg_turn_tools]
    assert (await control(ctx, restored, "cancel"))["status"] == "cancelled"
    bot.sender.send_burst.assert_not_called()


async def test_controller_native_managers_and_scopes(scene):
    from slavik_bot.art_pipeline import ArtJob
    from slavik_bot.tool_domains.browser_agent import BrowserAgentJob, BrowserAgentManager
    bot, ctx = scene
    ctx.jobs_enabled = ctx.browser_enabled = True
    ctx.browser_agent = BrowserAgentManager(bot)
    browser = BrowserAgentJob("web", CID, 5, 51, 7, "автор", "страница", source_topic=5)
    ctx.browser_agent.jobs["web"] = browser
    art = ArtJob("art", CID, 7, "автор", "картина")
    ctx.art = SimpleNamespace(jobs=[art])
    for kind, job in [("art", art), ("browser", browser)]:
        ctx.sender_id = 99
        assert not (await control(ctx, job, "pause", kind=kind))["ok"]
        ctx.sender_id = 7
        assert (await control(ctx, job, "pause", kind=kind))["status"] == "paused"
        gate = job.pause_gate
        assert not gate.is_set()
        assert (await control(ctx, job, "resume", kind=kind))["ok"]
        assert gate.is_set()
    await control(ctx, browser, "note", kind="browser", note="только цены")
    assert browser.notes == ["только цены"]
    assert (await control(ctx, browser, "cancel", kind="browser"))["ok"]
    result = json.loads(await execute_tool(ctx, dict(kind="analysis", action="start", task="Сравни", limit=5)))
    analysis = SimpleNamespace(job_id=result["job_id"])
    assert (await control(ctx, analysis, "pause", kind="analysis"))["stage"] == "paused"
    assert (await control(ctx, analysis, "resume", kind="analysis"))["stage"] == "collect"
    assert (await control(ctx, analysis, "cancel", kind="analysis"))["stage"] == "cancelled"
    assert not await ctx.bg_tasks.store.get(analysis.job_id)


async def test_project_delivery_after_antiban_pacing(scene, monkeypatch):
    from slavik_bot.burst_sender import AntiBanSender
    bot, ctx = scene
    ctx.sender = AntiBanSender()
    paced, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def send(*a, **kw):
        row = await ctx.bg_tasks.store.get(job.job_id)
        calls.append((json.loads(row["delivery_json"])["delivery_intent"]["state"], row["applied_revision"]))
        return SimpleNamespace(id=700)

    async def send_burst(*a, **kw):
        paced.set()
        await release.wait()
        reply = await ctx.sender._send_with_flood_guard(send, chat_id=CID)
        return [{"msg_id": reply.id}]

    monkeypatch.setattr(ctx.sender, "send_burst", send_burst)
    job = await start(ctx)
    await asyncio.wait_for(paced.wait(), 3)
    ctx.msg_id += 1
    await control(ctx, job, "note", note="добавь ссылку")
    release.set()
    await asyncio.wait_for(job._asyncio_task, 5)
    assert calls == [("sending", 2)]


async def test_reconcile_docker_and_waiting_render(sandbox):
    gov = sandbox.governor
    sandbox._docker.return_value = (0, "one\ntwo\nthree\n")
    await gov.reconcile(sandbox)
    assert "label=slavik.scope_mode=project" in sandbox._docker.call_args.args
    assert not await gov.acquire("interactive_repl", wait=False, evict=False)
    # Reconciled orphans have unload wired so interactive_repl can evict one when needed
    tok = await gov.acquire("interactive_repl", wait=False, evict=True)
    assert tok is not None
    await gov.release(tok)
    sandbox._docker.side_effect = FileNotFoundError
    await gov.reconcile(sandbox)
    async with gov.reserve("media_render_ffmpeg"):
        waiting = asyncio.Event()
        blocked = asyncio.create_task(gov.acquire("media_render_ffmpeg", on_wait=waiting.set))
        await asyncio.wait_for(waiting.wait(), 1)
        assert not blocked.done()
    await gov.release(await asyncio.wait_for(blocked, 1))
    assert not gov.active


async def test_finalizer_real_function_without_chat_lock(scene, monkeypatch):
    from slavik_bot.background_tasks import slavik_finalize_work_reply
    bot, ctx = scene
    await ctx.db.set_setting("style_coach_enabled", "0")
    seen = []

    async def model(messages, **kwargs):
        assert not bot._chat_lock(CID).locked()
        seen.append(messages[1]["content"])
        return {"content": "проверено"}

    bot.llm.chat_complete = model
    bot.finalize_completed_work = lambda **kwargs: slavik_finalize_work_reply(bot, **kwargs)
    job = await start(ctx)
    await asyncio.wait_for(job._asyncio_task, 5)
    assert any("ЗАВЕРШАЮЩИЙ ХОД" in text for text in seen)
    assert job.delivered


async def test_checkpoint_recovery_rolls_back_incomplete_workspace(scene):
    bot, ctx = scene
    store = ctx.bg_tasks.store
    pid = await store.create_run(CID, 7, trigger_msg_id=51,
        spec=dict(task="Проверь файлы", focus="auto", deliverables=[], is_dm=False, source_topic=0,
                  reply=51, reply_to_id=None))
    scope = SandboxScope(CID, 7, False, "project", pid)
    root = ctx.sandbox.project_root(scope)
    before = ctx.sandbox.staging_for(scope, "broken") / "before"
    before.mkdir()
    (before / "valid").write_text("ok")
    (root / "workspace" / "partial").write_text("partial")
    await ctx.bg_tasks.recover()
    job = ctx.bg_tasks._jobs[pid]
    await asyncio.wait_for(job._asyncio_task, 4)
    assert (root / "workspace" / "valid").exists() and not (root / "workspace" / "partial").exists()
    assert not before.parent.exists()
    assert (await store.get(pid))["state"] == "completed"


async def test_crash_after_final_confirmation_does_not_restart(db):
    now = [88.]
    store = ProjectStore(db, clock=lambda: now[0])
    pid, fence = await project(store)
    assert await store.transition(fence, "delivering")
    for state in ("prepared", "sending", "confirmed"):
        assert await store.delivery_intent(fence, "final-42", state, [990] if state == "confirmed" else [])
    now[0] += 70
    assert not await store.recover()
    assert (await store.get(pid))["state"] == "completed"


async def test_interrupt_while_waiting_for_render(scene, monkeypatch):
    bot, ctx = scene
    governor = bot.sandbox.governor
    waiting = asyncio.Event()
    real_transition = ctx.bg_tasks.store.transition

    async def transition(fence, state):
        ok = await real_transition(fence, state)
        if state == "waiting_resource" and ok:
            waiting.set()
        return ok

    monkeypatch.setattr(ctx.bg_tasks.store, "transition", transition)
    bot.llm.chat_complete.side_effect = [
        dict(tool_calls=[dict(id="video", type="function", function=dict(name="video_director", arguments="{}"))]),
        dict(content="уточнено"),
    ]
    async with governor.reserve("media_render_ffmpeg"):
        job = await start(ctx)
        await asyncio.wait_for(waiting.wait(), 3)
        row = await ctx.bg_tasks.store.get(job.job_id)
        assert row["state"] == "waiting_resource"
        ctx.msg_id += 1
        result = await control(ctx, job, "note", note="другой формат", delivery_timing="interrupt_current_step",
                               expected_step_id=row["active_step_id"])
        assert result["interrupt"]
        await asyncio.wait_for(job._asyncio_task, 3)
        assert job.delivered and not job.tools_run
    assert not governor.active
