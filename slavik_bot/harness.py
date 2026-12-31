"""Pure-agency runtime harness primitives for Slavik (v5.1+).

Replaces scattered mutable turn flags and parallel tool state races with:
- ContextVar-isolated per-call scratch state (`ToolOutcome`)
- Structured `TurnLedger` tracking reads, writes, reactions, media & `res#N` handles
- Declarative `BeforeTool` contract hooks (e.g. Read-Before-Write) without regex nudges
"""
from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Literal, Optional, get_args

from .multimodal_turn import VisualObservation, begin_visual_capture, end_visual_capture


@dataclass
class _CallScratch:
    """Isolated per-invocation mutable state (safe under asyncio.gather)."""
    ok: bool = True
    raw_out: str = ""
    side_effects: dict[str, Any] = field(default_factory=dict)


_CALL_SCRATCH: ContextVar[Optional[_CallScratch]] = ContextVar("slavik_call_scratch", default=None)
_EFFECT_CAPTURE: ContextVar[tuple[str, dict] | None] = ContextVar("slavik_effect_capture", default=None)


@contextmanager
def capture_call_effects(call_id: str, effects: dict):
    """Keep the invocation's receipts reachable if wait_for cancels the executor."""
    token = _EFFECT_CAPTURE.set((call_id, effects))
    try:
        yield
    finally:
        _EFFECT_CAPTURE.reset(token)


def begin_call_scratch(call_id: str = "", round_index: int = 0) -> tuple[_CallScratch, Any]:
    capture = _EFFECT_CAPTURE.get()
    scratch = _CallScratch(side_effects=capture[1] if capture and capture[0] == call_id else {})
    token = _CALL_SCRATCH.set(scratch)
    return scratch, (token, begin_visual_capture(call_id, round_index))


def end_call_scratch(token: Any) -> None:
    call, visual = token
    end_visual_capture(visual)
    _CALL_SCRATCH.reset(call)


def current_call_scratch() -> Optional[_CallScratch]:
    return _CALL_SCRATCH.get()


def set_call_ok(ok: bool) -> None:
    s = _CALL_SCRATCH.get()
    if s is not None:
        s.ok = bool(ok)


def set_call_raw_out(raw_out: str) -> None:
    s = _CALL_SCRATCH.get()
    if s is not None:
        s.raw_out = str(raw_out or "")


def record_call_effect(key: str, value: Any) -> None:
    s = _CALL_SCRATCH.get()
    if s is not None:
        if key in ("sent_media_ids", "sent_text_ids", "reactions"):
            s.side_effects.setdefault(key, []).extend(value)
        else:
            s.side_effects[key] = value


def toolset_metrics(tools: list | None) -> dict[str, Any]:
    """Hash the ordered provider schemas using the same character convention as W0."""
    wire = json.dumps(tools, ensure_ascii=False) if tools else ""
    return {"toolset_hash": hashlib.sha256(wire.encode()).hexdigest()[:16], "wire_toolset_chars": len(wire)}


def _positive_ids(*groups) -> tuple[int, ...]:
    return tuple(sorted({int(mid) for group in groups for mid in (group or ()) if int(mid or 0) > 0}))


def _receipts(effects: dict, sent_ids=()) -> tuple[int, ...]:
    return _positive_ids(sent_ids, effects.get("receipt_ids"), effects.get("sent_media_ids"),
                         effects.get("sent_text_ids"))


CallStatus = Literal["completed", "partial", "failed", "queued", "delivered", "uncertain",
                     "not_started", "interrupted", "replayed"]


@dataclass(frozen=True, slots=True)
class CallFact:
    call_id: str
    tool: str
    status: CallStatus
    executed: bool
    receipt_ids: tuple[int, ...] = ()
    elapsed_ms: int = 0
    error_code: str = ""
    job_id: str = ""

    @classmethod
    def from_call(cls, call) -> CallFact:
        effects = call.effects
        receipts = _receipts(effects, call.extra.get("sent_ids"))
        status = call.status
        if status not in get_args(CallStatus):
            status = "completed" if call.ok else "failed"
        if receipts and status in ("completed", "failed"):
            status = "delivered" if call.ok else "partial"
        if status == "delivered" and not receipts:
            status = "completed" if call.ok else "failed"
        job_id = (effects.get("art_job") or (effects.get("bg_task") or {}).get("job_id")
                  or (effects.get("analysis_job") or {}).get("id") or "")
        error = type(call.exc).__name__ if call.exc else call.extra.get("error_code", "")
        executed = call.started and status not in ("not_started", "replayed") and call.status != "unavailable"
        return cls(call.id, call.name, status, executed,
                   receipts, call.ms, error, str(job_id))


@dataclass(frozen=True, slots=True)
class RoundFacts:
    round_index: int
    calls: tuple[CallFact, ...]
    workspace: dict[str, Any] | None = None

    @classmethod
    def from_calls(cls, round_index: int, calls) -> RoundFacts:
        ws = None
        for c in reversed(calls):
            cand = (c.effects or {}).get("workspace_diff") or c.extra.get("workspace_diff")
            if isinstance(cand, dict) and (cand.get("changed") or cand.get("available")):
                ws = cand
                break
        return cls(round_index, tuple(CallFact.from_call(c) for c in calls), ws)

    def format_suffix(self, sent_ids=()) -> str:
        """Execution and delivery are independent. Keep the original order in calls only."""
        rows = []
        for fact in self.calls:
            row = f"{fact.tool}={fact.status}"
            if fact.job_id:
                row += f" job={fact.job_id}"
            if fact.receipt_ids:
                row += " msg=" + ",".join(f"#{mid}" for mid in fact.receipt_ids)
            rows.append(row)
        ids = _positive_ids(sent_ids, *(c.receipt_ids for c in self.calls))
        if ids:
            rows.append("turn_delivered=" + ",".join(f"#{mid}" for mid in ids))
        out = "\n[TurnLedger: " + "; ".join(sorted(rows)) + "]" if rows else ""
        if self.workspace:
            from .workspace_inventory import WorkspaceInventory
            ws_line = WorkspaceInventory.describe(self.workspace)
            if ws_line:
                out += "\n" + ws_line
        return out


@dataclass
class ToolOutcome:
    """Immutable per-call result returned by ToolExecutor.execute_outcome()."""
    tool: str
    call_id: str
    ok: bool
    display_out: str
    raw_out: str
    elapsed_ms: int = 0
    read_only: bool = False
    side_effects: dict[str, Any] = field(default_factory=dict)
    observations: tuple[VisualObservation, ...] = ()

    @property
    def status(self) -> str:
        effects = self.side_effects
        if effects.get("status") and effects["status"] != "delivered":
            return effects["status"]
        if self.ok and effects.get("delivery_status") == "queued":
            return "queued"
        if not self.ok:
            return "partial" if _receipts(effects) else "failed"
        if _receipts(effects):
            return "delivered"
        return "completed"


@dataclass
class TurnLedger:
    """Single source of truth for everything observed and performed during one agent turn."""
    turn_id: str = ""
    outcomes: list[ToolOutcome] = field(default_factory=list)
    read_refs: set[str] = field(default_factory=set)
    prompt_shown_refs: set[str] = field(default_factory=set)
    written_refs: set[str] = field(default_factory=set)
    sent_media_ids: list[int] = field(default_factory=list)
    sent_text_ids: list[int] = field(default_factory=list)
    reactions_sent: list[tuple[int, str]] = field(default_factory=list)
    res_handles: dict[str, str] = field(default_factory=dict)
    prefix_hash: str = ""
    dynamic_hash: str = ""
    requested_model: str = ""
    actual_models: list[str] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    turn_started_mono: float = 0.0
    first_useful_ms: int = 0
    rounds: list[RoundFacts] = field(default_factory=list)
    static_sys_hash: str = ""
    toolset_hash: str = ""
    wire_toolset_chars: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    cache_usage_complete: bool = True

    @property
    def cache_hit_ratio(self) -> float | None:
        if self.input_tokens and self.cache_usage_complete:
            return self.cached_tokens / self.input_tokens
        return None

    def record_llm_step(self, static_sys: str, tools: list | None, res: dict) -> dict:
        self.static_sys_hash = hashlib.sha256(static_sys.encode()).hexdigest()[:16]
        metrics = res.get("wire_toolset") or toolset_metrics(tools)
        self.toolset_hash = metrics["toolset_hash"]
        self.wire_toolset_chars = metrics["wire_toolset_chars"]
        tokens = int(res.get("prompt_tokens") or res.get("input_tokens") or 0)
        cached = res.get("cached_tokens_opt", res.get("cached_tokens"))
        self.input_tokens += tokens
        if res.get("cached_tokens_reported", cached is not None) and cached is not None:
            self.cached_tokens += int(cached)
        elif tokens:
            self.cache_usage_complete = False
        return {
            "static_sys_hash": self.static_sys_hash, **metrics,
            "input_tokens": self.input_tokens, "turn_cached_tokens": self.cached_tokens,
            "cache_hit_ratio": self.cache_hit_ratio, "cache_usage_complete": self.cache_usage_complete,
        }

    def record_round(self, round_index: int, calls) -> None:
        facts = RoundFacts.from_calls(round_index, calls)
        self.rounds.append(facts)
        # ToolExecutor records its own outcomes immediately. Fill gaps at the loop boundary.
        for call, fact in zip(calls, facts.calls):
            if isinstance(call.outcome, ToolOutcome):
                if not any(o is call.outcome for o in reversed(self.outcomes)):
                    self.record_outcome(call.outcome)
                continue
            effects = dict(call.effects, status=fact.status)
            if fact.receipt_ids:
                effects["receipt_ids"] = list(fact.receipt_ids)
            if fact.error_code:
                effects["error_code"] = fact.error_code
            self.record_outcome(ToolOutcome(call.name, call.id, call.ok, call.display,
                                            call.raw, call.ms, call.read_only, effects))

    def mark_first_useful(self) -> None:
        if not self.first_useful_ms and self.turn_started_mono > 0.0:
            import time as _t
            self.first_useful_ms = max(1, int((_t.monotonic() - self.turn_started_mono) * 1000))

    def record_artifact(
        self,
        *,
        kind: str,
        msg_id: int = 0,
        path: str = "",
        voice_id: str = "",
        recipient_msg_id: int = 0,
        note: str = "",
    ) -> None:
        message_id = int(msg_id or 0)
        if message_id > 0:
            self.mark_first_useful()
        self.artifacts.append({
            "kind": str(kind or "unknown")[:40],
            "msg_id": message_id,
            "status": "delivered" if message_id > 0 else "prepared",
            "path": str(path or "")[:200],
            "voice_id": str(voice_id or "")[:80],
            "recipient_msg_id": int(recipient_msg_id or 0),
            "note": str(note or "")[:160],
        })

    def format_delivery_receipts(self) -> str:
        """Report full counts even when only the last eight records per group are shown."""
        sections = []
        for delivered, label in ((True, "Фактически доставлено в этом ходе"),
                                 (False, "Подготовлено без подтверждения отправки")):
            group = [a for a in self.artifacts if (a["msg_id"] > 0) == delivered]
            if not group:
                continue
            bits = []
            for a in group[-8:]:
                parts = [f"kind={a['kind']}"]
                if delivered:
                    parts.append(f"msg=#{a['msg_id']}")
                if a.get("recipient_msg_id"):
                    parts.append(f"reply_to=#{a['recipient_msg_id']}")
                if a.get("voice_id"):
                    parts.append(f"voice={a['voice_id'][:24]}")
                if a.get("path"):
                    parts.append(f"file={a['path'][:48]}")
                bits.append("[" + ", ".join(parts) + "]")
            sections.append(f"{label} (всего={len(group)}, показано={len(bits)}): " + "; ".join(bits))
        return "\n".join(sections)

    def record_outcome(self, outcome: ToolOutcome) -> None:
        self.outcomes.append(outcome)
        eff = outcome.side_effects or {}
        if outcome.ok:
            self.read_refs.update(map(str, eff.get("read_refs", ())))
            self.written_refs.update(map(str, eff.get("written_refs", ())))
        for key, target in (("sent_media_ids", self.sent_media_ids), ("sent_text_ids", self.sent_text_ids)):
            for mid in eff.get(key, ()):
                if int(mid or 0) > 0 and int(mid) not in target:
                    target.append(int(mid))
        for rx in eff.get("reactions", ()):
            if isinstance(rx, (list, tuple)) and len(rx) == 2:
                self.reactions_sent.append((int(rx[0]), str(rx[1])))
        if _receipts(eff) or eff.get("reactions") or (
            outcome.ok and outcome.status == "completed" and outcome.tool in (
                "chat_update", "send_voice", "send_sticker", "send_sticker_file",
                "send_web_image", "send_dm", "reply_to_message", "forward_messages")
        ):
            self.mark_first_useful()

    def delivery_facts(self, steps, *, text=False, reaction=False, media=False, voice=False, clicked=False):
        """Observed sends and failures coexist, e.g. a reaction following a failed GIF."""
        kinds = {a["kind"] for a in self.artifacts if a["msg_id"] > 0}
        missing = []
        for step in steps:
            tool = step.get("tool", "")
            if tool in ("inline_gif", "inline_sticker"):
                kind = tool.removeprefix("inline_")
                if step.get("ok"):
                    kinds.add(kind)
                else:
                    missing.append(kind)
            elif tool == "chat_update" and step.get("sent_ids"):
                kinds.add("progress")
            elif step.get("status") in ("not_delivered", "partial", "uncertain"):
                missing.append(tool)
        if media and not kinds.difference({"progress"}):
            kinds.add("media")
        if text or self.sent_text_ids:
            kinds.add("text")
        if reaction or self.has_reaction():
            kinds.add("reaction")
        if voice:
            kinds.add("voice")
        if clicked:
            kinds.add("button")
        return {"delivered_kinds": sorted(kinds), "undelivered": sorted(set(missing))}

    def ok_tool_names(self) -> set[str]:
        return {o.tool for o in self.outcomes if o.ok}

    def has_reaction(self) -> bool:
        return bool(self.reactions_sent) or ("react_to_message" in self.ok_tool_names())

    def has_user_facing_action(
        self,
        *,
        sent_voice: bool = False,
        sent_media: bool = False,
        replied: bool = False,
        sent_texts: bool = False,
        progress_art: bool = False,
        clicked_button: bool = False,
    ) -> bool:
        return bool(
            sent_voice
            or sent_media
            or replied
            or sent_texts
            or progress_art
            or clicked_button
            or self.sent_media_ids
            or self.sent_text_ids
            or any(a["msg_id"] > 0 for a in self.artifacts)
            or any(_receipts(o.side_effects) and not o.side_effects.get("progress") for o in self.outcomes)
            or self.has_reaction()
        )


BeforeToolCheck = Callable[[str, dict[str, Any], TurnLedger], Optional[str]]


class BeforeToolRegistry:
    """Declarative pre-execution contract hooks (zero regex railroading)."""

    def __init__(self) -> None:
        self._hooks: list[tuple[str, BeforeToolCheck]] = []

    def register(self, name: str, fn: BeforeToolCheck) -> None:
        self._hooks.append((name, fn))

    def check(self, tool_name: str, args: dict[str, Any], ledger: TurnLedger) -> Optional[str]:
        for _hname, fn in self._hooks:
            refusal = fn(tool_name, args, ledger)
            if refusal:
                return refusal
        return None


def read_before_write_memory_hook(
    tool_name: str, args: dict[str, Any], ledger: TurnLedger
) -> Optional[str]:
    """Require reading a memory item (via memory_open, shown in prompt context, or explicit expected_version)
    before superseding or merging it."""
    if tool_name != "memory_change":
        return None
    op = str(args.get("op") or "").strip().lower()
    ref = str(args.get("ref") or "").strip()
    if op in ("supersede", "merge") and ref:
        has_ver = bool(args.get("expected_version"))
        if has_ver:
            return None
        num_digits = "".join(ch for ch in ref if ch.isdigit())
        candidates = {ref, f"mem:{ref}"}
        if num_digits:
            candidates.update({num_digits, f"M-{num_digits}", f"O-{num_digits}", f"P-{num_digits}", f"#{num_digits}"})
        known = ledger.read_refs | ledger.prompt_shown_refs
        if not (candidates & known):
            return (
                f"ОТКАЗ (Read-Before-Write): сначала прочитай текущую версию `{ref}` через "
                f"`memory_open(ref='{ref}', view='versions')` или передай явный `expected_version`."
            )
    return None


def default_before_tool_registry() -> BeforeToolRegistry:
    reg = BeforeToolRegistry()
    reg.register("read_before_write_memory", read_before_write_memory_hook)
    return reg
