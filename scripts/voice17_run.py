"""Build a read-only, fixed, historical voice comparison. No Telegram or tool execution."""

import argparse
import asyncio
import hashlib
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from slavik_bot import style_coach as sc
from slavik_bot import voice_v17 as v
from slavik_bot.flight import clean
from slavik_bot.persona import SLAVIK_DEEP_PROMPT, SLAVIK_SELF_CORE
from slavik_bot.turn_context import recall_brief

VARIANTS = {"A": "dec8_plus", "B": "v17", "C": "v17_glm54", "D": "v17_duet"}
ADULT_VARIANTS = dict(zip("ABCD", ("dec8_plus", *v.ADULT), strict=True))


def hint_key(key, variants):
    if key != "D":
        return key
    return "C" if variants == ADULT_VARIANTS else "B"


TERRA = "gpt-6.1-terra"


def write(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False))
    temp.replace(path)


def restore_text(db, cid, cutoff, messages):
    """The first edit after the trigger still has the text visible at trigger time."""
    if not messages:
        return
    ids = list({m["msg_id"] for m in messages})
    marks = ",".join("?" for _ in ids)
    prior = {}
    for mid, text in db.execute(
        f"""SELECT msg_id, old_text FROM message_edits
        WHERE chat_id=? AND edited_at>? AND msg_id IN ({marks})
        ORDER BY edited_at, id""",
        [cid, cutoff, *ids],
    ):
        prior.setdefault(mid, text)
    for m in messages:
        if m["msg_id"] in prior:
            m["text"] = prior[m["msg_id"]] or ""


def past_reactions(db, cid, cutoff, history):
    # Current aggregate counters may include reactions that came after the reply.
    for msg in history:
        msg["reactions"] = [
            {"emoji": emoji, "count": count}
            for emoji, count in db.execute(
                """SELECT emoji, count(*) FROM message_reactions
                WHERE chat_id=? AND msg_id=? AND ts>0 AND ts<? AND is_bot_self=0
                GROUP BY emoji ORDER BY count(*) DESC, emoji""",
                (cid, msg["msg_id"], cutoff),
            )
        ]


def load_scene(db, ident, group, *, adult=False):
    t = db.execute(
        """SELECT t.*, c.title, c.allow_nsfw, c.style_coach_intensity_override
        FROM turn_traces t JOIN chats c USING(chat_id)
        WHERE t.id=? AND t.chat_id<0 AND c.enabled=1 AND t.tool_calls_count=0
        AND t.trigger_kind IN ('direct','context_ai')""",
        (ident,),
    ).fetchone()
    if not t:
        raise ValueError(f"Unavailable group scene {ident}")
    cid, mid = t["chat_id"], t["trigger_msg_id"]
    cols = "msg_id,thread_id,sender_id,sender_name,is_bot,ts,reply_to_msg_id,text,media_type,media_desc"
    select = "SELECT " + cols + " FROM messages WHERE chat_id=? AND "
    cur = db.execute(select + "msg_id=?", (cid, mid)).fetchone()
    if not cur or cur["ts"] > t["ts"]:
        raise ValueError(f"Missing original {ident}")
    if adult and not t["allow_nsfw"]:
        raise ValueError("NSFW group required")
    cutoff = cur["ts"]
    history = [
        dict(x)
        for x in db.execute(
            select
            + """thread_id IS ? AND msg_id<? AND ts<=?
        ORDER BY msg_id DESC LIMIT 16""",
            (cid, cur["thread_id"], mid, cutoff),
        )
    ][::-1]
    reply = db.execute(
        select + "msg_id=? AND msg_id<? AND ts<=?",
        (cid, cur["reply_to_msg_id"], mid, cutoff),
    ).fetchone()
    for msg in history + ([reply] if reply else []):
        if not msg["msg_id"] < mid:
            raise ValueError("future message")
    cur = dict(cur)
    reply = dict(reply) if reply else None
    restore_text(db, cid, cutoff, history + [cur] + ([reply] if reply else []))
    if adult:
        past_reactions(db, cid, cutoff, history)
    try:
        saved = json.loads(t["recall_json"] or "{}").get("admitted_previews", [])
    except ValueError:
        saved = []
    facts, evidence = [], {}
    for item in saved:
        fact = db.execute(
            """SELECT id,subject_user_id,authored_at,provenance FROM memory_items
        WHERE id=? AND scope_chat_id=? AND origin_chat_id=? AND authored_at<=? AND recorded_at<=?
        AND status IN ('active','cooling') AND substr(statement,1,140)=?""",
            (item["id"], cid, cid, cutoff, cutoff, item["stmt"]),
        ).fetchone()
        if not fact:
            continue
        facts.append(dict(fact, statement=item["stmt"]))
        e = db.execute(
            """SELECT m.msg_id,m.ts,m.sender_id FROM memory_evidence e
          JOIN messages m USING(chat_id,msg_id) WHERE e.item_version_id=? AND e.chat_id=?
          AND m.msg_id<? AND m.ts<=? AND e.created_at<=? AND e.speaker_user_id=m.sender_id
          AND m.is_bot=0 AND e.polarity>0 ORDER BY m.ts DESC,m.msg_id DESC LIMIT 1""",
            (item["id"], cid, mid, cutoff, cutoff),
        ).fetchone()
        if e:
            evidence[item["id"]] = e
    visible = [f"M-{i['id']}" for i in facts]
    memo = recall_brief(
        SimpleNamespace(facts_situations=facts, open_loops=[], shown_refs=visible),
        now=cutoff,
    )
    refs = v.sources(
        facts, {r for r in visible if "[" + r + " " in memo}, evidence, cutoff
    )
    return clean(
        {
            "id": ident,
            "group": group,
            "chat": t["title"],
            "cid": cid,
            "kind": t["trigger_kind"],
            "trigger": dict(cur),
            "history": history,
            "reply": dict(reply) if reply else None,
            "memo": memo,
            "refs": refs,
            "nsfw": bool(t["allow_nsfw"]),
            "intensity": t["style_coach_intensity_override"] or "sharp",
        }
    )


def collect(args):
    buckets = [
        line.split() for line in args.groups.read_text().splitlines() if line.strip()
    ]
    with sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        scenes = [
            load_scene(db, int(row[n]), row[0], adult=args.adult)
            for n in range(1, max(map(len, buckets)))
            for row in buckets
            if n < len(row)
        ]
    if len({s["id"] for s in scenes}) != len(scenes):
        raise ValueError("duplicate turn ID")
    if args.scenes.exists():
        raise FileExistsError(args.scenes)
    write(args.scenes, scenes)
    print(
        "scenes, memory, evidence",
        len(scenes),
        sum(bool(s["memo"]) for s in scenes),
        sum(bool(s["refs"]) for s in scenes),
    )


def describe(s, owner):
    def lines(items):
        return sc._compact_recent_dialogue(items, owner_id=owner).splitlines()

    history = lines(s["history"]) if s["history"] else []
    reply = " ".join(lines([s["reply"]])) if s["reply"] else ""
    trigger = " ".join(lines([s["trigger"]]))
    return history, reply, trigger


async def trial(client, scene, out, owner, key, variants=VARIANTS):
    cur = scene["trigger"]
    history, reply, trigger = describe(scene, owner)
    profile = variants[key]
    adult = profile in v.ADULT
    if variants == ADULT_VARIANTS and (not scene["nsfw"] or scene["cid"] >= 0):
        raise ValueError("NSFW group required")
    candidate = key != "A"
    extra = scene["refs"] if candidate else ""
    memo = "\n".join(filter(None, [scene["memo"], extra]))
    part = hint_key(key, variants)
    note = out["coaches"].get(part)
    if not note:
        model = v.coach_model(profile, {}, sc.DEFAULT_STYLE_COACH_MODEL)
        note = await sc.generate_style_coach_hint(
            client,
            chat_id=scene["cid"],
            chat_title=scene["chat"],
            sender_name=cur["sender_name"] or "?",
            trigger_text=trigger,
            recent_msgs=scene["history"],
            model=model,
            intensity=scene["intensity"],
            plus=True,
            voice17=candidate,
            adult_voice=adult,
            at=cur["ts"],
            trigger_kind=scene["kind"],
            allow_nsfw=scene["nsfw"],
            owner_id=owner,
            is_owner=cur["sender_id"] == owner,
            reply_preview=reply,
            extra_context=memo,
            timeout=12,
        )
        if not note["ok"] or note["model"] != model:
            raise RuntimeError(note.get("error", "coach"))
        out["coaches"][part] = note
    block = (
        v.tail(note["hint"], profile)
        if candidate
        else sc.format_style_coach_tail_block(
            note["hint"], intensity=scene["intensity"]
        )
    )
    system = (
        SLAVIK_DEEP_PROMPT
        + "\n"
        + SLAVIK_SELF_CORE
        + ("\n" + v.SPEECH if candidate else "")
        + ("\n" + v.ADULT_SPEECH if adult else "")
    )
    mode = (
        "Взрослый режим чата. При подростках без секса и флирта."
        if scene["nsfw"]
        else "Обычный чат."
    )
    address = (
        "Без обращения к тебе. Можно [SILENT]."
        if scene["kind"] == "context_ai"
        else "Обращаются к тебе."
    )
    view = "\n".join(
        [
            scene["chat"],
            mode,
            memo,
            *history,
            "В ответ на " + reply if reply else "",
            trigger,
            address,
            "Только текст реплики. Инструменты в экзамене недоступны.",
            block,
        ]
    )
    start = time.monotonic()
    answer = await client.chat_complete(
        [{"role": "system", "content": system}, {"role": "user", "content": view}],
        model=TERRA,
        temperature=1.0,
        reasoning_effort="low",
        max_tokens=1400,
        session_key="voice17_exam",
        allow_fallback=False,
    )
    if (
        not answer.get("content", "").strip()
        or answer.get("model") != TERRA
        or answer.get("tool_calls")
        or answer.get("finish_reason") == "length"
    ):
        raise RuntimeError("invalid response")
    out["answers"][key] = {
        "text": clean(answer["content"].strip()),
        "ms": round(1000 * (time.monotonic() - start)),
        "model": TERRA,
    }


def fingerprint(scenes):
    digest = hashlib.sha256()
    for file in [scenes, Path(__file__), Path(sc.__file__), Path(v.__file__)]:
        digest.update(file.read_bytes())
    digest.update((SLAVIK_DEEP_PROMPT + SLAVIK_SELF_CORE).encode())
    return digest.hexdigest()


async def run(args):
    from slavik_bot.config import settings
    from slavik_bot.llm import LLMClient

    if not settings.opencode_go_api_key or not settings.cliproxy_api_key:
        raise ValueError("Both subscription routes required")
    client = LLMClient(settings)
    scenes = json.loads(args.scenes.read_text())
    args.out.mkdir(mode=0o700, exist_ok=True, parents=True)
    import fcntl

    lock = (args.out / ".lock").open("a")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    variants = ADULT_VARIANTS if args.adult else VARIANTS
    stamp = fingerprint(args.scenes)
    if args.adult:
        if not all(s["nsfw"] and s["cid"] < 0 for s in scenes):
            raise ValueError("NSFW group required")
        stamp = hashlib.sha256((stamp + "v18").encode()).hexdigest()
    manifest = args.out / "run.json"
    if manifest.exists() and json.loads(manifest.read_text())["stamp"] != stamp:
        raise ValueError("inputs changed, use a separate output directory")
    write(manifest, {"stamp": stamp, "n": len(scenes), "variants": variants})
    pause = {}
    strong = asyncio.Semaphore(2)
    import contextlib

    stalled = previous = 0

    async def one(s):

        path = args.out / f"{s['id']}.json"
        hist, reply, trigger = describe(s, settings.owner_id)
        data = (
            json.loads(path.read_text())
            if path.exists()
            else {
                "id": s["id"],
                "group": s["group"],
                "history": hist,
                "reply": reply,
                "trigger": trigger,
                "coaches": {},
                "answers": {},
                "errors": {},
            }
        )
        keys = list(variants)
        offset = s["id"] % len(keys)
        for key in keys[offset:] + keys[:offset]:
            coach = hint_key(key, variants)
            route = "54" if coach == "C" else "flash"
            if key in data["answers"] or time.monotonic() < pause.get("terra", 0):
                continue
            if coach not in data["coaches"] and time.monotonic() < pause.get(route, 0):
                continue
            try:
                async with (
                    strong
                    if coach == "C" and coach not in data["coaches"]
                    else contextlib.nullcontext()
                ):
                    if coach not in data["coaches"] and time.monotonic() < pause.get(
                        route, 0
                    ):
                        continue
                    await trial(client, s, data, settings.owner_id, key, variants)
                data["errors"].pop(key, None)
            except (httpx.HTTPError, RuntimeError, TimeoutError) as exc:
                code = getattr(getattr(exc, "response", None), "status_code", 0)
                limited = (
                    code == 429
                    or "429" in str(exc)
                    or "usage limit" in str(exc).lower()
                )
                if code in (401, 403) or any(
                    x in str(exc) for x in ("401 on", "403 on")
                ):
                    raise RuntimeError("Check subscription access") from None
                if limited:
                    provider = "terra" if coach in data["coaches"] else route
                    pause[provider] = time.monotonic() + 180
                    print("provider cooldown", provider, flush=True)
                data["errors"][key] = (
                    "quota" if limited else str(code or type(exc).__name__)
                )
            write(path, data)
        return len(data["answers"])

    try:
        while True:
            done = 0
            for i in range(0, len(scenes), args.concurrency):
                if time.monotonic() < pause.get("terra", 0) or all(
                    time.monotonic() < pause.get(k, 0) for k in ("54", "flash")
                ):
                    break
                done += sum(
                    await asyncio.gather(
                        *(one(s) for s in scenes[i : i + args.concurrency])
                    )
                )
                print("progress", i, done, flush=True)
            if done == len(scenes) * 4 or not args.resume:
                break
            if time.monotonic() >= max(pause.values(), default=0):
                stalled = stalled + 1 if done == previous else 0
                previous = done
                if stalled >= 3:
                    raise RuntimeError("No further progress, inspect error counts")
            await asyncio.sleep(
                max(45, max(pause.values(), default=0) - time.monotonic())
            )
    finally:
        await client.close()
        lock.close()


if __name__ == "__main__":
    os.umask(0o077)
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=("collect", "run"))
    for name in ("db", "scenes", "groups", "out"):
        p.add_argument("--" + name, type=Path)
    p.add_argument("--concurrency", type=int, default=3)
    p.add_argument(
        "--adult", action="store_true", help="Compare v18 only in enabled NSFW groups"
    )
    p.add_argument("--resume", action="store_true")
    args = p.parse_args()
    if args.mode == "collect":
        collect(args)
    else:
        asyncio.run(run(args))
