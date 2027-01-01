"""v16. Passive flight recorder. No model calls, no control over agent decisions."""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import json
import logging
import re
import shutil
import sqlite3
import time
import uuid
import zlib
from collections import deque
from contextlib import contextmanager

from .telemetry import current_scope, get_bot_version, _redact_str

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_steps(
 id INTEGER PRIMARY KEY,chat_id INTEGER,topic INTEGER,actor INTEGER,rid INTEGER,msg_id INTEGER,
 turn TEXT,ts REAL,data TEXT);
CREATE INDEX IF NOT EXISTS research_scope ON research_steps(chat_id,topic,actor,rid,ts);
CREATE TABLE IF NOT EXISTS task_runs(
 turn_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, conversation_id TEXT NOT NULL, chat_id INTEGER,
 thread_id INTEGER, msg_id INTEGER, ts REAL, version TEXT, state TEXT, incomplete INTEGER DEFAULT 0,
 incomplete_reason TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS task_origin ON task_runs(chat_id,msg_id);
CREATE INDEX IF NOT EXISTS task_trace ON task_runs(task_id);
CREATE TABLE IF NOT EXISTS erased_msg_origins(
 chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, erased_at REAL NOT NULL,
 PRIMARY KEY(chat_id, msg_id));
CREATE INDEX IF NOT EXISTS idx_erased_origins_ts ON erased_msg_origins(erased_at);
CREATE TABLE IF NOT EXISTS trace_spans(
 id INTEGER PRIMARY KEY, turn_id TEXT, span_id TEXT UNIQUE, parent_span_id TEXT, ts REAL,
 kind TEXT, ms INTEGER, ok INTEGER, job_id TEXT, artifact_id TEXT);
CREATE INDEX IF NOT EXISTS spans_by_turn ON trace_spans(turn_id,id);
CREATE TABLE IF NOT EXISTS trace_blobs(hash TEXT PRIMARY KEY, data BLOB);
CREATE TABLE IF NOT EXISTS context_snapshots(
 span_id TEXT, slot INTEGER, hash TEXT, PRIMARY KEY(span_id,slot));
CREATE INDEX IF NOT EXISTS snapshot_hash ON context_snapshots(hash);
CREATE TABLE IF NOT EXISTS delivery_receipts(
 chat_id INTEGER, msg_id INTEGER, turn_id TEXT, thread_id INTEGER, target_thread INTEGER,
 verified INTEGER, ts REAL,
 requester_id INTEGER NOT NULL DEFAULT 0,
 operation_id TEXT NOT NULL DEFAULT '',
 source_chat_id INTEGER NOT NULL DEFAULT 0,
 source_msg_id INTEGER NOT NULL DEFAULT 0,
 delivery_kind TEXT NOT NULL DEFAULT '',
 delivery_group_id TEXT NOT NULL DEFAULT '',
 delivery_revision INTEGER NOT NULL DEFAULT 1,
 PRIMARY KEY(chat_id,msg_id));
CREATE INDEX IF NOT EXISTS receipts_turn ON delivery_receipts(turn_id);
CREATE INDEX IF NOT EXISTS receipts_time ON delivery_receipts(ts);
CREATE TABLE IF NOT EXISTS review_coverage(trace_id INTEGER PRIMARY KEY,review_id INTEGER);
CREATE TABLE IF NOT EXISTS scene_evaluations(
 id INTEGER PRIMARY KEY, turn_id TEXT, ts REAL, scores TEXT, evidence TEXT, confidence TEXT, alternative TEXT);
CREATE TABLE IF NOT EXISTS trace_sources(chat_id INTEGER,msg_id INTEGER,turn_id TEXT,
 PRIMARY KEY(chat_id,msg_id,turn_id));
CREATE INDEX IF NOT EXISTS sources_turn ON trace_sources(turn_id);
CREATE TABLE IF NOT EXISTS recorder_stats(key TEXT PRIMARY KEY, value INTEGER);
"""
DAY = 86400
CAP = 1024**3
RESERVE = 1024**3
_bound = contextvars.ContextVar("recorder", default=None)
_parent = contextvars.ContextVar("parent", default="")
_secret = re.compile(
    r'(?i)\b(password|passwd|authorization|bearer|cookie|api[_-]?key|token|secret|session[_-]?key)["\s:=]+[^\s,;"}]+'
)
_data = re.compile(r"data:[^,\s]{1,100};base64,[a-zA-Z0-9+/=]+")
log = logging.getLogger(__name__)


# Text facts may contain serialized tool output. Screen before truncating it.
_private_payload = re.compile(
    r"data:[^,\s]{0,100}?(?:image/|;base64)|"
    r"\bencrypted_content\b|"
    r"(?<![A-Za-z0-9+/])(?:iVBORw0KGgo|/9j/4|R0lGOD(?:87a|89a)|UklGR)[A-Za-z0-9+/=]{6,}|"
    r"(?<![A-Za-z0-9+/])(?=[A-Za-z0-9+/]{120,})(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*[a-z])(?=[A-Za-z0-9+/]*[0-9+/])[A-Za-z0-9+/]{120,}={0,2}(?![A-Za-z0-9+/])",
)


def contains_private_payload(text: str) -> bool:
    return bool(_private_payload.search(text))


def fact_text(text: str) -> str:
    return "[redacted]" if contains_private_payload(text) else text


def clean(value):
    if isinstance(value, str):
        value = _data.sub(lambda m: digest(m[0].encode()), value)
        return _secret.sub("[redacted]", _redact_str(value, len(value)))
    if isinstance(value, bytes):
        return digest(value)
    if isinstance(value, dict):
        return {
            str(k): clean(v)
            for k, v in value.items()
            if str(k).lower()
            not in {
                "reasoning",
                "reasoning_preview",
                "reasoning_content",
                "encrypted_content",
                "raw_output_items",
                "reasoning_details",
                "thinking",
                "signature",
                "headers",
                "authorization",
                "secret",
                "session",
                "cookie",
                "token",
                "api_key",
                "password",
                "prompt_cache_key",
                "env",
                "access_token",
                "session_key",
                "user",
                "api_key_hash",
                "auth",
                "bearer",
            }
        }
    if isinstance(value, (list, tuple, set)):
        return [clean(i) for i in value]
    return value if isinstance(value, (int, float, bool, type(None))) else "[object]"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(data):
    raw = json.dumps(clean(data), ensure_ascii=False, separators=(",", ":")).encode()
    return digest(raw), zlib.compress(raw, 3)


def freeze(v):
    # Callers mutate message lists in-place during subsequent rounds.
    if isinstance(v, dict):
        return {k: freeze(i) for k, i in v.items()}
    if isinstance(v, (list, tuple, set)):
        return [freeze(i) for i in v]
    return v


@contextmanager
def bind(db, thread=0, task=""):
    rec = getattr(db, "flight", None)
    token = _bound.set((rec, thread, task, time.time(), rec.epoch) if rec else None)
    try:
        yield
    finally:
        try:
            _bound.reset(token)
        except ValueError:  # Generator finalized in another Context
            pass


def record(kind, data=None, *, ms=0, ok=None, parent="", job="", artifact="", sources=()):
    link = _bound.get()
    scope = current_scope()
    tid, cid = scope["turn_id"], scope["chat_id"]
    if not link or not tid or not cid:
        return ""
    rec, thread, task, started, epoch = link
    if rec.epoch != epoch:
        return ""
    sid = uuid.uuid4().hex
    try:
        rec.put(
            (
                tid,
                task or tid,
                cid,
                thread,
                scope["msg_id"],
                started,
                time.time(),
                sid,
                parent or _parent.get(),
                kind,
                ms,
                ok,
                str(job),
                artifact,
                freeze(data) if cid < 0 else None,
                tuple(sources) if cid < 0 else (),
            )
        )
    except Exception:
        rec.dropped += 1
    return sid


async def chat_post(post, *args, **kwargs):
    payload = kwargs["json"]
    # Remove volatile content before the recorder can even enqueue a turn.
    key = "input" if "input" in payload else "messages"
    visible_items = []
    for item in payload.get(key, []):
        if item.get("type") == "reasoning":
            continue
        field = "output" if item.get("type") == "function_call_output" else "content"
        parts = item.get(field)
        if isinstance(parts, list):
            item = {**item, field: [
                {"type": p["type"], "image_url": digest(str(p["image_url"]).encode())}
                if isinstance(p, dict) and p.get("type") in ("image_url", "input_image") and "image_url" in p else p
                for p in parts
            ]}
        visible_items.append(item)
    snapshot = {**payload, key: visible_items}
    snapshot.pop("include", None)
    sid = record("model.input", snapshot)
    started = time.monotonic()
    response = None
    visible = {}
    try:
        response = await post(*args, **kwargs)
        if sid and response.status_code == 200:
            try:
                obj = response.json()
                if "output" in obj:
                    visible = {"output": [i for i in obj["output"] if i.get("type") in ("message", "function_call")],
                               "usage": obj.get("usage")}
                else:
                    msg = obj["choices"][0]["message"]
                    visible = {
                        "content": msg.get("content"),
                        "tool_calls": msg.get("tool_calls"),
                        "usage": obj.get("usage"),
                    }
            except Exception:
                pass
        return response
    finally:
        status = getattr(response, "status_code", 0)
        record(
            "model.output",
            dict(visible, status=status, model=payload.get("model"),
                 failure=next((key for key in ("usage_limit_reached", "auth_unavailable", "rate_limit")
                               if status >= 400 and key in response.text[:3000]), None)),
            ms=int(1000 * (time.monotonic() - started)),
            ok=status == 200,
            parent=sid,
        )


_RECEIPT_COLUMNS = {
    "requester_id": "INTEGER NOT NULL DEFAULT 0",
    "operation_id": "TEXT NOT NULL DEFAULT ''",
    "source_chat_id": "INTEGER NOT NULL DEFAULT 0",
    "source_msg_id": "INTEGER NOT NULL DEFAULT 0",
    "delivery_kind": "TEXT NOT NULL DEFAULT ''",
    "delivery_revision": "INTEGER NOT NULL DEFAULT 1",
}

_RECEIPT_UPSERT = """
ON CONFLICT(chat_id,msg_id) DO UPDATE SET
    turn_id=COALESCE(NULLIF(turn_id,''),excluded.turn_id),
    thread_id=CASE WHEN verified=1 AND COALESCE(thread_id,0)<>0 THEN thread_id
                   ELSE COALESCE(NULLIF(excluded.thread_id,0),thread_id,excluded.thread_id) END,
    target_thread=COALESCE(NULLIF(target_thread,0),excluded.target_thread,target_thread),
    verified=CASE WHEN verified=1 THEN 1 ELSE COALESCE(excluded.verified,verified) END,
    requester_id=COALESCE(NULLIF(requester_id,0),excluded.requester_id),
    operation_id=COALESCE(NULLIF(operation_id,''),excluded.operation_id),
    source_chat_id=COALESCE(NULLIF(source_chat_id,0),excluded.source_chat_id),
    source_msg_id=COALESCE(NULLIF(source_msg_id,0),excluded.source_msg_id),
    delivery_kind=CASE WHEN delivery_kind='dialogue' AND excluded.delivery_kind<>''
                       THEN excluded.delivery_kind ELSE COALESCE(NULLIF(delivery_kind,''),excluded.delivery_kind) END,
    delivery_group_id=COALESCE(NULLIF(delivery_group_id,''),excluded.delivery_group_id),
    delivery_revision=max(delivery_revision,excluded.delivery_revision)
"""


async def bootstrap(db):
    con = db.conn
    receipt_cols = {r[1] for r in await (await con.execute("PRAGMA table_info(delivery_receipts)")).fetchall()}
    for name, spec in _RECEIPT_COLUMNS.items():
        if name not in receipt_cols:
            await con.execute(f"ALTER TABLE delivery_receipts ADD COLUMN {name} {spec}")
    # Safe migration for existing DBs created before v38.5 (incomplete_reason separation)
    cols = {r[1] for r in await (await con.execute("PRAGMA table_info(task_runs)")).fetchall()}
    if "incomplete_reason" not in cols:
        await con.execute("ALTER TABLE task_runs ADD COLUMN incomplete_reason TEXT NOT NULL DEFAULT ''")
        await con.execute(
            """UPDATE task_runs
               SET incomplete_reason = CASE
                   WHEN chat_id > 0 THEN 'dm_private'
                   WHEN incomplete = 1 THEN 'legacy_incomplete'
                   ELSE ''
               END
               WHERE incomplete_reason = ''"""
        )
        await con.commit()
    if not await (await con.execute("SELECT 1 FROM recorder_stats WHERE key='migrated'")).fetchone():
        # Use exact integer ids only. Do not infer delivery from text or nearby timestamps.
        await con.executescript(f"""
        BEGIN;
        UPDATE turn_traces SET turn_id='legacy-'||id WHERE turn_id='';
        INSERT OR IGNORE INTO review_coverage SELECT t.id, r.id FROM turn_traces t JOIN ai_reviews r
          ON (r.chat_id=0 OR t.chat_id=r.chat_id) AND t.id BETWEEN r.from_trace_id AND r.to_trace_id;
        INSERT INTO delivery_receipts
          (chat_id,msg_id,turn_id,thread_id,target_thread,verified,ts,requester_id,source_chat_id,source_msg_id)
        SELECT t.chat_id,j.value,t.turn_id,m.thread_id,NULL,NULL,t.ts,t.user_id,t.chat_id,t.trigger_msg_id
          FROM turn_traces t JOIN json_each(CASE WHEN json_valid(t.sent_msg_ids_json) THEN t.sent_msg_ids_json ELSE '[]' END) j
          LEFT JOIN messages m ON m.chat_id=t.chat_id AND m.msg_id=j.value
          WHERE t.turn_id!='' AND j.type='integer' AND j.value>0 ORDER BY t.id {_RECEIPT_UPSERT};
        INSERT INTO delivery_receipts
          (chat_id,msg_id,turn_id,thread_id,target_thread,verified,ts,requester_id,source_chat_id,source_msg_id)
        SELECT a.chat_id,a.msg_id,min(t.turn_id),m.thread_id,NULL,NULL,a.created_at,t.user_id,t.chat_id,t.trigger_msg_id
        FROM art_generations a JOIN messages m USING(chat_id,msg_id)
        JOIN turn_traces t ON t.chat_id=m.chat_id AND t.trigger_msg_id=m.reply_to_msg_id
        WHERE t.trigger_kind!='art_bg' AND instr(t.steps_json,a.job_id)>0 AND a.job_id!=''
        GROUP BY a.chat_id,a.msg_id HAVING count(*)=1 {_RECEIPT_UPSERT};
        UPDATE chat_feedback SET
          thread_id=coalesce(nullif(thread_id,0),json_extract(meta_json,'$.thread_id'),0),
          followup_msg_id=coalesce(nullif(followup_msg_id,0),json_extract(meta_json,'$.reply_msg_id'),
             json_extract(meta_json,'$.followup_msg_id'),0) WHERE json_valid(meta_json);
        UPDATE chat_feedback AS f SET turn_id=d.turn_id,thread_id=coalesce(nullif(f.thread_id,0),d.thread_id,0)
          FROM delivery_receipts d WHERE d.chat_id=f.chat_id AND d.msg_id=f.bot_msg_id AND f.turn_id='';
        INSERT INTO recorder_stats VALUES('migrated',1);
        COMMIT;
        """)
    db.flight = Recorder(db)


class Recorder:
    def __init__(self, db):
        self.db = db
        self.queue = deque()
        self.writer = None
        self.dropped = 0
        self.next_check = 0
        self.low = False
        self.epoch = 0

    def put(self, row):
        if len(self.queue) >= 128:
            self.dropped += 1
            return
        self.queue.append(row)
        if not self.writer or self.writer.done():
            self.writer = asyncio.create_task(self.run())

    async def flush(self):
        if self.writer:
            await asyncio.shield(self.writer)

    @staticmethod
    def pack(batch, low):
        runs, spans, blobs, snaps, sources = [], [], {}, [], []
        for tid, task, cid, thread, mid, start, ts, sid, parent, kind, ms, ok, job, art, data, ids in batch:
            inc_flag = int(low or cid > 0)
            inc_reason = "dm_private" if cid > 0 else ("low_disk" if low else "")
            runs.append(
                (
                    tid,
                    task,
                    f"{cid}/{thread}",
                    cid,
                    thread,
                    mid,
                    start,
                    get_bot_version(),
                    kind,
                    inc_flag,
                    inc_reason,
                )
            )
            spans.append((tid, sid, parent or tid, ts, kind, ms, ok, job, art))
            if low or data is None:
                continue
            sources.extend((cid, int(i), tid) for i in set(ids) | {mid} if i)
            parts = [data]
            if kind == "model.input":
                messages = data.pop("input" if "input" in data else "messages", [])
                tools = data.pop("tools", [])
                parts = [data, tools, *messages]
            for i, part in enumerate(parts):
                key, compressed = encode(part)
                blobs[key] = compressed
                snaps.append((sid, i, key))
        return runs, spans, blobs, snaps, sources

    async def run(self):
        con = self.db.conn
        while self.queue:
            epoch = self.epoch
            batch = [self.queue.popleft() for _ in range(min(16, len(self.queue)))]
            try:
                if time.time() > self.next_check:
                    async with self.db._write_lock:
                        await self.prune_locked()
                        await con.commit()
                runs, spans, blobs, snaps, sources = await asyncio.to_thread(self.pack, batch, self.low)
                async with self.db._write_lock:
                    if epoch != self.epoch:
                        continue
                    await con.execute("SAVEPOINT flight")
                    try:
                        await con.executemany(
                            """INSERT INTO task_runs(
                                turn_id, task_id, conversation_id, chat_id, thread_id,
                                msg_id, ts, version, state, incomplete, incomplete_reason
                            ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(turn_id) DO UPDATE SET
                                state=excluded.state,
                                incomplete=max(incomplete,excluded.incomplete),
                                incomplete_reason=CASE
                                    WHEN task_runs.incomplete_reason != '' THEN task_runs.incomplete_reason
                                    ELSE excluded.incomplete_reason
                                END""",
                            runs,
                        )
                        await con.executemany(
                            """INSERT INTO trace_spans(turn_id,span_id,parent_span_id,ts,kind,ms,ok,job_id,artifact_id)
                            VALUES(?,?,?,?,?,?,?,?,?)""",
                            spans,
                        )
                        await con.executemany("INSERT OR IGNORE INTO trace_blobs VALUES(?,?)", blobs.items())
                        await con.executemany("INSERT INTO context_snapshots VALUES(?,?,?)", snaps)
                        await con.executemany("INSERT OR IGNORE INTO trace_sources VALUES(?,?,?)", sources)
                        lost = self.dropped
                        await con.execute(
                            """INSERT INTO recorder_stats VALUES('dropped',?)
                            ON CONFLICT(key) DO UPDATE SET value=value+excluded.value""",
                            (lost,),
                        )
                        await con.execute("RELEASE flight")
                        self.dropped -= lost
                    except Exception:
                        await con.execute("ROLLBACK TO flight")
                        await con.execute("RELEASE flight")
                        raise
            except Exception as exc:
                self.dropped += len(batch)
                log.warning("flight batch unavailable (%s)", type(exc).__name__)

    async def prune_locked(self):
        con = self.db.conn
        now = time.time()
        await con.execute("DELETE FROM dm_turns WHERE started_at<?", (now - 7 * DAY,))
        await con.execute("DELETE FROM research_steps WHERE ts<?", (now - 2 * DAY,))
        self.next_check = now + 300
        self.low = shutil.disk_usage(self.db.path.parent).free < RESERVE
        total = (await (await con.execute("SELECT sum(length(data)) FROM trace_blobs")).fetchone())[0] or 0
        if self.low or total > CAP:
            await con.execute("""UPDATE task_runs SET incomplete=1,
                incomplete_reason=CASE WHEN incomplete_reason='' THEN 'low_disk' ELSE incomplete_reason END
                WHERE turn_id IN
                (SELECT turn_id FROM task_runs WHERE incomplete=0 ORDER BY ts LIMIT
                (SELECT 1+count(*)/10 FROM task_runs WHERE incomplete=0))""")
        await con.execute(
            """UPDATE turn_traces SET steps_json='[]',trigger_text='',final_text='',recall_json='{}',
            reasoning_preview='',error=CASE WHEN error!='' THEN 'error' ELSE '' END
            WHERE ts<? AND (steps_json!='[]' OR trigger_text!='' OR final_text!='' OR reasoning_preview!='')""",
            (now - 14 * DAY,),
        )
        for table, stamp in (("art_specs", "created_at"), ("art_attempts", "started_at")):
            await con.execute(
                f"DELETE FROM {table} WHERE (chat_id > 0 AND {stamp} < ?) OR (chat_id <= 0 AND {stamp} < ?)",
                (now - 3 * DAY, now - 14 * DAY),
            )
        await con.execute(
            """UPDATE art_generations SET raw_request='', scene_prompt='', ref_notes='', refs_json='[]',
               participants_json='[]', plan_json='{}', chain_spec_json='[]'
               WHERE (chat_id > 0 AND created_at < ?) OR (chat_id <= 0 AND created_at < ?)""",
            (now - 3 * DAY, now - 14 * DAY),
        )
        await con.execute(
            """UPDATE chat_feedback SET preview='',actor_name='',meta_json='{}'
            WHERE ts<? AND (preview!='' OR actor_name!='' OR meta_json!='{}')""",
            (now - 14 * DAY,),
        )
        await con.execute(
            """UPDATE decision_log SET input_state='',reason='',meta_json='{}'
            WHERE ts<? AND (input_state!='' OR reason!='' OR meta_json!='{}')""",
            (now - 14 * DAY,),
        )
        await con.execute(
            """UPDATE task_runs SET incomplete=1,
               incomplete_reason=CASE WHEN incomplete_reason='' THEN 'retention_14d' ELSE incomplete_reason END
               WHERE ts<? AND incomplete=0""",
            (now - 14 * DAY,),
        )
        await con.execute("DELETE FROM erased_msg_origins WHERE erased_at < ?", (now - 30 * DAY,))
        await con.execute("""DELETE FROM context_snapshots WHERE span_id IN
            (SELECT s.span_id FROM trace_spans s JOIN task_runs r USING(turn_id) WHERE r.incomplete=1)""")
        await con.execute(
            "DELETE FROM trace_blobs WHERE NOT EXISTS (SELECT 1 FROM context_snapshots c WHERE c.hash=trace_blobs.hash)"
        )
        for table in ("task_runs", "trace_spans", "scene_evaluations", "delivery_receipts"):
            await con.execute(f"DELETE FROM {table} WHERE ts<?", (now - 180 * DAY,))
        await con.execute(
            "DELETE FROM trace_sources WHERE turn_id NOT IN (SELECT turn_id FROM task_runs WHERE incomplete=0)"
        )

    async def _erase_research(self, cid, mids):
        """Forget only the steps that quote a deleted message, by its ID or its own words."""
        con = self.db.conn
        rows = await (await con.execute("SELECT id,msg_id,data FROM research_steps WHERE chat_id=?", (cid,))).fetchall()
        if not rows:
            return

        def plain(text):
            return " ".join(re.sub(r'\\+[nrt"]', " ", text or "").replace('"', " ").split()).casefold()

        gone = {int(m) for m in mids}
        words = []
        for mid in gone:
            row = await (await con.execute("SELECT text FROM messages WHERE chat_id=? AND msg_id=?", (cid, mid))).fetchone()
            text = plain(row[0])[:60] if row else ""
            if len(text) >= 12:
                words.append(text)
        hit = [(sid,) for sid, mid, data in rows
               if mid in gone or gone & {int(n) for n in re.findall(r"\d{1,12}", data)}
               or any(w in plain(data) for w in words)]
        await con.executemany("DELETE FROM research_steps WHERE id=?", hit)

    async def _erase_traces_for_mids(self, cid, mids):
        """Scrub only turn_traces triggered by, delivered as, or quoting a deleted message."""
        con = self.db.conn
        gone = {int(m) for m in mids if int(m) > 0}
        if not gone:
            return

        def plain(text):
            return " ".join(re.sub(r'\\+[nrt"]', " ", text or "").replace('"', " ").split()).casefold()

        words = []
        for mid in gone:
            row = await (await con.execute("SELECT text FROM messages WHERE chat_id=? AND msg_id=?", (cid, mid))).fetchone()
            text = plain(row[0])[:60] if row else ""
            if len(text) >= 12:
                words.append(text)

        gone_list = sorted(gone)
        cand_rows = {}
        for i in range(0, len(gone_list), 400):
            chunk = gone_list[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            cur = await con.execute(
                f"""SELECT id, trigger_msg_id, sent_msg_ids_json, trigger_text, final_text, steps_json
                   FROM turn_traces
                   WHERE (chat_id=? AND trigger_msg_id IN ({ph}))
                      OR turn_id IN (SELECT turn_id FROM trace_sources WHERE chat_id=? AND msg_id IN ({ph}))""",
                [cid, *chunk, cid, *chunk],
            )
            for r in await cur.fetchall():
                cand_rows[int(r[0])] = r

        hit = []
        id_pat = re.compile(rf"(?<!\d)#(?:{'|'.join(str(m) for m in sorted(gone))})(?!\d)") if gone else None
        for row_id, trig_mid, sent_raw, trig_txt, fin_txt, steps_raw in cand_rows.values():
            if not (trig_txt or fin_txt or (steps_raw and steps_raw != "[]")):
                continue
            sent_ids = set()
            try:
                sent_ids = {int(x) for x in json.loads(sent_raw or "[]") if str(x).lstrip("-").isdigit()}
            except Exception:
                pass
            if int(trig_mid or 0) in gone or (sent_ids & gone):
                hit.append((row_id,))
                continue
            blob = f"{trig_txt or ''} {fin_txt or ''} {steps_raw or ''}"
            if id_pat is not None and id_pat.search(blob):
                hit.append((row_id,))
                continue
            if words:
                blob_plain = plain(blob)
                if any(w in blob_plain for w in words):
                    hit.append((row_id,))
        if hit:
            await con.executemany(
                """UPDATE turn_traces SET steps_json='[]',trigger_text='',final_text='',recall_json='{}',
                phases_json='{}',reasoning_preview='',suppressed_reason='redacted' WHERE id=?""",
                hit,
            )

    async def erase_visual_forms_locked(self, cid, *, user_id=0):
        if user_id:
            await self.db.conn.execute(
                """DELETE FROM art_visual_forms WHERE (?=0 OR scope_chat_id=?) AND
                   (subject_id IN (?,?) OR CAST(source_json->>'author_id' AS INTEGER)=?
                    OR CAST(source_json->>'user_id' AS INTEGER)=?)""",
                (cid, cid, str(user_id), f"user:{user_id}", user_id, user_id))
        else:
            await self.db.conn.execute(
                """DELETE FROM art_visual_forms WHERE ?=0 OR scope_chat_id=?
                   OR CAST(COALESCE(source_json->>'chat_id',source_json->>'source_chat_id') AS INTEGER)=?""",
                (cid, cid, cid))

    async def _erase_art_generations(self, cid, mids=None, *, pending_originals=None):
        """Cascade-erase derived art_generations, sent_media_log and local art_originals for deleted messages/chats."""
        con = self.db.conn
        now = time.time()
        art_dir = self.db.path.parent / "art_originals"

        def _unlink_originals(target_cid: int, target_mids: set[int]) -> None:
            if pending_originals is not None:
                pending_originals.update((target_cid, mid) for mid in target_mids)
                return
            if not art_dir.is_dir():
                return
            from .art_originals import unlink_original
            for m in target_mids:
                unlink_original(art_dir, target_cid, m)

        if mids:
            gone = {int(m) for m in mids if int(m) > 0}
            if not gone:
                return
            await con.executemany(
                "INSERT INTO erased_msg_origins(chat_id, msg_id, erased_at) VALUES(?,?,?) "
                "ON CONFLICT(chat_id, msg_id) DO UPDATE SET erased_at=excluded.erased_at",
                [(int(cid), m, now) for m in sorted(gone)],
            )
            cur = await con.execute(
                "SELECT msg_id, source_msg_id, plan_json, refs_json FROM art_generations WHERE chat_id=?",
                (int(cid),),
            )
            await con.execute(
                """DELETE FROM art_visual_forms
                   WHERE CAST(COALESCE(source_json->>'chat_id',source_json->>'source_chat_id',scope_chat_id) AS INTEGER)=?
                     AND CAST(COALESCE(source_json->>'msg_id',source_json->>'source_msg_id') AS INTEGER)
                         IN (SELECT value FROM json_each(?))""", (int(cid), json.dumps(list(gone))))
            del_mids: set[int] = set()
            def uses_deleted_ref(raw):
                try:
                    refs = json.loads(raw or "[]")
                except (TypeError, ValueError):
                    return False
                for ref in refs if isinstance(refs, list) else ():
                    if isinstance(ref, dict):
                        source_chat = ref.get("source_chat_id") or ref.get("chat_id") or cid
                        if str(source_chat) != str(cid):
                            continue
                        mid = str(ref.get("msg_id") or ref.get("source_msg_id") or 0)
                        if mid.isdecimal() and int(mid) in gone:
                            return True
                    elif isinstance(ref, str) and any(int(m) in gone for m in re.findall(r"#(\d+)", ref)):
                        return True
                return False

            for row_mid, src_mid, plan_raw, refs_raw in await cur.fetchall():
                rm = int(row_mid or 0)
                sm = int(src_mid or 0)
                ask_mid = 0
                if plan_raw:
                    try:
                        pd = json.loads(plan_raw)
                        if isinstance(pd, dict) and str(pd.get("ask_msg_id") or "").lstrip("-").isdigit():
                            ask_mid = int(pd.get("ask_msg_id") or 0)
                    except Exception:
                        pass
                if rm in gone or sm in gone or ask_mid in gone or uses_deleted_ref(refs_raw):
                    del_mids.add(rm)
            all_scrub = gone | del_mids
            if del_mids:
                dm_list = sorted(del_mids)
                for i in range(0, len(dm_list), 400):
                    ch = dm_list[i : i + 400]
                    ph = ",".join("?" for _ in ch)
                    await con.execute(f"DELETE FROM art_generations WHERE chat_id=? AND msg_id IN ({ph})", [int(cid), *ch])
            if all_scrub:
                sc_list = sorted(all_scrub)
                has_visual_log = await (await con.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sent_media_log'"
                )).fetchone()
                for i in range(0, len(sc_list), 200):
                    ch = sc_list[i : i + 200]
                    ph = ",".join("?" for _ in ch)
                    await con.execute(
                        f"""DELETE FROM art_attempts WHERE chat_id=? AND
                        (source_msg_id IN ({ph}) OR delivered_msg_id IN ({ph}) OR (job_id,revision) IN
                        (SELECT job_id,revision FROM art_specs WHERE chat_id=? AND
                         (source_msg_id IN ({ph}) OR delivered_msg_id IN ({ph}))))""",
                        [int(cid), *ch, *ch, int(cid), *ch, *ch])
                    await con.execute(
                        f"DELETE FROM art_specs WHERE chat_id=? AND (source_msg_id IN ({ph}) OR delivered_msg_id IN ({ph}))",
                        [int(cid), *ch, *ch])
                    await con.execute(
                        f"DELETE FROM art_job_state WHERE chat_id=? AND delivered_msg_id IN ({ph})",
                        [int(cid), *ch])
                    await con.execute(
                        f"DELETE FROM art_series_pages WHERE chat_id=? AND delivered_msg_id IN ({ph})",
                        [int(cid), *ch])
                    await con.execute(f"DELETE FROM delivery_receipts WHERE chat_id=? AND msg_id IN ({ph})", [int(cid), *ch])
                    if has_visual_log:
                        await con.execute(f"DELETE FROM sent_media_log WHERE chat_id=? AND msg_id IN ({ph})", [int(cid), *ch])
                _unlink_originals(int(cid), all_scrub)
        else:
            await con.execute(
                "INSERT INTO erased_msg_origins(chat_id, msg_id, erased_at) VALUES(?, 0, ?) "
                "ON CONFLICT(chat_id, msg_id) DO UPDATE SET erased_at=excluded.erased_at",
                (int(cid), now),
            )
            await self.erase_visual_forms_locked(cid)
            for table in ("art_attempts", "art_specs", "art_job_state", "art_series_pages"):
                await con.execute(f"DELETE FROM {table} WHERE ?=0 OR chat_id=?", (int(cid), int(cid)))
            if int(cid) == 0:
                cur = await con.execute("SELECT chat_id, msg_id FROM art_generations")
                for target, mid in await cur.fetchall():
                    _unlink_originals(target, {mid})
                await con.execute("DELETE FROM art_generations")
                try:
                    await con.execute("DELETE FROM sent_media_log")
                except sqlite3.OperationalError:
                    pass
            else:
                cur = await con.execute("SELECT msg_id FROM art_generations WHERE chat_id=?", (int(cid),))
                all_mids = {int(r[0]) for r in await cur.fetchall() if int(r[0] or 0) > 0}
                await con.execute("DELETE FROM art_generations WHERE chat_id=?", (int(cid),))
                try:
                    await con.execute("DELETE FROM sent_media_log WHERE chat_id=?", (int(cid),))
                except sqlite3.OperationalError:
                    pass
                _unlink_originals(int(cid), all_mids)

    async def erase_locked(self, cid, mids=None, *, user_id=0, pending_originals=None):
        from .telemetry import get_telemetry
        self.epoch += 1
        self.dropped += len(self.queue)
        self.queue.clear()
        con = self.db.conn
        if mids:
            await self._erase_research(cid, mids)
            await self._erase_traces_for_mids(cid, mids)
            await self._erase_art_generations(cid, mids)
            await con.executemany(
                """UPDATE task_runs SET incomplete=1, incomplete_reason='erased' WHERE turn_id IN
                (SELECT turn_id FROM trace_sources WHERE chat_id=? AND msg_id=?)""",
                [(cid, m) for m in mids],
            )
        else:
            await con.execute("DELETE FROM research_steps WHERE chat_id=? OR ?=0", (cid, cid))
            if user_id:
                await self.erase_visual_forms_locked(cid, user_id=user_id)
                # Unlike shared prompt traces, delivery attribution has an exact owner.
                cur = await con.execute(
                    """SELECT chat_id,msg_id FROM messages WHERE sender_id=? AND (?=0 OR chat_id=?)
                       UNION SELECT chat_id,msg_id FROM memory_source_state
                         WHERE speaker_user_id=? AND (?=0 OR chat_id=?)
                       UNION SELECT d.chat_id,d.msg_id FROM delivery_receipts d
                       LEFT JOIN turn_traces t ON t.turn_id=d.turn_id AND t.chat_id=d.chat_id
                       WHERE (?=0 OR d.chat_id=?) AND (d.requester_id=? OR (d.requester_id=0 AND t.user_id=?)
                         OR EXISTS (SELECT 1 FROM memory_source_state s
                            WHERE s.chat_id=COALESCE(NULLIF(d.source_chat_id,0),d.chat_id)
                              AND s.msg_id=d.source_msg_id AND s.speaker_user_id=?))""",
                    (user_id,cid,cid,user_id,cid,cid,cid,cid,user_id,user_id,user_id),
                )
                targets = {}
                for chat, mid in await cur.fetchall():
                    targets.setdefault(chat, []).append(mid)
                for chat, ids in targets.items():
                    await self._erase_art_generations(chat, ids, pending_originals=pending_originals)
            else:
                await self._erase_art_generations(cid, None)
            # Memory may be embedded in another participant's prompt in this chat.
            await con.execute(
                "UPDATE task_runs SET incomplete=1, incomplete_reason='erased' WHERE chat_id=? OR ?=0",
                (cid, cid),
            )
            await con.execute(
                """UPDATE turn_traces SET steps_json='[]',trigger_text='',final_text='',recall_json='{}',
                reasoning_preview='',suppressed_reason='redacted' WHERE turn_id IN (SELECT turn_id FROM task_runs WHERE incomplete=1 AND (chat_id=? OR ?=0))""",
                (cid, cid),
            )
        await con.execute(
            "DELETE FROM scene_evaluations WHERE turn_id IN (SELECT turn_id FROM task_runs WHERE incomplete=1)"
        )
        tel = get_telemetry()
        if tel is not None:
            tel.scrub_chat_msgs(int(cid), mids)
        if user_id:
            # Retention is independent of erasure. Never expire unrelated receipts here.
            await con.execute("""DELETE FROM context_snapshots WHERE span_id IN
                (SELECT span_id FROM trace_spans JOIN task_runs USING(turn_id) WHERE incomplete=1)""")
            await con.execute("DELETE FROM trace_blobs WHERE NOT EXISTS (SELECT 1 FROM context_snapshots c WHERE c.hash=trace_blobs.hash)")
            await con.execute("DELETE FROM trace_sources WHERE turn_id IN (SELECT turn_id FROM task_runs WHERE incomplete=1)")
        else:
            await self.prune_locked()


async def is_origin_erased_locked(con, chat_id: int, msg_ids: list[int] | tuple[int, ...] = (), *, created_at: float = 0.0) -> bool:
    """Return True if chat_id (whole chat erase after created_at) or any msg_id in msg_ids was explicitly erased."""
    cid = int(chat_id or 0)
    if not cid:
        return False
    cur = await con.execute(
        "SELECT erased_at FROM erased_msg_origins WHERE chat_id IN (?, 0) AND msg_id = 0 ORDER BY erased_at DESC LIMIT 1",
        (cid,),
    )
    row = await cur.fetchone()
    if row is not None:
        er_ts = float(row[0] or 0.0)
        if created_at <= 0.0 or er_ts >= float(created_at):
            return True
    clean_ids = sorted({int(m) for m in (msg_ids or ()) if int(m or 0) > 0})
    if not clean_ids:
        return False
    ph = ",".join("?" for _ in clean_ids)
    cur2 = await con.execute(
        f"SELECT 1 FROM erased_msg_origins WHERE chat_id = ? AND msg_id IN ({ph}) LIMIT 1",
        [cid, *clean_ids],
    )
    return (await cur2.fetchone()) is not None


async def save_receipts(con, cid, tid, ids, steps, *, requester_id=0, operation_id="",
                        source_chat_id=0, source_msg_id=0, delivery_kind="", delivery_group_id="",
                        delivery_revision=1, thread_id=None, target_thread=None, verified=None):
    for mid in ids or ():
        if int(mid or 0) <= 0:
            continue
        check = {}
        kind, operation = delivery_kind, operation_id
        for step in steps:
            if mid in (step.get("sent_ids") or ()) and step.get("tool") in (
                "python_repl", "send_voice", "video_director", "generate_music", "generate_art"
            ) and not operation_id:
                kind = step["tool"]
                operation = step.get("operation_id") or f"{tid}:{kind}:{mid}"
            proof = step.get("receipt") or (step if step.get("tool") == "delivery_receipt" else {})
            if isinstance(proof, dict) and mid in (proof.get("sent_ids") or []):
                check = proof
        observed = next((a for a in check.get("actual", [])
                         if a.get("id") == mid and a.get("chat") == cid), {})
        topic = observed.get("topic")
        if topic is not None:
            reply = observed.get("reply")
            await con.execute(
                """UPDATE messages SET thread_id=?,reply_to_msg_id=?
                   WHERE chat_id=? AND msg_id=? AND is_bot=1""",
                (topic, None if reply == topic else reply, cid, mid),
            )
        # A failed readback must not masquerade as the intended destination.
        await con.execute(
            """INSERT INTO delivery_receipts
               (chat_id,msg_id,turn_id,thread_id,target_thread,verified,ts,requester_id,operation_id,
                source_chat_id,source_msg_id,delivery_kind,delivery_group_id,delivery_revision)
               SELECT :cid,:mid,:tid,CASE WHEN :checked THEN :actual ELSE COALESCE(:thread,
                      (SELECT thread_id FROM messages WHERE chat_id=:cid AND msg_id=:mid)) END,
                      :target,:verified,:ts,:requester,:operation,:source_chat,:source_msg,:kind,:group_id,:revision
               WHERE NOT EXISTS (SELECT 1 FROM erased_msg_origins WHERE chat_id=:cid AND msg_id=:mid)
                 AND NOT EXISTS (SELECT 1 FROM erased_msg_origins
                                 WHERE chat_id=:source_chat AND msg_id=:source_msg AND msg_id>0)
               """ + _RECEIPT_UPSERT,
            dict(cid=cid, mid=mid, tid=tid or "", checked=bool(check), actual=topic, thread=thread_id,
                 target=check.get("expected_topic", target_thread), verified=check.get("ok", verified),
                 ts=time.time(), requester=int(requester_id or 0), operation=operation or "",
                 source_chat=source_chat_id or (cid if source_msg_id else 0), source_msg=source_msg_id or 0,
                 kind=kind or "", group_id=delivery_group_id or "", revision=delivery_revision or 1),
        )
        await con.execute(
            """UPDATE chat_feedback SET turn_id=? WHERE turn_id='' AND chat_id=? AND bot_msg_id=?""",
            (tid or "", cid, mid),
        )
