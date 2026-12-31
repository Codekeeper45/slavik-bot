"""LLM-only work_plan primitive. The caller supplies no authority fields."""
from ..work_state import CLOSED, turn_work
from ..work_store import WorkStore


async def execute_tool(ctx, args):
    work = turn_work(ctx)
    store = WorkStore(ctx.db, work.scope)
    action = args.get("action")
    configured = getattr(ctx, "turn_effort", "") or await configured_effort(ctx.db, ctx.settings, ctx.chat)
    mode = "auto" if configured == "auto" else f"fixed:{configured}"
    try:
        if action in ("complete", "cancel"):
            state = "completed" if action == "complete" else "cancelled"
            if args.get("state", state) != state:
                raise ValueError("conflicting_plan_state")
            args = dict(args, action="close", state=state)
            action = "close"
        if action == "read":
            if args.keys() - {"action", "plan_id"}:
                raise ValueError("unknown_read_field")
            plan = await store.read(args.get("plan_id"))
        elif action in ("create", "update", "suspend", "resume", "close"):
            args = dict(args)
            for key in ("plan_effort", "effort"):
                if key in args:
                    if "next_reasoning_effort" in args:
                        raise ValueError("conflicting_effort")
                    args["next_reasoning_effort"] = args.pop(key)
            plan = await store.save(ctx, args)
        else:
            raise ValueError("invalid_action")
    except ValueError as exc:
        return {"ok": False, "error": str(exc), "effort_mode": mode, "effort_applied": False}
    work.remember_plan(plan, written=action != "read")
    if "next_reasoning_effort" in args and plan["state"] not in CLOSED:
        work.next_effort = args["next_reasoning_effort"]
        work.next_plan_id = plan["plan_id"]
    active = work.effort_plan_id == plan["plan_id"] and plan["plan_effort"]
    pending = work.next_plan_id == plan["plan_id"] and work.next_effort
    return {"ok": True, **plan, "effort_mode": mode,
            "effort_applied": mode == "auto" and bool(active or pending)}


async def configured_effort(db, settings, chat):
    default = getattr(settings, "default_reasoning_effort", "") or "auto"
    raw = chat.get("reasoning_effort") or chat.get("reasoning_effort_override")
    if not raw and hasattr(db, "get_setting"):
        try:
            raw = await db.get_setting("reasoning_effort", default)
        except Exception:
            raw = default
    value = str(raw or default).strip().lower()
    return value if value in ("auto", "none", "minimal", "low", "medium", "high") else "auto"
