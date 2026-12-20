#!/usr/bin/env python3
"""Is anything in flight? Run before restarting slavik-bot (AGENTS.md p.4). Reads only the events log.

Busy = a turn started without its end, a background art job launched without its result, a video_director run
without its done, all within --minutes. 08.12: a restart at 07:41 silently killed three manga-page art jobs because
only turns were checked. Exit code 1 when busy.

    python scripts/restart_guard.py [--minutes 20] [--log data/logs/slavik_events.jsonl]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def scan(lines: list[str], since: float) -> list[str]:
    turns: dict[str, str] = {}
    arts: dict[str, str] = {}
    directors: dict[str, str] = {}
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if float(e.get("ts") or 0) < since:
            continue
        ev, tid, d = e.get("event"), str(e.get("turn_id") or ""), e.get("data") or {}
        if ev == "lifecycle" and str(d.get("phase") or "") in ("starting", "ready"):
            # A newer process started after older unclosed turns/jobs: drop stale entries from the dead process.
            turns.clear()
            arts.clear()
            directors.clear()
            continue
        where = f"{str(e.get('dt') or '')[11:19]} chat {e.get('chat_id')} msg #{e.get('msg_id')}"
        if ev == "turn_start":
            turns[tid] = where
        elif ev == "turn_end":
            turns.pop(tid, None)
        elif ev == "video_director_start":
            directors[tid] = where
        elif ev == "video_director_done":
            directors.pop(tid, None)
        elif ev == "tool_exec" and d.get("tool") == "generate_art":
            for jid in re.findall(r"#([0-9a-f]{8}) запущено", str(d.get("out_preview") or "")):
                arts[jid] = where
        elif ev == "summary_started":
            turns[f"summary-{e.get('chat_id')}"] = where
        elif ev == "summary_finished":
            turns.pop(f"summary-{e.get('chat_id')}", None)
        elif ev == "browser_job_started":
            turns["browser-" + d["job_id"]] = where
        elif ev == "browser_job_finished":
            turns.pop("browser-" + d["job_id"], None)
        elif ev == "bg_task_started":
            turns["bg-" + str(d.get("job_id") or "")] = where
        elif ev == "bg_task_finished":
            turns.pop("bg-" + str(d.get("job_id") or ""), None)
        elif ev == "art_job_started":
            arts[str(d.get("job_id") or "")]=where
        elif ev in ("art_job_result","art_job_finished"):
            arts.pop(str(d.get("job_id") or ""), None)
    return ([f"ход {t} ({w})" for t, w in turns.items()] + [f"арт #{j} ({w})" for j, w in arts.items()]
            + [f"video_director {t} ({w})" for t, w in directors.items()])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=20.0)
    ap.add_argument("--log", default=str(ROOT / "data" / "logs" / "slavik_events.jsonl"))
    a = ap.parse_args()
    p = Path(a.log)
    with p.open("rb") as f:
        f.seek(max(0, p.stat().st_size - 30_000_000))
        lines = f.read().decode("utf-8", "replace").splitlines()
    busy = scan(lines, time.time() - a.minutes * 60)
    for b in busy:
        print("ЗАНЯТО:", b)
    print("свободно" if not busy else f"занято: {len(busy)}")
    return 1 if busy else 0


if __name__ == "__main__":
    sys.exit(main())
