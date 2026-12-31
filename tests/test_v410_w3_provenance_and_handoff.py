"""Warm transfer on a separate Shadow DB. No live network or Telegram."""
import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.background_tasks import BackgroundTaskManager
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.project_store import checkpoint_json, ProjectStore
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.search_notebook import research_step
from slavik_bot.shadow_bench.branch import create_shadow_branch
from slavik_bot.work_sources import register
from test_v410_w12_work_state_and_batch_manifest import executor, tool


@pytest.fixture
async def shadow(tmp_path):
    base = Database(tmp_path / "base.db")
    await base.connect()
    await base.upsert_chat(-42)
    await base.update_chat(-42, enabled=1, allow_sandbox=1, sandbox_owner_only=0)
    await base.close()
    branch = create_shadow_branch(base.path, base_data_dir=tmp_path)
    path = branch.prepare_case_db(case_key="warm", chat_id=-42)["case_db_path"]
    db = Database(path)
    await db.connect()
    db.memory_engine = MemoryEngine(db)
    await db.memory_engine.skills.ensure_schema()
    sb = SandboxManager(path.parent, tmp_path / "worker.py")
    sb._docker = AsyncMock(return_value=(0,""))
    ex = executor(db,sb)
    c = ex.ctx
    c.chat = await db.get_chat(-42)
    c.client = object()
    c.is_shadow = True
    c.llm = SimpleNamespace(chat_complete=AsyncMock(return_value=dict(content="SILENT")))
    c.bg_tasks = BackgroundTaskManager(SimpleNamespace(db=db,sandbox=sb,settings=c.settings,llm=c.llm,
        client=c.client, finalize_completed_work=AsyncMock(return_value="SILENT")))
    c.bg_tasks_enabled = True
    try:
        yield ex
    finally:
        await c.bg_tasks.shutdown()
        await db.close()


async def prepare(ex):
    c = ex.ctx
    root = c.sandbox.workspace_for(-42)
    await c.db.save_message(-42, 91, 88, "Борис", "", None, "исходник")
    (root / "secret").write_bytes(b"other")
    (root / "selected").write_bytes(b"chosen")
    aid = await register(c, root, "/workspace/selected", hashlib.sha256(b"chosen").hexdigest(),
                         6, sources=[(-42,91,1,88)])
    await research_step(c,"chat_search",{},"#91 img#3","completed")
    p = await tool(ex, "create", goal="Доделать обе версии", items=[dict(id=1,title="песня",refs=["R-90",aid])])
    batch = await ex._sandbox_rpc("batch_create",dict(items=[1,2],plan_id=p["plan_id"]))
    return dict(action="start", task="Доделай", handoff=dict(plan_id=p["plan_id"],expected_revision=1,
                artifact_refs=[aid], batch_refs=[batch["id"]], research_refs=["R-90"]))


async def launch(ex, args):
    out = await ex.execute_outcome("project_control", args)
    return json.loads(out.raw_out)


async def test_warm_handoff_and_erasure(shadow):
    ex = shadow
    c = ex.ctx
    args = await prepare(ex)
    result = await launch(ex,args)
    assert result["ok"], result
    pid = result["project_id"]
    job = c.bg_tasks._jobs[pid]
    await asyncio.wait_for(job._asyncio_task, 5)
    replay = await launch(ex,args)
    assert replay["replayed"] and replay["project_id"] == pid
    cp = json.loads((await c.bg_tasks.store.get(pid))["checkpoint_json"])
    assert cp["version"] == 3 and cp["work_revision"] == 2 and cp["research_refs"][0]["through_step_id"]
    assert "img#3" not in json.dumps(cp)
    prompt = str(c.llm.chat_complete.await_args_list[0])
    assert "Доделать обе версии" in prompt and cp["handoff_ref"] in prompt
    project = c.sandbox.project_root(job.runtime.scope, create=False)
    assert (project / "workspace/selected").read_bytes() == b"chosen"
    assert not (project / "workspace/secret").exists()
    await c.db.memory_engine.forget_user(chat_id=-42,user_id=88)
    assert not project.exists() and not c.work_state.plans and not c.work_state.batches
    assert not (c.sandbox.workspace_for(-42) / "selected").exists()
    assert (c.sandbox.workspace_for(-42) / "secret").exists()
    for table in ("work_plans","work_batches","project_runs","project_handoffs","research_steps","work_artifacts"):
        assert not await c.db.conn.execute_fetchall("SELECT * FROM "+table), table


@pytest.mark.parametrize("bad", ["digest","scope","symlink","revision"])
async def test_no_partial_project(shadow, bad):
    args = await prepare(shadow)
    c = shadow.ctx
    path = c.sandbox.workspace_for(-42) / "selected"
    if bad == "scope":
        c.thread_id += 1
    elif bad == "digest":
        path.write_bytes(b"broken")
    elif bad == "symlink":
        path.unlink()
        path.symlink_to("secret")
    else:
        args["handoff"]["expected_revision"] += 1
    assert not (await launch(shadow,args))["ok"]
    assert not await c.db.conn.execute_fetchall("SELECT * FROM project_runs")
    assert not c.bg_tasks._jobs


async def test_crash_uncertain_and_checkpoint(shadow):
    store = ProjectStore(shadow.ctx.db)
    pid = await store.create_run(-42,77)
    fence = await store.acquire_lease(pid,"one")
    assert await store.commit_checkpoint(fence, {"applied_revision": 1})
    for state in ("prepared","sending","uncertain"):
        assert await store.delivery_intent(fence,"D-1",state)
    assert not await store.delivery_intent(fence,"D-1","prepared")
    assert not await store.acquire_lease(pid,"two")
    rows = await store.db.conn.execute_fetchall("SELECT status FROM work_deliveries")
    assert rows[0][0] == "uncertain"
    assert json.loads(checkpoint_json(dict(version=2, completed_steps=[])))["version"] == 3
    with pytest.raises(ValueError):
        checkpoint_json(dict(batch_refs=[{"tool_context":{}}]))


async def test_erasure_during_copy_fences_commit(shadow, monkeypatch):
    import threading
    from slavik_bot import project_handoff
    args = await prepare(shadow)
    started, resume = threading.Event(), threading.Event()
    original = project_handoff._copy
    def paused(*a):
        original(*a)
        started.set()
        assert resume.wait(5)
    monkeypatch.setattr(project_handoff,"_copy",paused)
    task = asyncio.create_task(launch(shadow,args))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        await asyncio.wait_for(shadow.ctx.db.memory_engine.forget_user(chat_id=-42,user_id=88),3)
    finally:
        resume.set()
    assert not (await task)["ok"]
    assert not await shadow.ctx.db.conn.execute_fetchall("SELECT * FROM project_runs")
    assert not shadow.ctx.bg_tasks._jobs


async def test_restart_before_first_step(shadow):
    ex = shadow
    ctx = ex.ctx
    blocked = asyncio.Event()
    async def hold(*a, **kw):
        blocked.set()
        await asyncio.Event().wait()
    ctx.llm.chat_complete.side_effect = hold
    result = await launch(ex,await prepare(ex))
    pid = result["project_id"]
    await asyncio.wait_for(blocked.wait(),3)
    manager = ctx.bg_tasks
    assert (await manager.controller.execute(ctx,dict(action="pause",job_id=pid)))["ok"]
    ctx.llm.chat_complete.side_effect = None
    assert (await manager.controller.execute(ctx,dict(action="resume",job_id=pid)))["ok"]
    await asyncio.wait_for(manager._jobs[pid]._asyncio_task,5)
    assert ctx.llm.chat_complete.await_count >= 2
    assert "Доделать обе версии" in str(ctx.llm.chat_complete.await_args_list[1])
    row = await manager.store.get(pid)
    assert row["lease_generation"] == 2 and json.loads(row["checkpoint_json"])["version"] == 3


@pytest.mark.parametrize("phase", ["preparing", "staged"])
async def test_orphan_reservation_can_be_retried(shadow, phase):
    from slavik_bot.sandbox_repl import SandboxScope
    c = shadow.ctx
    args = await prepare(shadow)
    pid = "bg_interrupted"
    root = c.sandbox.project_root(SandboxScope(-42, 77, False, "project", pid))
    (root / "staging" / "partial").write_bytes(b"partial")
    async with c.bg_tasks.store.write() as conn:
        await conn.execute("""INSERT INTO project_handoffs VALUES
            ('H-interrupted',?,-42,1,77,?,1,'turn',?,'{}',0,NULL)""",
            (pid, args["handoff"]["plan_id"], phase))
    await c.bg_tasks.recover()
    assert not root.exists()
    assert not c.bg_tasks._jobs
    result = await launch(shadow, args)
    assert result["ok"] and result["project_id"] != pid
    await asyncio.wait_for(c.bg_tasks._jobs[result["project_id"]]._asyncio_task, 5)
