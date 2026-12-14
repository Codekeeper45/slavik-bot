"""Render a private blind comparison from two or three recorded answers per scene. No model calls."""

import argparse
import html
import json
import random
import time
from pathlib import Path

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
button.opt{display:block;width:100%;text-align:left;white-space:pre-wrap;overflow-wrap:anywhere;background:transparent;color:var(--ink);border:1px solid var(--line);
 border-radius:8px;padding:10px 12px;margin:6px 0;font:inherit;cursor:pointer}
button.opt:hover{border-color:var(--mute)} button.opt[aria-pressed="true"]{border-color:var(--pick);box-shadow:inset 0 0 0 2px var(--pick)}
button.opt:focus-visible,button.act:focus-visible{outline:2px solid var(--pick);outline-offset:2px}
.bad{font-size:14px;color:var(--mute)} .who{display:none;font-size:12px;color:var(--mute)} body.reveal .who{display:inline}
.bar{position:fixed;left:0;right:0;bottom:0;background:var(--card);border-top:1px solid var(--line);padding:10px 16px;display:flex;gap:10px;align-items:center;justify-content:center}
button.act{font:inherit;padding:8px 14px;border-radius:8px;border:1px solid var(--line);background:var(--bg);color:var(--ink);cursor:pointer}
#score{color:var(--mute)}
</style></head><body><main>
<h1>Какой ответ лучше</h1>
<p class="lead">Варианты в каждой сцене перемешаны. Выбери тот, который ты бы хотел видеть от Славика. Если все плохие, нажми «все мимо». Выбор хранится только в этом браузере.</p>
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
    ` · __A__ ${c.A} · __B__ ${c.B} · __C__ ${c.C} · все мимо: ${c.none}` : "");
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

NAMES = {"A": "История", "B": "До", "C": "После", "none": "все мимо"}


def build_html(args: argparse.Namespace, *, rows=None, names=NAMES) -> None:
    res = rows if rows is not None else json.loads(Path(args.results).read_text())

    rnd = random.Random(14)
    blocks = []
    for n, r in enumerate(res, 1):
        opts = [(key, r[key]) for key in ("A", "B", "C") if key in r]
        if len(opts) < 2 or any(not text.strip() for _, text in opts):
            raise ValueError(f"Missing candidate for scene {n}")
        rnd.shuffle(opts)
        buttons = "".join(
            f'<button class="opt" data-v="{v}">{html.escape(t).replace("||", " ‖ ")} <span class="who">· {html.escape(names[v])}</span></button>'
            for v, t in opts
        )
        blocks.append(
            f'<section class="scene" data-id="{html.escape(str(r["id"]))}"><div class="meta">Сцена {n} · {html.escape(str(r.get("chat") or ""))}'
            f"{(' · ' + html.escape(r['kind'])) if r.get('kind') else ''}</div>"
            f'<div class="chat">{html.escape(chr(10).join(r.get("history") or [])[-1600:])}</div>'
            f'<div class="trig">{html.escape(str(r.get("trigger") or ""))}</div>{buttons}'
            f'<button class="opt bad" data-v="none">все мимо</button></section>'
        )
    page = PAGE.replace("__STAMP__", json.dumps(str(time.time_ns())))
    for key in ("A", "B", "C"):
        page = page.replace(
            f"__{key}__",
            json.dumps(names[key], ensure_ascii=False)[1:-1]
            .replace("<", r"\u003c")
            .replace("$", r"\u0024")
            .replace(chr(96), r"\u0060"),
        )
    path = Path(args.out)
    path.touch(mode=0o600)
    path.chmod(0o600)
    path.write_text(page.replace("__SCENES__", "\n".join(blocks)), encoding="utf-8")
    print(f"{args.out}: {len(res)} scenes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", required=True)
    parser.add_argument("--out", required=True)
    build_html(parser.parse_args())
