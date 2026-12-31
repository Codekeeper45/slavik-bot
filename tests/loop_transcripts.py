"""Deterministic loop transcript recorder for verifying zero-drift across v40.5 waves.

Captures normalized `chat_complete` inputs, `MultimodalTurn.compact`/`close` snapshots,
and `save_turn_trace` records across loop/turn tests with deterministic UUIDs so
old and new worktrees (or pre/post wave runs) can be compared byte-for-byte.

Usage:
  .venv/bin/python tests/loop_transcripts.py --record /tmp/before.json tests/test_v1209*.py
  .venv/bin/python tests/loop_transcripts.py --compare /tmp/before.json /tmp/after.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_HEX12_RE = re.compile(r"\b(?:t_|turn_|job_|art_)[0-9a-f]{6,16}\b", re.I)
_MS_KEYS = {"latency_ms", "total_ms", "recall_ms", "llm_ms", "tools_ms", "ms", "ttfr_ms", "total_perceived_ms"}


def normalize_obj(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k in sorted(obj.keys(), key=str):
            ks = str(k)
            if ks in _MS_KEYS or ks.endswith("_ms") or ks.endswith("_ts") or ks in ("ts", "created_at", "updated_at"):
                out[ks] = "<TIME>"
            else:
                out[ks] = normalize_obj(obj[k])
        return out
    if isinstance(obj, (list, tuple)):
        return [normalize_obj(x) for x in obj]
    if isinstance(obj, str):
        s = _UUID_RE.sub("<UUID>", obj)
        s = _HEX12_RE.sub("<ID>", s)
        return s
    return obj


def _record_suite(python_bin: str, targets: list[str], out_path: Path) -> int:
    harness_code = r'''
import json, os, sys, uuid, pytest
from pathlib import Path
from slavik_bot.llm import LLMClient
from slavik_bot.multimodal_turn import MultimodalTurn
from slavik_bot.db import Database

events = {}
current_test = ["<module>"]
counter = [0]

def _fixed_uuid4():
    counter[0] += 1
    return uuid.UUID(int=counter[0])

uuid.uuid4 = _fixed_uuid4

def _rec(kind, payload):
    events.setdefault(current_test[0], []).append({"kind": kind, "data": payload})

_orig_chat = LLMClient.chat_complete
async def _wrap_chat(self, messages, *args, **kwargs):
    _rec("chat_complete", {
        "model": kwargs.get("model", ""),
        "use_responses": bool(kwargs.get("use_responses", False)),
        "has_turn": kwargs.get("multimodal_turn") is not None,
        "messages_len": len(messages) if isinstance(messages, list) else 0,
        "roles": [m.get("role") for m in messages if isinstance(m, dict)] if isinstance(messages, list) else [],
        "tool_names": [t.get("function", {}).get("name") for t in (kwargs.get("tools") or []) if isinstance(t, dict)],
    })
    return await _orig_chat(self, messages, *args, **kwargs)
LLMClient.chat_complete = _wrap_chat

_orig_compact = MultimodalTurn.compact
def _wrap_compact(self, messages, *args, **kwargs):
    _rec("turn.compact", {"messages_len": len(messages)})
    return _orig_compact(self, messages, *args, **kwargs)
MultimodalTurn.compact = _wrap_compact

_orig_trace = Database.save_turn_trace
async def _wrap_trace(self, *args, **kwargs):
    _rec("save_turn_trace", {
        "model": kwargs.get("model", ""),
        "steps_count": len(kwargs.get("steps") or []),
        "step_tools": [(s.get("tool"), s.get("ok"), s.get("status")) for s in (kwargs.get("steps") or []) if isinstance(s, dict)],
    })
    return await _orig_trace(self, *args, **kwargs)
Database.save_turn_trace = _wrap_trace

class _Plugin:
    def pytest_runtest_setup(self, item):
        current_test[0] = item.nodeid
        counter[0] = 0

rc = pytest.main(["-q", "--tb=no"] + sys.argv[2:], plugins=[_Plugin()])
Path(sys.argv[1]).write_text(json.dumps(events, ensure_ascii=False, indent=2, default=str), "utf-8")
sys.exit(rc)
'''
    proc = subprocess.run([python_bin, "-c", harness_code, str(out_path), *targets], cwd=str(ROOT))
    return proc.returncode


def _compare(old_path: Path, new_path: Path) -> int:
    old = normalize_obj(json.loads(old_path.read_text("utf-8")))
    new = normalize_obj(json.loads(new_path.read_text("utf-8")))
    keys = sorted(set(old) | set(new))
    diffs = []
    for k in keys:
        if old.get(k) != new.get(k):
            diffs.append(k)
    print(f"[transcripts] compared={len(keys)} diffs={len(diffs)}")
    for k in diffs[:20]:
        oh = hashlib.sha256(json.dumps(old.get(k), sort_keys=True).encode()).hexdigest()[:10]
        nh = hashlib.sha256(json.dumps(new.get(k), sort_keys=True).encode()).hexdigest()[:10]
        print(f"  DIFF {k}: old={oh} ({len(old.get(k) or [])} ev) new={nh} ({len(new.get(k) or [])} ev)")
    return 1 if diffs else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--python", default=sys.executable)
    ap.add_argument("--record", type=Path)
    ap.add_argument("--compare", nargs=2, type=Path, metavar=("OLD", "NEW"))
    ap.add_argument("targets", nargs="*")
    args = ap.parse_args(argv)
    if args.record:
        return _record_suite(args.python, args.targets or ["tests/test_v405_w0_fixes.py"], args.record)
    if args.compare:
        return _compare(args.compare[0], args.compare[1])
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
