"""Project execution. The registry observes, the store authorizes, the worker decides."""
from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from contextvars import ContextVar
from dataclasses import replace

from .sandbox_repl import SandboxScope
from .project_artifacts import ArtifactRegistry, ProjectTarget, delivery_artifacts

sending_project = ContextVar("sending_project", default=None)


class Replan(Exception):
    """The current inference predates an accepted revision."""


class ProjectMailbox:
    def __init__(self):
        self._queue = asyncio.Queue()

    def post(self, note):
        self._queue.put_nowait(note)

    async def wait(self):
        return await self._queue.get()


class ManagedStep:
    def __init__(self, step_id, operation, *, terminate=None, force=None, cleanup=None,
                 cooperative_sec=3, terminate_sec=5):
        self.step_id = step_id
        self.result_task = asyncio.create_task(operation)
        self.terminate = terminate
        self.force = force
        self.cleanup = cleanup
        self.cooperative_sec = cooperative_sec
        self.terminate_sec = terminate_sec

    async def wait_exited(self):
        await asyncio.gather(self.result_task, return_exceptions=True)

    async def interrupt(self):
        task = self.result_task
        task.cancel()
        if not (await asyncio.wait({task}, timeout=self.cooperative_sec))[0]:
            if self.terminate:
                await self.terminate()
            if not (await asyncio.wait({task}, timeout=self.terminate_sec))[0]:
                if self.force:
                    await self.force()
                task.cancel()
        await self.wait_exited()
        if self.cleanup:
            await self.cleanup()

    async def run(self, mailbox):
        while True:
            mailbox_task = asyncio.create_task(mailbox.wait())
            try:
                await asyncio.wait({self.result_task, mailbox_task}, return_when=asyncio.FIRST_COMPLETED)
                if self.result_task.done():
                    return self.result_task.result()
                note = mailbox_task.result()
                if (note["delivery_timing"] == "interrupt_current_step"
                        and note["expected_step_id"] == self.step_id):
                    await self.interrupt()
                    return None
            except asyncio.CancelledError:
                await self.interrupt()
                raise
            finally:
                mailbox_task.cancel()
                await asyncio.gather(mailbox_task, return_exceptions=True)


class ProjectSender:
    """Scope the sender only for this project call, including retries after pacing."""
    def __init__(self, runtime, sender, *, assembly=False):
        self.runtime, self.sender = runtime, sender
        self.assembly = assembly

    def __getattr__(self, name):
        method = getattr(self.sender, name)
        if name not in ("send_file_safe", "send_album_safe", "send_burst", "run_action_safe"):
            return method

        async def invoke(*args, **kwargs):
            from .burst_sender import AntiBanSender
            if self.assembly:
                raise PermissionError("Project assembly has no Telegram delivery target")
            if name == "run_action_safe" and not kwargs.get("remember_own", True):
                return await method(*args, **kwargs)
            if not isinstance(self.sender, AntiBanSender):
                return await self.runtime.send(lambda: method(*args, **kwargs))
            token = sending_project.set(self.runtime)
            try:
                return await method(*args, **kwargs)
            finally:
                sending_project.reset(token)
        return invoke


def _snapshot_step(stage):
    # The persistent IPython mount cannot be swapped while it is running.
    # A private rollback copy is never mounted in the container or offered for delivery.
    for mount, backup in (("workspace", "before"), ("artifacts", "before_artifacts")):
        shutil.copytree(stage.parent.parent / mount, stage / "copying", symlinks=True)
        (stage / "copying").rename(stage / backup)


def _clean_stage(stage, committed):
    if not stage.exists():
        return
    for mount, backup in (("workspace", "before"), ("artifacts", "before_artifacts")):
        previous = stage / backup
        if not committed and previous.exists():
            folder = stage.parent.parent / mount
            if folder.exists():
                shutil.rmtree(folder)
            previous.rename(folder)
    shutil.rmtree(stage)


async def _disk_call(fn, *args):
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class ProjectRuntime:
    def __init__(self, manager, ctx, job, store):
        self.manager, self.job, self.store = manager, job, store
        self.sandbox = ctx.sandbox or getattr(manager.bot, "sandbox", None)
        self.scope = SandboxScope(job.chat_id, job.sender_id, bool(ctx.is_owner), "project", job.job_id)
        self.ops = getattr(manager.bot, "ops", None)
        self.mailbox = ProjectMailbox()
        self.fence = None
        self.facts = {}
        self.delivery_lock = asyncio.Lock()
        self.owner = uuid.uuid4().hex
        self.ready = asyncio.Event()
        self.heartbeat_task = None
        self.context = ctx
        self.final_text = False
        self.registry = None
        self.children = {}
        self.child_ids = set()

    async def load_work_state(self):
        # Source topic may differ from the delivery target, including on restart.
        from .work_projection import load_work_state
        work = await load_work_state(self.store.db, self.context)
        if plan := self.facts.get("work_plan_ref"):
            work.effort_plan_id = plan
            work.plans = {k: v for k, v in work.plans.items() if k == plan}
            work.batches = {k: v for k, v in work.batches.items() if k in self.facts["batch_refs"]}
        return work

    def track_child(self, job, task):
        self.children[job.job_id] = (job, task)
        self.child_ids.add(job.job_id)
        task.add_done_callback(lambda _: self.job.child_update.set())

    async def cancel_children(self):
        tasks = [task for _, task in self.children.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self.children.clear()

    async def collect_children(self):
        if not self.children:
            return []
        try:
            if not await self.store.transition(self.fence, "waiting_child"):
                raise asyncio.CancelledError()
            self.touch("waiting_child", "waiting_child")
            await asyncio.gather(*(task for _, task in self.children.values()), return_exceptions=True)
            reports = []
            for child, task in self.children.values():
                error = child.error
                if task.cancelled():
                    error = "cancelled"
                elif task.exception():
                    error = str(task.exception())
                report = dict(job_id=child.job_id, status=child.status, error=error, ok=not error)
                if getattr(child, "artifact", None):
                    report.update(child.artifact)
                if hasattr(child, "summary"):
                    report.update(summary=child.summary, artifacts=child.artifacts)
                reports.append(report)
            await self.admitted()
            return reports
        finally:
            await self.cancel_children()

    async def inventory(self):
        if not self.registry:
            return []
        self.facts["artifact_refs"] = await self.registry.run(self.registry.scan)
        return self.registry.overview()

    def touch(self, stage, status="running"):
        if self.ops:
            self.ops.touch(self.job.job_id, status=status, stage=stage, requested_revision=self.job.version,
                           meta_patch=dict(active_step_id=self.fence.active_step_id if self.fence else "",
                                           done_artifacts=len(self.job.sent_msg_ids), total=len(self.job.deliverables)))

    async def waiting(self):
        if not await self.store.transition(self.fence, "waiting_resource"):
            raise asyncio.CancelledError()
        self.touch(self.job.current_tool, "waiting_resource")

    async def admitted(self):
        if not await self.store.transition(self.fence, "running"):
            raise asyncio.CancelledError()
        self.touch(self.job.current_tool)

    def sandbox_options(self):
        return dict(attempt=self.fence.active_attempt,
                    runtime_state_required=self.facts.get("runtime_state_required", False),
                    on_wait=self.waiting, on_admitted=self.admitted)

    async def _heartbeat(self, worker):
        try:
            while True:
                await asyncio.sleep(15)
                f = self.fence
                if not await self.store.heartbeat(f.project_id, f.lease_owner, f.lease_generation):
                    worker.cancel()
                    return
                if self.ops:
                    self.ops.touch(f.project_id)
        except Exception:
            worker.cancel()
            raise

    async def open(self, restored):
        j = self.job
        if not restored:
            ctx = self.context
            await self.store.create_run(j.chat_id, j.sender_id, project_id=j.job_id, thread_id=j.delivery_topic,
                trigger_msg_id=j.msg_id, root_op_id=j.origin_turn_id,
                subjects=getattr(ctx, "project_subjects", ()), origins=getattr(ctx, "project_origins", ()),
                spec=dict(task=j.task, focus=j.focus, deliverables=j.deliverables, reply=j.delivery_reply,
                          runtime_state_required=j.runtime_state_required,
                          source_topic=ctx.thread_id, reply_to_id=ctx.reply_to_id, is_dm=ctx.is_dm))
        self.fence = await self.store.acquire_lease(j.job_id, self.owner)
        if not self.fence:
            raise asyncio.CancelledError()
        self.heartbeat_task = asyncio.create_task(self._heartbeat(asyncio.current_task()))
        row = await self.store.get(j.job_id)
        self.facts = json.loads(row["checkpoint_json"]) or dict(
            version=3, goal=j.task, origin=[j.chat_id, j.msg_id], completed_steps=[], pending_calls=[],
            children=[], artifact_refs=[], workspace_revision=0, runtime_state_required=j.runtime_state_required)
        if restored and self.sandbox:
            await self.sandbox.reset_project(j.job_id)
            done = {step["step_id"] for step in self.facts.get("completed_steps", ()) if step["status"] == "finished"}
            for stage in (self.sandbox.project_root(self.scope) / "staging").iterdir():
                await _disk_call(_clean_stage, stage, stage.name in done)
        if not self.sandbox:
            from .sandbox_repl import SandboxManager
            from pathlib import Path
            self.sandbox = SandboxManager(self.store.db.path.parent, Path(__file__).with_name("sandbox_worker.py"))
        if self.sandbox:
            root = self.sandbox.project_root(self.scope)
            target = ProjectTarget(j.job_id, root / "workspace", root / "artifacts",
                                   root_op_id=j.origin_turn_id, scope=self.scope)
            self.registry = ArtifactRegistry(target, self.facts.get("artifact_refs", ()))
            await self.inventory()
        self.facts.setdefault("children", [])
        self.facts.setdefault("completed_steps", [])
        self.facts.setdefault("workspace_revision", 0)
        self.facts.update(version=3, session_generation=self.fence.lease_generation,
                          resume_mode="replan" if restored else "new")
        j.child_art_job_ids = list(self.facts["children"])
        confirmed = json.loads(row["delivery_json"]).get("confirmed", {})
        j.sent_msg_ids = list(dict.fromkeys(mid for ids in confirmed.values() for mid in ids))
        self.facts["delivery_intents"] = list(dict.fromkeys([*self.facts.get("delivery_intents", ()), *confirmed]))
        j.version = row["requested_revision"]
        j.notes = [dict(n, is_author=n["author_id"] == j.sender_id, read=False)
                   for n in json.loads(row["notes_json"])]
        await self.apply_revision(1 if not restored else max(1, row["applied_revision"]))
        self.touch("ready")
        self.ready.set()

    async def close(self):
        await self.cancel_children()
        self.ready.set()
        if self.heartbeat_task:
            self.heartbeat_task.cancel()
            await asyncio.gather(self.heartbeat_task, return_exceptions=True)
        if self.sandbox and self.fence and self.job.status in ("done", "error", "timeout", "cancelled", "uncertain"):
            row = await self.store.get(self.job.job_id)
            if row and row["lease_generation"] == self.fence.lease_generation:
                await self.sandbox.reset_project(self.job.job_id)

    async def apply_revision(self, revision):
        self.facts["applied_revision"] = revision
        if not await self.store.commit_checkpoint(self.fence, self.facts):
            raise asyncio.CancelledError()

    async def send(self, call):
        from .burst_sender import _extract_sent_msg_id
        from telethon.errors import RPCError
        async with self.delivery_lock:
            if await self.manager._check_chat_allowed(self.context, self.job) is None:
                raise asyncio.CancelledError()
            intent = ("final-" if self.final_text else "send-") + uuid.uuid4().hex
            fence = self.fence
            for state in ("prepared", "sending"):
                if not await self.store.delivery_intent(fence, intent, state, artifacts=delivery_artifacts.get()):
                    row = await self.store.get(fence.project_id)
                    if row and row["requested_revision"] > row["applied_revision"]:
                        raise Replan()
                    raise asyncio.CancelledError()
            try:
                sent = await call()
            except BaseException as exc:
                state = "failed" if isinstance(exc, RPCError) else "uncertain"
                if state == "uncertain":
                    self.job.status = state
                await self.store.delivery_intent(fence, intent, state)
                raise
            ids = []
            for item in sent if isinstance(sent, (list, tuple)) else [sent]:
                mid = (item.get("msg_id") if isinstance(item, dict) else
                       item if type(item) is int else _extract_sent_msg_id(item))
                if mid and mid > 0:
                    ids.append(mid)
            refs = delivery_artifacts.get()
            if not await self.store.delivery_intent(fence, intent, "confirmed" if ids else "uncertain", ids,
                                                    artifacts=refs):
                raise asyncio.CancelledError()
            if not ids:
                self.job.status = "uncertain"
                raise asyncio.CancelledError()
            for ref in refs:
                ref.update(delivered=True, delivered_intent_id=intent, delivered_msg_ids=ids)
            self.job.sent_msg_ids = list(dict.fromkeys(self.job.sent_msg_ids + ids))
            self.facts["delivery_intents"].append(intent)
            from .memory_engine.outcome_window import notify_receipts
            await notify_receipts(self.store.db, self.job.chat_id, ids)
            return sent

    async def group(self, items, execute, results, start, pending, ctx):
        step_id = uuid.uuid4().hex
        ids = [item["tc"]["id"] for item in items]
        self.facts["pending_calls"] = ids + pending
        await self.apply_revision(self.facts["applied_revision"])
        fence = await self.store.start_step(self.fence, step_id)
        if not fence:
            raise Replan()
        self.fence = fence
        if self.registry:
            ctx.output_target = self.registry.target = replace(self.registry.target, step_id=step_id)
        self.touch(items[0]["fn"])
        sandbox = self.sandbox
        stage = sandbox.staging_for(self.scope, step_id) if sandbox else None
        repl = any(i["fn"] in ("python_repl", "video_director") for i in items)
        profile = {"video_director": "media_render_ffmpeg", "browser": "browser_session",
                   "browser_agent": "browser_session"}.get(items[0]["fn"], "remote_api_wait")
        if items[0]["fn"] == "browser_agent" and items[0]["parsed_args"].get("mode") == "background":
            profile = "remote_api_wait"  # BrowserAgentManager admits the child itself.

        async def one(offset, item):
            results[start + offset] = await execute(item, use_sem=len(items) > 1)

        governor = self.manager.governor
        token = None
        committed = False

        async def work():
            nonlocal token
            token = await governor.acquire(profile, on_wait=self.waiting)
            await self.admitted()
            self.touch(items[0]["fn"])
            if stage and repl:
                await _disk_call(_snapshot_step, stage)
            try:
                await asyncio.gather(*(one(i, item) for i, item in enumerate(items)))
                reports = await self.collect_children()
                if reports:
                    results[start] = json.dumps(reports[0] if len(reports) == 1 else reports, ensure_ascii=False)
                if self.registry:
                    await self.inventory()
            finally:
                await self.cancel_children()
            return True

        async def stop(force=False):
            if sandbox and repl:
                await sandbox.stop_attempt(self.scope, fence.active_attempt, force=force)

        try:
            step = ManagedStep(step_id, work(), terminate=stop, force=lambda: stop(True))
            completed = await step.run(self.mailbox)
            for i in range(start, start+len(items)):
                if results[i] is None:
                    results[i] = json.dumps({"status": "interrupted", "step_id": step_id})
            from .flight import fact_text
            summary = dict(calls=[dict(id=cid, tool=item["fn"], preview=fact_text(results[start+i])[:300],
                                       truncated=len(results[start+i]) > 300)
                                  for i, (cid, item) in enumerate(zip(ids, items))],
                           status="finished" if completed else "interrupted")
            self.facts.update(pending_calls=pending, children=list(self.job.child_art_job_ids))
            if repl and completed:
                self.facts["workspace_revision"] += 1
            if not await self.store.commit_step_result(fence, summary, facts=self.facts):
                raise asyncio.CancelledError()
            committed = bool(completed)
            self.fence = replace(fence, active_step_id="")
            self.facts["completed_steps"].append(dict(summary, step_id=step_id, attempt=fence.active_attempt))
        finally:
            try:
                if stage:
                    row = await self.store.get(fence.project_id)
                    # Only the current generation owns rollback. A takeover reconciles orphan stages.
                    if row and row["lease_generation"] == fence.lease_generation:
                        if not committed and repl:
                            await sandbox.reset_session(self.scope)
                        await _disk_call(_clean_stage, stage, committed)
                        if not committed and self.registry:
                            self.registry = ArtifactRegistry(self.registry.target, self.facts.get("artifact_refs", ()))
            finally:
                if token is not None:
                    await governor.release(token)
        self.touch("step_finished")


class AnalysisJobManager:
    """Control adapter over the existing analysis_jobs command and single consumer."""
    async def execute(self, ctx, args):
        from . import analysis_jobs
        action = args["action"]
        if not ctx.jobs_enabled or ctx.trigger_kind != "direct":
            raise PermissionError("Analysis unavailable")
        if action == "list":
            rows = await analysis_jobs.rows(ctx.db, """SELECT id,stage,updated FROM analysis_jobs
                WHERE chat_id=? AND (actor=? OR ?) ORDER BY updated DESC""",
                ctx.chat_id, ctx.sender_id, int(ctx.is_owner))
            return dict(ok=True, jobs=rows)
        params = dict(args, action="amend" if action == "note" else action)
        if action == "note":
            params["instructions"] = args.get("note")
        if action == "start":
            params["instructions"] = args.get("task", "")
        answer = json.loads(await analysis_jobs.command(ctx, params))
        return {"ok": True, **answer, "job_id": str(answer.get("id", ""))}


def _change_pause(job, action):
    if action == "pause" and job.pause_gate is None:
        job.pause_gate = asyncio.Event()
    elif action == "resume" and job.pause_gate is not None:
        job.pause_gate.set()
        job.pause_gate = None
    else:
        return dict(ok=False, status=job.to_dict()["status"])
    return dict(ok=True, job_id=job.job_id, status=job.to_dict()["status"])


class OperationController:
    """Route explicit operation IDs to their owning manager, preserving its ACL."""
    def __init__(self, manager):
        self.manager = manager
        self.analysis = AnalysisJobManager()

    async def execute(self, ctx, args):
        from .background_tasks import _legacy_tool
        from .tool_domains import browser_agent

        manager = self.manager
        action = str(args.get("action") or "status").strip().lower()
        art_jid = str(args.get("art_job_id") or "").strip()
        jid = str(args.get("job_id") or "").strip()
        kind = args.get("kind", "project")
        if kind == "project" and art_jid and not jid:
            kind = "art"
        if kind == "art" and not jid and art_jid:
            jid = art_jid
        store = getattr(manager, "store", None)
        if "handoff" in args:
            if action != "start" or kind != "project" or manager is None:
                return dict(ok=False, error="invalid_handoff_target")
            from .project_handoff import start_handoff
            return await start_handoff(ctx, manager, args)
        if kind != "project" and not getattr(ctx, "bg_tasks_enabled", False):
            return dict(ok=False, error="unavailable")
        if kind == "analysis":
            return await self.analysis.execute(ctx, args)
        if kind == "browser":
            if not ctx.browser_enabled or not ctx.browser_agent:
                return dict(ok=False, error="unavailable")
            if action in ("note", "pause", "resume"):
                job = next((j for j in ctx.browser_agent.scoped(ctx) if j.job_id == jid), None)
                if not job or job.status != "running":
                    return dict(ok=False, error="not_running")
                if action == "note":
                    text = str(args.get("note") or "").strip()
                    if text:
                        job.notes.append(text)
                    return dict(ok=bool(text), job_id=jid, pending_notes=len(job.notes))
                return _change_pause(job, action)
            params = dict(args, action={"start": "run", "list": "status"}.get(action, action), mode="background")
            from .tools import ToolExecutor
            return json.loads(await browser_agent.execute(ctx, params, executor=ToolExecutor(ctx)))
        if kind == "art":
            if not ctx.art:
                return dict(ok=False, error="unavailable")
            if action in ("pause", "resume"):
                job = next((j for j in ctx.art.jobs if j.job_id == jid and j.chat_id == ctx.chat_id
                            and (ctx.is_owner or ctx.sender_id == j.user_id)), None)
                if not job or job.status not in ("queued", "running", "qa_repair", "clarification_edit"):
                    return dict(ok=False, error="not_running")
                answer = _change_pause(job, action)
                if answer["ok"] and ctx.ops:
                    ctx.ops.touch(jid, status=answer["status"])
                return answer
            if action == "start":
                from .tools import ToolExecutor
                outcome = await ToolExecutor(ctx).execute_outcome("generate_art", {"prompt": args.get("task", "")})
                return dict(ok=outcome.ok, result=outcome.display_out, children=ctx.spawned_art_job_ids)
            if action in ("status", "list"):
                return dict(ok=True, jobs=[j.to_dict() for j in ctx.art.jobs if j.chat_id == ctx.chat_id
                    and (not jid or j.job_id == jid) and (ctx.is_owner or j.user_id == ctx.sender_id)])
            if action == "note" and jid:
                return ctx.art.attach_clarification_to_active_job(ctx.chat_id, args.get("note", ""),
                    user_id=ctx.sender_id, target_job_id=jid, is_owner=ctx.is_owner) or dict(ok=False)
            if action == "cancel":
                return await ctx.art.cancel_job(ctx.chat_id, jid, actor_id=ctx.sender_id, is_owner=ctx.is_owner)
            return dict(ok=False, error="unsupported_action", action=action, kind=kind)
        if kind != "project":
            return dict(ok=False, error="unknown_kind")
        if action == "start":
            result = json.loads(await _legacy_tool(ctx, args))
            if result.get("ok"):
                runtime = manager._jobs[result["job_id"]].runtime
                if runtime:
                    await runtime.ready.wait()
                    if not runtime.fence:
                        return dict(ok=False, error="project_not_acquired")
            return result
        if action in ("list", "status"):
            result = json.loads(await _legacy_tool(ctx, dict(args, action="status")))
            if store:
                jobs = {j["job_id"]: j for j in result["jobs"]}
                async with store.db.conn.execute(
                    """SELECT project_id,state,active_step_id,active_attempt,requested_revision,applied_revision
                       FROM project_runs WHERE chat_id=? AND (?='' OR project_id=?) ORDER BY updated_at DESC""",
                    (ctx.chat_id, jid, jid)) as cur:
                    for row in await cur.fetchall():
                        entry = jobs.setdefault(row[0], dict(job_id=row[0], status=row[1]))
                        entry.update(dict(row))
                result["jobs"] = list(jobs.values())
            return result
        if action == "note" and not jid and manager:
            candidates = [j.job_id for j in manager._jobs.values()
                          if j.chat_id == ctx.chat_id and j.status in ("running", "delivering")]
            if len(candidates) == 1:
                jid = candidates[0]
        row = await store.get(jid) if store and jid else None
        if not row:
            return json.loads(await _legacy_tool(ctx, args))
        if row["chat_id"] != ctx.chat_id:
            return dict(ok=False, error="not_found")
        job = manager._jobs.get(jid)
        authorized = ctx.is_owner or ctx.sender_id == row["requester_id"]
        if action == "note":
            timing = args.get("delivery_timing", "after_current_step")
            text = str(args.get("note") or args.get("task") or "").strip()
            target = str(args.get("art_job_id") or "")
            if not text or len(text) > 1200 or (target and (not job or target not in job.child_art_job_ids)):
                return dict(ok=False, error="invalid_note_or_child")
            if not authorized and timing == "interrupt_current_step":
                return dict(ok=False, error="permission_denied")
            msg = await ctx.db.get_message_by_id(ctx.chat_id, ctx.msg_id)
            note = await store.append_note(jid, text, source_msg_id=ctx.msg_id,
                content_rev=(msg or {}).get("content_rev", 1), author_id=ctx.sender_id,
                author_name=ctx.sender_name, delivery_timing=timing,
                expected_step_id=args.get("expected_step_id", ""), art_job_id=target)
            if not note:
                return dict(ok=False, status=row["state"])
            forwarded = []
            if job and not target and len(job.child_art_job_ids) == 1:
                target = job.child_art_job_ids[0]
            if job and not note.get("duplicate"):
                job.version = max(job.version, note["version"])
                entry = dict(note, is_author=ctx.sender_id == row["requester_id"], is_owner=ctx.is_owner, read=False)
                job.notes.append(entry)
                job.notes.sort(key=lambda n: n["version"])
                job.child_update.set()
                if note["interrupt"] and job.runtime:
                    job.runtime.mailbox.post(note)
                if authorized and target and ctx.art:
                    result = ctx.art.attach_clarification_to_active_job(ctx.chat_id, text,
                        user_id=ctx.sender_id, target_job_id=target, is_owner=ctx.is_owner)
                    if result and not result.get("denied") and result.get("ok", True):
                        forwarded.append(result)
                        entry["forwarded"] = True
            return dict(ok=True, job_id=jid, status=row["state"], queued_for_worker=True,
                        forwarded_to_child_art_jobs=forwarded, **note)
        if not authorized:
            return dict(ok=False, error="permission_denied")
        if action == "resume":
            ok = await store.resume(jid)
            if ok:
                await manager.restore(await store.get(jid))
        elif action in ("cancel", "pause"):
            ok = await (store.request_cancel(jid) if action == "cancel" else store.pause(jid))
            if ok and job:
                job.status = "cancelled" if action == "cancel" else "paused"
                task = job._asyncio_task
                if task and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                if job.runtime:
                    job.runtime.touch(job.status, job.status)
            if ok and action == "cancel":
                ctx.managed_own_work = True
        else:
            return dict(ok=False, error="unknown_action")
        updated = await store.get(jid)
        return dict(ok=ok, job_id=jid, status=updated["state"] if updated else "erased")
