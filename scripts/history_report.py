"""Offline paired outcomes for scripts/replay_history.py. No network or external assets."""

import argparse
import datetime as dt
import json
import os
import sqlite3
import statistics
from collections import Counter
from pathlib import Path

TZ = dt.timezone(dt.timedelta(hours=5))
# Classify the test environment, never infer semantic success from a tool's name.
LOCAL = {
    "chat_search",
    "chat_read_context",
    "chat_read_history",
    "chat_sql",
    "recall",
    "memory_open",
    "hybrid_search",
    "chat_ant_search",
    "get_chat_digest",
    "count_mentions",
    "get_tool_result",
    "find_chat_references",
    "read_skill",
    "chat_read_message",
    "chat_read_messages",
    "chat_get_message",
    "chat_get_messages",
    "chat_people",
    "chat_read_thread",
    "chat_search_history",
    "search_memory",
    "chat_list_topics",
    "chat_top_users",
    "chat_activity",
    "chat_history_digest",
    "chat_analytics",
    "chat_participants",
    "chat_read_range",
}
IGNORE = {"final_answer", "delivery_receipt"}


def unpack(steps):
    return [
        {
            "name": s["tool"],
            "ok": s.get("ok"),
            "dup": bool(s.get("dup")),
            "ms": s.get("ms"),
            "args": s.get("args_obj") or s.get("args"),
            "out": s.get("out", ""),
            "env": (
                "local"
                if s["tool"] in LOCAL
                else "queue"
                if s["tool"] == "analysis_job"
                else "target"
                if s["tool"] == "delivery_target"
                else "other"
            ),
        }
        for s in steps
        if s.get("tool") and s["tool"] not in IGNORE
    ]


def collect(root):
    pairs = json.loads((root / "cases.json").read_text())
    arts = {}
    for pair in pairs:
        if "case" not in pair:
            old = pair["old"]
            arts.setdefault((old["chat_id"], old["trigger_msg_id"]), []).append(
                old["id"]
            )
    db = sqlite3.connect(f"file:{root / 'snapshot.db'}?immutable=1&mode=ro", uri=True)
    rows = []
    for pair in pairs:
        if "case" not in pair:
            continue
        c, t = pair["case"], pair["old"]
        path = root / "results" / (c["case_id"] + ".json")
        info = {
            "id": t["id"],
            "chat": c["chat_title"],
            "mid": c["origin_msg_id"],
            "topic": c["thread_id"],
            "reply": c["reply_to_msg_id"],
            "kind": c["trigger_kind"],
            "trace": c["trace_only"],
            "partial": c.get("truncated", False),
            "media": c["trigger_media"]["media_type"],
            "ts": dt.datetime.fromtimestamp(t["ts"], TZ).strftime("%d.%m %H:%M"),
            "prompt": c["prompts"][0],
            "art": arts.get((c["chat_id"], c["origin_msg_id"]), []),
            "name": c.get("sender_name") or "—",
            "version": t["bot_version"],
            "done": path.exists(),
        }
        original = []
        for mid in t["sent"]:
            record = db.execute(
                "SELECT thread_id,reply_to_msg_id,text FROM messages WHERE chat_id=? AND msg_id=?",
                (c["chat_id"], mid),
            ).fetchone()
            if record:
                original.append([mid, *record])
        parent = db.execute(
            "SELECT sender_name,text FROM messages WHERE chat_id=? AND msg_id=? AND ts<?",
            (c["chat_id"], c["reply_to_msg_id"], c["origin_ts"]),
        ).fetchone()
        info["parent"] = parent
        info["old"] = {
            "text": t["final_text"],
            "sent": original,
            "ids": t["sent"],
            "model": t["model"],
            "steps": unpack(t["steps"]),
            "ms": t["total_ms"],
            "rounds": t["llm_rounds"],
            "tokens": t["prompt_tokens"],
            "why": t["suppressed_reason"],
        }
        if info["done"]:
            d = json.loads(path.read_text())
            if (
                d["prompts"] != c["prompts"]
                or c["chat_id"] != d["chat_id"]
                or d["case_id"] != c["case_id"]
            ):
                raise ValueError("stale result " + c["case_id"])
            steps = [s for r in d["records"] for s in r["steps"]]
            out = d["outbox"]
            info["new"] = {
                "text": "\n".join(r["final_text"] or "" for r in d["records"]),
                "sent": [
                    [m["msg_id"], None, m.get("reply_to"), m["text"]]
                    for m in out["messages"]
                ],
                "ids": [m["msg_id"] for m in out["messages"]],
                "steps": unpack(steps),
                "why": " ".join(r["suppressed_reason"] or "" for r in d["records"]),
                "model": ",".join(r["model"] or "" for r in d["records"]),
                "ms": d["latency_ms"],
                "rounds": d["llm_rounds"],
                "tokens": d["prompt_tokens"],
            }
            info["voice_trace"] = d.get("voice_trace", {})
            info["examples_sent"] = d.get("voice_examples_sent")
            info.update(
                routes=d["routes"],
                gate=d["gate_decisions"],
                jobs=d["queued"],
                receipts=[s for s in steps if s.get("tool") == "delivery_receipt"],
                simulated={k: len(v) for k, v in out.items() if v and k != "messages"},
            )
        vote = root / "votes" / (c["case_id"] + ".json")
        if info["done"] and vote.exists():
            info["vote"] = json.loads(vote.read_text())
        other = root / "control" / "results" / (c["case_id"] + ".json")
        if info["done"] and other.exists():
            other_result = json.loads(other.read_text())
            if (
                other_result["prompts"] != c["prompts"]
                or other_result["chat_id"] != c["chat_id"]
            ):
                raise ValueError("different control trigger")
            other_vote = root / "control" / "votes" / (c["case_id"] + ".json")
            info["control"] = {
                "text": " ".join(
                    r["final_text"] or "" for r in other_result["records"]
                ),
                "tools": other_result["tools"],
                "vote": json.loads(other_vote.read_text())
                if other_vote.exists()
                else None,
            }
        rows.append(info)
    db.close()
    return rows


def summarize(rows):
    ok = [r for r in rows if r["done"]]
    metrics = {
        "total": len(rows),
        "done": len(ok),
        "days": dict(Counter(x["ts"][:5] for x in ok)),
        "chats": len({x["chat"] for x in ok}),
        "trace_only": sum(x["trace"] for x in ok),
        "incomplete": [x["id"] for x in ok if x["partial"]],
        "gates": dict(Counter(str(x["gate"][0]) for x in ok if x["gate"])),
        "queue": [r["id"] for r in ok if r["jobs"]],
        "receipts": dict(Counter(str(s.get("ok")) for r in ok for s in r["receipts"])),
        "routes": dict(
            Counter(model for r in ok for model, v in r["routes"] if v == 200)
        ),
        "glm_turns": sum(["glm-5.3-flash", 200] in r["routes"] for r in ok),
    }
    voted = [r["vote"] for r in ok if r.get("vote")]
    metrics["votes"] = len(voted)
    metrics["preferences"] = {
        k: dict(Counter(v[k] for v in voted)) for k in ("voice", "intent", "tools")
    }
    metrics["by_position"] = {
        k: dict(
            Counter(
                ("first" if v[k] == v["first"] else "second")
                if v[k] in ("old", "new")
                else v[k]
                for v in voted
            )
        )
        for k in ("voice", "intent", "tools")
    }
    metrics["paired_length"] = {
        k: statistics.median(
            [len(r[k]["text"]) for r in ok if r["old"]["text"] and r["new"]["text"]]
            or [0]
        )
        for k in ("old", "new")
    }
    metrics["both_text"] = sum(bool(r["old"]["text"] and r["new"]["text"]) for r in ok)
    metrics["with_examples"] = sum(r["examples_sent"] is True for r in ok)
    metrics["without_examples"] = sum(r["examples_sent"] is False for r in ok)
    metrics["director_ok"] = sum(r["voice_trace"].get("director_ok", False) for r in ok)
    metrics["control_n"] = sum("control" in r for r in ok)
    metrics["scenes"] = dict(Counter(r["voice_trace"].get("scene", "—") for r in ok))
    for label in ("old", "new"):
        records = [x[label] for x in ok]
        calls = [s for r in records for s in r["steps"]]
        texts = [len(r["text"]) for r in records if r["text"]]
        local = [s for s in calls if s["env"] == "local"]
        metrics[label] = {
            "with_text": len(texts),
            "median_chars": statistics.median(texts) if texts else 0,
            "with_tools": sum(bool(r["steps"]) for r in records),
            "calls": len(calls),
            "local_calls": len(local),
            "local_errors": sum(s["ok"] is False for s in local),
            "local_unknown": sum(s["ok"] is None for s in local),
            "local_dup": sum(s["dup"] for s in local),
            "local_by_tool": dict(Counter(s["name"] for s in local)),
            "tools": dict(Counter(s["name"] for s in calls)),
            "flagged": dict(Counter(s["name"] for s in calls if s["ok"] is False)),
            "rounds": sum(r["rounds"] for r in records),
            "tokens": sum(r["tokens"] for r in records),
        }
    return metrics


def render(root):
    rows = collect(root)
    metrics = summarize(rows)
    for name, content in [
        ("metrics.json", json.dumps(metrics, ensure_ascii=False, indent=2)),
        (
            "benchmark.html",
            PAGE.replace(
                "@@DATA@@",
                json.dumps([metrics, rows], ensure_ascii=False).replace("<", r"\u003c"),
            ),
        ),
    ]:
        path = root / name
        tmp = path.with_suffix(".building")
        tmp.write_text(content)
        tmp.replace(path)
    print(metrics["done"], metrics["total"], flush=True)


PAGE = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
<title>Славик · Теневой прогон</title>
<style>
body{max-width:1130px;padding:24px;margin:auto;background:#faf9f6;color:#182322;font:16px/1.52 system-ui}
h1{font-size:clamp(26px,4vw,42px);margin:0} small,summary{color:#48615d}header{position:sticky;top:0;background:#faf9f6;padding:10px 0;z-index:2}
article{border-top:2px solid #bfcac7;padding:18px 0 32px;overflow-wrap:anywhere}
section{display:grid;grid-template-columns:1fr 1fr;gap:28px}section>div{min-width:0}
b{color:#006b58}button,select,input{font:inherit;padding:6px;max-width:100%;border-radius:5px;border:1px solid #bdcac4;background:white;color:inherit}
button,summary{cursor:pointer}pre{white-space:pre-wrap;font:14px/1.5 monospace;background:#eff2ee;padding:8px}
p{white-space:pre-wrap}h3{margin:10px 0}em{color:#9b4425}strong{font-size:19px}
@media(max-width:670px){section{grid-template-columns:1fr}body{padding:12px}header{position:static}}
</style><h1>Славик · 10–12 декабря 2026</h1><div id="summary"></div>
<details><summary>Как читать результаты</summary>
Luna сравнивала ответы X и Y в перемешанном порядке. X соответствует полю first. Суждения модели могут быть ошибочны.
Оценка учитывает до четырёх соседних реплик, родительскую реплику, сокращённые тексты и вызовы.
В режиме «Вслепую» порядок А и Б задаётся отдельно. Раскрывайте оценку после собственного выбора.

Каждый ход запускается независимо на истории до запроса по времени Алматы. В следующем ходе остаётся настоящий старый диалог.
Сравниваются несколько рабочих версий с одной тестовой. Для 35 входов сохранился только текст трассы.
Настройки чатов взяты на момент снимка. Поиск работает по уцелевшим записям. Названия и статус тем Telegram не восстановлены.
В основном прогоне доступны 100 примеров за 3–9 декабря, в контроле они отключены.
40 примеров из самого экзамена исключены. Влияние банка нельзя строго отделить от случайности генерации.
В обоих проходах Luna сравнивает вариант со старой трассой, прямого голосования двух новых вариантов нет. Время и текст отредактированных сообщений восстановлены по доступным записям.
Стенд моделирует Telegram, арты и голос. Веб, файлы, Python и внешние сервисы ограничены.
Задания в очереди не исполняются. Статус вызова относится к протоколу инструмента. Качество ответа оценивается по содержанию.
Прошедшие когда-то фильтр инициативы ходы не позволяют оценить частоту всех пропущенных поводов.
Модель GLM могла ответить, а её рекомендация могла остаться неиспользованной.
</details>
<header><input id="q" placeholder="Номер, текст, инструмент"> <select id="chat"><option value="">Все чаты</option></select>
<select id="day"><option value="">Все дни</option><option>10.12</option><option>11.12</option><option>12.12</option></select>
<select id="filter"><option>Готовые</option><option>С инструментами</option><option>Ошибка поиска или справки</option><option>Очередь</option>
<option>Доставка</option><option>Изменился набор действий</option><option>Решил промолчать</option><option>Неполный вход</option><option>Ожидание</option><option>Голос хуже по Luna</option><option>Понимание хуже по Luna</option><option>Выбор инструментов хуже по Luna</option><option>Выбор инструментов лучше по Luna</option><option>Примеры в запросе Terra</option></select>
<label><input type="checkbox" id="blind"> Вслепую</label>
<div><button id="prev">←</button> <span id="nav"></span> <button id="next">→</button></div></header>
<main id="list"></main><script>
const [m,rows]=@@DATA@@,el=id=>document.getElementById(id),esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
const pretty=o=>'<pre>'+esc(JSON.stringify(o,null,2))+'</pre>';
const arr=r=>r.steps.map(s=>s.name).join(' · ');
const line=(t,r)=>'<div><b>'+t+'</b><p>'+esc(r.text||r.sent.map(x=>x[3]).join(' / ')||r.why||'Без текста')+'</p><small>'+esc(arr(r)||'Без вызовов')+'</small><details><summary>Проверить действия и выход</summary>'+pretty(r)+'</details></div>';
el('summary').innerHTML='<strong>'+m.done+' / '+m.total+'</strong> ходов · '+m.chats+' чатов · '+m.queue.length+' ходов с заданиями · GLM ответил в '+m.glm_turns+' · примеры в запросе Terra у '+m.with_examples+'<p>Медиана длины непустого ответа '+m.old.median_chars+' → '+m.new.median_chars+' знаков. Вызовов по истории, памяти, справке и результатам '+m.old.local_calls+' → '+m.new.local_calls+'. Ошибок среди них '+m.old.local_errors+' → '+m.new.local_errors+'.</p><details><summary>Все показатели</summary>'+pretty(m)+'</details>';
const label={voice:'Голос',intent:'Понимание',tools:'Инструменты'};
el('summary').innerHTML+='<details><summary>Слепое сравнение Luna · '+m.votes+' оценок</summary>'+Object.entries(m.preferences).map(([key,v])=>'<p>'+label[key]+' · тень '+(v.new||0)+' · было '+(v.old||0)+' · равны '+(v.tie||0)+' · без оценки '+(v.na||0)+'</p>').join('')+'</details>';
for(let title of new Set(rows.map(r=>r.chat)))el('chat').add(new Option(title,title));
let page=0, size=12;
function redraw(){
let F=el('filter').selectedIndex,Q=el('q').value.toLowerCase(),C=el('chat').value,D=el('day').value,B=el('blind').checked;
let items=rows.filter(r=>{
 if(C&&C!==r.chat||!r.ts.startsWith(D)||Q&&![r.id,r.prompt,r.name,r.old.text,r.new?.text,arr(r.old),r.done?arr(r.new):''].join(' ').toLowerCase().includes(Q))return false;
 if(!r.done)return F===8;
 return [true,r.old.steps.length||r.new.steps.length,r.new.steps.some(s=>s.env==='local'&&s.ok===false),r.jobs.length,r.receipts.length,arr(r.old)!==arr(r.new),r.gate[0]===false,r.trace||r.partial,false,r.vote?.voice==='old',r.vote?.intent==='old',r.vote?.tools==='old',r.vote?.tools==='new',r.examples_sent===true][F]});
page=Math.min(Math.max(0,page),Math.max(0,Math.ceil(items.length/size)-1));
el('nav').textContent=(items.length?page*size+1:0)+'–'+Math.min(items.length,(page+1)*size)+' из '+items.length;
el('list').innerHTML=items.slice(page*size,page*size+size).map(r=>{
let a=B&&((r.id*2654435761>>>0)%101<50);
return '<article><small>#'+r.id+' · '+r.ts+' · '+esc(r.chat)+' · '+esc(r.kind)+' · тема '+(r.topic??'?')+' · сообщение '+r.mid+'</small>'+
(r.trace||r.partial?'<em> Неполный вход</em>':'')+(r.parent?'<details><summary>На что отвечали</summary>'+pretty(r.parent)+'</details>':'')+
'<h3>'+esc(r.name)+'</h3><p>'+esc(r.prompt||r.media||'Нет текста')+'</p>'+
(r.done?'<section>'+line(B?'А':'Было',a?r.new:r.old)+line(B?'Б':'Тень',a?r.old:r.new)+'</section><details><summary>Версия, решение, очередь и доставка</summary>'+pretty({shadow:B?(a?'А':'Б'):'справа',base:r.version,art:r.art,gate:r.gate,jobs:r.jobs,receipts:r.receipts,simulated:r.simulated,routes:r.routes,voice:r.voice_trace,examples_sent:r.examples_sent})+'</details>'+(r.control?'<details><summary>Контроль без банка примеров</summary>'+pretty(r.control)+'</details>':'')+(r.vote?'<details><summary>Слепая оценка Luna</summary><p>'+esc(r.vote.note)+'</p>'+pretty(r.vote)+'</details>':''):'В очереди')+'</article>'}).join('')}
for(let id of ['q','chat','day','filter','blind'])el(id).oninput=()=>{page=0;redraw()};
el('next').onclick=()=>{page++;redraw();scrollTo(0,0)};el('prev').onclick=()=>{page--;redraw();scrollTo(0,0)};redraw()
</script></html>"""

if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    render(parser.parse_args().directory.resolve())
