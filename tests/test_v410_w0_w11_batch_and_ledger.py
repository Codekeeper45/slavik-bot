"""W0 / W1.1. Real schedulers and wire adapters, no database, provider or Telegram."""
import asyncio
import hashlib
import io
import json
import time
from types import SimpleNamespace

import pytest

from slavik_bot import persona, sandbox_worker
from slavik_bot.agent_loop import AgentLoop, LoopConfig, LoopHooks
from slavik_bot.config import Settings
from slavik_bot.harness import ToolOutcome, TurnLedger, toolset_metrics
from slavik_bot.llm import LLMClient
from slavik_bot.llm_base import TERRA
from slavik_bot.multimodal_turn import MultimodalTurn, ObservationStore
from slavik_bot.sandbox_repl import MAX_RPC_PER_EXEC, _ExecRPC
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.turn_loop import _main_suffix


def test_static_budgets():
    stickers = [
        dict(doc_id=2000000+i, emoji="🔥", alt_emoji="😏", pack_short=f"slavik_pack_{i % 3}",
             description="Славик сидит с ухмылкой, подмигивает и держит кружку кофе на тёмном фоне")
        for i in range(12)
    ]
    assert len(persona.DEFAULT_PERSONAS) == 16
    for p in persona.DEFAULT_PERSONAS:
        for nsfw in (0, 1):
            chat = dict(chat_id=-1001, allow_stickers=1, allow_nsfw=nsfw)
            prompt = persona.build_static_system_prompt(p, chat, stickers)
            assert len(prompt) <= 18500, (p["id"], nsfw, len(prompt))
    base = persona.build_static_system_prompt(persona.DEFAULT_PERSONAS[0], dict(allow_stickers=1, allow_nsfw=1), [])
    assert len(base) <= 15678 < 15700
    assert len(TOOL_SCHEMAS) == 56
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) <= 30464 < 30850


def test_metrics_weighted_ratio_dynamic_tools_and_unreported_usage():
    ledger = TurnLedger()
    first = ledger.record_llm_step("статический", TOOL_SCHEMAS, dict(prompt_tokens=100, cached_tokens=90))
    second = ledger.record_llm_step("статический", TOOL_SCHEMAS[:-1], dict(prompt_tokens=300, cached_tokens=30))
    assert first["static_sys_hash"] == second["static_sys_hash"]
    assert first["toolset_hash"] != second["toolset_hash"]
    assert first["wire_toolset_chars"] == len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert second["input_tokens"] == 400 and second["turn_cached_tokens"] == 120
    assert ledger.cache_hit_ratio == second["cache_hit_ratio"] == 0.3
    final = ledger.record_llm_step("другой", None, dict(prompt_tokens=20, cached_tokens=0, cached_tokens_reported=False))
    assert final["wire_toolset_chars"] == 0 and final["static_sys_hash"] != second["static_sys_hash"]
    assert final["cache_hit_ratio"] is None and not final["cache_usage_complete"]
    assert TurnLedger().cache_hit_ratio is None


@pytest.mark.asyncio
async def test_actual_responses_wire_metrics(tmp_path):
    import httpx
    client = LLMClient(Settings(db_path=tmp_path / "unused.db", cliproxy_base_url="http://localhost:8317/v1"))
    turn = MultimodalTurn(ObservationStore())
    payloads = []

    async def post(url, *, json, **kw):
        payloads.append(json)
        return httpx.Response(200, json=dict(output=[dict(type="message", role="assistant",
            content=[dict(type="output_text", text="готово")])]))

    client._provider_post = post
    try:
        res = await client.chat_complete([dict(role="user", content="Который час?")], model=TERRA,
            tools=TOOL_SCHEMAS, session_key="chat_1", use_responses=True, multimodal_turn=turn, allow_fallback=False)
        wire = json.dumps(payloads[0]["tools"], ensure_ascii=False)
        assert res["wire_toolset"] != toolset_metrics(TOOL_SCHEMAS)
        metrics = TurnLedger().record_llm_step("sys", TOOL_SCHEMAS, res)
        assert metrics["toolset_hash"] == hashlib.sha256(wire.encode()).hexdigest()[:16]
        assert metrics["wire_toolset_chars"] == len(wire)
    finally:
        turn.close()
        await client.close()


def reads(n):
    return [dict(method="web_search", args={"i": i}) for i in range(n)]


@pytest.mark.asyncio
@pytest.mark.parametrize("n", [0, 25, 80, 90, 1000])
async def test_batch_cardinality_order_and_real_budget(n):
    async def handler(method, args):
        await asyncio.sleep(0)
        return args["i"]

    assert MAX_RPC_PER_EXEC == 80
    rpc = _ExecRPC(handler, time.monotonic()+10)
    rows = await rpc.batch(reads(n), 6)
    assert len(rows) == n
    assert len(rpc.ledger) == min(n, 80)
    assert [r["result"] for r in rows[:80]] == list(range(min(n, 80)))
    for i, row in enumerate(rows[80:], 80):
        assert row["status"] == "not_started" and f"calls[{i}]" in row["error"]
        assert not any(row[k] for k in ("ok", "operation_ok", "transport_ok"))


@pytest.mark.asyncio
async def test_single_and_batch_budget_application_and_transport_errors():
    async def handler(method, args):
        if args["i"] == 0:
            return {"ok": False, "error": "boom"}
        if args["i"] == 1:
            raise OSError("channel")
        return {"i": args["i"]}

    rpc = _ExecRPC(handler, time.monotonic()+10)
    await rpc.invoke("web_search", {"i": 0})
    rows = await rpc.batch(reads(80), 2)
    assert rows[0]["result"] == {"ok": False, "error": "boom"}
    for item in (rows[0], rpc.ledger[0], rpc.ledger[1]):
        assert item["transport_ok"] and not item["operation_ok"] and not item["ok"]
        assert item["status"] == "failed" and item["error"] == "boom"
    assert rows[1]["error"] == "channel" and not rows[1]["transport_ok"]
    assert rows[2]["ok"] and rows[2]["operation_ok"]
    assert rows[79]["status"] == "not_started" and len(rpc.ledger) == 80
    assert [r["seq"] for r in rpc.ledger] == list(range(1, 81))


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency,peak", [(0, 1), (3, 3), (12, 10)])
async def test_mutation_barriers(concurrency, peak):
    active = high = 0
    history = []

    async def handler(method, args):
        nonlocal active, high
        if method == "web_search":
            active += 1
            high = max(high, active)
            await asyncio.sleep(0)
            active -= 1
        history.append((method, active))
        return True

    rpc = _ExecRPC(handler, time.monotonic()+10)
    writes = [dict(method="save_memory"), dict(method="remember_user")]
    rows = await rpc.batch(reads(12) + writes + reads(7), concurrency)
    assert len(rows) == 21 and all(r["ok"] for r in rows)
    assert high == peak and history[12:14] == [("save_memory", 0), ("remember_user", 0)]


@pytest.mark.asyncio
async def test_deadline_rechecked_after_read_slot():
    invoked = []

    async def handler(method, args):
        invoked.append(args["i"])
        rpc.hard_deadline = time.monotonic()-1
        return "ok"

    rpc = _ExecRPC(handler, time.monotonic()+10)
    rows = await rpc.batch(reads(3)+[dict(method="save_memory")], 1)
    assert invoked == [0] and len(rpc.ledger) == 1
    assert len(rows) == 4 and rows[0]["ok"]
    for i, row in enumerate(rows[1:], 1):
        assert row["status"] == "not_started" and f"calls[{i}]" in row["error"]
        assert "hard_deadline" in row["error"]


def test_worker_tuple_defer_and_short_reply(monkeypatch):
    api = sandbox_worker.SlavikSandboxAPI()
    frames = []

    def send(frame):
        frames.append(frame)
        reply = dict(type="rpc_batch_res", req_id=frame["req_id"], ok=True, results=[dict(ok=True, result=1)])
        monkeypatch.setattr(sandbox_worker, "PROTO_IN", io.StringIO(json.dumps(reply)+"\n"))

    monkeypatch.setattr(sandbox_worker, "_require_active_exec_token", lambda: "test")
    monkeypatch.setattr(sandbox_worker, "_send", send)
    rows = api.batch([("web_search", {"i": 0}), api.defer.web_search(i=1)])
    assert frames[0]["calls"] == reads(2)
    assert len(rows) == 2 and rows[1]["status"] == "uncertain" and len(frames) == 1


def test_partial_delivery_survives_failure_and_receipts_stay_separate():
    ledger = TurnLedger(turn_started_mono=time.monotonic()-0.2)
    ledger.record_outcome(ToolOutcome("python_repl", "p", False, "error", "error", side_effects={
        "status": "partial", "sent_media_ids": [11], "sent_text_ids": [12], "reactions": [(7, "🔥")]}))
    assert ledger.sent_media_ids == [11] and ledger.sent_text_ids == [12]
    assert ledger.reactions_sent == [(7, "🔥")] and ledger.first_useful_ms >= 100
    assert ledger.has_user_facing_action()
    ledger = TurnLedger(turn_started_mono=time.monotonic()-0.2)
    ledger.record_artifact(kind="zip", msg_id=0, path="local.zip")
    assert ledger.artifacts[-1]["status"] == "prepared"
    assert "доставлено" not in ledger.format_delivery_receipts().lower()
    assert not ledger.has_user_facing_action() and ledger.first_useful_ms == 0
    for mid in range(1, 12):
        ledger.record_artifact(kind="voice", msg_id=mid)
    assert ledger.artifacts[-1]["status"] == "delivered"
    delivered, prepared = ledger.format_delivery_receipts().splitlines()
    assert "всего=11" in delivered and delivered.count("msg=#") == 8 and "#11" in delivered
    assert "local.zip" not in delivered and "local.zip" in prepared
    assert ledger.has_user_facing_action() and ledger.first_useful_ms > 0


def wire(name, args="{}", cid=None):
    return dict(id=cid or name, function=dict(name=name, arguments=args))


def loop_and_hooks(execute, **kwargs):
    ctx = SimpleNamespace(ledger=TurnLedger())
    loop = AgentLoop(None, None, None, [], ctx, {}, LoopConfig(dedupe_in_batch=True))
    hooks = LoopHooks(prepare=lambda c: setattr(c, "read_only", c.name == "web_search"),
                      timeout=lambda c: 1, failure=lambda c, exc: type(exc).__name__,
                      execute=execute, suffix=lambda calls: _main_suffix(ctx.ledger), **kwargs)
    return loop, hooks, ctx.ledger


@pytest.mark.asyncio
async def test_mixed_round_suffix_independent_of_last_tool():
    async def execute(c):
        effects = {"send_voice": {"sent_media_ids": [51]},
                   "generate_art": {"status": "queued", "art_job": "A"},
                   "web_search": {}}[c.name]
        outcome = ToolOutcome(c.name, c.id, True, "ok", "ok", side_effects=effects)
        ledger.record_outcome(outcome)
        return outcome

    tails = []
    for names in (["send_voice", "generate_art", "web_search"], ["web_search", "send_voice", "generate_art"]):
        loop, hooks, ledger = loop_and_hooks(execute)
        await loop.run_tools(2, dict(tool_calls=list(map(wire, names))), hooks)
        assert len(ledger.outcomes) == 3 and len(ledger.rounds) == 1
        assert [c.tool for c in ledger.rounds[0].calls] == names
        tails.append(loop.messages[-1]["content"])
    assert tails[0] == tails[1]
    assert "send_voice=delivered msg=#51" in tails[0] and "generate_art=queued job=A" in tails[0]
    assert "web_search=completed" in tails[0] and "повторная отправка" not in tails[0]


@pytest.mark.asyncio
async def test_external_timeout_bad_json_replay_and_not_started():
    async def execute(c):
        if c.name == "send_voice":
            c.extra["sent_ids"] = [77]
        raise asyncio.TimeoutError()

    loop, hooks, ledger = loop_and_hooks(execute)
    calls = [wire("send_voice"), wire("web_search"), wire("web_search", cid="twin"), wire("bad", "{")]
    await loop.run_tools(0, dict(tool_calls=calls), hooks)
    facts = ledger.rounds[0].calls
    assert [f.status for f in facts] == ["uncertain", "failed", "replayed", "failed"]
    assert [o.status for o in ledger.outcomes] == [f.status for f in facts]
    assert facts[0].receipt_ids == (77,) and ledger.has_user_facing_action()
    assert not facts[-1].executed and facts[-1].error_code == "invalid_json"
    assert "send_voice=uncertain msg=#77" in loop.messages[-1]["content"]

    async def stop(batch, later):
        return False

    loop, hooks, ledger = loop_and_hooks(execute, run_batch=stop)
    await loop.run_tools(1, dict(tool_calls=calls[:2]), hooks)
    assert len(ledger.outcomes) == 2 and all(o.status == "not_started" for o in ledger.outcomes)
    assert all(not fact.executed for fact in ledger.rounds[0].calls)


def test_protocol_frames_keep_global_indices_and_do_not_resend(monkeypatch):
    from slavik_bot.sandbox_repl import PROTOCOL_LINE_LIMIT

    assert sandbox_worker.PROTOCOL_LINE_LIMIT == PROTOCOL_LINE_LIMIT
    monkeypatch.setattr(sandbox_worker, "_require_active_exec_token", lambda: "test")
    monkeypatch.setattr(sandbox_worker, "PROTOCOL_LINE_LIMIT", 240)
    seen = []

    def reply(frame):
        assert len(json.dumps(frame).encode())+1 <= 240
        assert frame["offset"] == frame["calls"][0]["args"]["i"]
        seen.extend(r["args"]["i"] for r in frame["calls"])
        return [dict(ok=True, result=r["args"]["i"]) for r in frame["calls"]]

    monkeypatch.setattr(sandbox_worker, "_batch_frame", reply)
    items = reads(90)
    items[10] = None
    items[20]["args"]["large"] = "я"*1000
    rows = sandbox_worker.SlavikSandboxAPI().batch(items)
    assert len(rows) == len(items)
    assert seen == [i for i in range(90) if i not in (10, 20)]
    for i in (10, 20):
        assert rows[i]["status"] == "not_started" and f"calls[{i}]" in rows[i]["error"]


@pytest.mark.asyncio
async def test_wait_for_keeps_effects_on_real_cancellation():
    from dataclasses import replace
    from slavik_bot.harness import begin_call_scratch, end_call_scratch, record_call_effect

    async def execute(c):
        _, token = begin_call_scratch(c.id)
        try:
            record_call_effect("sent_media_ids", [111])
            record_call_effect("sent_media_ids", [112])
            record_call_effect("reactions", [(31, "🔥")])
            await asyncio.Event().wait()
        finally:
            end_call_scratch(token)

    loop, hooks, ledger = loop_and_hooks(execute)
    await loop.run_tools(0, dict(tool_calls=[wire("python_repl")]), replace(hooks, timeout=lambda c: 0.01))
    fact, = ledger.rounds[0].calls
    assert fact.status == "uncertain" and fact.receipt_ids == (111, 112)
    assert ledger.sent_media_ids == [111, 112] and ledger.reactions_sent == [(31, "🔥")]
    assert ledger.has_user_facing_action() and not ledger.outcomes[0].ok


@pytest.mark.asyncio
async def test_partial_and_interrupted_in_same_round():
    async def execute(c):
        if c.name == "python_repl":
            return ToolOutcome(c.name, c.id, False, "boom", "boom", side_effects={"sent_media_ids": [23]})
        return ToolOutcome(c.name, c.id, False, "revision", "revision", side_effects={"status": "interrupted"})

    loop, hooks, ledger = loop_and_hooks(execute)
    await loop.run_tools(0, dict(tool_calls=[wire("python_repl"), wire("generate_art")]), hooks)
    tail = _main_suffix(ledger)
    assert "python_repl=partial msg=#23" in tail and "generate_art=interrupted" in tail
    assert ledger.sent_media_ids == [23] and ledger.has_user_facing_action()
