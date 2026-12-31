"""Pure-agency runtime harness primitives for Slavik (v5.1+).

Replaces scattered mutable turn flags and parallel tool state races with:
- ContextVar-isolated per-call scratch state (`ToolOutcome`)
- Structured `TurnLedger` tracking reads, writes, reactions, media & `res#N` handles
- Declarative `BeforeTool` contract hooks (e.g. Read-Before-Write) without regex nudges
"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .multimodal_turn import VisualObservation, begin_visual_capture, end_visual_capture


@dataclass
class _CallScratch:
    """Isolated per-invocation mutable state (safe under asyncio.gather)."""
    ok: bool = True
    raw_out: str = ""
    side_effects: dict[str, Any] = field(default_factory=dict)


_CALL_SCRATCH: ContextVar[Optional[_CallScratch]] = ContextVar("slavik_call_scratch", default=None)


def begin_call_scratch(call_id: str = "", round_index: int = 0) -> tuple[_CallScratch, Any]:
    scratch = _CallScratch()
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
        s.side_effects[key] = value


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
        if effects.get("status"):
            return effects["status"]
        if not self.ok:
            return "partial" if effects.get("receipt_ids") else "failed"
        if effects.get("receipt_ids") or effects.get("sent_media_ids") or effects.get("sent_text_ids"):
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
        if int(msg_id or 0) > 0:
            self.mark_first_useful()
        self.artifacts.append({
            "kind": str(kind or "unknown")[:40],
            "msg_id": int(msg_id or 0),
            "path": str(path or "")[:200],
            "voice_id": str(voice_id or "")[:80],
            "recipient_msg_id": int(recipient_msg_id or 0),
            "note": str(note or "")[:160],
        })

    def format_delivery_receipts(self) -> str:
        """Compact ground-truth summary of actually delivered artifacts and recipients in this turn."""
        if not self.artifacts:
            return ""
        bits: list[str] = []
        for a in self.artifacts[-8:]:
            parts = [f"kind={a['kind']}"]
            if a.get("msg_id"):
                parts.append(f"msg=#{a['msg_id']}")
            if a.get("recipient_msg_id"):
                parts.append(f"reply_to=#{a['recipient_msg_id']}")
            if a.get("voice_id"):
                parts.append(f"voice={a['voice_id'][:24]}")
            if a.get("path"):
                parts.append(f"file={a['path'][:48]}")
            bits.append("[" + ", ".join(parts) + "]")
        return "Фактически доставлено в этом ходе: " + "; ".join(bits)

    def record_outcome(self, outcome: ToolOutcome) -> None:
        self.outcomes.append(outcome)
        eff = outcome.side_effects or {}
        if outcome.ok:
            for r in eff.get("read_refs", ()):
                self.read_refs.add(str(r))
            for w in eff.get("written_refs", ()):
                self.written_refs.add(str(w))
            for mid in eff.get("sent_media_ids", ()):
                self.sent_media_ids.append(int(mid))
            for tid in eff.get("sent_text_ids", ()):
                self.sent_text_ids.append(int(tid))
            for rx in eff.get("reactions", ()):
                if isinstance(rx, (list, tuple)) and len(rx) == 2:
                    self.reactions_sent.append((int(rx[0]), str(rx[1])))
            if (
                eff.get("sent_media_ids")
                or eff.get("sent_text_ids")
                or eff.get("receipt_ids")
                or outcome.tool in ("chat_update", "send_voice", "send_sticker", "send_sticker_file", "send_web_image", "send_dm", "reply_to_message", "forward_messages")
            ):
                self.mark_first_useful()

    def delivery_facts(self, steps, *, text=False, reaction=False, media=False, voice=False, clicked=False):
        """Observed sends and failures coexist, e.g. a reaction following a failed GIF."""
        kinds = {a["kind"] for a in self.artifacts if a.get("msg_id")}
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
