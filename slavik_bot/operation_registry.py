"""Unified Chat Operation Registry (v38.5) — Single source of objective runtime facts
for ALL long-running or asynchronous chat operations (`art`, `tts`, `background_task`, `sandbox`).

Constitutional invariants:
- Pure facts only (`op_id`, `kind`, `trigger_msg_id`, `status`, `started_at`, `last_heartbeat_at`, `revision`).
- Zero arbitrary age cutoffs (e.g., old 180s/150s hiding of live art jobs): an operation remains
  active as long as its real lifecycle `status` is active (`queued`, `running`, `qa_repair`,
  `clarification_edit`, `delivering`).
- Rendered strictly into `volatile_tail` (never static prefix) so KV-cache reuse stays intact.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Optional

ACTIVE_OP_STATUSES = frozenset({
    "queued", "waiting_child", "waiting_resource", "paused",
    "running",
    "qa_repair",
    "clarification_edit",
    "delivering",
})

TERMINAL_OP_STATUSES = frozenset({
    "done", "completed", "uncertain",
    "failed",
    "cancelled",
})


@dataclass
class OperationRecord:
    op_id: str
    kind: str  # "art" | "tts" | "background_task" | "sandbox"
    chat_id: int
    user_id: int = 0
    user_name: str = ""
    trigger_msg_id: int = 0
    status: str = "queued"
    summary: str = ""
    started_at: float = field(default_factory=time.time)
    last_heartbeat_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    requested_revision: int = 1
    rendered_revision: int = 0
    qa_revision: int = 0
    delivered_revision: int = 0
    delivered_msg_ids: list[int] = field(default_factory=list)
    error: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def is_active(self) -> bool:
        return self.status in ACTIVE_OP_STATUSES

    def to_fact_dict(self, now: Optional[float] = None) -> dict[str, Any]:
        ts_now = float(now if now is not None else time.time())
        end_ts = self.finished_at if (self.finished_at and not self.is_active) else ts_now
        return {
            "op_id": self.op_id,
            "kind": self.kind,
            "chat_id": int(self.chat_id),
            "user_id": int(self.user_id or 0),
            "user_name": self.user_name[:40],
            "trigger_msg_id": int(self.trigger_msg_id or 0),
            "status": self.status,
            "summary": self.summary[:160],
            "elapsed_sec": max(0, int(end_ts - float(self.started_at or ts_now))),
            "heartbeat_age_sec": max(0, int(ts_now - float(self.last_heartbeat_at or self.started_at or ts_now))),
            "requested_revision": int(self.requested_revision),
            "rendered_revision": int(self.rendered_revision),
            "qa_revision": int(self.qa_revision),
            "delivered_revision": int(self.delivered_revision),
            "delivered_msg_ids": list(self.delivered_msg_ids[:8]),
            "error": self.error[:180],
            **{key: self.meta[key] for key in ("stage", "active_step_id", "done_artifacts", "total")
               if key in self.meta},
        }


class OperationRegistry:
    """In-memory lifecycle registry for all async/long operations across chats."""

    def __init__(self, *, max_records: int = 300, recent_terminal_ttl_sec: float = 900.0):
        self._records: dict[str, OperationRecord] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._max_records = max(50, int(max_records))
        self._recent_terminal_ttl = max(60.0, float(recent_terminal_ttl_sec))

    def bind_task(self, op_id: str, task: asyncio.Task) -> None:
        """Bind the actual worker, never the calling dialogue task."""
        self._tasks[op_id] = task

        def finished(done):
            if self._tasks.get(op_id) is done:
                self._tasks.pop(op_id)
                rec = self.get(op_id)
                if done.cancelled() and rec and rec.status not in ("paused", "uncertain"):
                    self.update(op_id, status="cancelled")

        task.add_done_callback(finished)

    def subject_operations(self, chat_id: int, user_id: int) -> list[str]:
        return [key for key, rec in self._records.items()
                if rec.user_id == user_id and (not chat_id or rec.chat_id == chat_id)]

    async def erase_operations(self, ids: list[str]) -> int:
        pending = []
        for key in ids:
            task = self._tasks.get(key)
            if task is not None and task is not asyncio.current_task() and not task.done():
                task.cancel()
                pending.append(task)
            self._records.pop(key, None)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return sum(task.cancelled() for task in pending)

    def register(
        self,
        *,
        op_id: str,
        kind: str,
        chat_id: int,
        thread_id: int = 0,
        user_id: int = 0,
        user_name: str = "",
        trigger_msg_id: int = 0,
        status: str = "queued",
        stage: str = "",
        summary: str = "",
        started_at: Optional[float] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> OperationRecord:
        now = time.time()
        st = float(started_at if started_at is not None else now)
        m = dict(meta or {})
        if thread_id:
            m["thread_id"] = int(thread_id)
        if stage:
            m["stage"] = str(stage)[:64]
        rec = OperationRecord(
            op_id=str(op_id),
            kind=str(kind or "background_task"),
            chat_id=int(chat_id),
            user_id=int(user_id or 0),
            user_name=str(user_name or "")[:40],
            trigger_msg_id=int(trigger_msg_id or 0),
            status=str(status or "queued"),
            summary=str(summary or "")[:160],
            started_at=st,
            last_heartbeat_at=now,
            meta=m,
        )
        self._records[rec.op_id] = rec
        self._prune(now)
        return rec

    def update(
        self,
        op_id: str,
        *,
        status: Optional[str] = None,
        stage: Optional[str] = None,
        summary: Optional[str] = None,
        requested_revision: Optional[int] = None,
        rendered_revision: Optional[int] = None,
        qa_revision: Optional[int] = None,
        delivered_revision: Optional[int] = None,
        delivered_msg_ids: Optional[list[int]] = None,
        delivered_msg_id: Optional[int] = None,
        error: Optional[str] = None,
        note: Optional[str] = None,
        meta_patch: Optional[dict[str, Any]] = None,
    ) -> Optional[OperationRecord]:
        rec = self._records.get(str(op_id))
        if rec is None:
            return None
        now = time.time()
        rec.last_heartbeat_at = now
        if status is not None:
            rec.status = str(status)
            if rec.status in TERMINAL_OP_STATUSES and not rec.finished_at:
                rec.finished_at = now
        if stage is not None:
            rec.meta["stage"] = str(stage)[:64]
        if summary is not None:
            rec.summary = str(summary)[:160]
        if requested_revision is not None:
            rec.requested_revision = int(requested_revision)
        if rendered_revision is not None:
            rec.rendered_revision = int(rendered_revision)
        if qa_revision is not None:
            rec.qa_revision = int(qa_revision)
        if delivered_revision is not None:
            rec.delivered_revision = int(delivered_revision)
        if delivered_msg_ids is not None:
            rec.delivered_msg_ids = [int(m) for m in delivered_msg_ids if int(m or 0) > 0][:8]
        if delivered_msg_id is not None and int(delivered_msg_id or 0) > 0:
            if int(delivered_msg_id) not in rec.delivered_msg_ids:
                rec.delivered_msg_ids = (rec.delivered_msg_ids + [int(delivered_msg_id)])[-8:]
        if error is not None:
            rec.error = str(error)[:180]
        if note is not None and not rec.error:
            rec.meta["note"] = str(note)[:180]
        if meta_patch:
            rec.meta.update(meta_patch)
        return rec

    def touch(self, op_id: str, **kwargs: Any) -> Optional[OperationRecord]:
        """Update heartbeat and optional lifecycle fields on an existing operation."""
        return self.update(op_id, **kwargs)

    def list_for_chat(self, chat_id: int, *, include_recent_done_sec: float = 300.0) -> list[OperationRecord]:
        now = time.time()
        out: list[OperationRecord] = []
        for rec in self._records.values():
            if int(rec.chat_id) != int(chat_id):
                continue
            if rec.is_active or (
                include_recent_done_sec > 0.0
                and rec.finished_at > 0.0
                and (now - rec.finished_at) <= include_recent_done_sec
            ):
                out.append(rec)
        return out

    def heartbeat(self, op_id: str) -> None:
        rec = self._records.get(str(op_id))
        if rec is not None:
            rec.last_heartbeat_at = time.time()

    def get(self, op_id: str) -> Optional[OperationRecord]:
        return self._records.get(str(op_id))

    def list_active(self, chat_id: int, *, kind: str = "") -> list[dict[str, Any]]:
        now = time.time()
        out = []
        for rec in self._records.values():
            if int(rec.chat_id) != int(chat_id):
                continue
            if kind and rec.kind != kind:
                continue
            if rec.is_active:
                out.append(rec.to_fact_dict(now))
        out.sort(key=lambda d: d["elapsed_sec"], reverse=True)
        return out

    def list_recent_terminal(
        self,
        chat_id: int,
        *,
        kind: str = "",
        within_sec: float = 300.0,
        limit: int = 4,
    ) -> list[dict[str, Any]]:
        now = time.time()
        cutoff = now - max(10.0, float(within_sec))
        out = []
        for rec in self._records.values():
            if int(rec.chat_id) != int(chat_id):
                continue
            if kind and rec.kind != kind:
                continue
            if not rec.is_active and float(rec.finished_at or 0.0) >= cutoff:
                out.append(rec.to_fact_dict(now))
        out.sort(key=lambda d: d["elapsed_sec"])
        return out[: max(1, int(limit))]

    def format_volatile_fact_block(
        self,
        chat_id: int,
        *,
        exclude_kinds: tuple[str, ...] = (),
        include_recent_failed_sec: float = 300.0,
    ) -> str:
        """Compact, purely factual runtime snapshot for `volatile_tail` (never static prefix!)."""
        now = time.time()
        excl = set(exclude_kinds)
        active = [r for r in self.list_active(chat_id) if r["kind"] not in excl]
        failed = [
            r
            for r in self.list_recent_terminal(chat_id, within_sec=include_recent_failed_sec, limit=4)
            if r["kind"] not in excl and r["status"] in ("failed", "cancelled")
        ]
        if not active and not failed:
            return ""
        lines = ["### ФАКТ СРЕДЫ: АКТИВНЫЕ И НЕДАВНИЕ ОПЕРАЦИИ В ЭТОМ ЧАТЕ"]
        for r in active[:6]:
            rev_s = f" | rev={r['rendered_revision']}/{r['requested_revision']}" if r["kind"] == "art" else ""
            if "active_step_id" in r:
                rev_s += (f" | stage={r.get('stage','')} active_step_id={r['active_step_id']}"
                          f" done_artifacts={r.get('done_artifacts',0)}/{r.get('total',0)}")
            lines.append(
                f"• [{r['kind']}] #{r['op_id']} (trigger=#{r['trigger_msg_id']}, {r['user_name'] or 'uid:' + str(r['user_id'])}): "
                f"status={r['status']} | elapsed={r['elapsed_sec']}s | hb={r['heartbeat_age_sec']}s{rev_s} | «{r['summary']}»"
            )
        for r in failed[:3]:
            err_s = f" | error={r['error']}" if r["error"] else ""
            lines.append(
                f"• [{r['kind']}] #{r['op_id']} (trigger=#{r['trigger_msg_id']}): "
                f"status={r['status']}{err_s} | «{r['summary']}»"
            )
        return "\n".join(lines)

    def _prune(self, now: float) -> None:
        if len(self._records) <= self._max_records:
            return
        # Drop oldest terminal records first; never drop active operations!
        term = [
            (float(r.finished_at or r.started_at), oid)
            for oid, r in self._records.items()
            if not r.is_active
        ]
        term.sort()
        for fin_ts, oid in term:
            if len(self._records) <= self._max_records and (now - fin_ts) < self._recent_terminal_ttl:
                break
            self._records.pop(oid, None)
