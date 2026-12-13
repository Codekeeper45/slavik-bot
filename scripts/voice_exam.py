"""Voice exam (stage B, AGENTS.md: no voice change without it): the same real scenes, three voices, a blind choice.

  blind17  — four matched voices. Use --directory RESULTS --out PRIVATE.html on the laptop.
  compare  — real v15 shadow replay results, grouped by case and generation profile.
  collect  — on the server, read-only: real scenes from the chat DB, with the kind of moment from Decision-1
             (all kinds: business, trouble, praise, a jab, banter), plus scenes from an extra JSON file.
  run      — on the server, network only: for every scene the answers of
               A  the 7-8 December voice (persona + StyleCoach note),
               B  the new voice (short character + director note + kind of moment), one answer,
               C  the new voice with drafts for banter (legacy v14.2 control).
             Tools are off in the exam: one reply as it would go to the chat.
  html     — on the laptop: a local page that shows each scene with the three answers in random order and
             keeps the choice in the browser. Never publish it: the scenes are people's real messages.

  python scripts/voice_exam.py collect --out scenes.json [--extra old_scenes.json] [--per-kind 4]
  python scripts/voice_exam.py run --scenes scenes.json --out results.json
  python scripts/voice_exam.py html --results results.json --out exam.html
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import random
import re
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TERRA_NOTE = "\n\n(Инструменты в этом прогоне недоступны: ответь одной репликой, как отправил бы в чат. Несколько пузырей разделяй ||)"
FOOTER = (
    "Обращайся естественно тому, кому уместно по ситуации (автору, другому участнику или всему чату). "
    "На прикладную задачу отвечай чётко без лишних лекций; в живой беседе не ограничивайся сухим комментарием — "
    "можешь вспомнить прошлый эпизод, выдать байку/анекдот/чёрную шутку, кинуть стикер или мем, запустить код/арт по делу "
    "или повернуть разговор в свою сторону (без афоризмов и анкетных допросов)."
)


def _line(row: sqlite3.Row) -> str:
    who = "Славик (ты)" if row["is_bot"] else re.sub(r"\s+", " ", str(row["sender_name"] or "?"))[:22]
    txt = re.sub(r"\s+", " ", str(row["text"] or "")).strip()[:230]
    md = re.sub(r"\s+", " ", str(row["media_desc"] or "")).strip()[:130]
    if row["media_type"]:
        txt = (txt + f" [{row['media_type']}{': ' + md if md else ''}]").strip()
    return f"{who}: {txt}" if txt else ""


SCENE_KINDS = ("дело", "беда", "похвала", "подкол", "трёп")


async def collect(args: argparse.Namespace) -> None:
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient
    from slavik_bot.voice_lab import classify_scene

    st = Settings()
    con = sqlite3.connect(f"file:{st.db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    llm = LLMClient(st)
    turns = con.execute(
        """SELECT t.turn_id, t.chat_id, t.trigger_msg_id, t.final_text, c.title, c.allow_nsfw
           FROM turn_traces t JOIN chats c ON c.chat_id = t.chat_id
           WHERE t.trigger_kind = 'direct' AND t.final_text <> '' AND t.chat_id < 0 AND t.ts > ?
           ORDER BY t.ts DESC LIMIT ?""",
        (time.time() - args.days * 86400, args.limit),
    ).fetchall()
    by_kind: dict[str, list[dict[str, Any]]] = {}
    for t in turns:
        rows = con.execute(
            "SELECT * FROM messages WHERE chat_id = ?1 AND msg_id <= ?2 AND thread_id=(SELECT thread_id FROM messages WHERE chat_id=?1 AND msg_id=?2) ORDER BY msg_id DESC LIMIT 13",
            (t["chat_id"], t["trigger_msg_id"]),
        ).fetchall()[::-1]
        if not rows or int(rows[-1]["msg_id"]) != int(t["trigger_msg_id"]) or rows[-1]["is_bot"]:
            continue
        hist = [x for x in (_line(r) for r in rows[:-1]) if x]
        trig = _line(rows[-1])
        kind, conf = await classify_scene(llm, "\n".join(hist[-10:]) + "\n[ПОСЛЕДНЕЕ СООБЩЕНИЕ] " + trig, nsfw=bool(t["allow_nsfw"]))
        if args.only and kind not in args.only.split(","):
            continue
        if not kind or conf < 0.6 or len(by_kind.setdefault(kind, [])) >= args.per_kind:
            continue
        by_kind[kind].append({"id": t["turn_id"], "chat": t["title"], "nsfw": int(t["allow_nsfw"] or 0), "kind": kind,
                              "history": hist, "trigger": trig, "live": t["final_text"]})
        if all(len(by_kind.get(k, [])) >= args.per_kind for k in (args.only.split(",") if args.only else SCENE_KINDS)):
            break
    scenes = [s for k in by_kind for s in by_kind[k]]
    if args.extra:
        for s in json.load(open(args.extra, encoding="utf-8")):
            body = str(s.get("body") or "")
            if "Переписка:" not in body:
                continue
            hist_s = body.split("Переписка:", 1)[1].split("Последнее сообщение", 1)[0].strip().splitlines()
            trig_s = body.rsplit("\n", 1)[-1]
            scenes.append({"id": str(s.get("id")), "chat": s.get("chat"), "nsfw": int(s.get("chat") in ("База Бубра", "Чатик")),
                           "kind": "", "history": [h for h in hist_s if h.strip()], "trigger": trig_s, "live": s.get("now") or ""})
    Path(args.out).write_text(json.dumps(scenes, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"scenes: {len(scenes)}; by kind: " + ", ".join(f"{k} {len(v)}" for k, v in by_kind.items()))


async def run(args: argparse.Namespace) -> None:
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient
    from slavik_bot.persona import SLAVIK_DEEP_PROMPT, SLAVIK_SELF_CORE
    from slavik_bot import style_coach as sc
    from slavik_bot import voice_lab as vl

    st = Settings()
    llm = LLMClient(st)
    scenes = json.load(open(args.scenes, encoding="utf-8"))
    wins_db = None
    if args.wins_status:
        # examples from voice_wins for the full new voice (C); the db is the one Settings points at, read only here
        from slavik_bot.db import Database
        wins_db = Database(st.db_path)
        await wins_db.connect()
    sem = asyncio.Semaphore(args.conc)
    new_sys = vl.new_voice_prompt() + "\n" + SLAVIK_SELF_CORE
    old_sys = SLAVIK_DEEP_PROMPT + "\n" + SLAVIK_SELF_CORE
    principles = "Опорные принципы:\n" + sc.COACH_PRINCIPLES  # the same rules as the live director

    async def terra(system: str, user: str) -> str:
        res = await llm.chat_complete([{"role": "system", "content": system}, {"role": "user", "content": user}],
                                      model="gpt-6.1-terra", temperature=1.0, reasoning_effort="low", max_tokens=1400,
                                      session_key="voice_exam", allow_fallback=False)
        return str(res.get("content") or "").strip()

    async def one(s: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            view = f"Чат: {s['chat']}\n\nПереписка:\n" + "\n".join(s["history"]) + f"\n\nПоследнее сообщение, после которого твой ход:\n{s['trigger']}"
            context = str(s.get("scene_context") or "")
            if context:
                view = context + "\n\n" + view
            state = "\n".join(s["history"][-10:]) + "\n[ПОСЛЕДНЕЕ СООБЩЕНИЕ] " + s["trigger"]
            coach_sys = sc.DEFAULT_STYLE_COACH_PROMPT + f"\n\nАктивный градус режиссуры (sharp): {sc.INTENSITY_DESCRIPTIONS['sharp']}\n" + principles
            coach_res, (kind, _), note = await asyncio.gather(
                llm.chat_complete([{"role": "system", "content": coach_sys}, {"role": "user", "content": view + "\n\nКороткая острая режиссура (угол + тон + 2 коротких захода в голосе Славика, без воды и выдумки фактов):"}],
                                  model=sc.DEFAULT_STYLE_COACH_MODEL, temperature=0.95, reasoning_effort="none", max_tokens=700,
                                  session_key="voice_exam_coach", allow_fallback=False),
                vl.classify_scene(llm, state, nsfw=bool(s.get("nsfw"))),
                vl.director_note(llm, chat_title=s["chat"], nsfw=bool(s.get("nsfw")), history_lines=s["history"],
                                 trigger_line=s["trigger"], scene_context=context),
            )
            coach_block = sc.format_style_coach_tail_block(str(coach_res.get("content") or "")[:1200], intensity="sharp")
            drafts = kind in vl.DRAFT_SCENES
            examples = []
            if wins_db is not None and kind not in ("дело", "беда"):
                examples = await vl.find_voice_examples(wins_db, llm, state[-1500:], nsfw=bool(s.get("nsfw")), status=args.wins_status)
            ex_block = ("\n\n" + vl.format_examples_block(examples)) if examples else ""
            a, b, c_raw = await asyncio.gather(
                terra(old_sys, view + "\n\n" + FOOTER + "\n\n" + coach_block + TERRA_NOTE),
                terra(new_sys, view + "\n\n" + vl.format_director_block(note.get("note") or "", kind, drafts=False) + TERRA_NOTE),
                terra(new_sys, view + ex_block + "\n\n" + vl.format_director_block(note.get("note") or "", kind, drafts=drafts) + TERRA_NOTE),
            )
            c, tone, _ = vl.split_drafts(c_raw)
            print(f"{s['id']} {kind or '?'} ok", file=sys.stderr)
            return {**s, "kind": s.get("kind") or kind, "A": a, "B": b, "C": c, "C_tone": tone, "C_drafts": drafts,
                    "director": note.get("note") or "", "C_examples": [e["reply"] for e in examples]}

    try:
        out = await asyncio.gather(*(one(s) for s in scenes), return_exceptions=True)
    finally:
        if wins_db is not None:
            await wins_db.close()  # an open aiosqlite thread keeps the process from exiting
    for s, r in zip(scenes, out):
        if not isinstance(r, dict):
            print(f"{s['id']} failed: {r!r}"[:300], file=sys.stderr)
    good = [r for r in out if isinstance(r, dict)]
    Path(args.out).write_text(json.dumps(good, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"done: {len(good)} of {len(scenes)}")


PAGE = """<!DOCTYPE html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Экзамен голоса Славика</title>
<style>
:root{color-scheme:light dark;--bg:#f6f5f2;--card:#fff;--ink:#1d1d1f;--mute:#6b6b70;--line:#dddbd5;--pick:#2f6f4f}
@media (prefers-color-scheme:dark){:root{--bg:#141414;--card:#1f1f21;--ink:#ececec;--mute:#9a9aa0;--line:#333;--pick:#5fb487}}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:760px;margin:0 auto;padding:24px 16px 80px}
h1{font-size:22px;margin:0 0 4px} p.lead{color:var(--mute);margin:0 0 20px}
.scene{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:0 0 18px}
.meta{color:var(--mute);font-size:13px;margin-bottom:8px}
.chat{font-size:14px;white-space:pre-wrap;border-left:3px solid var(--line);padding-left:10px;margin-bottom:10px}
.trig{font-weight:600;margin-bottom:12px}
button.opt{display:block;width:100%;text-align:left;background:transparent;color:var(--ink);border:1px solid var(--line);
 border-radius:8px;padding:10px 12px;margin:6px 0;font:inherit;cursor:pointer}
button.opt:hover{border-color:var(--mute)} button.opt[aria-pressed="true"]{border-color:var(--pick);box-shadow:inset 0 0 0 2px var(--pick)}
button.opt:focus-visible,button.act:focus-visible{outline:2px solid var(--pick);outline-offset:2px}
.bad{font-size:14px;color:var(--mute)} .who{display:none;font-size:12px;color:var(--mute)} body.reveal .who{display:inline}
.bar{position:fixed;left:0;right:0;bottom:0;background:var(--card);border-top:1px solid var(--line);padding:10px 16px;display:flex;gap:10px;align-items:center;justify-content:center}
button.act{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink);cursor:pointer}
#score{color:var(--mute)}
</style></head><body><main>
<h1>Какой ответ лучше</h1>
<p class="lead">В каждой сцене три ответа в случайном порядке. Выбери тот, который ты бы хотел видеть от Славика. Если все плохие, нажми «все мимо». Выбор хранится только в этом браузере.</p>
__SCENES__
</main>
<div class="bar"><span id="score"></span><button class="act" id="reveal">Показать, где какой</button><button class="act" id="save">Скачать выбор</button></div>
<script>
const KEY = "slavik_voice_exam_" + __STAMP__;
const picks = JSON.parse(localStorage.getItem(KEY) || "{}");
function paint(){
  document.querySelectorAll(".scene").forEach(sc => {
    const id = sc.dataset.id;
    sc.querySelectorAll("button.opt").forEach(b => b.setAttribute("aria-pressed", picks[id] === b.dataset.v ? "true" : "false"));
  });
  const n = Object.keys(picks).length, tot = document.querySelectorAll(".scene").length;
  const c = {A:0,B:0,C:0,none:0}; Object.values(picks).forEach(v => c[v] = (c[v]||0)+1);
  document.getElementById("score").textContent = `Выбрано ${n} из ${tot}` + (document.body.classList.contains("reveal") ?
    ` · 7–8 дек.: ${c.A} · новый: ${c.B} · новый с черновиками и опытом: ${c.C} · все мимо: ${c.none}` : "");
}
document.addEventListener("click", e => {
  const b = e.target.closest("button.opt"); if (!b) return;
  const id = b.closest(".scene").dataset.id; picks[id] = b.dataset.v; localStorage.setItem(KEY, JSON.stringify(picks)); paint();
});
document.getElementById("reveal").onclick = () => { document.body.classList.toggle("reveal"); paint(); };
document.getElementById("save").onclick = () => {
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([JSON.stringify(picks, null, 1)], {type: "application/json"}));
  a.download = "voice_exam_choice.json"; a.click();
};
paint();
</script></body></html>
"""

NAMES = {"A": "7–8 декабря", "B": "новый", "C": "новый с черновиками и опытом", "none": "все мимо"}


def build_html(args: argparse.Namespace, *, rows=None, names=NAMES) -> None:
    res = rows if rows is not None else json.loads(Path(args.results).read_text())

    rnd = random.Random(14)
    blocks = []
    for n, r in enumerate(res, 1):
        opts = [("A", r.get("A") or ""), ("B", r.get("B") or ""), ("C", r.get("C") or "")]
        rnd.shuffle(opts)
        buttons = "".join(
            f'<button class="opt" data-v="{v}">{html.escape(t).replace("||", " ‖ ")} <span class="who">· {names[v]}</span></button>'
            for v, t in opts
        )
        blocks.append(
            f'<section class="scene" data-id="{html.escape(str(r["id"]))}"><div class="meta">Сцена {n} · {html.escape(str(r.get("chat") or ""))}'
            f'{(" · " + html.escape(r["kind"])) if r.get("kind") else ""}</div>'
            f'<div class="chat">{html.escape(chr(10).join(r.get("history") or [])[-1600:])}</div>'
            f'<div class="trig">{html.escape(str(r.get("trigger") or ""))}</div>{buttons}'
            f'<button class="opt bad" data-v="none">все мимо</button></section>'
        )
    page = PAGE.replace("__SCENES__", "\n".join(blocks)).replace("__STAMP__", json.dumps(str(int(time.time()))))
    if rows is not None:
        page = page.replace("7–8 дек.:", "Декабрь:").replace("новый с черновиками и опытом:", "v15:").replace("новый:", "v14.2:")
    Path(args.out).write_text(page, encoding="utf-8")
    print(f"{args.out}: {len(res)} scenes")


def compare_replays(args: argparse.Namespace) -> None:
    """Render only complete matched triples, without generating any additional answers."""
    root = Path(args.directory)
    profiles = {"A": "dec8", "B": "new", "C": "dec8_plus"}
    db = sqlite3.connect(f"file:{root / 'snapshot.db'}?mode=ro&immutable=1", uri=True)
    db.row_factory = sqlite3.Row
    scenes = []
    try:
        for pair in json.loads((root / "cases.json").read_text()):
            case = pair.get("case")
            if not case:
                continue
            key = str(int(case["case_id"]))
            answers = {}
            for letter, profile in profiles.items():
                path = root / profile / f"{key}.json"
                if not path.exists():
                    break
                result = json.loads(path.read_text())
                if result.get("execution_error") or result.get("voice_trace", {}).get("profile") != profile:
                    break
                out = result["outbox"]
                texts = [str(m["text"]) for m in out["messages"] if m.get("text")]
                texts += [f"[{kind}]" for kind in ("files","stickers","voices","reactions","art_jobs") if out.get(kind)]
                answers[letter] = "\n".join(texts) or "[пауза]"
            if len(answers) != 3:
                continue
            history = db.execute("""SELECT * FROM messages WHERE chat_id=? AND msg_id<?
                AND ts<? AND coalesce(thread_id,0)=? ORDER BY msg_id DESC LIMIT 6""",
                (case["chat_id"],case["origin_msg_id"],case["origin_ts"],case["thread_id"] or 0)).fetchall()
            scenes.append(dict(id=key, chat=case["chat_title"], history=[_line(x) for x in reversed(history)],
                               trigger=f'{case["sender_name"]}: {case["prompts"][0]}', **answers))
    finally:
        db.close()
    if not scenes:
        raise ValueError("Нет полных троек для сравнения")
    build_html(args, rows=scenes, names={"A":"Декабрь", "B":"v14.2", "C":"v15", "none":"все мимо"})


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect"); c.add_argument("--out", required=True); c.add_argument("--extra", default=""); c.add_argument("--per-kind", type=int, default=4)
    c.add_argument("--days", type=int, default=21); c.add_argument("--limit", type=int, default=400)
    c.add_argument("--only", default="", help="только эти виды сцен через запятую, например беда")
    r = sub.add_parser("run"); r.add_argument("--scenes", required=True); r.add_argument("--out", required=True); r.add_argument("--conc", type=int, default=3)
    r.add_argument("--wins-status", default="", help="подмешать в C примеры из voice_wins с этим статусом (live, trial)")
    h = sub.add_parser("html"); h.add_argument("--results", required=True); h.add_argument("--out", required=True)
    comp = sub.add_parser("compare")
    comp.add_argument("--directory", required=True)
    comp.add_argument("--out", required=True)
    blind = sub.add_parser("blind17")
    blind.add_argument("--directory", required=True)
    blind.add_argument("--out", required=True)
    blind.add_argument("--originals", help="Private JSON map of trace ID to original group reply for reveal")
    args = ap.parse_args()
    if args.cmd == "blind17":
        from scripts.voice17_page import build
        build(args.directory, args.out, originals=args.originals)
        return
    if args.cmd == "compare":
        return compare_replays(args)
    if args.cmd == "collect":
        asyncio.run(collect(args))
    elif args.cmd == "run":
        asyncio.run(run(args))
    else:
        build_html(args)


if __name__ == "__main__":
    main()
