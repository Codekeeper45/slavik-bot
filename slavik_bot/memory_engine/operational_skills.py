"""Versioned operational defaults. Only the model interprets a task or a correction."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .schema import OPERATIONAL_DDL, source_revision

STUDIOS = {
    "generate_art": "art_prompt_master",
    "video_director": "video_director",
    "browser_agent": "browser_agent",
    "background_task": "background_worker",
}
CAPABILITIES = (
    *STUDIOS,
    "python_repl",
    "send_voice",
    "dialogue_format",
    "chat_research",
    "archive_analysis",
    "audio_production",
    "deliverable_format",
)
CONSUMERS = ("caller_llm", *STUDIOS.values(), "sandbox_sdk")


@dataclass(frozen=True, slots=True)
class SkillProjection:
    skill_id: int
    version: int
    scope: str
    capability: str
    task_family: str
    consumer: str
    fields: Mapping[str, Any]


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def specification(capability, task_family, routing, execution):
    if capability not in CAPABILITIES or not isinstance(task_family, str) or not task_family.strip():
        raise ValueError("invalid capability or task_family")
    if not isinstance(routing, dict) or not isinstance(execution, dict):
        raise TypeError("routing and execution must be objects")
    return encode(routing), encode(execution)


async def one(conn, sql, *args):
    return await (await conn.execute(sql, args)).fetchone()


class SkillStore:
    def __init__(self, engine):
        self.engine = engine

    async def ensure_schema(self):
        e = self.engine
        await e.ensure_schema()
        if not e._skills_ready:
            async with e.db._write_lock:
                if not e._skills_ready:
                    await e.conn.executescript(OPERATIONAL_DDL)
                    e._skills_ready = True
                    e._skill_revision += 1
                    e.db.skill_store = self
                    e._eligible_cache.clear()

    async def upsert(self, **kwargs):
        return await self.mutate("upsert", **kwargs)

    async def supersede(self, skill_id, **kwargs):
        return await self.mutate("supersede", skill_id=skill_id, **kwargs)

    async def revoke(self, skill_id, **kwargs):
        return await self.mutate("revoke", skill_id=skill_id, **kwargs)

    async def mutate(
        self,
        action,
        *,
        chat_id,
        actor_uid,
        mutation_key,
        is_owner=False,
        chat_authorized=False,
        scope="personal",
        subject_user_id=None,
        skill_id=0,
        capability="",
        task_family="",
        routing=None,
        execution=None,
        source_msg_id=0,
        source_turn_id="",
        source_operation_id="",
        expected_epochs=None,
        source_content_rev=None,
        sources=None,
        inferred=False,
    ):
        await self.ensure_schema()
        e, con = self.engine, self.engine.conn
        if (
            action not in ("upsert", "supersede", "revoke")
            or not isinstance(mutation_key, str)
            or not mutation_key
        ):
            raise ValueError("invalid mutation")
        if type(actor_uid) is not int or actor_uid <= 0 or scope not in ("personal", "global", "chat"):
            raise PermissionError("invalid actor or scope")
        async with e.db._write_lock:
            now = time.time()
            if expected_epochs is not None and not await e.epochs_unchanged(chat_id, expected_epochs):
                raise PermissionError("changed memory epoch")
            old = None
            if action != "upsert":
                old = await one(
                    con,
                    """SELECT m.*,s.capability,s.task_family,s.routing_json,s.execution_json
                    FROM memory_items m JOIN operational_skills s ON m.id=s.item_version_id WHERE m.id=?""",
                    skill_id,
                )
                if not old:
                    raise ValueError("unknown skill")
                cid, uid = old["scope_chat_id"], old["subject_user_id"]
                capability = capability or old["capability"]
                task_family = task_family or old["task_family"]
                if routing is None:
                    routing = json.loads(old["routing_json"])
                if execution is None:
                    execution = json.loads(old["execution_json"])
            else:
                cid = 0 if scope == "global" else chat_id
                uid = (
                    (actor_uid if subject_user_id is None else subject_user_id) if scope == "personal" else 0
                )
                if scope == "personal" and uid <= 0 or scope != "global" and not cid:
                    raise ValueError("invalid scope")
            if (
                cid
                and cid != chat_id
                or is_owner is not True
                and (not cid or (uid != actor_uid if uid else chat_authorized is not True))
            ):
                raise PermissionError("insufficient skill authority")
            replay = await one(
                con,
                """SELECT m.* FROM operational_skills s JOIN memory_items m
                ON m.id=s.item_version_id WHERE mutation_key=?""",
                mutation_key,
            )
            if replay:
                if (cid, uid) != (replay["scope_chat_id"], replay["subject_user_id"]):
                    raise PermissionError("mutation scope mismatch")
                return {"ok": True, "id": replay["id"], "version": replay["version_num"], "deduped": True}
            if inferred and source_msg_id:
                # An explicit tool action on this message outranks a concurrent observer.
                direct = await one(
                    con,
                    """SELECT 1 FROM memory_evidence v
                    JOIN operational_skills s USING(item_version_id)
                    WHERE v.chat_id=? AND v.msg_id=? AND v.content_rev=? AND s.mutation_key LIKE 'tool:%'""",
                    chat_id,
                    source_msg_id,
                    source_content_rev,
                )
                if direct:
                    return {"ok": False, "reason": "explicit_action"}
            if old and old["status"] != "active":
                raise ValueError("inactive skill")
            route, spec = specification(
                capability,
                task_family,
                routing if routing is not None else {},
                execution if execution is not None else {},
            )
            slot = "operational:" + encode([capability, task_family])
            if not old:
                old = await one(
                    con,
                    """SELECT * FROM memory_items WHERE scope_chat_id=? AND
                    subject_user_id=? AND slot_key=? AND status='active'""",
                    cid,
                    uid,
                    slot,
                )
            if (
                old
                and action == "supersede"
                and slot != old["slot_key"]
                and await one(
                    con,
                    "SELECT 1 FROM memory_items WHERE scope_chat_id=? AND subject_user_id=? AND slot_key=? AND status='active'",
                    cid,
                    uid,
                    slot,
                )
            ):
                raise ValueError("target skill already exists")
            if old and old["kind"] != "operational_skill":
                raise ValueError("reserved slot")
            evidence = dict(sources or {})
            evidence[source_msg_id] = source_content_rev
            for mid, expected in evidence.items():
                if mid:
                    msg = await one(
                        con,
                        """SELECT sender_id,content_rev,is_bot,ts FROM messages
                        WHERE chat_id=? AND msg_id=?""",
                        chat_id,
                        mid,
                    )
                    if not msg or msg["is_bot"] or msg["sender_id"] != actor_uid:
                        raise PermissionError("source is not an actor message")
                    if expected is not None and expected != msg["content_rev"]:
                        raise ValueError("stale source revision")
                    fence = await e.get_erasure_cutoff(chat_id, actor_uid)
                    if fence is not None and msg["ts"] <= fence:
                        raise PermissionError("erased source")
                evidence[mid] = await source_revision(con, chat_id, mid, now)
                if mid and await one(
                    con,
                    """SELECT 1 FROM memory_source_state
                        WHERE chat_id=? AND msg_id=? AND availability='erased'""",
                    chat_id,
                    mid,
                ):
                    raise PermissionError("erased source")
            series = old["series_id"] if old else uuid.uuid4().hex
            version = old["version_num"] + 1 if old else 1
            if old:
                await con.execute(
                    """UPDATE memory_items SET status='superseded',valid_to=?,modified_at=?
                    WHERE id=?""",
                    (now, now, old["id"]),
                )
            revoked = action == "revoke"
            tier = 4 if is_owner else 0 if inferred else 3
            cur = await con.execute(
                """INSERT INTO memory_items(
                series_id,scope_chat_id,origin_chat_id,visibility_scope,share_scope,family,kind,
                subject_user_id,slot_key,statement,provenance,authority_tier,status,authored_at,
                valid_from,recorded_at,modified_at,last_confirmed_at,last_verified_use_at,version_num)
                VALUES(?,?,?,?,?,'experience','operational_skill',?,?,?,?,?,?,?,?,?,?,?,0,?)""",
                (
                    series,
                    cid,
                    cid,
                    "chat" if cid else "global",
                    "federated" if uid and cid < 0 else "local",
                    uid,
                    slot,
                    f"{capability} · {task_family}",
                    "admin_policy" if is_owner else "inferred" if inferred else "self_asserted",
                    tier,
                    "archived" if revoked else "active",
                    now,
                    now,
                    now,
                    now,
                    now,
                    version,
                ),
            )
            iid = cur.lastrowid
            if old:
                await con.execute("UPDATE memory_items SET superseded_by_id=? WHERE id=?", (iid, old["id"]))
            await con.executemany(
                """INSERT INTO memory_evidence(item_version_id,chat_id,msg_id,content_rev,
                speaker_user_id,polarity,authority_tier,source_event_key,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                [
                    (
                        iid,
                        chat_id,
                        mid,
                        rev,
                        actor_uid,
                        -1 if revoked else 1,
                        tier,
                        f"{mutation_key}:{mid}",
                        now,
                    )
                    for mid, rev in evidence.items()
                ],
            )
            await con.executemany(
                "INSERT INTO memory_item_people VALUES(?,?,?)",
                [(iid, u, role) for u, role in ((uid, "subject"), (actor_uid, "speaker")) if u],
            )
            await con.execute(
                """INSERT INTO operational_skills(item_version_id,capability,task_family,
                routing_json,execution_json,source_turn_id,source_operation_id,source_content_rev,
                mutation_key,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    iid,
                    capability,
                    task_family,
                    "{}" if revoked else route,
                    "{}" if revoked else spec,
                    source_turn_id,
                    source_operation_id,
                    evidence[source_msg_id],
                    mutation_key,
                    now,
                ),
            )
            if source_msg_id:
                await con.execute(
                    """UPDATE memory_source_state SET outcome_rev=content_rev
                    WHERE chat_id=? AND msg_id=?""",
                    (chat_id, source_msg_id),
                )
            await con.commit()
            self.invalidate(cid)
            return {"ok": True, "id": iid, "version": version, "deduped": False}

    def invalidate_sources(self):
        self.engine._skill_revision += 1
        self.engine._eligible_cache.clear()

    def invalidate(self, cid):
        e = self.engine
        e._bump_corpus_rev(cid)
        e._skill_revision += 1
        e._eligible_cache.clear()

    async def routes(self, cid):
        """Bilateral links only. A DM can import only its own participant's public defaults."""
        rows = await self.engine.ro_conn.execute(
            """SELECT m.id,m.version_num,m.scope_chat_id,m.subject_user_id,
            s.capability,s.task_family,s.routing_json,s.execution_json
            FROM operational_skills s JOIN memory_items m ON m.id=s.item_version_id
            WHERE m.status='active' AND m.kind='operational_skill' AND m.family='experience'
            AND (m.scope_chat_id IN (0,:cid) OR (m.scope_chat_id<0 AND m.share_scope='federated'
              AND m.subject_user_id>0 AND (m.subject_user_id=:cid OR (:cid<0 AND EXISTS (
                SELECT 1 FROM chat_federation_links l WHERE l.status IN ('auto','linked')
                AND (l.chat_a,l.chat_b) IN ((m.scope_chat_id,:cid),(:cid,m.scope_chat_id)))))))
            AND NOT EXISTS (SELECT 1 FROM memory_item_people p JOIN memory_erasure_fences f
              ON f.user_id=p.user_id AND f.chat_id IN (0,m.scope_chat_id,:cid)
              WHERE p.item_version_id=m.id AND m.authored_at<=f.cutoff_ts)
            AND NOT EXISTS (SELECT 1 FROM memory_evidence v JOIN memory_source_state t USING(chat_id,msg_id)
              WHERE v.item_version_id=m.id AND (v.content_rev<>t.content_rev OR t.availability='erased'))
            ORDER BY (m.scope_chat_id=:cid) DESC,(m.subject_user_id>0) DESC,m.id DESC""",
            {"cid": cid},
        )
        routes = []
        modes = {}
        for row in await rows.fetchall():
            source = row["scope_chat_id"]
            if source not in (0, cid):
                for chat in (source, cid):
                    if chat not in modes:
                        modes[chat] = (await self.engine.get_effective_policy(chat))["effective"][
                            "federation_mode"
                        ]
                if "isolated" in (modes[source], modes[cid]):
                    continue
                if cid < 0 and "manual_only" in (modes[source], modes[cid]):
                    link = await one(
                        self.engine.ro_conn,
                        """SELECT 1 FROM chat_federation_links
                        WHERE chat_a=? AND chat_b=? AND status='linked'""",
                        min(cid, source),
                        max(cid, source),
                    )
                    if not link:
                        continue
            routes.append(dict(row))
        return tuple(routes)


class SkillResolver:
    def __init__(self, engine):
        self.engine = engine

    async def resolve(
        self,
        chat_id,
        requester_id,
        consumer="caller_llm",
        *,
        topic_id=0,
        use_prompt_master=True,
        capability=None,
        task_family=None,
    ):
        if consumer not in CONSUMERS:
            raise ValueError("unknown consumer")
        await self.engine.skills.ensure_schema()
        bundle = await self.engine._load_eligible_bundle(chat_id)
        result, seen = [], set()
        for row in bundle.skill_routes:
            uid, cid = row["subject_user_id"], row["scope_chat_id"]
            cap, family = row["capability"], row["task_family"]
            if (
                uid
                and uid != requester_id
                or capability
                and cap != capability
                or task_family
                and family != task_family
            ):
                continue
            if (cap, family) in seen:
                continue
            seen.add((cap, family))
            studio = STUDIOS.get(cap) if cap != "generate_art" or use_prompt_master else None
            if consumer == "caller_llm":
                fields = json.loads(row["routing_json"])
                if not studio:
                    fields.update(json.loads(row["execution_json"]))
            elif consumer == studio or consumer == "sandbox_sdk" and cap == "python_repl":
                fields = json.loads(row["execution_json"])
            else:
                continue
            scope = (
                "global" if not cid else "chat" if not uid else "personal" if cid == chat_id else "federated"
            )
            result.append(
                SkillProjection(
                    row["id"], row["version_num"], scope, cap, family, consumer, MappingProxyType(fields)
                )
            )
        window = getattr(self.engine, "outcome_window", None)
        if window:
            for facts in window.pending(chat_id, topic_id, requester_id):
                result.append(
                    SkillProjection(0, 0, "pending", "feedback", "", consumer, MappingProxyType(facts))
                )
        return tuple(result)


def render(projections):
    def display(v):
        if isinstance(v, dict):
            return ", ".join(f"{k}={display(x)}" for k, x in v.items())
        if isinstance(v, list):
            return ", ".join(map(display, v))
        return str(v)

    if not projections:
        return ""
    lines = ["Рабочие форматы по умолчанию. Явные условия текущего заказа приоритетнее."]
    for p in projections:
        if p.scope == "pending":
            lines.append(
                f"• Реплика заказчика, связь с результатом ещё не подтверждена — {display(dict(p.fields))}"
            )
        else:
            ref = f"#{p.skill_id} v{p.version}"
            lines.append(
                f"• {ref} {p.capability} / {p.task_family} ({p.scope}) {display(dict(p.fields))}".rstrip()
            )
    return "\n".join(lines)


async def project(ctx, consumer, **kwargs):
    e = getattr(ctx, "memory_engine", None) or getattr(getattr(ctx, "db", None), "memory_engine", None)
    if not hasattr(e, "skill_resolver"):
        return ()
    projections = await e.skill_resolver.resolve(ctx.chat_id, ctx.sender_id, consumer, topic_id=getattr(ctx, "thread_id", 0) or 0, **kwargs)
    if consumer in STUDIOS.values() and projections:
        from ..harness import record_call_effect

        record_call_effect("skill_shown", [p.skill_id for p in projections if p.skill_id])
    return projections


async def migrate_operational_skills(engine, classify, *, is_owner, item_ids=None):
    """Classify legacy experiences out of lock. Preserve original identity, evidence and people.

    classify(row) returns a structured specification or None for non-operational memories.
    Re-running skips converted records. Neither scope nor authority comes from the classifier.
    """
    if is_owner is not True:
        raise PermissionError("owner migration only")
    await engine.skills.ensure_schema()
    rows = await (
        await engine.ro_conn.execute(
            """SELECT id, statement, version_num, scope_chat_id,
        subject_user_id,kind FROM memory_items WHERE family='experience' AND status='active'
        AND kind IN ('lesson','mistake','insight','correction') AND superseded_by_id IS NULL
        AND (? IS NULL OR id IN (SELECT value FROM json_each(?))) ORDER BY id DESC""",
            (None if item_ids is None else 1, encode(list(item_ids or ()))),
        )
    ).fetchall()
    proposals = []
    for row in rows:
        skill = await classify(dict(row))
        if not skill:
            continue
        cap, family = skill["capability"], skill["task_family"]
        route, spec = specification(cap, family, skill.get("routing", {}), skill["execution"])
        proposals.append((row, cap, family, route, spec))
    con, converted, affected = engine.conn, [], set()
    async with engine.db._write_lock:
        now = time.time()
        for row, cap, family, route, spec in proposals:
            iid, cid, uid = row["id"], row["scope_chat_id"], row["subject_user_id"]
            if not cid and uid:
                continue
            slot = "operational:" + encode([cap, family])
            existing = await one(
                con,
                """SELECT id FROM memory_items WHERE scope_chat_id=? AND
                subject_user_id=? AND slot_key=? AND status='active'""",
                cid,
                uid,
                slot,
            )
            cur = await con.execute(
                """UPDATE memory_items SET kind='operational_skill',statement=?,
                associative_cues='',slot_key=?,share_scope=?,modified_at=?,status=?,superseded_by_id=?
                WHERE id=? AND statement=? AND version_num=? AND status='active' AND kind=?""",
                (
                    f"{cap} · {family}",
                    slot,
                    "federated" if uid and cid < 0 else "local",
                    now,
                    "superseded" if existing else "active",
                    existing[0] if existing else None,
                    iid,
                    row["statement"],
                    row["version_num"],
                    row["kind"],
                ),
            )
            if not cur.rowcount:
                continue
            await con.execute(
                """INSERT INTO operational_skills(item_version_id,capability,task_family,
                routing_json,execution_json,source_content_rev,mutation_key,created_at)
                VALUES(?,?,?,?,?,COALESCE((SELECT content_rev FROM memory_evidence
                WHERE item_version_id=? ORDER BY id DESC LIMIT 1),1),?,?)""",
                (iid, cap, family, route, spec, iid, f"migration:{iid}", now),
            )
            await con.execute("DELETE FROM memory_fts_v3 WHERE item_id=?", (iid,))
            affected.add(cid)
            converted.append(iid)
        if 0 in affected:
            affected.update(
                r[0] for r in await (await con.execute("SELECT chat_id FROM memory_snapshots")).fetchall()
            )
        await con.executemany("DELETE FROM memory_snapshots WHERE chat_id=?", [(c,) for c in affected])
        await con.commit()
        for cid in affected:
            engine.skills.invalidate(cid)
    await engine._delete_vec_items(converted)
    for cid in affected:
        if cid:
            await engine.publish_world_snapshot(cid, force=True)
    return converted
