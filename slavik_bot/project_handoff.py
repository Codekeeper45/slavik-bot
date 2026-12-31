"""Warm project start. No worker can lease a transfer before the final transaction."""
from __future__ import annotations

import asyncio
import weakref
import json
import os
import shutil
import time
import uuid

from .project_store import checkpoint_json, encode
from .sandbox_repl import SandboxScope
from .work_sources import context_sources, inherit, link, regular_file, fingerprint
from .work_state import WORK_TTL, WorkScope, plan_live, refs
from .work_store import unpack


def _copy(root, rows):
    stage = root / "staging" / "handoff"
    stage.mkdir(mode=0o700)
    for row in rows:
        dest = stage / row["path"].removeprefix("/workspace/")
        with regular_file(row["root"], row["path"]) as (src, _, _):
            dest.parent.mkdir(parents=True, exist_ok=True)
            if os.fstat(src.fileno()).st_size != row["bytes"]:
                raise ValueError("artifact_changed")
            with dest.open("xb") as out:
                remaining = row["bytes"]
                while remaining:
                    chunk = src.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("artifact_changed")
                    remaining -= out.write(chunk)
                if src.read(1):
                    raise ValueError("artifact_changed")
        if fingerprint(stage, row["path"]) != (row["sha256"], row["bytes"]):
            raise ValueError("artifact_changed")
    stage.chmod(0o777)
    os.replace(stage, root / "workspace")


async def _epochs(conn, pid):
    return [tuple(r) for r in await conn.execute_fetchall("""
        SELECT s.source_chat_id,s.source_msg_id,s.content_rev,s.subject_id,
            coalesce(g.epoch,0),coalesce(c.epoch,0),coalesce(m.content_rev,0),m.availability
        FROM work_sources s
        LEFT JOIN memory_epochs g ON g.chat_id=0 AND g.user_id=s.subject_id
        LEFT JOIN memory_epochs c ON c.chat_id=s.source_chat_id AND c.user_id=s.subject_id
        LEFT JOIN memory_source_state m ON m.chat_id=s.source_chat_id AND m.msg_id=s.source_msg_id
        WHERE object_type='project' AND object_id=? ORDER BY 1,2,3,4""", (pid,))]


async def _transfer(ctx, store, spec, request):
    scope = WorkScope.of(ctx)
    if not isinstance(request, dict) or request.keys() - {
            "plan_id", "expected_revision", "artifact_refs", "research_refs", "batch_refs"}:
        raise ValueError("invalid_handoff")
    plan, rev = request.get("plan_id"), request.get("expected_revision")
    if not isinstance(plan, str) or type(rev) is not int:
        raise ValueError("invalid_revision")
    artifacts, research, batches = (list(dict.fromkeys(refs(request.get(k, []))))
                                    for k in ("artifact_refs", "research_refs", "batch_refs"))
    key = (*scope.key, plan, rev)
    pid, hid = "bg_" + uuid.uuid4().hex, "H-" + uuid.uuid4().hex
    files, boundaries, versions = [], [], {}
    now = time.time()
    async with store.write() as conn:
        existing = await conn.execute_fetchall("""SELECT project_id,state,manifest_json FROM project_handoffs
            WHERE chat_id=? AND topic_id=? AND actor_id=? AND plan_id=? AND plan_revision=?""", key)
        if existing:
            old_pid, state, payload = existing[0]
            if state == "committed":
                return dict(json.loads(payload), replayed=True)
            if state != "aborted":
                raise ValueError("handoff_in_progress")
            await conn.execute("DELETE FROM project_handoffs WHERE project_id=?", (old_pid,))
        found = await conn.execute_fetchall("""SELECT * FROM work_plans WHERE chat_id=? AND topic_id=?
            AND actor_id=? AND plan_id=? AND revision=? AND privacy_scope_json=? AND
            (expires_at IS NULL OR expires_at>?) AND state NOT IN ('cancelled','completed','delegated')""",
            (*key, scope.privacy, now))
        if not found:
            raise ValueError("plan_not_found_or_revision_conflict")
        current = unpack(found[0])
        if not plan_live(current, now):
            raise ValueError("plan_not_found_or_revision_conflict")
        await link(conn, "project", pid, context_sources(ctx))
        await inherit(conn, "project", pid, "plan", plan)
        if artifacts and (not ctx.sandbox or not ctx.chat.get("allow_sandbox", 1)
                          or ctx.chat.get("sandbox_owner_only") and not ctx.is_owner):
            raise ValueError("sandbox_unavailable")
        for aid in artifacts:
            rows = await conn.execute_fetchall("""SELECT * FROM work_artifacts WHERE chat_id=? AND topic_id=?
                AND actor_id=? AND artifact_id=? AND project_id='' AND root=? AND EXISTS
                (SELECT 1 FROM work_sources WHERE object_type='artifact' AND object_id=?)""",
                (*scope.key, aid, str(ctx.sandbox.workspace_location(ctx.chat_id, is_owner=ctx.is_owner)), aid))
            if not rows:
                raise ValueError("artifact_not_found")
            files.append(dict(rows[0]))
            await inherit(conn, "project", pid, "artifact", aid)
        for bid in batches:
            rows = await conn.execute_fetchall("""SELECT revision FROM work_batches WHERE chat_id=? AND topic_id=?
                AND actor_id=? AND batch_id=? AND plan_id IN ('',?)""", (*scope.key, bid, plan))
            if not rows:
                raise ValueError("batch_not_found")
            versions[bid] = rows[0][0]
            await inherit(conn, "project", pid, "batch", bid)
        for ref in research:
            if not ref.startswith("R-") or not ref[2:].isdigit():
                raise ValueError("invalid_research_ref")
            steps = await conn.execute_fetchall("""SELECT id FROM research_steps WHERE chat_id=? AND topic=?
                AND actor=? AND rid=? AND ts>? ORDER BY id""", (*scope.key, int(ref[2:]), now-172800))
            if not steps:
                raise ValueError("research_not_found")
            boundaries.append(dict(ref=ref, through_step_id=steps[-1][0]))
            for step in steps:
                await inherit(conn, "project", pid, "research", str(step[0]))
        epochs = await _epochs(conn, pid)
        if any(a == "erased" or r and actual and r != actual for _, _, r, _, _, _, actual, a in epochs):
            raise ValueError("stale_source")
        await conn.execute("""INSERT INTO project_handoffs VALUES(?,?,?,?,?,?,?,?,'preparing','{}',?,NULL)""",
                           (hid, pid, *key, ctx.turn_id, now))
    root = None
    try:
        if files:
            root = ctx.sandbox.project_root(SandboxScope(ctx.chat_id, ctx.sender_id, ctx.is_owner, "project", pid))
            copy = asyncio.create_task(asyncio.to_thread(_copy, root, files))
            try:
                await asyncio.shield(copy)
            except asyncio.CancelledError:
                await asyncio.gather(copy, return_exceptions=True)
                raise
        async with store.write() as conn:
            await conn.execute("UPDATE project_handoffs SET state='staged' WHERE transfer_id=? AND state='preparing'", (hid,))
        for row in files:
            if await asyncio.to_thread(fingerprint, row["root"], row["path"]) != (row["sha256"], row["bytes"]):
                raise ValueError("artifact_changed")
        async with store.write() as conn:
            if await _epochs(conn, pid) != epochs:
                raise ValueError("source_erased_or_changed")
            for boundary in boundaries:
                if not await conn.execute_fetchall("SELECT 1 FROM research_steps WHERE id=?",
                                                   (boundary["through_step_id"],)):
                    raise ValueError("research_revoked")
            for bid, version in versions.items():
                if not await conn.execute_fetchall("SELECT 1 FROM work_batches WHERE batch_id=? AND revision=?", (bid,version)):
                    raise ValueError("batch_revision_conflict")
            now = time.time()
            updated = await conn.execute_fetchall("""UPDATE work_plans SET state='delegated',project_id=?,
                revision=revision+1,updated_at=?,expires_at=? WHERE chat_id=? AND topic_id=? AND actor_id=? AND plan_id=?
                AND revision=? AND (expires_at IS NULL OR expires_at>?) RETURNING *""", (pid, now, now + WORK_TTL, *key, now))
            if not updated:
                raise ValueError("revision_conflict")
            privacy = dict(subjects={}, origins=[])
            await store._extend_scope(conn, ctx.chat_id, privacy, {r[3] for r in epochs},
                                      {r[:3] for r in epochs if r[1]})
            await inherit(conn, "plan", plan, "project", pid)
            previous = [r[0] for r in await conn.execute_fetchall("""SELECT DISTINCT delivery_group_id
                FROM delivery_receipts WHERE chat_id=? AND requester_id=? AND turn_id=? AND delivery_group_id!=''""",
                (ctx.chat_id,ctx.sender_id,ctx.turn_id))]
            imported = [dict(artifact_id=r["artifact_id"], container_path=r["path"],
                             rel_path=r["path"][11:], sha256=r["sha256"], bytes=r["bytes"],
                             kind="file", role=r["role"], producer="handoff", delivered=False,
                             delivered_msg_ids=[], delivered_intent_id="") for r in files]
            facts = dict(work_plan_ref=plan, work_revision=rev+1, handoff_ref=hid, batch_refs=batches,
                         artifact_refs=imported, research_refs=boundaries, delivery_intents=previous,
                         completed_steps=[], pending_calls=[], runtime_state_required=spec["runtime_state_required"])
            if boundaries:
                facts["research_ref"] = boundaries[-1]["ref"]
            await conn.execute("""INSERT INTO project_runs(project_id,chat_id,thread_id,requester_id,trigger_msg_id,
                root_op_id,state,spec_json,privacy_scope_json,checkpoint_json,artifacts_json,created_at,updated_at)
                VALUES(?,?,?,?,?,?,'queued',?,?,?,?,?,?)""",
                (pid, ctx.chat_id, ctx.delivery_topic or 0, ctx.sender_id, ctx.msg_id, ctx.turn_id,
                 encode(spec), encode(privacy), checkpoint_json(facts), encode(dict(refs=imported)), now, now))
            result = dict(ok=True, status="accepted", project_id=pid, job_id=pid, handoff_ref=hid,
                          plan_revision=rev+1, imported_artifacts=artifacts, previous_deliveries=previous,
                          research_refs=boundaries, batch_refs=batches, replayed=False,
                          transferred_items=[i["id"] for i in current["items"] if i["status"] not in ("done","cancelled")])
            cur = await conn.execute("""UPDATE project_handoffs SET state='committed',manifest_json=?,committed_at=?
                WHERE transfer_id=? AND state='staged'""", (encode(result), now, hid))
            if cur.rowcount != 1:
                raise ValueError("handoff_revoked")
    except BaseException:
        async with store.write() as conn:
            await conn.execute("UPDATE project_handoffs SET state='aborted' WHERE transfer_id=? AND state!='committed'", (hid,))
            if not await store.get(pid):
                await conn.execute("DELETE FROM work_sources WHERE object_type='project' AND object_id=?", (pid,))
            else:
                root = None
        if root:
            await asyncio.to_thread(shutil.rmtree, root, True)
        raise
    if ctx.work_state:
        ctx.work_state.remember_plan(unpack(updated[0]), written=True)
    return result


async def start_handoff(ctx, manager, args):
    task = str(args.get("task") or "").strip()
    if not task or not getattr(ctx, "bg_tasks_enabled", False) or manager is not ctx.bg_tasks:
        return dict(ok=False, error="handoff_unavailable")
    if not isinstance(args.get("deliverables", []), list) or not all(
            isinstance(item, str) for item in args.get("deliverables", [])):
        return dict(ok=False, error="invalid_deliverables")
    if not manager.store:
        manager.bind(ctx.db)
    spec = dict(task=task, focus=args.get("focus") or "auto", deliverables=args.get("deliverables") or [],
                runtime_state_required=args.get("runtime_state_required") is True, source_topic=ctx.thread_id,
                reply=ctx.delivery_reply or ctx.msg_id, reply_to_id=ctx.reply_to_id, is_dm=ctx.is_dm)
    try:
        checkpoint_json(dict(goal=spec))
        locks = ctx.db.__dict__.setdefault("_transfer_locks", weakref.WeakValueDictionary())
        lock_key = WorkScope.of(ctx).key
        lock = locks.setdefault(lock_key, asyncio.Lock())
        async with lock:
            result = await _transfer(ctx, manager.store, spec, args["handoff"])
    except (OSError, TypeError, ValueError) as exc:
        return dict(ok=False, error=str(exc) if not isinstance(exc, OSError) else "artifact_io_failed")
    if not result["replayed"]:
        pid = result["project_id"]
        started = manager.spawn(ctx, task=task, focus=spec["focus"], deliverables=spec["deliverables"],
                                restored_id=pid, runtime_state_required=spec["runtime_state_required"])
        if started["ok"]:
            runtime = manager._jobs[pid].runtime
            await runtime.ready.wait()
            result["runtime_state"] = "acquired" if runtime.fence else "queued"
        else:
            result["runtime_state"] = "queued"
    ctx.non_control_work_in_turn = True
    return result


async def recover_transfers(store, sandbox):
    """A single bot owns this DB. After restart no live copy owns old reservations."""
    stale = []
    async with store.write() as conn:
        rows = await conn.execute_fetchall("""
            SELECT chat_id,topic_id,actor_id,project_id FROM project_handoffs h
            WHERE state IN ('preparing','staged')
              AND NOT EXISTS (SELECT 1 FROM project_runs p WHERE p.project_id=h.project_id)""")
        locks = getattr(store.db, "_transfer_locks", {})
        for cid, topic, uid, pid in rows:
            lock = locks.get((cid, topic, uid))
            if lock and lock.locked():
                continue
            await conn.execute("UPDATE project_handoffs SET state='aborted' WHERE project_id=?", (pid,))
            await conn.execute("DELETE FROM work_sources WHERE object_type='project' AND object_id=?", (pid,))
            stale.append(SandboxScope(cid, uid, False, "project", pid))
    if sandbox:
        for scope in stale:
            root = sandbox.project_root(scope, create=False)
            await asyncio.to_thread(shutil.rmtree, root, True)
