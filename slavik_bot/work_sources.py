"""Transactional provenance for work objects. Source tuples are chat, message, revision, subject."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import time
import uuid
import weakref
from contextlib import contextmanager
from pathlib import Path

from .work_state import WorkScope

SCHEMA = """
CREATE TABLE IF NOT EXISTS work_sources(
 object_type TEXT NOT NULL,object_id TEXT NOT NULL,source_chat_id INTEGER NOT NULL,
 source_msg_id INTEGER NOT NULL,content_rev INTEGER NOT NULL,subject_id INTEGER NOT NULL,
 PRIMARY KEY(object_type,object_id,source_chat_id,source_msg_id,subject_id));
CREATE INDEX IF NOT EXISTS work_subject ON work_sources(subject_id,source_chat_id);
CREATE INDEX IF NOT EXISTS work_origin ON work_sources(source_chat_id,source_msg_id);
CREATE TABLE IF NOT EXISTS work_artifacts(
 artifact_id TEXT PRIMARY KEY,chat_id INTEGER,topic_id INTEGER,actor_id INTEGER,
 project_id TEXT NOT NULL,root TEXT NOT NULL,path TEXT NOT NULL,sha256 TEXT NOT NULL,
 bytes INTEGER NOT NULL,role TEXT NOT NULL,created_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS work_file ON work_artifacts(root,path);
CREATE TABLE IF NOT EXISTS work_deliveries(
 intent_id TEXT PRIMARY KEY,project_id TEXT NOT NULL,chat_id INTEGER,topic_id INTEGER,
 kind TEXT NOT NULL,artifact_refs TEXT NOT NULL,status TEXT NOT NULL,
 msg_ids TEXT NOT NULL DEFAULT '[]',updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS work_destination ON work_deliveries(project_id,status);
CREATE TABLE IF NOT EXISTS project_handoffs(
 transfer_id TEXT PRIMARY KEY,project_id TEXT UNIQUE,chat_id INTEGER,topic_id INTEGER,actor_id INTEGER,
 plan_id TEXT NOT NULL,plan_revision INTEGER NOT NULL,origin_turn_id TEXT,state TEXT NOT NULL,
 manifest_json TEXT NOT NULL,created_at REAL,committed_at REAL,
 UNIQUE(chat_id,topic_id,actor_id,plan_id,plan_revision));
CREATE TABLE IF NOT EXISTS outcome_candidates(
 candidate_id TEXT PRIMARY KEY,chat_id INTEGER,topic_id INTEGER,msg_id INTEGER,content_rev INTEGER,
 operation_id TEXT,delivery_group_id TEXT,delivery_revision INTEGER,state TEXT,expires_at REAL,
 UNIQUE(chat_id,msg_id,content_rev,operation_id,delivery_group_id,delivery_revision));
CREATE INDEX IF NOT EXISTS outcome_expiry ON outcome_candidates(state,expires_at);
"""


def track(db, state):
    if not hasattr(db, "_work_states"):
        db._work_states = weakref.WeakValueDictionary()
    db._work_states[id(state)] = state
    return state


async def link(conn, kind, oid, sources):
    rows = set()
    for cid, mid, rev, uid in set(sources):
        if mid:
            found = await conn.execute_fetchall(
                """SELECT speaker_user_id,content_rev,availability FROM memory_source_state
                   WHERE chat_id=? AND msg_id=? UNION ALL SELECT sender_id,content_rev,'available'
                   FROM messages WHERE chat_id=? AND msg_id=? LIMIT 1""", (cid, mid, cid, mid))
            if not found and await conn.execute_fetchall(
                    "SELECT 1 FROM erased_msg_origins WHERE chat_id=? AND msg_id=?", (cid, mid)):
                raise ValueError("source_erased")
            if found:
                speaker, actual, availability = found[0]
                if availability == "erased" or rev and actual and rev != actual:
                    raise ValueError("source_erased_or_changed")
                rev = actual or rev
                if speaker:
                    rows.add((kind, oid, cid, mid, rev, speaker))
        if mid or uid:
            rows.add((kind, oid, cid, mid, rev or 0, uid or 0))
    if rows:
        await conn.executemany("INSERT OR IGNORE INTO work_sources VALUES(?,?,?,?,?,?)", rows)


async def inherit(conn, kind, oid, parent, ref):
    await conn.execute("""INSERT OR IGNORE INTO work_sources
        SELECT ?,?,source_chat_id,source_msg_id,content_rev,subject_id FROM work_sources
        WHERE object_type=? AND object_id=?""", (kind, oid, parent, ref))


def context_sources(ctx):
    cid = ctx.chat_id
    yield cid, ctx.msg_id or 0, 0, ctx.sender_id
    for uid in getattr(ctx, "project_subjects", ()):
        yield cid, 0, 0, uid
    for origin in getattr(ctx, "project_origins", ()):
        yield (*origin[:2], origin[2] if len(origin) > 2 else 0, 0)
    yield from getattr(ctx, "work_origins", ())


async def index_work(conn, ctx, kind, oid, scope, refs):
    sources = list(context_sources(ctx)) if ctx else [(scope.chat_id, 0, 0, scope.actor_id)]
    for ref in set(refs):
        if ref.startswith("msg:") and ref[4:].isdigit():
            sources.append((scope.chat_id, int(ref[4:]), 0, 0))
        elif ref.startswith("R-") and ref[2:].isdigit():
            rows = await conn.execute_fetchall(
                "SELECT id FROM research_steps WHERE chat_id=? AND topic=? AND actor=? AND rid=?",
                (*scope.key, int(ref[2:])))
            for row in rows:
                await inherit(conn, kind, oid, "research", str(row[0]))
        elif ref.startswith(("A-", "B-", "W-")):
            parent, table, key = {"A": ("artifact","work_artifacts","artifact_id"),
                                  "B": ("batch","work_batches","batch_id"),
                                  "W": ("plan","work_plans","plan_id")}[ref[0]]
            if await conn.execute_fetchall(
                    f"SELECT 1 FROM {table} WHERE {key}=? AND chat_id=? AND topic_id=? AND actor_id=?",
                    (ref, *scope.key)):
                await inherit(conn, kind, oid, parent, ref)
        elif ref.startswith("/workspace/") and ctx and ctx.sandbox:
            from .sandbox_repl import scope_for
            root = ctx.sandbox.workspace_location(scope_for(ctx), is_owner=ctx.is_owner)
            rows = await conn.execute_fetchall("""SELECT artifact_id FROM work_artifacts
                WHERE chat_id=? AND topic_id=? AND actor_id=? AND root=? AND path=?""",
                (*scope.key, str(root), ref))
            for row in rows:
                await inherit(conn, kind, oid, "artifact", row[0])
    await link(conn, kind, oid, sources)


@contextmanager
def regular_file(root, path):
    parts = path.removeprefix("/workspace/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise ValueError("invalid_artifact_path")
    canonical_root = Path(root).resolve(strict=True)
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open(canonical_root, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        with os.fdopen(os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb") as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or (
                    Path(f"/proc/self/fd/{stream.fileno()}").resolve() != canonical_root.joinpath(*parts)):
                raise ValueError("unsafe_artifact")
            yield stream, fd, parts[-1]
    finally:
        os.close(fd)


def fingerprint(root, path):
    with regular_file(root, path) as (stream, _, _):
        return hashlib.file_digest(stream, "sha256").hexdigest(), stream.tell()


def remove_files(files, sandbox_root=None):
    errors = 0
    sb_resolved = Path(sandbox_root).resolve() if sandbox_root is not None else None
    for root, path, digest in files:
        # A restored or Shadow DB can contain paths from a different installation.
        if sb_resolved is not None:
            root_path = Path(root)
            try:
                root_parent = root_path.resolve().parent
            except OSError:
                root_parent = root_path.parent.resolve()
            if root_parent != sb_resolved or not root_path.name.startswith("chat_"):
                continue
        try:
            with regular_file(root, path) as (stream, fd, name):
                if hashlib.file_digest(stream, "sha256").hexdigest() == digest and os.path.samestat(
                        os.fstat(stream.fileno()), os.stat(name, dir_fd=fd, follow_symlinks=False)):
                    os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass
        except (ValueError, OSError):
            errors += 1
    return errors


async def register(ctx, root, path, digest, size, *, role="output", sources=(), fence=None):
    from .project_store import ProjectStore
    scope = WorkScope.of(ctx)
    pid = getattr(getattr(ctx, "output_target", None), "project_id", "")
    async with ProjectStore(ctx.db).write() as conn:
        if fence is not None and fence != getattr(ctx.db, "_work_fence", 0):
            raise ValueError("source_erased_during_staging")
        rows = await conn.execute_fetchall("""SELECT artifact_id FROM work_artifacts
            WHERE chat_id=? AND topic_id=? AND actor_id=? AND root=? AND path=? AND sha256=?
            AND project_id=? ORDER BY created_at DESC LIMIT 1""",
            (*scope.key, str(root), path, digest, pid))
        aid = rows[0][0] if rows and role == "output" else "A-" + uuid.uuid4().hex
        await conn.execute("INSERT OR IGNORE INTO work_artifacts VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                           (aid, *scope.key, pid, str(root), path, digest, size, role, time.time()))
        await link(conn, "artifact", aid, [*context_sources(ctx), *sources])
        if pid:
            await inherit(conn, "project", pid, "artifact", aid)
        return aid


async def register_changes(ctx, root, diff, fence):
    result = {}
    for entry in (*diff.created, *diff.modified):
        try:
            digest, size = await asyncio.to_thread(fingerprint, root, entry.path)
            if size == entry.size:
                result[entry.path] = await register(ctx, root, entry.path, digest, size, fence=fence)
        except (OSError, ValueError):
            continue
    return result


async def erase_locked(conn, cid, uid):
    found = await conn.execute_fetchall("""SELECT DISTINCT object_type,object_id FROM work_sources w
        WHERE (?=0 OR source_chat_id=?) AND (subject_id=? OR EXISTS(
        SELECT 1 FROM memory_source_state s WHERE s.chat_id=w.source_chat_id AND s.msg_id=w.source_msg_id
        AND s.speaker_user_id=?))""", (cid, cid, uid, uid))
    objects = {tuple(row) for row in found}
    for table, kind, key in (("work_plans","plan","plan_id"), ("work_batches","batch","batch_id"),
                             ("work_artifacts","artifact","artifact_id")):
        objects.update((kind, r[0]) for r in await conn.execute_fetchall(
            f"SELECT {key} FROM {table} WHERE actor_id=? AND (?=0 OR chat_id=?)", (uid,cid,cid)))
    def ids(kind):
        return json.dumps([v for k,v in objects if k == kind])
    inside = " IN (SELECT value FROM json_each(?))"
    objects.update(("batch", r[0]) for r in await conn.execute_fetchall(
        "SELECT batch_id FROM work_batches WHERE plan_id" + inside, (ids("plan"),)))
    objects.update(("project", r[0]) for r in await conn.execute_fetchall(
        "SELECT project_id FROM project_handoffs WHERE plan_id" + inside, (ids("plan"),)))
    objects.update(("project", r[0]) for r in await conn.execute_fetchall(
        "SELECT project_id FROM project_handoffs WHERE actor_id=? AND (?=0 OR chat_id=?)", (uid, cid, cid)))
    files = await conn.execute_fetchall(
        "SELECT root,path,sha256 FROM work_artifacts WHERE root!='' AND artifact_id" + inside, (ids("artifact"),))
    for table, kind, key in (("work_plans","plan","plan_id"), ("work_batches","batch","batch_id"),
                             ("work_artifacts","artifact","artifact_id"), ("research_steps","research","id"),
                             ("outcome_candidates","candidate","candidate_id")):
        await conn.execute(f"DELETE FROM {table} WHERE {key}" + inside, (ids(kind),))
    await conn.execute(
        "DELETE FROM project_handoffs WHERE (actor_id=? AND (?=0 OR chat_id=?)) OR plan_id" + inside,
        (uid, cid, cid, ids("plan")),
    )
    await conn.executemany("DELETE FROM work_sources WHERE object_type=? AND object_id=?", objects)
    return objects, files


async def erase_project_locked(conn, pid):
    await conn.execute("""DELETE FROM work_sources WHERE object_type='artifact' AND object_id IN
        (SELECT artifact_id FROM work_artifacts WHERE project_id=?)""", (pid,))
    await conn.execute("DELETE FROM work_sources WHERE object_type='project' AND object_id=?", (pid,))
    for table in ("work_artifacts", "work_deliveries", "project_handoffs"):
        await conn.execute(f"DELETE FROM {table} WHERE project_id=?", (pid,))


def invalidate(db, objects):
    db._work_fence = getattr(db, "_work_fence", 0) + 1
    for state in list(getattr(db, "_work_states", {}).values()):
        for kind, oid in objects:
            if kind == "plan":
                state.plans.pop(oid, None)
                state.proposals.pop(oid, None)
            if kind == "batch":
                state.batches.pop(oid, None)
