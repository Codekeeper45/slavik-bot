#!/usr/bin/env python3
"""Offline Behavioral & Telemetry Report Generator for Slavik Bot (v8.7).

Reads SQLite (`turn_traces`, `decision_log`, `chat_feedback`, `chats`) and
JSONL (`slavik_events.jsonl` + rotated `.gz` archives) to produce a compact
Markdown diagnostic report for analyzing Slavik's decisions, memory, graphs,
tools, and live chat reactions.

Usage:
  python scripts/analyze_behavior.py --hours 24
  python scripts/analyze_behavior.py --chat-id -1001000001504 --hours 48
  python scripts/analyze_behavior.py --turn-id ab12cd34ef
"""
from __future__ import annotations

import argparse
import gzip
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

TZ_LOCAL = timezone(timedelta(hours=5))


def _fmt_ts(ts: float) -> str:
    return datetime.fromtimestamp(float(ts or 0), TZ_LOCAL).strftime("%m-%d %H:%M:%S")


def _iter_jsonl_records(
    jsonl_path: Path,
    *,
    since_ts: Optional[float] = None,
    chat_id: Optional[int] = None,
    turn_id: Optional[str] = None,
    include_rotated: bool = False,
) -> list[dict[str, Any]]:
    files: list[Path] = []
    if include_rotated and jsonl_path.parent.is_dir():
        rot = []
        for p in jsonl_path.parent.glob(f"{jsonl_path.name}.*"):
            parts = p.name.split(".")
            idx = 9999
            for tok in parts:
                if tok.isdigit():
                    idx = int(tok)
                    break
            rot.append((idx, p))
        rot.sort(key=lambda x: -x[0])
        files.extend(p for _, p in rot)
    if jsonl_path.is_file():
        files.append(jsonl_path)

    out: list[dict[str, Any]] = []
    for fpath in files:
        opener = gzip.open if fpath.suffix == ".gz" else open
        try:
            with opener(fpath, "rt", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    if since_ts is not None and float(rec.get("ts") or 0) < since_ts:
                        continue
                    if chat_id is not None and rec.get("chat_id") != chat_id:
                        continue
                    if turn_id is not None and str(rec.get("turn_id") or "") != turn_id:
                        continue
                    out.append(rec)
        except Exception:
            continue
    return out


def _dump_turn_dossier(conn: sqlite3.Connection, jsonl_path: Path, turn_id: str) -> str:
    lines: list[str] = [f"# Turn Dossier `{turn_id}`\n"]
    cur = conn.execute("SELECT * FROM turn_traces WHERE turn_id = ? LIMIT 1", (turn_id,))
    tr = cur.fetchone()
    if tr:
        d = dict(tr)
        lines.append("## Turn Trace")
        lines.append(
            f"- **Chat:** `{d['chat_id']}` | **User:** `{d['user_id']}` | **Trigger:** `{d.get('trigger_kind') or 'direct'}`"
            + (f" (score={d['decision_score']:.3f})" if d.get("decision_score") is not None else "")
        )
        lines.append(
            f"- **Model:** `{d['model']}` | **Tokens:** prompt={d['prompt_tokens']} (cached={d['cached_tokens']}), out={d['completion_tokens']} | **Wall:** `{d['total_ms']}ms`"
        )
        if d.get("trigger_text"):
            lines.append(f"- **Trigger text:** {d['trigger_text'][:300]}")
        if d.get("final_text"):
            lines.append(f"- **Final text:** {d['final_text'][:400]}")
        if d.get("suppressed_reason"):
            lines.append(f"- **Suppressed:** `{d['suppressed_reason']}`")
        if d.get("error"):
            lines.append(f"- **Error:** `{d['error']}`")
        if d.get("reasoning_preview"):
            lines.append(f"\n### Reasoning Preview\n```\n{d['reasoning_preview'][:1200]}\n```")
        lines.append("")

    cur_d = conn.execute("SELECT * FROM decision_log WHERE turn_id = ? ORDER BY ts ASC", (turn_id,))
    decs = [dict(r) for r in cur_d.fetchall()]
    if decs:
        lines.append("## Decision Log")
        for dc in decs:
            lines.append(
                f"- [{_fmt_ts(dc['ts'])}] `{dc['subsystem']}` -> **{dc['decision']}** "
                f"(score={dc['score']}, thr={dc['threshold']}, {dc['latency_ms']}ms) — {dc['reason']}"
            )
            if dc.get("input_state"):
                lines.append(f"  ```text\n  {dc['input_state'][:900]}\n  ```")
        lines.append("")

    cur_f = conn.execute("SELECT * FROM chat_feedback WHERE turn_id = ? ORDER BY ts ASC", (turn_id,))
    fbs = [dict(r) for r in cur_f.fetchall()]
    if fbs:
        lines.append("## Chat Feedback")
        for fb in fbs:
            lines.append(
                f"- [{_fmt_ts(fb['ts'])}] `{fb['feedback_kind']}` sentiment=`{fb['sentiment']}` "
                f"emoji={fb['emoji'] or '-'} delay={fb['delay_sec']}s actor=`{fb['actor_name'] or fb['actor_user_id']}` "
                f"{fb['preview'][:160]}"
            )
        lines.append("")

    events = _iter_jsonl_records(jsonl_path, turn_id=turn_id, include_rotated=True)
    lines.append(f"## Event Timeline ({len(events)} events)")
    for ev in events:
        ok_s = "OK" if ev.get("ok", True) else "ERR"
        ms_s = f" {ev['ms']}ms" if ev.get("ms") is not None else ""
        data_s = json.dumps(ev.get("data") or {}, ensure_ascii=False)[:260]
        lines.append(f"- `{_fmt_ts(ev.get('ts', 0))}` **{ev.get('event')}** [{ok_s}{ms_s}] `{data_s}`")
    return "\n".join(lines)


def build_report(
    db_path: Path,
    jsonl_path: Path,
    *,
    chat_id: Optional[int] = None,
    hours: float = 24.0,
    turn_id: Optional[str] = None,
) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        if turn_id:
            return {"markdown": _dump_turn_dossier(conn, jsonl_path, turn_id)}

        since_ts = time.time() - max(0.5, float(hours)) * 3600.0
        cw = "AND chat_id = ?" if chat_id is not None else ""
        params = [since_ts] + ([int(chat_id)] if chat_id is not None else [])

        chats_map = {
            int(r["chat_id"]): str(r["title"] or r["chat_id"])
            for r in conn.execute("SELECT chat_id, title FROM chats").fetchall()
        }

        turns = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM turn_traces WHERE ts >= ? {cw} ORDER BY ts DESC",
                params,
            ).fetchall()
        ]
        decisions = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM decision_log WHERE ts >= ? {cw} ORDER BY ts DESC",
                params,
            ).fetchall()
        ]
        feedback = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM chat_feedback WHERE ts >= ? {cw} ORDER BY ts DESC",
                params,
            ).fetchall()
        ]
        events = _iter_jsonl_records(
            jsonl_path, since_ts=since_ts, chat_id=chat_id, include_rotated=(hours > 24.0)
        )

        by_kind = Counter(str(t.get("trigger_kind") or "direct") for t in turns)
        err_turns = sum(1 for t in turns if (t.get("error") or "").strip())
        silent_turns = sum(1 for t in turns if (t.get("suppressed_reason") or "") == "silent_opt_out")
        total_pt = sum(int(t.get("prompt_tokens") or 0) for t in turns)
        total_cat = sum(int(t.get("cached_tokens") or 0) for t in turns)
        cache_pct = round(100.0 * total_cat / total_pt, 1) if total_pt > 0 else 0.0
        avg_ms = int(sum(int(t.get("total_ms") or 0) for t in turns) / len(turns)) if turns else 0

        # Decision-1 stats
        ctx_decs = [d for d in decisions if d.get("subsystem") == "context_ai"]
        dec_counts = Counter(str(d.get("decision") or "") for d in ctx_decs)
        hist = {"0.00-0.30": 0, "0.30-0.50": 0, "0.50-0.68": 0, "0.68-0.85": 0, "0.85-1.00": 0}
        borderline: list[dict[str, Any]] = []
        for d in ctx_decs:
            sc = d.get("score")
            thr = d.get("threshold") or 0.68
            if sc is None:
                continue
            scf = float(sc)
            if scf < 0.30:
                hist["0.00-0.30"] += 1
            elif scf < 0.50:
                hist["0.30-0.50"] += 1
            elif scf < 0.68:
                hist["0.50-0.68"] += 1
            elif scf < 0.85:
                hist["0.68-0.85"] += 1
            else:
                hist["0.85-1.00"] += 1
            if abs(scf - float(thr)) <= 0.12:
                borderline.append(d)

        # Feedback & autonomous engagement
        fb_by_kind = Counter(str(f.get("feedback_kind") or "") for f in feedback)
        fb_by_sent = Counter(str(f.get("sentiment") or "") for f in feedback if f.get("feedback_kind") == "reaction")
        auto_turn_ids = {
            str(t.get("turn_id"))
            for t in turns
            if t.get("turn_id")
            and t.get("trigger_kind") in ("context_ai", "spontaneous")
            and (t.get("suppressed_reason") or "") != "silent_opt_out"
        }
        engaged_auto = {
            str(f.get("turn_id"))
            for f in feedback
            if str(f.get("turn_id") or "") in auto_turn_ids
            and (
                f.get("feedback_kind") == "reply_to_bot"
                or (f.get("feedback_kind") == "reaction" and f.get("sentiment") in ("positive", "funny"))
            )
        }

        # JSONL subsystem telemetry
        ev_counts = Counter(str(e.get("event") or "") for e in events)
        recall_evs = [e for e in events if e.get("event") == "memory_recall"]
        avg_adm = (
            round(sum(len((e.get("data") or {}).get("admitted") or []) for e in recall_evs) / len(recall_evs), 2)
            if recall_evs
            else 0.0
        )
        avg_rej = (
            round(sum(len((e.get("data") or {}).get("rejected_sample") or []) for e in recall_evs) / len(recall_evs), 2)
            if recall_evs
            else 0.0
        )
        graph_hits_cnt = sum(1 for e in recall_evs if (e.get("data") or {}).get("graph_pointers"))
        link_evs = [e for e in events if e.get("event") == "link_verify"]
        unlinked_turns = sum(1 for e in link_evs if not e.get("ok", True))

        tool_evs = [e for e in events if e.get("event") == "tool_exec"]
        tool_stats: dict[str, dict[str, Any]] = {}
        for te in tool_evs:
            tn = str((te.get("data") or {}).get("tool") or "unknown")
            st = tool_stats.setdefault(tn, {"calls": 0, "errors": 0, "total_ms": 0})
            st["calls"] += 1
            if not te.get("ok", True):
                st["errors"] += 1
            st["total_ms"] += int(te.get("ms") or 0)

        scope_lbl = f"{chats_map.get(chat_id, chat_id)} (`{chat_id}`)" if chat_id is not None else "ALL CHATS"
        md: list[str] = [
            f"# Slavik Behavioral & Telemetry Report — {scope_lbl} (last {hours:g}h)\n",
            "## 1. Turns Overview",
            f"- **Total turns:** `{len(turns)}` | **Errors:** `{err_turns}` | **`[SILENT]` opt-outs:** `{silent_turns}`",
            f"- **By trigger_kind:** `{dict(by_kind)}`",
            f"- **Avg latency:** `{avg_ms}ms` | **Prompt cache hit rate:** `{cache_pct}%` ({total_cat:,} / {total_pt:,} tokens)\n",
            "## 2. Decision-1 (`context_ai`) Calibration",
            f"- **Evaluated:** `{len(ctx_decs)}` | **Breakdown:** `{dict(dec_counts)}`",
            f"- **Score histogram:** `{hist}`",
        ]
        if borderline:
            md.append(f"- **Borderline examples (`|score - thr| <= 0.12`, top 5):**")
            for bd in borderline[:5]:
                snip = (bd.get("input_state") or "").splitlines()[-1][:140]
                md.append(
                    f"  - [{_fmt_ts(bd['ts'])}] **{bd['decision']}** score=`{bd['score']}` (thr=`{bd['threshold']}`) "
                    f"turn=`{bd.get('turn_id') or '-'}` — `{snip}`"
                )
        md.append("")
        md.append("## 3. Chat Feedback & Autonomous Engagement")
        md.append(f"- **Feedback counts:** `{dict(fb_by_kind)}`")
        md.append(f"- **Reaction polarity:** `{dict(fb_by_sent)}`")
        if auto_turn_ids:
            pct_eng = round(100.0 * len(engaged_auto) / len(auto_turn_ids), 1)
            md.append(f"- **Autonomous engagement (reply or positive/funny reaction):** `{len(engaged_auto)}/{len(auto_turn_ids)}` (`{pct_eng}%`)")
        md.append("")
        md.append("## 4. Memory, Graph, Vector & Link Telemetry (JSONL)")
        md.append(
            f"- **System 1 recalls:** `{len(recall_evs)}` (avg admitted=`{avg_adm}`, avg near-miss rejected=`{avg_rej}`, turns with graph pointers=`{graph_hits_cnt}`)"
        )
        md.append(
            f"- **Writes/Mutations:** `memory_write={ev_counts['memory_write']}`, `portrait_write={ev_counts['portrait_write']}`, "
            f"`memory_mutate={ev_counts['memory_mutate']}`, `memory_compress={ev_counts['memory_compress']}`, "
            f"`memory_reflect={ev_counts['memory_reflect']}`, `memory_verified_use={ev_counts['memory_verified_use']}`"
        )
        md.append(
            f"- **Search/Ref/Safety:** `vector_search={ev_counts['vector_search']}`, `ref_deep_search={ev_counts['ref_deep_search']}`, "
            f"`decision_chunk_scout={ev_counts['decision_chunk_scout']}`, `decision_image_safety={ev_counts['decision_image_safety']}`, "
            f"`llm_fallback={ev_counts['llm_fallback']}`"
        )
        md.append(f"- **Link verify:** `{len(link_evs)}` turns with links, `{unlinked_turns}` caught invalid/deleted `#msg_id`")
        md.append("")
        if tool_stats:
            md.append("## 5. Top Tools")
            md.append("| Tool | Calls | Errors | Avg ms |")
            md.append("| --- | ---: | ---: | ---: |")
            for tn, st in sorted(tool_stats.items(), key=lambda kv: -kv[1]["calls"])[:15]:
                avm = int(st["total_ms"] / st["calls"]) if st["calls"] else 0
                md.append(f"| `{tn}` | {st['calls']} | {st['errors']} | {avm} |")

        return {
            "scope": scope_lbl,
            "hours": hours,
            "turns_total": len(turns),
            "turns_by_kind": dict(by_kind),
            "decisions_total": len(ctx_decs),
            "decisions_by_outcome": dict(dec_counts),
            "decision_histogram": hist,
            "feedback_by_kind": dict(fb_by_kind),
            "reaction_polarity": dict(fb_by_sent),
            "event_counts": dict(ev_counts.most_common(30)),
            "markdown": "\n".join(md),
        }
    finally:
        conn.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="Analyze Slavik Bot behavior & full telemetry")
    ap.add_argument("--db", default="data/slavik.db", help="Path to slavik.db")
    ap.add_argument("--jsonl", default="data/logs/slavik_events.jsonl", help="Path to slavik_events.jsonl")
    ap.add_argument("--chat-id", type=int, default=None, help="Filter by chat_id")
    ap.add_argument("--hours", type=float, default=24.0, help="Lookback window in hours")
    ap.add_argument("--turn-id", default=None, help="Dump full forensic dossier for a single turn_id")
    ap.add_argument("--json", action="store_true", help="Output raw JSON summary")
    args = ap.parse_args()

    db_p = Path(args.db)
    if not db_p.is_file():
        print(f"DB not found: {db_p}", file=sys.stderr)
        return 1
    rep = build_report(
        db_p,
        Path(args.jsonl),
        chat_id=args.chat_id,
        hours=args.hours,
        turn_id=args.turn_id,
    )
    if args.json:
        out = {k: v for k, v in rep.items() if k != "markdown"}
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(rep["markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
