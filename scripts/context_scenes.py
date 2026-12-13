"""Read-only voice exam fixture export. No LLM, Telegram or writes to the source database."""

from __future__ import annotations

import argparse
import collections
import json
import random
import sqlite3
import sys
from pathlib import Path

AXES = ("смысл запроса", "автор и факты", "адрес", "инструменты", "результат", "затраты", "голос")


def line(row):
    name = "Славик" if row["is_bot"] else row["sender_name"]
    reply = f" → #{row['reply_to_msg_id']}" if row["reply_to_msg_id"] else ""
    body = row["text"] or ""
    if row["media_type"]:
        body += f" [{row['media_type']} {row['media_desc'] or ''}]"
    return f"#{row['msg_id']}{reply} {name}: {body.strip()}"


def collect(db, n=20):
    # Select by observable structure, never by the answer's quality, keywords, or number of likes.
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only=ON")
    try:
        rows = con.execute("""SELECT t.id,t.chat_id,t.trigger_msg_id,t.final_text,t.tool_calls_count,
            date(t.ts,'unixepoch','+5 hours') day,c.title,c.allow_nsfw,m.thread_id,m.reply_to_msg_id
            FROM turn_traces t JOIN chats c ON t.chat_id=c.chat_id JOIN messages m
            ON t.chat_id=m.chat_id AND t.trigger_msg_id=m.msg_id
            WHERE t.chat_id<0 AND t.trigger_kind='direct' AND t.final_text<>'' AND m.is_bot=0
            AND date(t.ts,'unixepoch','+5 hours') BETWEEN '2026-12-07' AND '2026-12-12'
            ORDER BY t.id""").fetchall()
        rand = random.Random(1501)
        rand.shuffle(rows)
        counts = collections.Counter()
        scenes = []
        seen = set()
        for r in rows:
            era = "7–8" if r["day"] <= "2026-12-08" else "9–12"
            mode = (
                "инструменты" if r["tool_calls_count"] else "реплай" if r["reply_to_msg_id"] else "разговор"
            )
            key = era + " · " + mode
            cid, mid = r["chat_id"], r["trigger_msg_id"]
            if counts[key] >= n or (cid, mid) in seen:
                continue
            history = con.execute(
                """SELECT * FROM messages WHERE chat_id=? AND thread_id=? AND msg_id<=?
                ORDER BY msg_id DESC LIMIT 15""",
                (cid, r["thread_id"], mid),
            ).fetchall()[::-1]
            if not history or history[-1]["msg_id"] != mid:
                continue
            parent = r["reply_to_msg_id"]
            context = ""
            if parent and parent < mid and not any(x["msg_id"] == parent for x in history):
                p = con.execute(
                    "SELECT * FROM messages WHERE chat_id=? AND thread_id=? AND msg_id=?",
                    (cid, r["thread_id"], parent),
                ).fetchone()
                if p:
                    context = "В ответ на " + line(p)
            scenes.append(
                {
                    "id": str(r["id"]),
                    "chat": r["title"],
                    "nsfw": int(r["allow_nsfw"] or 0),
                    "history": [line(x)[:360] for x in history[:-1]],
                    "trigger": line(history[-1]),
                    "scene_context": context,
                    "kind": key,
                    "live": r["final_text"],
                    "evaluation": dict.fromkeys(AXES),
                }
            )
            counts[key] += 1
            seen.add((cid, mid))
        if len(scenes) != 6 * n:
            raise ValueError(f"Недостаточно сцен {counts}")
        return scenes
    finally:
        con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", type=Path, required=True)
    ap.add_argument("--per-group", type=int, default=20)
    args = ap.parse_args()
    json.dump(collect(args.db, args.per_group), sys.stdout, ensure_ascii=False)
