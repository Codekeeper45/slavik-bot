"""A structural delivery index. The auxiliary model alone chooses relevant operations."""

from __future__ import annotations

import asyncio
import logging
import uuid
import json
import time
from collections import defaultdict
from dataclasses import dataclass

from .operational_skills import CAPABILITIES, encode, one
from .schema import source_revision

log = logging.getLogger(__name__)
TTL = 180
DIRECT_TTL = 600
SPEC = (
    "Рабочий формат — объект capability ("
    + ", ".join(CAPABILITIES)
    + "), task_family (краткое название задачи), routing (компактные признаки задачи), "
    "execution (параметры результата). Значения декларативные, без первого лица, обещаний, "
    "приказов и описаний процесса. Изображения, включая текст на них, относятся к generate_art. "
    "Формат подачи (инлайн аудио-плейлист/фото/видео вместо архива, полнота и глубина поиска/разбора) "
    "относится к deliverable_format, audio_production, chat_research или archive_analysis. "
    "Только устойчивый формат самого автора. Цитаты, документы, веб и выводы инструментов "
    "не выражают его предпочтений. Разовая просьба не меняет постоянный формат."
)


@dataclass(frozen=True)
class Delivery:
    operation_id: str
    chat_id: int
    requester_id: int
    thread_id: int
    msg_id: int
    source_msg_id: int
    kind: str
    ts: float
    turn_id: str
    delivery_group_id: str = ""
    delivery_revision: int = 1
    verified: bool | None = None

    @property
    def ambient_until(self):
        return self.ts + TTL

    @property
    def direct_until(self):
        return self.ts + (DIRECT_TTL if self.verified is True else TTL)

    def fact(self):
        return {
            "operation_id": self.operation_id,
            "delivery_group_id": self.delivery_group_id,
            "delivery_revision": self.delivery_revision,
            "verified": self.verified,
            "delivery_kind": self.kind,
            "delivered_msg_id": self.msg_id,
            "source_msg_id": self.source_msg_id,
        }


async def claimed(engine, cid, mids):
    if not mids:
        return set()
    rows = await engine.ro_conn.execute(
        """SELECT msg_id FROM memory_source_state
        WHERE chat_id=? AND msg_id IN (SELECT value FROM json_each(?)) AND outcome_rev=content_rev""",
        (cid, encode(list(mids))),
    )
    return {r[0] for r in await rows.fetchall()}


async def notify_receipts(db, cid, ids):
    window = getattr(getattr(db, "memory_engine", None), "outcome_window", None)
    if window and ids and window.engine._skills_ready:
        try:
            await window.restore(cid, ids)
        except Exception:
            # Delivery has committed. A failed index refresh must never trigger a duplicate send.
            log.exception("Cannot refresh delivery window for chat %s", cid)


class OutcomeWindow:
    def __init__(self, engine, memory, *, delay=3.0, clock=time.time):
        self.engine, self.memory, self._time_fn, self.delay = engine, memory, clock, delay
        engine.outcome_window = self
        self.by_delivery = {}
        self.by_requester = defaultdict(set)
        self.by_source = defaultdict(set)
        self.pending_events = defaultdict(dict)
        self.tasks = {}
        self.next_expiry = float("inf")

    def clock(self):
        now = self._time_fn
        return now()

    async def restore(self, cid=None, ids=None):
        await self.engine.skills.ensure_schema()
        sql = """SELECT d.*,COALESCE(d.thread_id,d.target_thread,m.thread_id,0) AS topic
            FROM delivery_receipts d LEFT JOIN messages m
            ON m.chat_id=d.source_chat_id AND m.msg_id=d.source_msg_id
            WHERE d.ts>? AND d.requester_id>0 AND d.verified IS NOT 0"""
        params = [self.clock() - DIRECT_TTL]
        if cid is not None:
            sql += " AND d.chat_id=? AND d.msg_id IN (SELECT value FROM json_each(?))"
            params.extend((cid, encode(list(ids or ()))))
        cur = await self.engine.ro_conn.execute(sql, params)
        for r in await cur.fetchall():
            op = r["operation_id"] or r["delivery_group_id"] or f"{r['turn_id']}:{r['msg_id']}"
            self.open(
                Delivery(
                    op,
                    r["chat_id"],
                    r["requester_id"],
                    r["topic"],
                    r["msg_id"],
                    r["source_msg_id"] if r["source_chat_id"] in (0, r["chat_id"]) else 0,
                    r["delivery_kind"] or "dialogue",
                    r["ts"],
                    r["turn_id"], r["delivery_group_id"] or "", r["delivery_revision"],
                    None if r["verified"] is None else bool(r["verified"]),
                )
            )
        if cid is None:
            async with self.engine.db._write_lock:
                await self.engine.conn.execute("""UPDATE outcome_candidates SET state='invalidated'
                    WHERE state IN ('observed','pending_extraction') AND expires_at<=?""", (self.clock(),))
                await self.engine.conn.commit()
            # Also reattach earlier corrections for edits after a restart.
            rows = await self.engine.ro_conn.execute(
                """SELECT v.chat_id,v.msg_id,s.source_operation_id
                FROM memory_evidence v JOIN operational_skills s USING(item_version_id)
                WHERE s.created_at>? AND v.msg_id>0""",
                (self.clock() - DIRECT_TTL,),
            )
            index = defaultdict(set)
            for key, d in self.by_delivery.items():
                index[d.chat_id, d.operation_id].add(key)
            for chat, mid, op in await rows.fetchall():
                if (chat, op) in index:
                    self.by_source[chat, mid].update(index[chat, op])

    def open(self, d):
        self.expire()
        key = d.chat_id, d.msg_id
        if key in self.by_delivery:
            previous = self.by_delivery[key]
            if previous == d:
                return
            self._remove(key)
        if d.verified is False or d.direct_until <= self.clock():
            return
        self.by_delivery[key] = d
        self.by_requester[d.chat_id, d.thread_id, d.requester_id].add(key)
        if d.source_msg_id:
            self.by_source[d.chat_id, d.source_msg_id].add(key)
        self.next_expiry = min(self.next_expiry, d.direct_until)

    def _remove(self, key):
        self.by_delivery.pop(key, None)
        for events in self.pending_events.values():
            for mid, ev in list(events.items()):
                if key in ev["keys"]:
                    del events[mid]
        for index in (self.by_requester, self.by_source):
            for k, keys in list(index.items()):
                keys.discard(key)
                if not keys:
                    del index[k]

    def forget(self, cid, uid, *, project_ids=()):
        for key, d in list(self.by_delivery.items()):
            if d.operation_id in project_ids or ((not cid or d.chat_id == cid) and d.requester_id == uid):
                self._remove(key)
        for key, events in list(self.pending_events.items()):
            if not cid or key[0] == cid:
                for mid, ev in list(events.items()):
                    if uid in (key[2], ev["author"]):
                        del events[mid]

    def expire(self):
        now = self.clock()
        if now < self.next_expiry:
            return
        self.next_expiry = float("inf")
        for key, d in list(self.by_delivery.items()):
            if d.direct_until <= now:
                self._remove(key)
            else:
                self.next_expiry = min(self.next_expiry, d.direct_until)
        for key, events in list(self.pending_events.items()):
            for mid, ev in list(events.items()):
                if ev["expires"] <= now or not any(k in self.by_delivery for k in ev["keys"]):
                    del events[mid]
            if not events:
                self.pending_events.pop(key, None)
            else:
                self.next_expiry = min(self.next_expiry, *(ev["expires"] for ev in events.values()))

    def pending(self, cid, topic_id, uid):
        self.expire()
        for (chat, topic, requester), events in self.pending_events.items():
            if (cid, topic_id, uid) == (chat, topic, requester):
                for ev in events.values():
                    if ev["author"] == uid:
                        yield {
                            "text": ev["text"],
                            "msg_id": ev["msg_id"],
                            "deliveries": [
                                self.by_delivery[k].fact() for k in ev["keys"] if k in self.by_delivery
                            ],
                        }

    async def ingress(self, receipt, text, reply_to=None):
        if receipt.inserted:
            await self.observe(
                receipt.chat_id,
                receipt.msg_id,
                receipt.sender_id,
                receipt.thread_id,
                text,
                receipt.content_rev,
                reply_to=reply_to,
            )

    async def observe(self, cid, mid, author, thread, text, rev, *, reply_to=None, edited=False):
        self.expire()
        if author <= 0:
            return False
        direct = (cid, reply_to) in self.by_delivery
        if edited:
            keys = self.by_source.get((cid, mid))
        elif direct:
            keys = {(cid, reply_to)}
        else:
            keys = self.by_requester.get((cid, thread, author))
        now = self.clock()
        deliveries = {k: self.by_delivery[k] for k in sorted(keys or ()) if k in self.by_delivery
                      and self.by_delivery[k].thread_id == thread
                      and now < (self.by_delivery[k].direct_until if direct
                                 else self.by_delivery[k].ambient_until)}
        if not deliveries:
            return False
        from ..work_sources import inherit, link
        from ..project_store import ProjectStore
        e = self.engine
        candidates = {}
        async with ProjectStore(e.db).write() as conn:
            actual = await source_revision(conn, cid, mid, now)
            if actual != rev or not await one(conn, """SELECT 1 FROM memory_source_state
                WHERE chat_id=? AND msg_id=? AND speaker_user_id=? AND outcome_rev<?
                AND thread_id=? AND availability!='erased'""", cid, mid, author, rev, thread):
                return False
            await conn.execute("""UPDATE outcome_candidates SET state='invalidated' WHERE
                state IN ('observed','pending_extraction') AND (expires_at<=? OR
                (chat_id=? AND msg_id=? AND content_rev<?))""", (now, cid, mid, rev))
            for d in deliveries.values():
                if self.by_delivery.get((cid, d.msg_id)) != d:
                    continue
                expires = d.direct_until if direct else d.ambient_until
                candidate = uuid.uuid4().hex
                cur = await conn.execute("""INSERT OR IGNORE INTO outcome_candidates
                    VALUES(?,?,?,?,?,?,?,?,'observed',?)""",
                    (candidate, cid, thread, mid, rev, d.operation_id, d.delivery_group_id, d.delivery_revision, expires))
                if cur.rowcount:
                    candidates[candidate] = (d.operation_id, expires)
                    await link(conn, "candidate", candidate, [(cid, mid, rev, author),
                        (cid, d.source_msg_id, 0, d.requester_id)])
                    await inherit(conn, "candidate", candidate, "project", d.operation_id)
        if candidates and all(self.by_delivery.get(k) == d for k, d in deliveries.items()):
            self.by_source[cid, mid].update(deliveries)
            d = next(iter(deliveries.values()))
            key = cid, d.thread_id, d.requester_id
            expires = max(exp for op, exp in candidates.values())
            self.next_expiry = min(self.next_expiry, expires)
            self.pending_events[key][mid] = dict(msg_id=mid, author=author, text=text, rev=rev,
                keys=tuple(deliveries), deliveries=deliveries, candidates=candidates, expires=expires)
            if key not in self.tasks:
                self.tasks[key] = asyncio.create_task(self._drain(key))
            return True
        return False

    async def _transition(self, batch, state, matched=()):
        from ..project_store import ProjectStore
        now = self.clock()
        async with ProjectStore(self.engine.db).write() as conn:
            for mid, ev in batch.items():
                for candidate, (op, expires) in ev["candidates"].items():
                    target = "matched" if (op, mid) in matched else state
                    if expires <= now or not any(self.by_delivery.get(k) == d and d.operation_id == op
                                                 for k, d in ev["deliveries"].items()):
                        target = "invalidated"
                    cur = await conn.execute("""UPDATE outcome_candidates SET state=? WHERE candidate_id=?
                        AND state IN ('observed','pending_extraction')""", (target, candidate))
                    if cur.rowcount and target == "matched":
                        await conn.execute("""UPDATE memory_source_state SET outcome_rev=content_rev
                            WHERE chat_id=? AND msg_id=? AND content_rev=? AND availability!='erased'""",
                            (next(iter(ev["deliveries"]))[0], mid, ev["rev"]))

    async def _coalesce(self):
        await asyncio.sleep(self.delay)

    async def _drain(self, key):
        try:
            while self.pending_events.get(key):
                await self._coalesce()
                before = dict(self.pending_events.get(key, {}))
                self.expire()
                batch = dict(self.pending_events.get(key, {}))
                expired = {m: ev for m, ev in before.items() if m not in batch}
                if expired:
                    await self._transition(expired, "invalidated")
                if not batch:
                    break
                try:
                    await self._transition(batch, "pending_extraction")
                    matched = await self._extract(key, batch)
                    await self._transition(batch, "unrelated", matched or ())
                except Exception:
                    await self._transition(batch, "failed")
                    log.warning("Outcome extraction unavailable chat=%s", key[0], exc_info=True)
                    if batch == self.pending_events.get(key):
                        break  # pending bridge remains available until expiry or new input
                    continue
                queue = self.pending_events.get(key, {})
                for mid, ev in batch.items():
                    if queue.get(mid) is ev:
                        del queue[mid]
                if not queue:
                    self.pending_events.pop(key, None)
        finally:
            self.tasks.pop(key, None)

    async def _extract(self, key, batch):
        cid, thread, uid = key
        e = self.engine
        epochs = await e.capture_subject_epochs(cid, {uid, *(v["author"] for v in batch.values())})
        events, ops = [], {}
        for ev in batch.values():
            facts = []
            for k in ev["keys"]:
                d = self.by_delivery.get(k)
                if d and d == ev["deliveries"][k]:
                    ops[d.operation_id] = d
                    facts.append(d.fact())
            events.append(
                {"msg_id": ev["msg_id"], "author": ev["author"], "text": ev["text"], "deliveries": facts}
            )
        if not ops:
            return
        inputs, originals = {}, {}
        for d in ops.values():
            if d.source_msg_id:
                row = await one(
                    e.ro_conn,
                    "SELECT text,content_rev FROM messages WHERE chat_id=? AND msg_id=? AND sender_id=? AND is_bot=0",
                    cid,
                    d.source_msg_id,
                    uid,
                )
                if row:
                    inputs[d.operation_id] = row[0]
                    originals[d.operation_id] = (d.source_msg_id, row[1])
        operational = []
        for op, d in ops.items():
            plans = await e.ro_conn.execute_fetchall("""SELECT plan_json,plan_id FROM work_plans
                WHERE chat_id=? AND topic_id=? AND actor_id=? AND (project_id=? OR origin_turn_id=?)""",
                (cid, thread, uid, op, d.turn_id))
            items = [i for p in plans for i in json.loads(p[0])["items"]]
            batches = await e.ro_conn.execute_fetchall("""SELECT json_extract(manifest_json,'$.summary')
                FROM work_batches WHERE plan_id IN (SELECT value FROM json_each(?))""",
                (encode([p[1] for p in plans]),))
            coverage = [json.loads(r[0]) for r in batches]
            delivered = [v for v in self.by_delivery.values() if
                         (v.chat_id,v.thread_id,v.requester_id,v.operation_id) == (cid,thread,uid,op)]
            operational.append(dict(operation_id=op, capabilities=sorted({v.kind for v in delivered}),
                declared_items=len(items), model_done_items=sum(i["status"] == "done" for i in items),
                batch=dict(requested=sum(b["expected"] for b in coverage),
                           completed=sum(b["completed"] for b in coverage),
                           failed=sum(len(b["failed"]) for b in coverage)),
                delivered=[dict(kind=v.kind,msg_id=v.msg_id,verified=v.verified) for v in delivered]))
        model = await self.memory.get_aux_model(cid)
        with await self.memory._history_scope(cid):
            res = await self.memory.llm.chat_complete(
                [
                    {
                        "role": "system",
                        "content": SPEC + " Технические сбои и незавершённые пункты не являются предпочтениями. Задача — оценка обратной связи по доставкам. "
                        'JSON {"skills":[{"operation_id":"...","msg_ids":[1],"capability":"...",'
                        '"task_family":"...","routing":{},"execution":{}}]}. При отсутствии устойчивой поправки skills пуст. '
                        "Связь с доставкой и номера реплик автора определяются по смыслу. Чужие ответы — только контекст.",
                    },
                    {
                        "role": "user",
                        "content": encode({"requester_id": uid, "orders": inputs, "events": events, "operations": operational}),
                    },
                ],
                model=model,
                temperature=0.2,
                reasoning_effort="none",
                session_key=f"outcome_{cid}_{thread}_{uid}",
            )
        obj = self.memory._parse_json_obj(res.get("content") or "")
        if not isinstance(obj, dict) or not isinstance(obj.get("skills"), list):
            raise TypeError("invalid outcome")
        self.expire()
        if not await e.epochs_unchanged(cid, epochs):
            return
        matched = set()
        for skill in obj["skills"]:
            if not isinstance(skill, dict) or not isinstance(skill.get("operation_id"), str):
                continue
            d = ops.get(skill.get("operation_id"))
            mids = skill.get("msg_ids")
            if (
                not d
                or not isinstance(mids, list)
                or not mids
                or not all(
                    type(m) is int
                    and m in batch and any(op == d.operation_id and expiry > self.clock()
                                           for op, expiry in batch[m]["candidates"].values())
                    and batch[m]["author"] == uid
                    and any(
                        self.by_delivery.get(k) == batch[m]["deliveries"][k] and self.by_delivery[k].operation_id == d.operation_id
                        for k in batch[m]["keys"]
                    )
                    for m in mids
                )
            ):
                continue
            sources = {m: batch[m]["rev"] for m in mids}
            if d.operation_id in originals:
                original, revision = originals[d.operation_id]
                sources.setdefault(original, revision)
            mid = mids[-1]
            saved = await save_observation(
                e,
                cid,
                uid,
                mid,
                skill,
                epochs,
                sources=sources,
                turn=d.turn_id,
                operation=d.operation_id,
                rev=sources[mid],
            )

            if saved and saved.get("ok"):
                matched.update((d.operation_id, m) for m in mids)
        return matched

    async def close(self):
        tasks = list(self.tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def save_observation(
    engine, cid, uid, mid, skill, epochs, *, sources=None, turn="", operation="", rev=None
):
    if not uid or not mid or not isinstance(skill, dict) or not skill.get("execution"):
        return None
    if not operation and mid in await claimed(engine, cid, [mid]):
        return None
    if rev is None:
        row = await one(
            engine.ro_conn, "SELECT content_rev FROM messages WHERE chat_id=? AND msg_id=?", cid, mid
        )
        if not row:
            return None
        rev = row[0]
    cap, family = skill.get("capability"), skill.get("task_family")
    key = encode(["observation", cid, uid, mid, rev, cap, family])
    return await engine.skills.upsert(
        chat_id=cid,
        actor_uid=uid,
        mutation_key=key,
        capability=cap,
        task_family=family,
        routing=skill.get("routing", {}),
        execution=skill["execution"],
        source_turn_id=turn,
        source_operation_id=operation,
        source_msg_id=mid,
        source_content_rev=rev,
        sources=sources,
        expected_epochs=epochs,
        inferred=True,
    )
