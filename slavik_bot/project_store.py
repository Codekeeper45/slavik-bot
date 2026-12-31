"""SQLite authority for project revisions, worker fencing and delivery receipts."""
from __future__ import annotations

import json
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

from .flight import contains_private_payload, save_receipts


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def safe_id(value: str) -> str:
    if not value or not value.isascii() or not all(c.isalnum() or c in "_-" for c in value):
        raise ValueError("Invalid project or step identifier")
    return value


@dataclass(frozen=True, slots=True)
class Fence:
    project_id: str
    lease_owner: str
    lease_generation: int
    active_step_id: str = ""
    active_attempt: int = 0

    def params(self):
        return (self.project_id, self.lease_owner, self.lease_generation,
                self.active_step_id, self.active_attempt)


CAS = """project_id=? AND lease_owner=? AND lease_generation=? AND active_step_id=?
         AND active_attempt=? AND lease_until>? AND cancel_requested_at IS NULL
         AND state IN ('running','waiting_resource','waiting_child','delivering')"""
CHECKPOINT_FIELDS = frozenset((
    "version", "goal", "origin", "applied_revision", "completed_steps", "pending_calls",
    "children", "artifact_refs", "delivery_intents", "workspace_revision", "session_generation",
    "resume_mode", "runtime_state_required",
    "work_plan_ref", "work_revision", "handoff_ref", "batch_refs", "research_refs",
    "research_ref", "visual_refs", "selected_artifacts", "visual_facts",
))


def checkpoint_json(facts):
    def verify(value):
        if isinstance(value, dict):
            if any(str(k).lower() in {"is_owner", "is_owner_verified", "tool_context", "permissions"}
                   or contains_private_payload(str(k)) for k in value):
                raise ValueError("Authority is not resumable")
            for child in value.values():
                verify(child)
        elif isinstance(value, str) and contains_private_payload(value):
            raise ValueError("Private payload is not resumable")
        elif isinstance(value, (list, tuple)):
            for child in value:
                verify(child)

    if facts.keys() - CHECKPOINT_FIELDS:
        raise ValueError("Unknown checkpoint field")
    verify(facts)
    if facts.get("version", 3) not in (2, 3):
        raise ValueError("Unsupported checkpoint")
    return encode({**facts, "version": 3})


async def attach_project_sources(runtime, *, subjects=(), origins=()):
    """A worker that lost its lease may no longer import personal materials."""
    if runtime is not None and not await runtime.store.attach_sources(
            runtime.fence, subjects=subjects, origins=origins):
        raise RuntimeError("Inactive project lease")


async def attach_project_messages(ctx, messages):
    runtime = getattr(ctx, "project_runtime", None)
    subjects, origins = set(), set()
    for msg in messages:
        if isinstance(msg, dict):
            mid, uid, rev = msg.get("msg_id"), msg.get("sender_id"), msg.get("content_rev")
        else:
            mid, uid, rev = getattr(msg, "id", None), getattr(msg, "sender_id", None), None
        if hasattr(ctx, "work_origins") and (mid or uid):
            ctx.work_origins.add((ctx.chat_id, int(mid or 0), int(rev or 0), int(uid or 0)))
        if uid:
            subjects.add(int(uid))
        if mid:
            origins.add((ctx.chat_id, int(mid), int(rev or 0)))
    if subjects or origins:
        await attach_project_sources(runtime, subjects=subjects, origins=sorted(origins))


class ProjectStore:
    def __init__(self, db, *, clock=time.time):
        self.db = db
        self.clock = clock

    @asynccontextmanager
    async def write(self):
        async with self.db._write_lock:
            conn = self.db.conn
            try:
                await conn.execute("BEGIN IMMEDIATE")
                yield conn
                await conn.commit()
            except BaseException:
                await conn.rollback()
                raise

    async def get(self, project_id):
        row = await (await self.db.conn.execute(
            "SELECT * FROM project_runs WHERE project_id=?", (project_id,))).fetchone()
        return dict(row) if row else None

    async def _epochs(self, chat_id, subjects):
        pairs = {str(int(uid)): [0, 0] for uid in subjects if int(uid)}
        async with self.db.conn.execute(
            """SELECT user_id,chat_id,epoch FROM memory_epochs WHERE chat_id IN (0,?)
               AND user_id IN (SELECT CAST(key AS INTEGER) FROM json_each(?))""",
            (chat_id, encode(pairs)),
        ) as rows:
            for uid, cid, epoch in await rows.fetchall():
                pairs[str(uid)][int(cid != 0)] = epoch
        return pairs

    async def _extend_scope(self, conn, chat_id, scope, subjects, origins):
        people = {int(uid) for uid in subjects if uid}
        seen = {tuple(ref) for ref in scope["origins"]}
        for origin in origins:
            cid, mid, rev = map(int, (*origin, 0) if len(origin) == 2 else origin)
            source = await (await conn.execute(
                """SELECT speaker_user_id,content_rev,availability FROM memory_source_state
                   WHERE chat_id=? AND msg_id=? UNION ALL
                   SELECT sender_id,content_rev,'available' FROM messages WHERE chat_id=? AND msg_id=? LIMIT 1""",
                (cid, mid, cid, mid))).fetchone()
            if source:
                if source[2] == "erased":
                    raise ValueError("Erased project source")
                if source[0]:
                    people.add(source[0])
            ref = (cid, mid, rev or (source[1] if source else 1))
            if ref not in seen:
                scope["origins"].append(list(ref))
                seen.add(ref)
        new = people.difference(map(int, scope["subjects"]))
        if new:
            scope["subjects"].update(await self._epochs(chat_id, new))

    async def attach_sources(self, fence: Fence, *, subjects=(), origins=()) -> bool:
        async with self.write() as conn:
            row = await (await conn.execute(
                f"SELECT chat_id,privacy_scope_json FROM project_runs WHERE {CAS}",
                (*fence.params(), self.clock()))).fetchone()
            if not row:
                return False
            scope = json.loads(row["privacy_scope_json"])
            await self._extend_scope(conn, row["chat_id"], scope, subjects, origins)
            await self.index_sources(conn, fence.project_id, row["chat_id"], subjects, origins)
            return await self._cas(conn, fence, "privacy_scope_json=?", (encode(scope),))

    async def index_sources(self, conn, pid, chat_id, subjects, origins):
        from .work_sources import link
        await link(conn, "project", pid, [(chat_id, 0, 0, int(u)) for u in subjects if u] +
                   [(o[0], o[1], o[2] if len(o) > 2 else 0, 0) for o in origins])

    async def create_run(self, chat_id, requester_id, *, project_id=None, thread_id=0,
                         trigger_msg_id=0, root_op_id="", spec=None, subjects=(), origins=()):
        pid = safe_id(project_id or uuid.uuid4().hex)
        async with self.write() as conn:
            refs = list(origins)
            if trigger_msg_id and not any(tuple(ref[:2]) == (chat_id, trigger_msg_id) for ref in refs):
                refs.append((chat_id, trigger_msg_id, 0))
            privacy = {"subjects": {}, "origins": []}
            await self._extend_scope(conn, chat_id, privacy, [requester_id, *subjects], refs)
            await self.index_sources(conn, pid, chat_id, [requester_id, *subjects], refs)
            now = self.clock()
            await conn.execute(
                """INSERT INTO project_runs(project_id,chat_id,thread_id,requester_id,trigger_msg_id,
                   root_op_id,state,spec_json,privacy_scope_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,'queued',?,?,?,?)""",
                (pid, chat_id, thread_id, requester_id, trigger_msg_id, root_op_id,
                 encode(spec or {}), encode(privacy), now, now))
        return pid

    async def acquire_lease(self, project_id, lease_owner, lease_sec=60.0):
        if not lease_owner:
            raise ValueError("Missing lease owner")
        async with self.write() as conn:
            now = self.clock()
            row = await (await conn.execute(
                """UPDATE project_runs SET lease_generation=lease_generation+1,lease_owner=?,
                   lease_until=?,heartbeat_at=?,state='running',active_step_id='',updated_at=?
                   WHERE project_id=? AND lease_until<=? AND cancel_requested_at IS NULL
                   AND state IN ('queued','running','waiting_resource','waiting_child','delivering')
                   AND COALESCE(json_extract(delivery_json,'$.delivery_intent.state'),'')!='sending'
                   RETURNING lease_generation,active_attempt""",
                (lease_owner, now+lease_sec, now, now, project_id, now))).fetchone()
            return Fence(project_id, lease_owner, row[0], "", row[1]) if row else None

    async def heartbeat(self, project_id, lease_owner, lease_generation, lease_sec=60.0):
        async with self.write() as conn:
            now = self.clock()
            cur = await conn.execute(
                """UPDATE project_runs SET heartbeat_at=?,lease_until=?
                   WHERE project_id=? AND lease_owner=? AND lease_generation=?
                   AND lease_until>? AND cancel_requested_at IS NULL""",
                (now, now+lease_sec, project_id, lease_owner, lease_generation, now))
            return bool(cur.rowcount)

    async def set_origin_reply(self, project_id, msg_ids, text=""):
        """Persist only origin reply message IDs in spec_json (never copies erasable message text)."""
        ids = [int(m) for m in (msg_ids or ()) if int(m or 0) > 0][:8]
        if not ids:
            return False
        async with self.write() as conn:
            cur = await conn.execute(
                """UPDATE project_runs SET spec_json=json_set(spec_json,'$.origin_reply',json(?))
                   WHERE project_id=?""",
                (encode({"msg_ids": ids}), project_id))
            return bool(cur.rowcount)

    async def append_note(self, project_id, text, *, source_msg_id, content_rev=1, author_id=0,
                          author_name="", delivery_timing="after_current_step", expected_step_id="",
                          art_job_id=""):
        if delivery_timing not in ("after_current_step", "interrupt_current_step") or not text.strip():
            raise ValueError("Invalid project note")
        async with self.write() as conn:
            row = await self.get(project_id)
            if not row or row["state"] in ("cancelled", "completed", "failed", "uncertain"):
                return None
            notes = json.loads(row["notes_json"])
            active = row["active_step_id"]
            for n in notes:
                if source_msg_id and (n["source_msg_id"], n["content_rev"]) == (source_msg_id, content_rev):
                    return dict(n, duplicate=True, active_step_id=active, interrupt=False)
            scope = json.loads(row["privacy_scope_json"])
            if author_id and str(author_id) not in scope["subjects"]:
                scope["subjects"].update(await self._epochs(row["chat_id"], [author_id]))
            if source_msg_id:
                scope["origins"].append([row["chat_id"], source_msg_id, content_rev])
            note = dict(note_seq=(notes[-1]["note_seq"] if notes else 0)+1, text=text,
                        source_msg_id=source_msg_id, content_rev=content_rev, author_id=author_id,
                        author_name=author_name, art_job_id=art_job_id, delivery_timing=delivery_timing,
                        expected_step_id=expected_step_id, version=row["requested_revision"]+1)
            notes.append(note)
            await conn.execute(
                """UPDATE project_runs SET notes_json=?,privacy_scope_json=?,updated_at=?,
                   requested_revision=requested_revision+1 WHERE project_id=?""",
                (encode(notes), encode(scope), self.clock(), project_id))
            return dict(note, active_step_id=active, interrupt=bool(
                active and active == expected_step_id and delivery_timing == "interrupt_current_step"))

    async def _cas(self, conn, fence, updates, values, condition=""):
        cur = await conn.execute(f"UPDATE project_runs SET {updates},updated_at=? WHERE {CAS} {condition}",
                                 (*values, self.clock(), *fence.params(), self.clock()))
        return bool(cur.rowcount)

    async def start_step(self, fence, step_id):
        safe_id(step_id)
        if fence.active_step_id:
            return None
        async with self.write() as conn:
            if await self._cas(conn, fence, "active_step_id=?,active_attempt=active_attempt+1",
                               (step_id,), "AND requested_revision=applied_revision"):
                return replace(fence, active_step_id=step_id, active_attempt=fence.active_attempt+1)

    async def _index_artifacts(self, conn, row, facts):
        from .work_sources import inherit
        topic = json.loads(row["spec_json"]).get("source_topic", row["thread_id"])
        for ref in facts.get("artifact_refs", []):
            if not isinstance(ref, dict) or not ref.get("artifact_id") or not ref.get("sha256"):
                continue
            cur = await conn.execute("INSERT OR IGNORE INTO work_artifacts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (ref["artifact_id"], row["chat_id"], topic, row["requester_id"], row["project_id"], "",
                 ref["container_path"], ref["sha256"], ref["bytes"], ref.get("role","output"), self.clock()))
            if cur.rowcount:
                await inherit(conn, "artifact", ref["artifact_id"], "project", row["project_id"])

    async def commit_checkpoint(self, fence, facts):
        async with self.write() as conn:
            row = await self.get(fence.project_id)
            if not row:
                return False
            rev = facts.get("applied_revision", row["applied_revision"])
            if not row["applied_revision"] <= rev <= row["requested_revision"]:
                return False
            seq = max((n["note_seq"] for n in json.loads(row["notes_json"]) if n["version"] <= rev), default=0)
            updated = await self._cas(conn, fence, """checkpoint_json=?,checkpoint_revision=checkpoint_revision+1,
                applied_revision=?,last_consumed_note_seq=?,artifacts_json=?""",
                (checkpoint_json(facts), rev, seq, encode({"refs": facts.get("artifact_refs", [])})))
            if updated:
                await self._index_artifacts(conn, row, facts)
            return updated

    async def commit_step_result(self, fence, result, *, facts=None):
        if not fence.active_step_id:
            return False
        async with self.write() as conn:
            row = await self.get(fence.project_id)
            if not row:
                return False
            facts = json.loads(encode(facts) if facts else row["checkpoint_json"])
            facts.setdefault("completed_steps", []).append(dict(result, step_id=fence.active_step_id,
                                                                 attempt=fence.active_attempt))
            facts.setdefault("pending_calls", [])
            updated = await self._cas(conn, fence, """checkpoint_json=?,checkpoint_revision=checkpoint_revision+1,
                artifacts_json=?,active_step_id=''""",
                (checkpoint_json(facts), encode({"refs": facts.get("artifact_refs", [])})))
            if updated:
                await self._index_artifacts(conn, row, facts)
            return updated

    async def request_cancel(self, project_id):
        async with self.write() as conn:
            now = self.clock()
            return bool((await conn.execute(
                """UPDATE project_runs SET cancel_requested_at=?,state='cancelled',lease_until=0,
                   updated_at=? WHERE project_id=? AND state NOT IN ('completed','cancelled','failed')""",
                (now, now, project_id))).rowcount)

    async def pause(self, project_id):
        async with self.write() as conn:
            return bool((await conn.execute(
                """UPDATE project_runs SET state='paused',lease_until=0,updated_at=? WHERE project_id=?
                   AND state IN ('queued','running','waiting_resource','waiting_child','delivering')
                   AND coalesce(json_extract(delivery_json,'$.delivery_intent.state'),'')!='sending'""",
                (self.clock(), project_id))).rowcount)

    async def resume(self, project_id):
        async with self.write() as conn:
            return bool((await conn.execute(
                "UPDATE project_runs SET state='queued',updated_at=? WHERE project_id=? AND state='paused'",
                (self.clock(), project_id))).rowcount)

    async def transition(self, fence, state):
        if state not in ("running", "waiting_child", "waiting_resource", "delivering"):
            raise ValueError("Invalid worker stage")
        async with self.write() as conn:
            return await self._cas(conn, fence, "state=?", (state,))

    async def finish(self, fence, state):
        async with self.write() as conn:
            return await self._cas(conn, fence, "state=?,lease_until=0", (state,),
                                   """AND requested_revision=applied_revision
                                   AND COALESCE(json_extract(delivery_json,'$.delivery_intent.state'),'')!='sending'""")

    async def child_receipts(self, fence, ids):
        """A child is a separate operation. Its IDs are facts, never a new send."""
        async with self.write() as conn:
            row = await self.get(fence.project_id)
            if not row or not await self._cas(conn, fence, "heartbeat_at=?", (self.clock(),)):
                return False
            await save_receipts(conn, row["chat_id"], row["root_op_id"] or fence.project_id, ids, [],
                                requester_id=row["requester_id"], operation_id=fence.project_id,
                                source_msg_id=row["trigger_msg_id"], delivery_kind="background_task",
                                delivery_revision=row["applied_revision"], target_thread=row["thread_id"])
            return True

    async def delivery_intent(self, fence, intent_id, state, msg_ids=(), *, artifacts=()):
        allowed = {"prepared": (None, "failed"), "sending": ("prepared",),
                   "confirmed": ("sending",), "failed": ("sending",), "uncertain": ("sending",)}
        async with self.write() as conn:
            row = await self.get(fence.project_id)
            if not row:
                return False
            delivery = json.loads(row["delivery_json"])
            previous = delivery.get("delivery_intent", {})
            if state == "prepared" and await conn.execute_fetchall(
                    "SELECT 1 FROM work_deliveries WHERE intent_id=? AND (project_id!=? OR status!='failed')",
                    (intent_id, fence.project_id)):
                return False
            if previous.get("state") == "sending" and previous["id"] != intent_id:
                return False
            current = previous.get("state") if previous.get("id") == intent_id else None
            if current not in allowed[state] or intent_id in delivery.get("confirmed", {}):
                return False
            scope = json.loads(row["privacy_scope_json"])
            if scope["subjects"] != await self._epochs(row["chat_id"], scope["subjects"]):
                return False
            if state in ("prepared", "sending") and await conn.execute_fetchall("""
                SELECT 1 FROM work_sources w JOIN memory_source_state s
                  ON s.chat_id=w.source_chat_id AND s.msg_id=w.source_msg_id
                WHERE w.object_type='project' AND w.object_id=? AND s.availability='erased' LIMIT 1""",
                (fence.project_id,)):
                return False
            if state in ("prepared", "sending") and row["requested_revision"] > row["applied_revision"]:
                return False
            delivery["delivery_intent"] = dict(id=intent_id, state=state, revision=row["applied_revision"])
            if state == "confirmed":
                if not msg_ids or not all(type(m) is int and m > 0 for m in msg_ids):
                    raise ValueError("Missing Telegram receipt")
                delivery.setdefault("confirmed", {})[intent_id] = list(msg_ids)
            updated = await self._cas(conn, fence, "delivery_json=?,state=?",
                                      (encode(delivery), "uncertain" if state == "uncertain" else row["state"]))
            if updated:
                if state == "prepared":
                    await conn.execute("""INSERT INTO work_deliveries VALUES(?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(intent_id) DO UPDATE SET status='prepared',updated_at=excluded.updated_at
                        WHERE work_deliveries.project_id=excluded.project_id AND work_deliveries.status='failed'""",
                        (intent_id, fence.project_id, row["chat_id"], row["thread_id"],
                         "media" if artifacts else "text", encode([a["artifact_id"] for a in artifacts]),
                         state, "[]", self.clock()))
                else:
                    await conn.execute("""UPDATE work_deliveries SET status=?,msg_ids=?,updated_at=?
                        WHERE intent_id=? AND project_id=?""",
                        (state, encode(list(msg_ids)), self.clock(), intent_id, fence.project_id))
            if updated and state == "confirmed":
                if artifacts:
                    selected = {a["artifact_id"] for a in artifacts}
                    facts = json.loads(row["checkpoint_json"])
                    refs = facts.get("artifact_refs", [])
                    for ref in refs:
                        if ref["artifact_id"] in selected:
                            ref.update(delivered=True, delivered_intent_id=intent_id,
                                       delivered_msg_ids=list(msg_ids))
                    await conn.execute("""UPDATE project_runs SET checkpoint_json=?,artifacts_json=?,
                        checkpoint_revision=checkpoint_revision+1 WHERE project_id=?""",
                        (checkpoint_json(facts), encode({"refs": refs}), fence.project_id))
                await save_receipts(conn, row["chat_id"], row["root_op_id"] or fence.project_id, msg_ids, [],
                                    requester_id=row["requester_id"], operation_id=fence.project_id,
                                    source_msg_id=row["trigger_msg_id"], delivery_kind="background_task",
                                    delivery_group_id=intent_id, delivery_revision=row["applied_revision"],
                                    target_thread=row["thread_id"])
            return updated

    async def recover(self):
        """Reconcile expired workers only. Never replay a send with unknown outcome."""
        async with self.write() as conn:
            now = self.clock()
            await conn.execute(
                """UPDATE project_runs SET state='uncertain',updated_at=?,
                   delivery_json=json_set(delivery_json,'$.delivery_intent.state','uncertain')
                   WHERE lease_until<=? AND json_extract(delivery_json,'$.delivery_intent.state')='sending'
                   AND cancel_requested_at IS NULL""", (now, now))
            await conn.execute("""UPDATE work_deliveries SET status='uncertain',updated_at=?
                WHERE status='sending' AND project_id IN (SELECT project_id FROM project_runs WHERE state='uncertain')""",
                (now,))
            # Confirmed final text is already in Telegram even if the worker died
            # between recording its receipt and marking the project complete.
            await conn.execute(
                """UPDATE project_runs SET state='completed',updated_at=?
                   WHERE state='delivering' AND lease_until<=? AND requested_revision=applied_revision
                   AND json_extract(delivery_json,'$.delivery_intent.state')='confirmed'
                   AND json_extract(delivery_json,'$.delivery_intent.id') LIKE 'final-%'
                   AND coalesce(json_array_length(checkpoint_json,'$.children'),0)=0""", (now, now))
            return [dict(r) for r in await (await conn.execute(
                """SELECT * FROM project_runs WHERE state IN ('queued','running','waiting_resource','waiting_child','delivering')
                   AND lease_until<=? AND cancel_requested_at IS NULL ORDER BY updated_at""", (now,))).fetchall()]
