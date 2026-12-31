"""Short-lived work chosen by the agent. No scheduling or delivery semantics."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

PLAN_STATES = ("active", "awaiting_confirmation", "suspended", "delegated", "completed", "cancelled")
CLOSED = ("completed", "cancelled")
ITEM_STATES = ("pending", "in_progress", "done", "blocked", "cancelled")
EFFORTS = ("", "low", "medium", "high")
WORK_TTL = 24 * 3600
ACTIVE_IDLE_TTL = 900
ACTIVE_ITEMS_IDLE_TTL = 3600
BATCH_METHODS = frozenset(("batch_create", "batch_record", "batch_record_many", "batch_status"))


@dataclass(frozen=True, slots=True)
class WorkScope:
    chat_id: int
    topic_id: int
    actor_id: int

    @classmethod
    def of(cls, ctx):
        return cls(int(ctx.chat_id), int(ctx.thread_id or 0), int(ctx.sender_id or 0))

    @property
    def key(self):
        if not self.actor_id or not self.chat_id:
            raise ValueError("work_scope_unavailable")
        return self.chat_id, self.topic_id, self.actor_id

    @property
    def privacy(self):
        chat, topic, actor = self.key
        return json.dumps(dict(chat_id=chat, topic_id=topic, actor_id=actor), separators=(",", ":"))


@dataclass(slots=True, weakref_slot=True)
class WorkState:
    scope: WorkScope
    plans: dict[str, dict] = field(default_factory=dict)
    batches: dict[str, dict] = field(default_factory=dict)
    next_effort: str = ""
    effort_plan_id: str = ""
    next_plan_id: str = ""
    # Only proposals written by this turn may acquire its outgoing message ID.
    proposals: dict[str, int] = field(default_factory=dict)

    def remember_plan(self, plan, *, written=False):
        pid = plan["plan_id"]
        if self.plans.get(pid, {}).get("revision", 0) > plan["revision"]:
            return
        self.plans[pid] = plan
        if written:
            if plan["state"] in ("active", "delegated"):
                self.effort_plan_id = pid
            elif self.effort_plan_id == pid:
                self.effort_plan_id = ""
            if self.next_plan_id == pid and plan["state"] not in ("active", "delegated"):
                self.next_effort = self.next_plan_id = ""
            self.proposals.pop(pid, None)
            if plan["state"] == "awaiting_confirmation":
                self.proposals[pid] = plan["revision"]


def turn_work(ctx):
    scope = WorkScope.of(ctx)
    if getattr(ctx, "work_state", None) is None or ctx.work_state.scope != scope:
        from .work_sources import track
        ctx.work_state = track(ctx.db, WorkState(scope))
    return ctx.work_state


def identifier(value):
    if type(value) not in (int, str) or not str(value).strip():
        raise ValueError("invalid_item_id")
    return str(value).strip()


def refs(value):
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ValueError("invalid_refs")
    return value


def patch_items(original, patches):
    if not isinstance(patches, list):
        raise ValueError("invalid_items")
    items = {i["id"]: i for i in original}
    seen = set()
    for patch in patches:
        if not isinstance(patch, dict) or patch.keys() - {"id", "title", "status", "refs", "expected_count"}:
            raise ValueError("invalid_item")
        key = identifier(patch.get("id"))
        if key in seen:
            raise ValueError("duplicate_item_id")
        seen.add(key)
        item = {**items.get(key, {"status": "pending"}), **patch, "id": key}
        if not isinstance(item.get("title"), str) or not item["title"].strip():
            raise ValueError("missing_item_title")
        if item["status"] not in ITEM_STATES:
            raise ValueError("invalid_item_status")
        if "expected_count" in item and (type(item["expected_count"]) is not int or item["expected_count"] < 0):
            raise ValueError("invalid_expected_count")
        refs(item.get("refs", []))
        items[key] = item
    return list(items.values())


def plan_idle_ttl(plan) -> int:
    if plan.get("state") != "active":
        return WORK_TTL
    return ACTIVE_ITEMS_IDLE_TTL if plan.get("items") else ACTIVE_IDLE_TTL


def plan_live(plan, now):
    return ((plan.get("expires_at") is None or plan["expires_at"] > now)
            and (plan["state"] != "active" or plan["updated_at"] > now - plan_idle_ttl(plan)))


def plan_patch(args, previous=None):
    action = args["action"]
    if args.keys() - {"action", "plan_id", "expected_revision", "goal", "items", "state",
                      "next_reasoning_effort", "resume_effort", "effort_scope"}:
        raise ValueError("unknown_plan_field")
    old = previous or {}
    if old.get("state") in CLOSED:
        raise ValueError("plan_closed")
    target = {"suspend": "suspended", "resume": "active", "close": "completed"}.get(action)
    state = args.get("state", target or old.get("state", "active"))
    if state not in PLAN_STATES or (action == "close" and state not in CLOSED):
        raise ValueError("invalid_plan_state")
    if action in ("suspend", "resume") and state != target:
        raise ValueError("conflicting_plan_state")
    goal = args.get("goal", old.get("goal", ""))
    if not isinstance(goal, str):
        raise ValueError("invalid_goal")
    effort = {k: args.get(k, old.get(k, "")) for k in ("next_reasoning_effort", "resume_effort")}
    if any(v not in EFFORTS for v in effort.values()):
        raise ValueError("invalid_effort")
    scope = args.get("effort_scope", "plan")
    if scope not in ("once", "plan"):
        raise ValueError("invalid_effort_scope")
    effort["plan_effort"] = old.get("plan_effort", "")
    if "next_reasoning_effort" in args and scope == "plan" and state in ("active", "delegated"):
        effort["plan_effort"] = args["next_reasoning_effort"]
    if state in CLOSED:
        effort = dict.fromkeys(effort, "")
    items = patch_items(old.get("items", []), args.get("items", []))
    if not goal.strip() and not items:
        raise ValueError("empty_plan")
    return dict(goal=goal, items=items, state=state, **effort)
