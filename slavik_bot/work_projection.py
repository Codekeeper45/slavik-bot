"""Compact work facts, independent of tool history and its compaction."""
from __future__ import annotations

import json
import logging
import time
from collections import Counter

from .work_state import CLOSED, WORK_TTL, plan_live, WorkScope, WorkState
from .work_store import WorkStore

log = logging.getLogger(__name__)


async def load_work_state(db, ctx):
    scope = WorkScope.of(ctx)
    if getattr(db, "ro_conn", None) is None:
        return WorkState(scope)
    try:
        return await WorkStore(db, scope).snapshot()
    except Exception:
        log.exception("Work snapshot unavailable")
        return WorkState(scope)


def _label(value):
    return json.dumps(value if len(value) <= 96 else value[:95] + "…", ensure_ascii=False)


def render_work_facts(state: WorkState | None, scope: WorkScope, detail="compact", *, reply_to_id=None):
    if not state or state.scope != scope:
        return ""
    now = time.time()
    plans = {pid: p for pid, p in state.plans.items() if p["state"] not in CLOSED
             and plan_live(p, now)}
    batches = [b for b in state.batches.values() if b["plan_id"] in plans or
               (not b["plan_id"] and b["updated_at"] > now - WORK_TTL)]
    lines = []
    for p in sorted(plans.values(), key=lambda p: (bool(reply_to_id and p["proposal_msg_id"] == reply_to_id),
                                                    p["updated_at"]), reverse=True):
        counts = Counter(i["status"] for i in p["items"])
        line = (f'{p["plan_id"]} v{p["revision"]} state={p["state"]} '
                f'age={max(0, int(now - p["updated_at"]))}s '
                f'age_sec={max(0, int(now - p.get("created_at", p["updated_at"])))} '
                f'idle_sec={max(0, int(now - p["updated_at"]))}')
        if p["proposal_msg_id"]:
            line += f' proposal=#{p["proposal_msg_id"]}'
            if p["proposal_msg_id"] == reply_to_id:
                line += " direct_reply_to_proposal=true"
        lines.append(line + f' done={counts["done"]} active={counts["in_progress"]} '
                     f'pending={counts["pending"]} blocked={counts["blocked"]} cancelled={counts["cancelled"]} '
                     f'goal={_label(p["goal"])}')
        for b in sorted((b for b in batches if b["plan_id"] == p["plan_id"]), key=lambda b: -b["updated_at"]):
            lines.append(_batch_line(b))
        for item in p["items"]:
            count = f' expected={item["expected_count"]}' if "expected_count" in item else ""
            links = " refs=" + _label(", ".join(item["refs"])) if item.get("refs") else ""
            lines.append(f'  {_label(item["id"])} {item["status"]} {_label(item["title"])}{count}{links}')
    for b in sorted((b for b in batches if not b["plan_id"]), key=lambda b: -b["updated_at"]):
        lines.append(_batch_line(b))
    if not lines:
        return ""
    text = f"Работа автора {scope.actor_id} topic={scope.topic_id}\n" + "\n".join(lines)
    if detail == "compact" and len(text) > 4000:
        batch_lines = [_batch_line(b) for b in sorted(batches, key=lambda b: -b["updated_at"])]
        tail_batches = ("\n" + "\n".join(batch_lines)) if batch_lines else ""
        head_budget = max(1200, 4000 - len(tail_batches))
        head = text[:head_budget]
        missing_batches = [bl for bl in batch_lines if bl not in head]
        extra = ("\n" + "\n".join(missing_batches)) if missing_batches else ""
        return head + f"… [превью, планов={len(plans)}, серий={len(batches)}]" + extra
    return text


def _batch_line(b):
    return (f'{b["batch_id"]} v{b["revision"]}: completed={b["completed"]}/{b["expected"]}, '
            f'failed={b["failed"]} missing_indices={b["missing_indices"]} '
            f'host_verified_files={b["verified_files"]} missing_files={b["missing_file_count"]} '
            f'checked_age={max(0, int(time.time() - b["checked_at"]))}s')


def context_work_facts(ctx):
    if not getattr(ctx, "work_state", None):
        return ""
    return render_work_facts(ctx.work_state, WorkScope.of(ctx), reply_to_id=ctx.reply_to_id)
