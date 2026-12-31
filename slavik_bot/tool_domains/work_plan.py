"""LLM-only work_plan primitive. The caller supplies no authority fields."""
from ..work_state import turn_work
from ..work_store import WorkStore


async def execute_tool(ctx, args):
    work = turn_work(ctx)
    store = WorkStore(ctx.db, work.scope)
    action = args.get("action")
    try:
        if action == "read":
            if args.keys() - {"action", "plan_id"}:
                raise ValueError("unknown_read_field")
            plan = await store.read(args.get("plan_id"))
        elif action in ("create", "update", "suspend", "resume", "close"):
            plan = await store.save(ctx, args)
            if "next_reasoning_effort" in args:
                work.next_effort = args["next_reasoning_effort"]
        else:
            raise ValueError("invalid_action")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    work.remember_plan(plan, written=action != "read")
    return {"ok": True, **plan}
