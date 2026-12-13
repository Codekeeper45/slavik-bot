"""Run only from an isolated code copy with snapshot.db, never in the bot directory."""

import argparse
import asyncio
import contextvars
import dataclasses
import datetime as dt
import fcntl
import json
import logging
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import time
import types
from pathlib import Path

import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.umask(0o077)
OUT = ROOT / "results"
SEED = Path("/dev/shm") / ("history-" + ROOT.name)
SOURCE = ROOT / "snapshot.db"
TZ = dt.timezone(dt.timedelta(hours=5))


def write(path, payload):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, default=str))
    tmp.replace(path)


def init(settings, day, days, *, no_examples=False):
    from slavik_bot.shadow_bench.history import clean_seed, manifest

    start = dt.datetime.fromisoformat(day).replace(tzinfo=TZ).timestamp()
    with sqlite3.connect(f"file:{SOURCE}?mode=ro&immutable=1", uri=True) as src:
        pairs = manifest(src, start, start + days * 86400, settings.owner_id)
        n = src.execute(
            "select count(*) from turn_traces where ts>=? and ts<?",
            (start, start + days * 86400),
        ).fetchone()[0]
        if n != len(pairs):
            raise ValueError("chat missing, incomplete manifest")
    SEED.mkdir(mode=0o700, exist_ok=True)
    if SEED.is_symlink() or SEED.stat().st_uid != os.getuid():
        raise RuntimeError("unsafe temp folder")
    with (SEED / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ident = ROOT / "identity.json"
        stamp = [3, no_examples, SOURCE.stat().st_mtime_ns, day, days, str(ROOT)]
        if ident.exists() and json.loads(ident.read_text()) != stamp:
            raise RuntimeError("new snapshot or dates require a new run directory")
        write(ident, stamp)
        write(ROOT / "cases.json", pairs)
        if (
            not (SEED / "base.db").exists()
            or not (SEED / "stamp.json").exists()
            or json.loads((SEED / "stamp.json").read_text()) != stamp
        ):
            shutil.copyfile(SOURCE, SEED / "new.db")
            with sqlite3.connect(SEED / "new.db") as db:
                db.execute("pragma journal_mode=off")
                clean_seed(db, start, no_examples=no_examples)
            (SEED / "new.db").replace(SEED / "base.db")
            write(SEED / "stamp.json", stamp)
    print("snapshot", n, "cases", sum("case" in p for p in pairs), flush=True)


def network(settings, calls, voice=None):
    from slavik_bot.llm import EMBEDDINGS_BASE_URL, SYSTEMONE_BASE_URL

    allowed = {
        settings.cliproxy_base_url + "/chat/completions": {
            "gpt-6.1-terra",
            "gpt-6-luna",
        },
        settings.opencode_go_base_url + "/chat/completions": {"glm-5.3-flash", "glm-5.4"},
        EMBEDDINGS_BASE_URL + "/embeddings": {"gemini-embedding-2"},
        SYSTEMONE_BASE_URL + "/systemone": {"gemini-decision-1", "gpt-6-luna-decision"},
    }
    permit = contextvars.ContextVar("model_route", default=False)

    def guard(event, args):
        if event in ("subprocess.Popen", "os.system", "os.posix_spawn", "os.exec") or (
            event == "socket.connect" and not permit.get()
        ):
            raise PermissionError("external action disabled in historical replay")

    sys.addaudithook(guard)
    original = httpx.AsyncClient._send_single_request

    async def send(self, request):
        try:
            model = json.loads(request.content).get("model", "")
        except (ValueError, TypeError, AttributeError, httpx.RequestNotRead):
            model = ""
        if request.method != "POST" or model not in allowed.get(str(request.url), ()):
            calls.append([model[:60], "blocked"])
            raise PermissionError("route outside replay")
        if voice is not None and model == "glm-5.3-flash":
            from slavik_bot.style_coach import PEAK8_DIRECTOR
            msgs = json.loads(request.content)["messages"]
            if msgs[0]["content"].startswith(PEAK8_DIRECTOR):
                voice["peak8_coach"] = True
                voice["recent_own"] = "### НЕДАВНИЕ РЕПЛИКИ" in msgs[-1]["content"]
                voice["liked"] = "### ЧТО ЗАШЛО" in msgs[-1]["content"]
        if voice is not None and model == "gpt-6.1-terra":
            data = json.loads(request.content)
            if data.get("tools") and "voice_examples_sent" not in voice:
                messages = json.dumps(data["messages"], ensure_ascii=False)
                from slavik_bot.persona import PEAK8_DEEP_PROMPT, PEAK8_SELF_CORE
                voice["peak8_persona"] = data["messages"][0]["content"].startswith(PEAK8_DEEP_PROMPT.strip())
                voice["peak8_core"] = any(PEAK8_SELF_CORE in str(m.get("content")) for m in data["messages"])
                voice["adult18"] = "### ЮМОР ВО ВЗРОСЛОМ ЧАТЕ" in messages
                voice["speech17"] = "### ЖИВАЯ РЕЧЬ" in messages
                voice["coauthor17"] = "### Идея соавтора" in messages
                voice["duet17"] = "Удачную строку можешь оставить дословно" in messages
                voice["origin17"] = "Источники воспоминаний" in messages
                voice["voice_examples_sent"] = "### ТАК У ТЕБЯ УЖЕ ЗАХОДИЛО" in messages
        item = [model, "network"]
        calls.append(item)
        token = permit.set(True)
        try:
            response = await original(self, request)
            item[1] = response.status_code
            if response.status_code in (429, 503):
                delay = response.headers.get("retry-after", "")
                cooldown = int(delay) + 30 if delay.isdigit() else 600
                with (ROOT / "pause-lock").open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    previous = (
                        int((ROOT / "pause").read_text())
                        if (ROOT / "pause").exists()
                        else 0
                    )
                    write(ROOT / "pause", max(previous, int(time.time() + cooldown)))
            return response
        finally:
            permit.reset(token)

    httpx.AsyncClient._send_single_request = send


def set_clock(when):
    # Change only bot wall clocks. Keep HTTP, TLS, backoffs, and event-loop deadlines real.
    delta = when - time.time()

    class Clock:
        def time(self):
            return time.time() + delta

        def __getattr__(self, name):
            return getattr(time, name)

    class Date(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(time.time() + delta, tz)

    clock = Clock()
    for name, mod in list(sys.modules.items()):
        if name.startswith("slavik_bot.") and mod:
            if hasattr(mod, "time") and (
                mod.time is time or getattr(mod.time, "_replay", False)
            ):
                mod.time = clock
            if (
                hasattr(mod, "datetime")
                and isinstance(mod.datetime, type)
                and issubclass(mod.datetime, dt.datetime)
            ):
                mod.datetime = Date
    clock._replay = True


def restore_reactions(db, chat_id, cutoff):
    counts = {}
    for mid, emoji, n in db.execute(
        """SELECT msg_id,emoji,count(*) FROM message_reactions
        WHERE chat_id=? AND ts>0 AND ts<? AND is_bot_self=0 GROUP BY msg_id,emoji""",
        (chat_id, cutoff),
    ):
        counts.setdefault(mid, {})[emoji] = n
    db.executemany(
        "UPDATE messages SET reactions_json=? WHERE chat_id=? AND msg_id=?",
        [(json.dumps({"counts": values}), chat_id, mid) for mid, values in counts.items()],
    )
    db.commit()


def chain_case(pairs):
    """A chronological replay with one database, original speakers and fresh bot turns."""
    steps = [{**p["case"], "old_ids": p["old"]["sent"]} for p in pairs]
    start = steps[0]
    if len(steps) < 2 or any((s["chat_id"], s["thread_id"] or 0) !=
                             (start["chat_id"], start["thread_id"] or 0) for s in steps):
        raise ValueError("a chain must stay inside one chat topic")
    if any(a["origin_msg_id"] >= b["origin_msg_id"] for a,b in zip(steps,steps[1:])):
        raise ValueError("messages out of order")
    return {**start, "prompts": [s["prompts"][0] for s in steps], "chain": steps}


async def run(settings, args):
    from slavik_bot.shadow_bench.history import cut_history
    from slavik_bot.shadow_bench.runner import run_single_shadow_case

    calls = args.calls
    pairs = json.loads((ROOT / "cases.json").read_text())
    cases = [p["case"] for p in pairs if "case" in p]
    if args.chain:
        by_id = {p["old"]["id"]: p for p in pairs if "case" in p}
        sequence = [by_id[i] for i in args.ids]
        cases = [chain_case(sequence)]
    random.Random(1212).shuffle(cases)
    first = args.ids or [
        4424,
        4449,
        4290,
        4009,
        4392,
        4393,
        4291,
        4292,
        3556,
        4174,
        4421,
    ]
    cases.sort(
        key=lambda c: (
            first.index(int(c["case_id"])) if int(c["case_id"]) in first else len(first)
        )
    )
    if args.ids:
        cases = [c for c in cases if int(c["case_id"]) in first]
    failures = 0
    for case in cases:
        key = case["case_id"]
        dest = OUT / (key + ".json")
        if dest.exists():
            continue
        with (OUT / (key + ".lock")).open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            if dest.exists():
                continue
            while (ROOT / "pause").exists() and not (OUT / "stop").exists():
                delay = int((ROOT / "pause").read_text() or "0") - time.time()
                if delay <= 0:
                    break
                await asyncio.sleep(min(delay, 60))
            if (OUT / "stop").exists():
                return
            calls.clear()
            args.voice.clear()
            with tempfile.TemporaryDirectory(dir=SEED) as tmp:
                root = Path(tmp)
                path = root / "case.db"
                shutil.copyfile(SEED / "base.db", path)
                with sqlite3.connect(path) as db:
                    cut_history(db, case)
                    # The current aggregate is unsafe for replay. Only reactions already recorded then can count.
                    restore_reactions(db, case["chat_id"], case["origin_ts"])
                    if args.profile:
                        from slavik_bot.voice_lab import generation_profile
                        profile = args.profile
                        db.execute("INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES (?,?,?)",
                                   (f"voice_profile_{case['chat_id']}", {"new":"v14", "dec8_plus":"new"}.get(profile, profile), case["origin_ts"]))
                        if profile.startswith("v18"):
                            nsfw = db.execute("SELECT allow_nsfw FROM chats WHERE chat_id=?", (case["chat_id"],)).fetchone()
                            profile = generation_profile(profile, chat_id=case["chat_id"], allow_nsfw=bool(nsfw and nsfw[0]))
                        db.commit()
                db.close()
                set_clock(case["origin_ts"])
                branch = types.SimpleNamespace(
                    root_dir=root,
                    prod_data_dir=None,
                    artifacts_dir=root / "artifacts",
                    media_vault_dir=root / "vault",
                    container_prefix=f"hist-{os.getpid()}-{key}-",
                    prepare_case_db=lambda path=path, case=case, **kw: {
                        "case_db_path": path,
                        "next_msg_id": case["origin_msg_id"] + 1,
                        "origin_ts": case["origin_ts"],
                    },
                )
                branch.artifacts_dir.mkdir()
                branch.media_vault_dir.mkdir()
                result = await run_single_shadow_case(
                    branch,
                    case,
                    settings,
                    effective_case_id=key,
                    context_mode="at_msg_id",
                    media_mode="mock",
                    case_timeout_sec=300,
                )
                if args.chain:
                    result["chain_ids"] = args.ids
                result["routes"] = list(calls)
                result.update(args.voice)
                result["topics"] = case["forum_topics"]
                # Success means the run produced a recorded decision. Never infer task quality from this.
                failed = bool(
                    result["execution_error"]
                    or (args.profile and result["records"] and (
                        result["voice_trace"].get("profile") != profile
                        or result["voice_trace"].get("director_ok") is False))
                    or any(r["error"] for r in result["records"])
                    or not (result["records"] or result["gate_decisions"] and not any(result["gate_decisions"]))
                    or not any(s == 200 for _, s in calls)
                    or any(s in (429, 503) for _, s in calls)
                    or any(t.get("model") != "gpt-6.1-terra" for t in result["records"])
                )
                print(
                    key,
                    "retry" if failed else "done",
                    result["latency_ms"],
                    len(result["tools"]),
                    calls[:10],
                    flush=True,
                )
                if failed:
                    write(OUT / "retry" / (key + ".json"), result)
                    failures += 1
                    if failures >= 3:
                        raise RuntimeError("three consecutive invalid cases")
                else:
                    failures = 0
                    write(dest, result)
                    (OUT / "retry" / (key + ".json")).unlink(missing_ok=True)
            if not args.ids:
                await asyncio.sleep(25)  # pace the offline queue behind live traffic
            if args.once:
                return


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True)
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--no-examples", action="store_true")
    ap.add_argument("--start", default="2026-12-10")
    ap.add_argument("--days", type=int, default=3)
    ap.add_argument("--ids", nargs="+", type=int)
    ap.add_argument("--profile", choices=("peak8","dec8","dec8_plus","v17","v17_glm54","v17_duet","v18","v18_glm54","v18_duet"))
    ap.add_argument("--chain", action="store_true")
    ap.add_argument("--once", action="store_true")
    args = ap.parse_args()
    if (
        (ROOT / "data/slavik.db").exists()
        or (ROOT / ".git").exists()
        or not SOURCE.is_file()
        or SOURCE.is_symlink()
    ):
        raise RuntimeError("isolated code copy and standalone snapshot.db required")
    load_dotenv(args.env)
    from slavik_bot.config import settings

    settings = dataclasses.replace(
        settings,
        telegram_api_id=0,
        telegram_api_hash="",
        telegram_phone="",
        openrouter_api_key="",
        tavily_api_key="",
        fish_audio_api_key="",
        google_genai_api_keys=(),
        toster_archive_db="",
        web_panel_token="",
        cliproxy_management_password="",
    )
    if args.profile:
        OUT = ROOT / args.profile
    OUT.mkdir(exist_ok=True)
    if args.chain:
        if not args.ids:
            ap.error("--chain requires --ids")
        OUT = OUT / "chains"
        OUT.mkdir(exist_ok=True)
    (OUT / "retry").mkdir(exist_ok=True)
    logging.disable(logging.WARNING)
    if args.init:
        init(settings, args.start, args.days, no_examples=args.no_examples)
    else:
        args.calls = []
        args.voice = {}
        network(settings, args.calls, args.voice)

        async def worker():
            while True:
                try:
                    await run(settings, args)
                except RuntimeError as exc:
                    if str(exc) != "three consecutive invalid cases":
                        raise
                    await asyncio.sleep(600)
                    continue
                if args.ids or args.once or (OUT / "stop").exists():
                    break
                pending = [
                    item["case"]["case_id"]
                    for item in json.loads((ROOT / "cases.json").read_text())
                    if "case" in item
                    and not (OUT / (item["case"]["case_id"] + ".json")).exists()
                ]
                if not pending:
                    break
                await asyncio.sleep(120)

        asyncio.run(worker())
