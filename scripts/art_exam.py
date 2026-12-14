"""Art exam (v15.2): the same real orders, three art pipelines, a blind choice by Owner.

  collect — on the server, read-only: chosen past pictures → the person's words, the talk before the order,
            Slavik's order, ref notes, the reference files that are still on disk, matching lore notes.
  run     — on the server, network only, from a copy of the code (old or new): the art director of that code
            writes the prompt, the image model draws. Variants:
              A  the old art director (run from a copy of the deployed code) + gpt-image-2.6
              B  the new art director + gpt-image-2.6
              C  the new art director's prompt (taken from B) + another image model (default gemini-3.1-flash-image)
            No self-check and no redraw here: the exam compares what the director and the model make on their own.
  html    — on the laptop: a local page with each order and the pictures in random order; the choice stays in the
            browser and can be saved to a file. Never publish it: the orders are people's real messages.

  python scripts/art_exam.py collect --arts arts.txt --out cases.json --files refs/
  python scripts/art_exam.py run --cases cases.json --variant A --out results_A.json --images img/
  python scripts/art_exam.py run --cases cases.json --variant B --out results_B.json --images img/
  python scripts/art_exam.py run --cases cases.json --variant C --from-results results_B.json --out results_C.json --images img/
  python scripts/art_exam.py html --results results_A.json results_B.json results_C.json --cases cases.json --out exam.html
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import html
import inspect
import json
import os
import random
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LIVE_ROOT = Path("/home/slavik/projects/slavik_bot")


def _clip(t: Any, n: int) -> str:
    return re.sub(r"\s+", " ", str(t or "")).strip()[:n]


def _line(r: sqlite3.Row, mark: bool = False) -> str:
    who = "Славик" if r["is_bot"] else (_clip(r["sender_name"], 28) or "?")
    txt = _clip(r["text"], 320)
    if r["media_type"]:
        md = _clip(r["media_desc"], 180)
        txt = (txt + f" [{r['media_type']}{': ' + md if md else ''}]").strip()
    return (f"#{r['msg_id']} {who}: {txt}" + ("   ← ЗАКАЗ" if mark else "")) if txt else ""


def _file_of(db: sqlite3.Connection, root: Path, *, media_id: int = 0, chat_id: int = 0, msg_id: int = 0) -> tuple[str, str, str]:
    if media_id:
        row = db.execute("SELECT file_path, mime_type, vision_desc FROM media_vault WHERE id = ?", (media_id,)).fetchone()
    else:
        row = db.execute(
            "SELECT file_path, mime_type, vision_desc FROM media_vault WHERE chat_id = ? AND source_msg_id = ?", (chat_id, msg_id)
        ).fetchone()
    if not row or not row[0]:
        return "", "", ""
    p = Path(row[0]) if str(row[0]).startswith("/") else root / row[0]
    return (str(p) if p.is_file() else ""), str(row[1] or "image/jpeg"), _clip(row[2], 300)


def collect(args: argparse.Namespace) -> None:
    root = Path(args.root)
    db = sqlite3.connect(f"file:{root / 'data' / 'slavik.db'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    files_dir = Path(args.files)
    files_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(files_dir, 0o700)
    wanted = [ln.split() for ln in Path(args.arts).read_text().splitlines() if ln.strip() and not ln.startswith("#")]
    cases = []
    for chat_s, msg_s, *label in wanted:
        cid, mid = int(chat_s), int(msg_s)
        a = db.execute("SELECT * FROM art_generations WHERE chat_id = ? AND msg_id = ?", (cid, mid)).fetchone()
        if not a:
            print("no art", cid, mid)
            continue
        chat = db.execute("SELECT title, allow_nsfw FROM chats WHERE chat_id = ?", (cid,)).fetchone()
        tr = db.execute(
            "SELECT trigger_msg_id, trigger_text FROM turn_traces WHERE chat_id = ? AND ts BETWEEN ? AND ? AND steps_json LIKE ? "
            "ORDER BY ts DESC LIMIT 1",
            (cid, a["created_at"] - 1200, a["created_at"] + 5, f"%{a['job_id']}%"),
        ).fetchone()
        ask_mid = int(tr["trigger_msg_id"] or 0) if tr else 0
        ask = db.execute("SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?", (cid, ask_mid)).fetchone() if ask_mid else None
        rows = list(reversed(db.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id <= ? ORDER BY msg_id DESC LIMIT 12", (cid, ask_mid or mid)
        ).fetchall()))
        lines = [ln for ln in (_line(r, mark=int(r["msg_id"]) == ask_mid) for r in rows) if ln]
        if ask and ask["reply_to_msg_id"] and ask["reply_to_msg_id"] not in {r["msg_id"] for r in rows}:
            rr = db.execute("SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?", (cid, ask["reply_to_msg_id"])).fetchone()
            if rr and _line(rr):
                lines.insert(0, f"(заказ отвечает на это сообщение) {_line(rr)}")
        refs_out = []
        for i, r in enumerate(json.loads(a["refs_json"] or "[]")):
            k = r.get("kind")
            path, mime, desc, label_s = "", "", "", ""
            if k == "vault":
                path, mime, desc = _file_of(db, root, media_id=int(r.get("media_id") or 0))
                label_s = f"картинка из сейфа «{_clip(r.get('title'), 80)}»"
            elif k == "chat_msg":
                path, mime, desc = _file_of(db, root, chat_id=cid, msg_id=int(r.get("msg_id") or 0))
                label_s = f"картинка из чата #{r.get('msg_id')} (от {_clip(r.get('label'), 30)})"
            elif k == "avatar" and r.get("username") == "slavik_userbot":
                p = root / "data" / "cache" / "self_avatar_7000000001.jpg"
                path, mime, label_s = (str(p) if p.is_file() else ""), "image/jpeg", "аватар Славика"
            elif k == "web_url":
                refs_out.append({"kind": "url", "url": r.get("url"), "label": f"картинка из интернета: {_clip(r.get('title') or r.get('url'), 120)}"})
                continue
            if not path:
                print("ref missing", cid, mid, k)
                continue
            dst = files_dir / f"{cid}_{mid}_{i}{Path(path).suffix or '.jpg'}"
            shutil.copyfile(path, dst)
            os.chmod(dst, 0o600)
            refs_out.append({"kind": "file", "file": dst.name, "mime": mime, "label": label_s + (f": {desc}" if desc else "")})
        text = f"{a['raw_request']} {ask['text'] if ask else ''}".lower()
        lore = []
        for lr in db.execute("SELECT slug, title, aliases, content, scope FROM lore WHERE slug NOT LIKE 'self_%' AND scope IN ('global', ?)",
                             (f"chat_{cid}",)):
            keys = [w.strip().lower() for w in f"{lr['title']},{lr['aliases']}".split(",") if len(w.strip()) >= 4]
            if any(k_ in text for k_ in keys):
                lore.append(f"{lr['title']}: {_clip(lr['content'], 220)}")
        cases.append({
            "id": f"{cid}_{mid}", "label": " ".join(label), "chat": chat["title"] if chat else str(cid),
            "nsfw": int(chat["allow_nsfw"] or 0) if chat else 0, "edit_mode": bool(a["edit_mode"]),
            "ask_author": ask["sender_name"] if ask else "", "ask_text": ask["text"] if ask else (tr["trigger_text"] if tr else ""),
            "order_context": "\n".join(lines), "raw_request": a["raw_request"], "ref_notes": a["ref_notes"],
            "refs": refs_out, "lore": lore[:4], "old_prompt": a["scene_prompt"][:1500], "old_qa": a["qa_verdict"],
        })
    out = Path(args.out)
    out.write_text(json.dumps(cases, ensure_ascii=False, indent=1))
    os.chmod(out, 0o600)
    print("cases:", len(cases))


def _self_cards() -> str:
    try:
        from slavik_bot.persona import SELF_LORE
    except Exception:
        return ""
    by = {x["slug"]: x for x in SELF_LORE}
    return "\n".join(f"{by[s]['title']}: {by[s]['content']}" for s in ("self_drawing", "self_look") if s in by)


def _generator_prompt(plan_prompt: str, labels: list[str], *, edit_mode: bool, ref_notes: str, lore: list[str]) -> str:
    """The same wrapping the live pipeline puts around the director's prompt (reference map, lore notes)."""
    prompt = plan_prompt
    if labels:
        hdr = (
            "ATTACHED REFERENCE MAP (EDIT MODE — apply the requested visual edits cleanly and visibly to Reference #1, redrawing affected areas as needed while keeping the rest consistent):"
            if edit_mode
            else "ATTACHED REFERENCE MAP (NEW SCENE — take ONLY character identity/design from refs unless EXPLICIT REFERENCE USAGE DIRECTIVES specify otherwise; NEVER copy old backgrounds/plots/poses from refs):"
        )
        notes = f"EXPLICIT REFERENCE USAGE DIRECTIVES: {ref_notes}\n" if ref_notes else ""
        prompt = f"{hdr}\n{notes}" + "\n".join(labels) + "\n\n" + prompt
    if lore:
        prompt = "Canon lore context: " + " | ".join(lore[:3]) + "\n" + prompt
    return prompt


async def _load_refs(case: dict[str, Any], files_dir: Path) -> tuple[list[tuple[bytes, str]], list[str]]:
    from slavik_bot.netguard import safe_get

    imgs: list[tuple[bytes, str]] = []
    labels: list[str] = []
    for r in case.get("refs") or []:
        try:
            if r["kind"] == "file":
                data, mime = (files_dir / r["file"]).read_bytes(), r.get("mime") or "image/jpeg"
            else:
                resp = await safe_get(r["url"], timeout=30.0, max_bytes=12_000_000)
                data, mime = resp.content, resp.content_type or "image/jpeg"
        except Exception as e:
            print("ref load failed", case["id"], e)
            continue
        imgs.append((data, mime))
        labels.append(f"Reference image #{len(imgs)}: {r.get('label') or ''}"[:600])
    return imgs, labels


async def run(args: argparse.Namespace) -> None:
    from slavik_bot.art_pipeline import ArtPipeline
    from slavik_bot.config import Settings
    from slavik_bot.db import Database
    from slavik_bot.llm import LLMClient

    cases = json.loads(Path(args.cases).read_text())
    files_dir = Path(args.files) if args.files else Path(args.cases).parent / "refs"
    img_dir = Path(args.images)
    img_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(img_dir, 0o700)
    st = Settings()
    tmp = Path(tempfile.mkdtemp(prefix="artexam_"))
    db = Database(tmp / "exam.db")  # a throwaway base: only the model settings live here
    await db.connect()
    for k in ("aux_model", "vision_model", "supervisor_model"):
        await db.set_setting(k, args.director_model)
    llm = LLMClient(st)
    # the image call may silently fall back to another model: write down which one really drew
    import contextvars
    drew: contextvars.ContextVar[dict[str, Any]] = contextvars.ContextVar("drew")
    orig_usage = llm._dispatch_usage

    def _usage(*a: Any, **kw: Any) -> Any:
        if kw.get("subsystem") == "art" and kw.get("ok") and kw.get("images_count"):
            try:
                drew.get()["image_model_used"] = kw.get("model")
            except LookupError:
                pass
        return orig_usage(*a, **kw)

    llm._dispatch_usage = _usage  # type: ignore[method-assign]
    pipe = ArtPipeline(db=db, llm=llm, sender=None, quotas=None, settings=st)  # type: ignore[arg-type]  # nothing is sent
    accepted = set(inspect.signature(pipe.run_prompt_master).parameters)
    prev = {r["id"]: r for r in json.loads(Path(args.from_results).read_text())} if args.from_results else {}
    canon = _self_cards()
    sem = asyncio.Semaphore(args.conc)

    async def one(case: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            res: dict[str, Any] = {"id": case["id"], "variant": args.variant}
            drew.set(res)
            refs, labels = await _load_refs(case, files_dir)
            chat = {"chat_id": 0, "allow_nsfw": case["nsfw"]}
            t0 = time.monotonic()
            try:
                if args.variant == "C" and case["id"] in prev and prev[case["id"]].get("plan"):
                    plan = prev[case["id"]]["plan"]
                else:
                    kw = {
                        "roster_lines": [], "lore_context": case.get("lore") or [], "ref_context": labels,
                        "ref_notes": case.get("ref_notes") or "", "edit_mode": case["edit_mode"],
                        "ref_images": refs, "ref_image_labels": labels,
                        "order_context": case.get("order_context") or "", "art_canon": canon,
                        "recent_styles": [], "lessons": [],
                    }
                    plan = await pipe.run_prompt_master(
                        case["raw_request"], chat, case.get("ask_author") or "?", [],
                        **{k: v for k, v in kw.items() if k in accepted},
                    )
                res["plan"] = {k: plan.get(k) for k in ("intent", "idea", "style", "prompt", "checklist") if plan.get(k)}
                res["director_sec"] = round(time.monotonic() - t0, 1)
                gen_prompt = _generator_prompt(
                    str(plan.get("prompt") or case["raw_request"]), labels,
                    edit_mode=case["edit_mode"], ref_notes=case.get("ref_notes") or "", lore=case.get("lore") or [],
                )
                t1 = time.monotonic()
                img, mime = await llm.generate_image(gen_prompt, ref_images=refs or None, model=args.image_model)
                res["image_sec"] = round(time.monotonic() - t1, 1)
                name = f"{case['id']}_{args.variant}.{'png' if 'png' in mime else 'jpg'}"
                (img_dir / name).write_bytes(img)
                os.chmod(img_dir / name, 0o600)
                res["image"] = name
            except Exception as e:
                res["error"] = f"{type(e).__name__}: {str(e)[:300]}"
            print(case["id"], args.variant, res.get("image") or res.get("error"), flush=True)
            return res

    try:
        results = await asyncio.gather(*(one(c) for c in cases))
    finally:
        await db.close()
        await llm.close()
        shutil.rmtree(tmp, ignore_errors=True)
    out = Path(args.out)
    for r in results:
        r["image_model"] = args.image_model
    out.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    os.chmod(out, 0o600)


PAGE_CSS = """
:root{color-scheme:light dark;--bg:#f6f5f2;--fg:#1d1d1b;--muted:#6b6a66;--card:#fff;--line:#e3e1dc;--pick:#2f6f4f;--miss:#a33a2a}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe7;--muted:#9c9a94;--card:#1f1f1d;--line:#33322f;--pick:#5fb487;--miss:#e07a69}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}
main{max-width:1280px;margin:0 auto;padding:24px 20px 80px}h1{font-size:22px;margin:0 0 4px}.sub{color:var(--muted);margin:0 0 20px}
.case{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px;margin:0 0 22px}
.case h2{font-size:16px;margin:0 0 8px}.ctx{white-space:pre-wrap;font-size:13px;color:var(--muted);max-height:220px;overflow:auto;border-left:3px solid var(--line);padding-left:10px;margin:8px 0}
.ask{margin:0 0 6px}.order{font-size:13px;margin:6px 0 12px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:14px;align-items:start}
figure{margin:0;border:2px solid var(--line);border-radius:8px;padding:8px}figure.best{border-color:var(--pick)}figure.miss{border-color:var(--miss)}
figure img{width:100%;height:auto;display:block;border-radius:4px;cursor:zoom-in}figcaption{display:flex;gap:8px;margin-top:8px;align-items:center}
button{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid var(--line);background:transparent;color:var(--fg);cursor:pointer}
button:focus-visible{outline:2px solid var(--pick);outline-offset:2px}.err{color:var(--miss);font-size:13px}
.bar{position:fixed;bottom:0;left:0;right:0;background:var(--card);border-top:1px solid var(--line);padding:10px 20px;display:flex;gap:12px;align-items:center}
.lbl{font-weight:600}
"""

PAGE_JS = """
const KEY='art_exam_v152';const st=JSON.parse(localStorage.getItem(KEY)||'{}');
function save(){localStorage.setItem(KEY,JSON.stringify(st));paint()}
function paint(){let done=0;document.querySelectorAll('.case').forEach(c=>{const id=c.dataset.id,s=st[id]||{};
 if(s.best)done++;c.querySelectorAll('figure').forEach(f=>{const v=f.dataset.v;f.classList.toggle('best',s.best===v);
 f.classList.toggle('miss',!!(s.miss||{})[v]);f.querySelector('.b').setAttribute('aria-pressed',s.best===v);
 f.querySelector('.m').setAttribute('aria-pressed',!!(s.miss||{})[v])})});
 document.getElementById('cnt').textContent=done+' из '+document.querySelectorAll('.case').length}
document.addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;const f=b.closest('figure');
 if(f){const id=f.closest('.case').dataset.id,v=f.dataset.v;st[id]=st[id]||{};if(b.classList.contains('b'))st[id].best=st[id].best===v?'':v;
 if(b.classList.contains('m')){st[id].miss=st[id].miss||{};st[id].miss[v]=!st[id].miss[v]}save()}
 if(b.id==='dl'){const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(st,null,1)],{type:'application/json'}));
 a.download='art_exam_choice.json';a.click()}});
document.addEventListener('click',e=>{const i=e.target.closest('figure img');if(i)window.open(i.src,'_blank')});paint();
"""


def _page_jpeg(path: Path, side: int = 1100) -> bytes:
    """A lighter copy for the page: the originals stay as they are."""
    import io

    from PIL import Image

    im = Image.open(path).convert("RGB")
    im.thumbnail((side, side))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=86)
    return buf.getvalue()


def make_html(args: argparse.Namespace) -> None:
    cases = {c["id"]: c for c in json.loads(Path(args.cases).read_text())}
    by_case: dict[str, list[dict[str, Any]]] = {}
    for rf in args.results:
        for r in json.loads(Path(rf).read_text()):
            by_case.setdefault(r["id"], []).append(r)
    img_dir = Path(args.images)
    rnd = random.Random(args.seed)
    key: dict[str, dict[str, str]] = {}
    blocks = []
    for n, (cid, case) in enumerate(cases.items(), 1):
        rs = by_case.get(cid) or []
        rnd.shuffle(rs)
        figs = []
        key[cid] = {}
        for i, r in enumerate(rs):
            slot = "XYZW"[i]
            key[cid][slot] = r["variant"]
            if r.get("image") and (img_dir / r["image"]).is_file():
                b64 = base64.b64encode(_page_jpeg(img_dir / r["image"])).decode()
                body = f'<img src="data:image/jpeg;base64,{b64}" alt="Вариант {slot}">'
            else:
                body = f'<p class="err">Не нарисовалось: {html.escape(str(r.get("error") or "нет файла"))}</p>'
            figs.append(
                f'<figure data-v="{slot}">{body}<figcaption><span class="lbl">{slot}</span>'
                f'<button class="b" aria-pressed="false">Лучший</button><button class="m" aria-pressed="false">Мимо</button></figcaption></figure>'
            )
        blocks.append(
            f'<section class="case" data-id="{html.escape(cid)}"><h2>{n}. {html.escape(case["chat"])}'
            f'{" · правка" if case["edit_mode"] else ""}</h2>'
            f'<p class="ask"><b>Просьба ({html.escape(case.get("ask_author") or "?")}):</b> {html.escape(case.get("ask_text") or "")}</p>'
            f'<div class="ctx">{html.escape(case["order_context"] or "")}</div>'
            f'<p class="order"><b>Заказ Славика:</b> {html.escape(case["raw_request"][:700])}</p>'
            f'<div class="grid">{"".join(figs)}</div></section>'
        )
    page = (
        '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>Экзамен артов</title><style>{PAGE_CSS}</style></head><body><main><h1>Экзамен артов</h1>"
        '<p class="sub">У каждого заказа картинки в случайном порядке. Отметь лучшую и те, что мимо. Выбор хранится в браузере, '
        "кнопка внизу сохраняет его в файл.</p>"
        + "".join(blocks)
        + f'</main><div class="bar"><span>Выбрано: <b id="cnt">0</b></span><button id="dl">Сохранить выбор в файл</button></div><script>{PAGE_JS}</script></body></html>'
    )
    out = Path(args.out)
    out.write_text(page)
    os.chmod(out, 0o600)
    kp = out.with_suffix(".key.json")
    kp.write_text(json.dumps(key, ensure_ascii=False, indent=1))
    os.chmod(kp, 0o600)
    print("page:", out, "key:", kp)


def score(args: argparse.Namespace) -> None:
    key = json.loads(Path(args.key).read_text())
    choice = json.loads(Path(args.choice).read_text())
    best: dict[str, int] = {}
    miss: dict[str, int] = {}
    for cid, s in choice.items():
        k = key.get(cid) or {}
        if s.get("best"):
            v = k.get(s["best"], "?")
            best[v] = best.get(v, 0) + 1
        for slot, on in (s.get("miss") or {}).items():
            if on:
                v = k.get(slot, "?")
                miss[v] = miss.get(v, 0) + 1
    print("лучший:", best, "мимо:", miss)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--arts", required=True, help="lines: chat_id msg_id [label]")
    c.add_argument("--out", required=True)
    c.add_argument("--files", required=True)
    c.add_argument("--root", default=str(LIVE_ROOT))
    r = sub.add_parser("run")
    r.add_argument("--cases", required=True)
    r.add_argument("--files", default="")
    r.add_argument("--variant", required=True, choices=["A", "B", "C"])
    r.add_argument("--from-results", default="")
    r.add_argument("--image-model", default="gpt-image-2.6")
    r.add_argument("--director-model", default="gpt-6.1-terra")
    r.add_argument("--conc", type=int, default=3)
    r.add_argument("--out", required=True)
    r.add_argument("--images", required=True)
    h = sub.add_parser("html")
    h.add_argument("--cases", required=True)
    h.add_argument("--results", nargs="+", required=True)
    h.add_argument("--images", required=True)
    h.add_argument("--seed", type=int, default=152)
    h.add_argument("--out", required=True)
    s = sub.add_parser("score")
    s.add_argument("--key", required=True)
    s.add_argument("--choice", required=True)
    args = ap.parse_args()
    if args.cmd == "collect":
        collect(args)
    elif args.cmd == "run":
        asyncio.run(run(args))
    elif args.cmd == "html":
        make_html(args)
    else:
        score(args)


if __name__ == "__main__":
    main()
