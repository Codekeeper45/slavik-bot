"""Shared mechanics of every tool-calling loop. No prompts, no policy, no Telegram."""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from .harness import TurnLedger, capture_call_effects
from .multimodal_turn import native_for_model


class LoopStop(Exception):
    """A hook ends the loop now. This round appends no tool messages."""


@dataclass(frozen=True, slots=True)
class LoopConfig:
    parallel: Literal["runs", "all_or_none", "serial"] = "runs"
    parallel_limit: int | None = 6
    dedupe_in_batch: bool = False
    isolate_cancel: bool = False
    first_tools: frozenset = frozenset()
    store_over: int | None = 2000
    store_skip: frozenset = frozenset()
    name_in_tool_message: bool = True
    assistant_message: Literal["raw", "rebuilt"] = "raw"
    not_started: str = '{"status":"not_started","reason":"new_revision"}'


@dataclass(slots=True)
class ToolCall:
    wire: dict
    name: str
    raw_args: Any
    args: dict
    error: str = ""
    read_only: bool = False
    signature: str = ""
    display: str = ""
    raw: str = ""
    ok: bool = False
    status: str = "failed"
    ms: int = 0
    timeout_s: float = 0.0
    parallel: int = 1
    observations: tuple = ()
    effects: dict = field(default_factory=dict)
    outcome: Any = None
    exc: BaseException | None = None
    handle: str = ""
    duplicate: bool = False
    started: bool = False
    extra: dict = field(default_factory=dict)

    @property
    def id(self) -> str:
        return str(self.wire.get("id") or "")


@dataclass(frozen=True, slots=True)
class StepRecord:
    round: int
    call: ToolCall
    prompt_tokens: int
    completion_tokens: int


@dataclass(slots=True)
class LoopResult:
    rounds: int = 0
    model: str = ""
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    llm_ms: int = 0
    tools_ms: int = 0
    steps: list[StepRecord] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LoopHooks:
    prepare: Callable
    timeout: Callable
    failure: Callable
    execute: Callable | None = None
    on_done: Callable | None = None
    run_batch: Callable | None = None
    busy: Callable = nullcontext
    suffix: Callable = lambda calls: ""


class AgentLoop:
    def __init__(self, llm, executor, turn, messages, ctx, chat, cfg):
        self.llm, self.executor, self.turn = llm, executor, turn
        self.messages, self.ctx, self.chat, self.cfg = messages, ctx, chat, cfg
        self.handles: dict[int, str] = {}
        self.results = getattr(ctx, "tool_results", {})
        self.result = LoopResult()
        self._seen: set[str] = set()
        self._sem = asyncio.Semaphore(cfg.parallel_limit) if cfg.parallel_limit else None

    def compact(self) -> None:
        if self.turn:
            self.turn.compact(self.messages, self.handles, self.results)

    async def complete(self, *, wait_s: float | None = None, **request) -> dict:
        pending = self.llm.chat_complete(
            self.messages, use_responses=bool(self.turn), multimodal_turn=self.turn, **request)
        res = await (asyncio.wait_for(pending, timeout=wait_s) if wait_s else pending)
        total = self.result
        total.rounds += 1
        total.model = str(res.get("model") or request.get("model") or "")
        total.prompt_tokens += int(res.get("prompt_tokens") or 0)
        total.cached_tokens += int(res.get("cached_tokens") or 0)
        total.completion_tokens += int(res.get("completion_tokens") or 0)
        total.reasoning_tokens += int(res.get("reasoning_tokens") or 0)
        total.llm_ms += int(res.get("latency_ms") or 0)
        return res

    async def run_tools(self, round_index: int, res: dict, hooks: LoopHooks) -> list[ToolCall]:
        self._accept(round_index, res)
        calls = [self._parse(wire, hooks) for wire in res["tool_calls"]]
        started = time.monotonic()
        for call in calls:
            if call.name in self.cfg.first_tools:
                await self.run_one(call, hooks)
        rest = [c for c in calls if c.name not in self.cfg.first_tools]
        if rest:
            async with hooks.busy():
                await self._schedule(rest, hooks)
        self.result.tools_ms += int((time.monotonic() - started) * 1000)
        self._commit(round_index, res, calls, hooks)
        return calls

    def _accept(self, round_index, res):
        if self.turn:
            self.turn.add_output(res)
            self.ctx.round_index = round_index
            self.ctx.native_vision_active = native_for_model(self.chat, self.result.model)
        if self.cfg.assistant_message == "raw":
            raw = res.get("raw_message") or {"role": "assistant", "content": res.get("content") or ""}
            self.messages.append(dict(raw, tool_calls=res["tool_calls"]))
        else:
            self.messages.append({"role": "assistant", "content": str(res.get("content") or "").strip() or None,
                                  "tool_calls": res["tool_calls"]})

    @staticmethod
    def _parse(wire, hooks) -> ToolCall:
        fn = wire.get("function") or {}
        call = ToolCall(wire, str(fn.get("name") or ""), fn.get("arguments", "{}"), {})
        try:
            raw = call.raw_args
            parsed = json.loads(raw or "{}") if isinstance(raw, str) else raw
            if not isinstance(parsed, dict):
                call.error = f"Ошибка: аргументы {call.name} — требуется объект JSON."
                call.extra["error_code"] = "invalid_arguments"
            else:
                call.args = parsed
        except json.JSONDecodeError as exc:
            call.extra["error_code"] = "invalid_json"
            call.error = f"Ошибка: аргументы {call.name} — невалидный JSON ({exc.msg})."
        hooks.prepare(call)
        return call

    async def _schedule(self, calls, hooks):
        if self.cfg.parallel == "all_or_none":
            batches = [calls] if all(c.read_only for c in calls) else [[c] for c in calls]
        else:
            batches = []
            for call in calls:
                if self.cfg.parallel == "runs" and call.read_only and batches and batches[-1][-1].read_only:
                    batches[-1].append(call)
                else:
                    batches.append([call])
        for i, batch in enumerate(batches):
            if not hooks.run_batch:
                await self.run_batch(batch, hooks)
            elif not await hooks.run_batch(batch, [c for later in batches[i + 1:] for c in later]):
                for call in [c for later in batches[i:] for c in later]:
                    if call.started:
                        continue
                    call.display = call.raw = self.cfg.not_started
                    call.status = "not_started"
                return

    async def run_batch(self, batch, hooks):
        unique, twins = {}, []
        for i, call in enumerate(batch):
            key = i
            if self.cfg.dedupe_in_batch and not call.error:
                key = f"{call.name}:{json.dumps(call.args, ensure_ascii=False, sort_keys=True, default=str)}"
            if key in unique:
                twins.append((call, unique[key]))
            else:
                unique[key] = call
        todo = list(unique.values())
        done = await asyncio.gather(*(self.run_one(c, hooks, parallel=len(todo)) for c in todo),
                                    return_exceptions=self.cfg.isolate_cancel and len(batch) > 1)
        for call, exc in zip(todo, done):
            if isinstance(exc, BaseException):
                call.exc, call.ok = exc, False
                call.status = "interrupted" if isinstance(exc, asyncio.CancelledError) else "failed"
                call.display = call.raw = hooks.failure(call, exc)
        for call, twin in twins:
            call.display, call.raw, call.ok, call.status = twin.display, twin.raw, twin.ok, "replayed"
            call.ms, call.parallel = twin.ms, twin.parallel

    async def run_one(self, call, hooks, *, parallel=1):
        if call.error:
            call.display = call.raw = call.error
            return
        call.parallel, call.timeout_s = parallel, hooks.timeout(call)
        started = time.monotonic()
        try:
            async with (self._sem if parallel > 1 and self._sem else nullcontext()):
                call.started = True
                work = hooks.execute(call) if hooks.execute else self.executor.execute_outcome(
                    call.name, call.args, call_id=call.id)
                with capture_call_effects(call.id, call.effects):
                    out = await asyncio.wait_for(work, timeout=call.timeout_s)
            call.outcome = out
            if isinstance(out, str):
                call.display = call.raw = out
                call.ok, call.status = True, "completed"
            else:
                call.display = str(out.display_out or "")
                call.raw = str(getattr(out, "raw_out", "") or call.display)
                call.ok, call.status = bool(getattr(out, "ok", True)), getattr(out, "status", "completed")
                call.observations = tuple(getattr(out, "observations", ()) or ())
                call.effects = dict(getattr(out, "side_effects", None) or {})
        except asyncio.CancelledError as exc:
            call.exc, call.status = exc, "interrupted"
            call.ms = int((time.monotonic() - started) * 1000)
            raise
        except Exception as exc:
            call.exc, call.ok = exc, False
            call.status = "uncertain" if isinstance(exc, asyncio.TimeoutError) and not call.read_only else "failed"
            call.display = call.raw = hooks.failure(call, exc)
        call.ms = int((time.monotonic() - started) * 1000)
        if hooks.on_done:
            await hooks.on_done(call)

    def _commit(self, round_index, res, calls, hooks):
        pt, ct = int(res.get("prompt_tokens") or 0), int(res.get("completion_tokens") or 0)
        for call in calls:
            call.duplicate = bool(call.signature) and call.signature in self._seen
            self._seen.add(call.signature)
            self.result.steps.append(StepRecord(round_index, call, pt, ct))
        ledger = getattr(self.ctx, "ledger", None)
        if isinstance(ledger, TurnLedger):
            ledger.record_round(round_index, calls)
        tail = hooks.suffix(calls)
        for i, call in enumerate(calls):
            full = call.raw if len(call.raw) >= len(call.display) else call.display
            if self.cfg.store_over is not None and len(full) > self.cfg.store_over and call.name not in self.cfg.store_skip:
                call.handle = f"res#{len(self.results) + 1}"
                self.results[call.handle] = full
                if isinstance(ledger, TurnLedger):
                    ledger.res_handles[call.handle] = call.name
                self.handles[len(self.messages)] = call.handle
                if call.name == "python_repl" and len(full) > len(call.display) and call.handle not in call.display:
                    call.display = f"{call.display}\n[полный вывод: {call.handle}, {len(full)} симв.]"
            if self.turn:
                self.turn.add_tool(call.id, round_index, call.observations)
            message = {"role": "tool", "tool_call_id": call.id}
            if self.cfg.name_in_tool_message:
                message["name"] = call.name
            message["content"] = call.display + (tail if i == len(calls) - 1 else "")
            self.messages.append(message)
