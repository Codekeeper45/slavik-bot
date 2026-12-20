"""toster_archive(action="scan"): the whole archive is read for one question, nothing is filtered out beforehand.

A list of nearest vectors cannot answer «где Кими была доном»: no passage says it in these words, and the 60 closest
held two of the four games. Measured 15.12.2026 on that question:

  whole archive in one SubQ request (3.7M tokens)  — «ни одной», confidently wrong;
  several streams per request (300k tokens)        — one game of four;
  one stream per request                           — all four, and every later mention of them;
  a paid decision model over every passage         — all four, but a pass costs a fifth of the Go five-hour allowance.

So every stream goes to SubQ Savant whole and alone. Vectors and words of the question add the seconds to look at twice,
the index of games adds who played what. A quote that is not in the subtitles is thrown away, the rest get a link.
Streams that could not be read are named in `coverage`, so «не нашлось» is never said over a silent failure.
"""

from __future__ import annotations

import asyncio
import bisect
import hashlib
import json
import logging
import re
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

import numpy as np

from .archive_games import LONG, _ask, _render, find_quote, games_by_video

log = logging.getLogger(__name__)
READERS = 32             # streams read at once, the longest first so that no tail is left for the end
READ_TIMEOUT = 300.0
WAIT_SEC = 240.0         # one tool call waits this long; the reading goes on and the next call picks it up
HINTS = 6                # nearest passages of every stream named as hints, per wording
PAGE_CHARS = 45_000      # Embro 20.12: the whole finding in one call where it fits
_TOK = re.compile(r"[0-9a-zа-яё]+", re.I)
_one = asyncio.Lock()
_running: dict[str, tuple["asyncio.Task[dict[str, Any]]", dict[str, Any]]] = {}

READ_PROMPT = """Ты ищешь ответ на вопрос в автосубтитрах одного видео шоу «Мафия с нейросетями». Строка: [секунда] говорящий: текст.
Подпись говорящего надёжна, имена внутри текста искажены: Гимини, Джимини, Гемени это Гемини; Кини, Тими, Ими это Кими;
Чаджи Пити, Чат Гопти это ЧатГПТ; Флш это Флэш. Не путай персонажей между собой.
Ночью рядовой маф говорит первым, дон после него решает, кого убить, проверяет на шерифа и пишет план; днём персонажи
врут о ролях. Справка о партиях собрана заранее и верна в большинстве случаев.
Прочитай видео до конца и выпиши КАЖДОЕ место, которое даёт ответ или его часть, пусть косвенно. Если видео прямо
отвечает «нет» (доном был другой), хватит одного такого места на партию. Слово без связи с вопросом не выписывай.
Верни только JSON: {"hits":[{"t":секунда строки,"speaker":"","quote":"дословно из строки, 4–16 слов",
"kind":"прямо|частично|косвенно|против","fact":"что это говорит по вопросу, до 14 слов"}],"also":[]}.
kind: «прямо» — место само подтверждает то, что ищут; «частично» — даёт часть ответа; «косвенно» — намёк или след;
«против» — показывает, что здесь это НЕ так (ищут, где дон Кими, а дон тут Мистраль), даже если сказано прямо. Если мест больше десяти,
распиши десять сильнейших, а секунды всех остальных перечисли числами в also. Ничего нет: {"hits":[],"also":[]}."""


def game_at(games: list[dict[str, Any]], t: float) -> Optional[dict[str, Any]]:
    return next((g for g in reversed(games) if g["start"] - 5 <= t <= g["end"] + 300), None)


def _load(arch: Any, video: str, date_from: str, date_to: str) -> dict[str, Any]:
    with arch._lock, closing(arch._conn()) as conn:
        vids = arch._videos(conn)
        allowed = [v for v in arch._filter_videos(vids, video, date_from, date_to) if vids[v]["stage"] == "done"]
        lines = {v: [(float(a), str(b or "?"), str(c)) for a, b, c in conn.execute(
            "SELECT start, speaker, text FROM utterances WHERE video_id=? ORDER BY start", (v,))] for v in allowed}
        arch._load_vectors(conn)
        return {"vids": {v: {"title": vids[v]["title"], "date": str(vids[v]["upload_date"] or "")} for v in allowed},
                "lines": lines, "games": games_by_video(conn), "coverage": arch._coverage(vids)}


def _hints(arch: Any, lines: dict[str, list[tuple[float, str, str]]], vecs: list[list[float]], queries: list[str]) -> dict[str, list[int]]:
    """Seconds of every stream nearest to the question by meaning, and lines holding all the words of a wording."""
    from .toster_archive import _norm, _stem
    out: dict[str, set[int]] = defaultdict(set)
    where: dict[str, list[int]] = defaultdict(list)
    for i, m in enumerate(arch._p_meta):
        where[m[0]].append(i)
    for v in vecs:
        q = np.asarray(v, dtype=np.float32)
        n = float(np.linalg.norm(q))
        if not (n > 0 and arch._p_mat.size and q.size == arch._p_mat.shape[1]):
            continue
        sims = arch._p_mat @ (q / n)
        for vid in lines:
            near = sorted(where.get(vid, ()), key=lambda i: -sims[i])[:HINTS]
            out[vid].update(int(arch._p_meta[i][1]) for i in near)
    wants = [w for w in ([_stem(t) for t in dict.fromkeys(_TOK.findall(_norm(q))) if len(t) >= 3] for q in queries) if w]
    for vid, ls in lines.items() if wants else ():
        low = ((s, " " + " ".join(_TOK.findall(_norm(tx)))) for s, _, tx in ls)
        out[vid].update([int(s) for s, t in low if any(all(" " + w in t for w in ws) for ws in wants)][:20])
    return {k: sorted(x) for k, x in out.items()}


async def scan(arch: Any, llm: Any, task: str, *, queries: list[str], video: str = "", date_from: str = "",
               date_to: str = "", live: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    t0 = time.monotonic()
    data = await asyncio.to_thread(_load, arch, video, date_from, date_to)
    vids, lines, games = data["vids"], data["lines"], data["games"]
    if not vids:
        return {"error": "под фильтры не попало ни одно обработанное видео (action=videos покажет список)"}
    wordings = list(dict.fromkeys([task, *queries]))[:9]
    try:
        vecs = await llm.embed_texts(wordings)
    except Exception as e:  # noqa: BLE001 - hints only; the streams are read whole anyway
        log.warning("archive scan without vector hints: %s", str(e)[:120])
        vecs = []
    hints = await asyncio.to_thread(_hints, arch, lines, vecs, queries)
    from .toster_archive import _date_h
    sem, unread, dropped = asyncio.Semaphore(READERS), [], 0
    hits: list[dict[str, Any]] = []
    cov = {**data["coverage"], "videos_read_whole": 0, "videos_asked": len(vids)}
    res = live if live is not None else {}
    res.update(task=task, hits=hits, games={v: games[v] for v in vids if v in games}, coverage=cov, videos=vids)

    async def read(v: str) -> None:
        nonlocal dropped
        cast = "\n".join(f"партия {g['n']} ({int(g['start'])}–{int(g['end'])} с): {g['cast']}" for g in games.get(v, []))
        body = (f"Видео «{vids[v]['title']}», {_date_h(vids[v]['date'])}\n" + (f"Справка о партиях:\n{cast}\n" if cast else "")
                + f"\n{_render(lines[v])}\n\nВОПРОС: {task}"
                + (f"\nДругие формулировки: {'; '.join(queries)}" if queries else "")
                + (f"\nПохожие места по смыслу и словам, проверь их, но читай всё: {', '.join(map(str, hints[v]))}" if hints.get(v) else ""))
        async with sem:
            try:
                got = await _ask(llm, LONG, READ_PROMPT, body, max_tokens=0, tries=2, timeout=READ_TIMEOUT)
            except Exception as e:  # noqa: BLE001 - named in coverage, never silent
                log.warning("archive scan %s: %s", v, str(e)[:160])
                unread.append(v)
                return
        cov["videos_read_whole"] += 1
        for h in got.get("hits") or []:
            try:
                at = find_quote(lines[v], str(h.get("quote") or ""), float(h.get("t") or 0))
            except (AttributeError, TypeError, ValueError):
                at = None
            if at is None:
                dropped += 1
                continue
            hits.append({"video_id": v, "t": at, "speaker": str(h.get("speaker") or ""), "quote": str(h["quote"])[:200],
                         "kind": str(h.get("kind") or "косвенно"), "fact": str(h.get("fact") or "")[:160]})

        starts = [ln[0] for ln in lines[v]]
        for t in got.get("also") or []:
            if isinstance(t, (int, float)) and starts:
                s, who, tx = lines[v][max(0, bisect.bisect_right(starts, float(t) + 0.99) - 1)]
                hits.append({"video_id": v, "t": s, "speaker": who, "quote": tx[:110], "kind": "косвенно", "fact": ""})

    await asyncio.gather(*(read(v) for v in sorted(vids, key=lambda v: -len(lines[v]))))
    if unread:
        cov["not_read"] = [{"video_id": v, "title": vids[v]["title"]} for v in unread]
        cov["note"] = "эти видео прочитать не удалось: скажи об этом или повтори scan с video по каждому"
    res["stats"] = {"sec": round(time.monotonic() - t0), "quotes_dropped": dropped, "hints": sum(map(len, hints.values())),
                    "vectors": bool(vecs)}
    return res


async def run(arch: Any, llm: Any, task: str, *, queries: list[str], video: str, date_from: str, date_to: str,
              offset: int, root: str) -> dict[str, Any]:
    """Page of a finished reading, or progress while it goes on. One reading at a time; a finished one is kept on disk."""
    args = {"task": task, "queries": queries, "video": video, "from": date_from, "to": date_to}
    st = Path(arch.path).stat()
    key = hashlib.sha256(json.dumps([args, int(st.st_mtime), st.st_size], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]
    kept = Path(root) / f"{key}.json"
    if kept.is_file():
        return page(json.loads(kept.read_text("utf-8")), offset)

    async def work(live: dict[str, Any]) -> dict[str, Any]:
        async with _one:
            res = await scan(arch, llm, task, queries=queries, video=video, date_from=date_from, date_to=date_to, live=live)
        if not res.get("error") and not res["coverage"].get("not_read"):
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_text(json.dumps(res, ensure_ascii=False), "utf-8")
        return res

    if key not in _running:
        live: dict[str, Any] = {}
        _running[key] = (asyncio.create_task(work(live)), live)
    job, live = _running[key]
    await asyncio.wait({job}, timeout=WAIT_SEC)
    if not job.done():
        part = page(live, offset) if live.get("videos") else {"task": task}
        return {"status": "ещё читаю: ниже только найденное к этой минуте, это НЕ полный ответ",
                "hint": "вызови scan с теми же query и queries ещё раз, он дождётся остального", **part}
    _running.pop(key, None)
    res = job.result()
    return res if res.get("error") else page(res, offset)


_RANK = {"прямо": 0, "частично": 1, "косвенно": 2, "против": 3}


def page(res: dict[str, Any], offset: int = 0) -> dict[str, Any]:
    """Hits grouped by game, the strongest games first; every page says how many groups are still ahead."""
    from .toster_archive import _clock, _date_h, _link
    groups: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    told = {(h["video_id"], int(h["t"])) for h in res["hits"] if h["fact"]}
    found = list({(h["video_id"], int(h["t"]), h["fact"][:40]): h for h in res["hits"]
                  if h["fact"] or (h["video_id"], int(h["t"])) not in told}.values())
    for h in found:
        g = game_at(res["games"].get(h["video_id"], []), h["t"])
        groups[(h["video_id"], g["n"] if g else 0)].append(h)

    def rank(h: dict[str, Any]) -> int:
        return _RANK.get(h["kind"], 2)

    order = sorted(groups.items(), key=lambda kv: (min(map(rank, kv[1])), -sum(rank(h) == 0 for h in kv[1]),
                                                   res["videos"][kv[0][0]]["date"], kv[0][1]))
    out: list[dict[str, Any]] = []
    used = 0
    for (v, n), hs in order[offset:]:
        g = next((x for x in res["games"].get(v, []) if x["n"] == n), None)
        hs = sorted(hs, key=lambda h: (rank(h), not h["fact"], h["t"]))
        item: dict[str, Any] = {
            "video": res["videos"][v]["title"], "video_id": v, "date": _date_h(res["videos"][v]["date"]),
            **({"game": f"партия {n}: {g['cast']}"} if g else {}), "places": len(hs),
            "hits": [{"at": _clock(h["t"]), "link": _link(v, h["t"] - 2), "who": h["speaker"], "quote": h["quote"],
                      "kind": h["kind"], "fact": h["fact"]} for h in hs[:6]]}
        if len(hs) > 6:
            item["more_at"] = [_clock(h["t"]) for h in hs[6:30]]
        size = len(json.dumps(item, ensure_ascii=False))
        if out and used + size > PAGE_CHARS:
            break
        out.append(item)
        used += size
    kinds = [h["kind"] for h in found]
    end = offset + len(out)
    ans: dict[str, Any] = {
        "task": res["task"], "coverage": res["coverage"],
        "found": {"places": len(kinds), **{k: kinds.count(k) for k in _RANK}, "groups": len(order), "videos": len({v for v, _ in groups})},
        "shown": f"{offset + 1}–{end} из {len(order)}" if out else "0", "results": out,
        "note": "kind — как место отвечает на вопрос, «против» — прямо отвечает «нет»; game — справка о партии. Спорное сверь через read"}
    if end < len(order):
        ans["next_offset"] = end
    return ans


async def rerank(llm: Any, task: str, items: list[dict[str, Any]], games: dict[str, list]) -> dict[int, float]:
    """Decision-1 over the short list of `search` (tenths of a cent): {} when it does not answer, the old order stays."""
    def text(x: dict[str, Any]) -> str:
        g = game_at(games.get(x["video_id"], []), x["start_sec"])
        return f"[{x['video']}, {x['date']}{'; ' + g['cast'] if g else ''}]\n{x['text']}"

    async def one(b: list[dict[str, Any]]) -> dict[int, float]:
        state = f"ЗАДАЧА ПОИСКА: {task}\n\n" + "\n\n".join(f"=== P{i} ===\n{text(x)}" for i, x in enumerate(b))
        qs = {f"p{i}": {"type": "noul", "instructions":
                        f"Does fragment P{i} give at least a partial, indirect or retold answer to the ЗАДАЧА ПОИСКА?"}
              for i in range(len(b))}
        got = await llm.decision_evaluate(state, qs, session_key="archive_decision", timeout=8.0, allow_fallback=False)
        return {x["id"]: float(a["noul"]) for i, x in enumerate(b)
                if isinstance(a := (got.get("answers") or {}).get(f"p{i}"), dict) and a.get("noul") is not None}

    try:
        got = await asyncio.gather(*(one(items[i:i + 10]) for i in range(0, len(items), 10)))
    except Exception as e:  # noqa: BLE001 - half of a ranking is worse than the plain one
        log.info("archive rerank skipped: %s", str(e)[:160])
        return {}
    return {k: p for d in got for k, p in d.items()}
