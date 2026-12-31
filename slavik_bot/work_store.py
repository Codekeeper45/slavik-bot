"""Scoped SQLite persistence shared by interactive turns, Shadow and project workers."""
from __future__ import annotations

import json
import time
import uuid

from .project_store import ProjectStore
from .work_sources import index_work, inherit, track
from .work_state import ACTIVE_IDLE_TTL, ACTIVE_ITEMS_IDLE_TTL, WORK_TTL, WorkScope, WorkState, plan_idle_ttl, plan_patch

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_plans (
 plan_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL, actor_id INTEGER NOT NULL,
 origin_turn_id TEXT NOT NULL, origin_msg_id INTEGER NOT NULL, proposal_msg_id INTEGER,
 revision INTEGER NOT NULL, state TEXT NOT NULL, plan_json TEXT NOT NULL, privacy_scope_json TEXT NOT NULL,
 project_id TEXT, next_reasoning_effort TEXT NOT NULL DEFAULT '', resume_effort TEXT NOT NULL DEFAULT '',
 created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL
);
CREATE INDEX IF NOT EXISTS idx_work_plan_scope ON work_plans(chat_id,topic_id,actor_id,state,updated_at);
CREATE TABLE IF NOT EXISTS work_batches (
 batch_id TEXT PRIMARY KEY, plan_id TEXT NOT NULL, chat_id INTEGER NOT NULL, topic_id INTEGER NOT NULL,
 actor_id INTEGER NOT NULL, revision INTEGER NOT NULL, manifest_json TEXT NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_work_batch_scope ON work_batches(chat_id,topic_id,actor_id,plan_id,updated_at);
"""

_SCOPE = "chat_id=? AND topic_id=? AND actor_id=?"
_PLAN = (
    _SCOPE
    + " AND privacy_scope_json=? AND (expires_at IS NULL OR expires_at>?)"
    + " AND (state!='active' OR updated_at>(CASE WHEN COALESCE(json_array_length(plan_json,'$.items'),0)>0 THEN ? ELSE ? END))"
)
_BATCH = _SCOPE + f""" AND ((plan_id='' AND updated_at>?) OR plan_id IN
    (SELECT plan_id FROM work_plans WHERE {_PLAN}))"""


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def unpack(row):
    plan = dict(row)
    plan.pop("privacy_scope_json")
    plan.update(json.loads(plan.pop("plan_json")))
    plan.setdefault("plan_effort", "")
    return plan


async def prune_work_locked(conn, now):
    await conn.execute("""DELETE FROM work_plans WHERE expires_at<=? AND NOT EXISTS
        (SELECT 1 FROM project_runs p WHERE p.project_id=work_plans.project_id AND
        p.state NOT IN ('cancelled','completed','failed','uncertain'))""", (now,))
    await conn.execute(
        """DELETE FROM work_batches WHERE (plan_id='' AND updated_at<=?)
           OR (plan_id!='' AND plan_id NOT IN (SELECT plan_id FROM work_plans))""", (now - WORK_TTL,))


    await conn.execute("""UPDATE outcome_candidates SET state='invalidated' WHERE expires_at<=?
        AND state IN ('observed','pending_extraction')""", (now,))
    await conn.execute("DELETE FROM outcome_candidates WHERE expires_at<?", (now-WORK_TTL,))
    for kind, table, key in (("candidate","outcome_candidates","candidate_id"), ("plan","work_plans","plan_id"),
                             ("batch","work_batches","batch_id"), ("research","research_steps","id")):
        await conn.execute(f"""DELETE FROM work_sources WHERE object_type=? AND NOT EXISTS
            (SELECT 1 FROM {table} WHERE {key}=work_sources.object_id)""", (kind,))


class WorkStore:
    def __init__(self, db, scope):
        self.db, self.scope = db, scope

    def plan_params(self, now):
        return (*self.scope.key, self.scope.privacy, now, now - ACTIVE_ITEMS_IDLE_TTL, now - ACTIVE_IDLE_TTL)

    def batch_params(self, now):
        return (*self.scope.key, now - WORK_TTL, *self.plan_params(now))

    async def snapshot(self):
        state = track(self.db, WorkState(self.scope))
        now = time.time()
        if not self.scope.actor_id or not self.scope.chat_id:
            return state
        reader = self.db.ro_conn
        rows = await reader.execute_fetchall(
            f"SELECT * FROM work_plans WHERE {_PLAN} AND state NOT IN ('completed','cancelled') ORDER BY updated_at DESC",
            self.plan_params(now))
        for row in rows:
            state.remember_plan(unpack(row))
        # Do not materialize 1..N records or their metrics in the prompt path.
        rows = await reader.execute_fetchall(
            f"""SELECT batch_id,plan_id,revision,updated_at,json_extract(manifest_json,'$.summary') AS summary
                FROM work_batches WHERE {_BATCH} ORDER BY updated_at DESC""",
            self.batch_params(now))
        for row in rows:
            if not row["plan_id"] or row["plan_id"] in state.plans:
                batch = dict(row)
                batch.update(json.loads(batch.pop("summary")))
                state.batches[row["batch_id"]] = batch
        return state

    async def read(self, pid):
        if not isinstance(pid, str) or not pid:
            raise ValueError("missing_plan_id")
        rows = await self.db.ro_conn.execute_fetchall(
            f"SELECT * FROM work_plans WHERE plan_id=? AND {_PLAN}", (pid, *self.plan_params(time.time())))
        if not rows:
            raise ValueError("plan_not_found")
        return unpack(rows[0])

    async def save(self, ctx, args):
        if self.scope != WorkScope.of(ctx):
            raise ValueError("work_scope_unavailable")
        create = args["action"] == "create"
        if create and ("plan_id" in args or "expected_revision" in args):
            raise ValueError("unexpected_create_revision_or_id")
        closing = args["action"] == "close"
        pid = args.get("plan_id")
        runtime = getattr(ctx, "project_runtime", None)
        runtime_pid = getattr(getattr(runtime, "fence", None), "project_id", None) if runtime else None
        implicit = closing and "plan_id" not in args
        if implicit:
            if runtime_pid:
                rows = await self.db.ro_conn.execute_fetchall(
                    f"SELECT * FROM work_plans WHERE {_PLAN} AND state='delegated' AND project_id=? LIMIT 2",
                    (*self.plan_params(time.time()), runtime_pid))
            else:
                rows = await self.db.ro_conn.execute_fetchall(
                    f"SELECT * FROM work_plans WHERE {_PLAN} AND state='active' LIMIT 2",
                    self.plan_params(time.time()))
            if len(rows) != 1:
                raise ValueError("ambiguous_plan" if rows else "plan_not_found")
            old = unpack(rows[0])
        else:
            old = None if create else await self.read(pid)
        if old:
            is_delegated = bool(old.get("project_id")) or old.get("state") == "delegated"
            if is_delegated:
                if not runtime_pid or (old.get("project_id") and old["project_id"] != runtime_pid):
                    raise ValueError("plan_delegated")
            rev = args.get("expected_revision", old["revision"] if closing else None)
            if type(rev) is not int or rev != old["revision"]:
                raise ValueError(f"revision_conflict current_revision={old['revision']}")
        data = plan_patch(args, old)
        # Only native work references have a resolver in W1.2. Opaque external
        # references are claims, never used here as proof of a file or delivery.
        work_refs = {r for item in args.get("items", []) for r in item.get("refs", []) if r.startswith(("B-", "W-"))}
        if work_refs:
            now = time.time()
            found = await self.db.ro_conn.execute_fetchall(
                f"""WITH requested AS (SELECT value FROM json_each(?))
                    SELECT batch_id FROM work_batches WHERE batch_id IN requested AND {_BATCH}
                    UNION SELECT plan_id FROM work_plans WHERE plan_id IN requested AND {_PLAN}""",
                (encode(list(work_refs)), *self.batch_params(now), *self.plan_params(now)))
            if len(found) != len(work_refs):
                raise ValueError("work_ref_not_found")
        packed = encode(dict(goal=data["goal"], items=data["items"], plan_effort=data["plan_effort"]))
        pid = old["plan_id"] if old else "W-" + uuid.uuid4().hex[:16]
        new_work_revision = None
        async with ProjectStore(self.db).write() as conn:
            now = time.time()
            if implicit:
                if runtime_pid:
                    matches = await conn.execute_fetchall(
                        f"SELECT plan_id FROM work_plans WHERE {_PLAN} AND state='delegated' AND project_id=? LIMIT 2",
                        (*self.plan_params(now), runtime_pid))
                else:
                    matches = await conn.execute_fetchall(
                        f"SELECT plan_id FROM work_plans WHERE {_PLAN} AND state='active' LIMIT 2",
                        self.plan_params(now))
                if len(matches) != 1 or matches[0][0] != pid:
                    raise ValueError("ambiguous_plan" if len(matches) > 1 else "revision_conflict")
            ttl = plan_idle_ttl(data)
            fields = (data["state"], packed, data["next_reasoning_effort"], data["resume_effort"], now, now + ttl)
            if create:
                cursor = await conn.execute(
                    """INSERT INTO work_plans(plan_id,chat_id,topic_id,actor_id,origin_turn_id,origin_msg_id,
                       privacy_scope_json,created_at,revision,state,plan_json,next_reasoning_effort,resume_effort,
                       updated_at,expires_at) VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?,?,?) RETURNING *""",
                    (pid, *self.scope.key, ctx.turn_id, ctx.msg_id, self.scope.privacy, now, *fields))
            else:
                cursor = await conn.execute(
                    f"""UPDATE work_plans SET state=?,plan_json=?,next_reasoning_effort=?,resume_effort=?,
                        updated_at=?,expires_at=?,revision=revision+1,
                        proposal_msg_id=CASE WHEN ?='awaiting_confirmation' THEN proposal_msg_id END
                        WHERE plan_id=? AND revision=? AND {_PLAN} RETURNING *""",
                    (*fields, data["state"], pid, rev, *self.plan_params(now)))
            row = await cursor.fetchone()
            await cursor.close()
            if not row:
                raise ValueError("revision_conflict")
            if runtime and old and old["project_id"]:
                if not await runtime.store._cas(conn, runtime.fence, "heartbeat_at=?", (now,)):
                    raise ValueError("inactive_project")
                new_work_revision = row["revision"]
            refs = [ref for item in data["items"] for ref in item.get("refs", ())]
            await index_work(conn, ctx, "plan", pid, self.scope, refs)
        if runtime and new_work_revision is not None:
            runtime.facts["work_revision"] = new_work_revision
        return unpack(row)

    async def bind_proposal(self, pid, revision, mid):
        if type(mid) is not int or mid <= 0:
            raise ValueError("invalid_proposal_msg_id")
        async with self.db._write_lock:
            now = time.time()
            cur = await self.db.conn.execute(
                f"""UPDATE work_plans SET proposal_msg_id=?,revision=revision+1,updated_at=?
                    WHERE plan_id=? AND revision=? AND state='awaiting_confirmation' AND {_PLAN}""",
                (mid, now, pid, revision, *self.plan_params(now)))
            await self.db.conn.commit()
            return cur.rowcount == 1

    async def batch(self, bid):
        if not isinstance(bid, str) or not bid:
            raise ValueError("missing_batch_id")
        rows = await self.db.ro_conn.execute_fetchall(
            f"SELECT * FROM work_batches WHERE batch_id=? AND {_BATCH}", (bid, *self.batch_params(time.time())))
        if not rows:
            raise ValueError("batch_not_found")
        return dict(rows[0])

    async def save_batch(self, bid, pid, revision, manifest, ctx=None):
        payload = encode(manifest)
        async with ProjectStore(self.db).write() as conn:
            now = time.time()
            if not revision:
                cur = await conn.execute(
                    f"""INSERT INTO work_batches(batch_id,plan_id,chat_id,topic_id,actor_id,revision,manifest_json,updated_at)
                        SELECT ?,?,?,?,?,1,?,? WHERE ?='' OR EXISTS
                        (SELECT 1 FROM work_plans WHERE plan_id=? AND {_PLAN})""",
                    (bid, pid, *self.scope.key, payload, now, pid, pid, *self.plan_params(now)))
            else:
                cur = await conn.execute(
                    f"""UPDATE work_batches SET manifest_json=?,revision=revision+1,updated_at=?
                        WHERE batch_id=? AND revision=? AND {_BATCH}""",
                    (payload, now, bid, revision, *self.batch_params(now)))
            if not cur.rowcount:
                raise ValueError("revision_conflict" if revision else "plan_not_found")
            refs = [r for i in manifest["items"] for r in i["input_refs"] + i["output_refs"]]
            await index_work(conn, ctx, "batch", bid, self.scope, refs)
            if pid:
                await inherit(conn, "batch", bid, "plan", pid)
                await inherit(conn, "plan", pid, "batch", bid)
        return now
