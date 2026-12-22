"""Shadow replay of past picture orders (v33.3): the recorded context and the same references, today's art director.

Runs on the server from the project folder. Reads the live base read-only, takes references through the closed panel,
sends nothing to chats and does not touch anybody's limits. The base used by the pipeline is a throwaway one.

  python scripts/art_replay.py 4434c f88ac --out /tmp/replay            # only the art director's staging and prompt
  python scripts/art_replay.py 4434c --out /tmp/replay --draw                # and the picture (spends GPT Image)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

BLOCKS = {
    "ЗАКАЗ ИЗ ЧАТА (": "order_context", "ВКУС И ОБЛИК СЛАВИКА:": "art_canon", "Каноны и лор чата (": "lore_context",
    "ПОСЛЕДНИЕ АРТЫ ЭТОГО ЧАТА (": "recent_styles", "ОПЫТ ПРОШЛЫХ АРТОВ (": "lessons",
    "ПРИКРЕПЛЁННЫЕ РЕФЕРЕНСЫ (": "ref_context", "ИДЕИ КОМПОЗИЦИИ (": "creative_ideas", "УКАЗАНИЯ ПО РЕФЕРЕНСАМ (": "",
    "Режим: ": "",
}


def _text(b: Any) -> str:
    try:
        return zlib.decompress(b).decode()
    except Exception:
        return b if isinstance(b, str) else bytes(b).decode("utf-8", "replace")


def recorded_blocks(user_text: str) -> dict[str, Any]:
    """The art director's recorded input, cut back into the arguments of run_prompt_master."""
    marks = sorted((user_text.find("\n" + h) + 1, h) for h in BLOCKS if "\n" + h in user_text)
    out: dict[str, Any] = {}
    for (pos, head), (end, _h) in zip(marks, marks[1:] + [(len(user_text), "")]):
        key, body = BLOCKS[head], user_text[pos:end].split("\n", 1)[-1].strip()
        if key in ("order_context", "art_canon", "creative_ideas"):
            out[key] = body
        elif key:
            out[key] = [x[2:] if x.startswith("- ") else x for x in body.split("\n- ")]
    return out


def load_case(db: sqlite3.Connection, job: str) -> dict[str, Any]:
    def snaps(span: str) -> list[str]:
        return [_text(r[0]) for r in db.execute(
            "SELECT b.data FROM context_snapshots x JOIN trace_blobs b ON b.hash = x.hash WHERE x.span_id = ? ORDER BY x.slot", (span,))]

    span = db.execute("SELECT span_id, job_id, turn_id FROM trace_spans WHERE kind = 'art.plan' AND job_id LIKE ?", (job + "%",)).fetchone()
    old = json.loads(snaps(span["span_id"])[0])
    gen = dict(db.execute("SELECT * FROM art_generations WHERE job_id = ?", (span["job_id"],)).fetchone())
    text = ""
    for r in db.execute("SELECT span_id FROM trace_spans WHERE turn_id = ? AND kind = 'model.input' ORDER BY id", (span["turn_id"],)):
        s = snaps(r["span_id"])
        if s and "арт-директор" in " ".join(s[1:]):
            c = json.loads(s[-1])["content"]
            text = c if isinstance(c, str) else str(c[0].get("text") or "")
            break
    return {"job": span["job_id"], "gen": gen, "old": old, "blocks": recorded_blocks(text)}


async def replay(args: argparse.Namespace) -> None:
    from slavik_bot import art_evidence
    from slavik_bot.art_pipeline import ArtPipeline
    from slavik_bot.config import Settings
    from slavik_bot.db import Database
    from slavik_bot.llm import LLMClient

    os.umask(0o077)
    st = Settings()
    live = sqlite3.connect(f"file:{args.db or st.db_path}?mode=ro", uri=True)
    live.row_factory = sqlite3.Row
    models = dict(live.execute("SELECT key, value FROM settings WHERE key IN ('vision_model', 'aux_model')").fetchall())
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    llm = LLMClient(st)
    sem = asyncio.Semaphore(args.conc)
    with tempfile.TemporaryDirectory(prefix="artreplay_") as tmp:
        db = Database(Path(tmp) / "replay.db")
        await db.connect()
        for k, v in models.items():
            await db.set_setting(k, v)
        pipe = ArtPipeline(db=db, llm=llm, sender=None, quotas=None, settings=st)  # type: ignore[arg-type]

        async def one(job: str) -> None:
            case = load_case(live, job)
            gen, old = case["gen"], case["old"]
            edit, refs, missing = bool(gen["edit_mode"]), [], []
            async with sem, httpx.AsyncClient(timeout=60, headers={"Authorization": f"Bearer {st.web_panel_token}"}) as http:
                for i, e in enumerate(old.get("refs") or []):
                    r = await http.get(f"{args.panel}/api/arts/{gen['chat_id']}/{gen['msg_id']}/refs/{i}")
                    if r.is_success:
                        refs.append((r.content, r.headers["content-type"].split(";")[0]))
                    else:
                        missing.append(str(e))
                res: dict[str, Any] = {"job": case["job"], "missing": missing, "edit": edit, "old_prompt": old.get("prompt")}
                try:
                    if missing:
                        raise RuntimeError("нет части рефов")
                    t0 = time.monotonic()
                    plan = await pipe.run_prompt_master(
                        gen["raw_request"], {"chat_id": gen["chat_id"], "allow_nsfw": 0}, "участник чата", [],
                        ref_notes=gen["ref_notes"] or "", edit_mode=edit, ref_images=refs or None,
                        ref_image_labels=list(old.get("labels") or []), **case["blocks"],
                    )
                    res["plan"], res["director_sec"] = plan, round(time.monotonic() - t0, 1)
                    labels = [str(x).split(" [", 1)[0] for x in (old.get("gen_labels") or old.get("labels") or [])]
                    for n, box in (plan.get("crops") or {}).items() if not edit and isinstance(plan.get("crops"), dict) else ():
                        i = int(n) - 1
                        if 0 <= i < len(refs) and old["refs"][i].get("kind") != "avatar":
                            refs[i] = art_evidence.crop(refs[i][0], box) or refs[i]
                    prompt = str(plan["prompt"]) + ("\n\nREFERENCE INDEX:\n" + "\n".join(labels) if labels else "")
                    if args.draw:
                        t0 = time.monotonic()
                        img, mime = await llm.generate_image(
                            prompt, ref_images=refs or None, model="gpt-image-2.6", edit_mode=edit,
                            aspect_ratio=str(old.get("aspect_ratio") or plan.get("aspect_ratio") or ""), complexity="medium" if edit else "",
                        )
                        res["image_sec"], res["image"] = round(time.monotonic() - t0, 1), f"{case['job']}.{mime.split('/')[-1]}"
                        (out / res["image"]).write_bytes(img)
                except Exception as e:
                    res["error"] = f"{type(e).__name__}: {str(e)[:300]}"
            (out / f"{case['job']}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))
            print(case["job"], res.get("error") or res.get("image") or "промпт готов", res.get("director_sec"), res.get("image_sec"), flush=True)

        try:
            await asyncio.gather(*(one(j) for j in args.jobs))
        finally:
            await db.close()
            await llm.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("jobs", nargs="+", help="начало job_id прошлых артов")
    ap.add_argument("--out", required=True)
    ap.add_argument("--draw", action="store_true")
    ap.add_argument("--db", default="", help="живая база, если скрипт запущен из отдельного worktree")
    ap.add_argument("--conc", type=int, default=4)
    ap.add_argument("--panel", default="http://127.0.0.1:8790")
    asyncio.run(replay(ap.parse_args()))
