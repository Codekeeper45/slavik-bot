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
import os
import json
import logging
import re
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

import numpy as np

from .archive_games import LONG, _ask, _render, games_by_video

log = logging.getLogger(__name__)
READERS = 32             # streams read at once, the longest first so that no tail is left for the end
READ_TIMEOUT = 300.0
WAIT_SEC = 240.0         # one tool call waits this long; the reading goes on and the next call picks it up
HINTS = 6                # nearest passages of every stream named as hints, per wording
PAGE_CHARS = 110_000     # Embro 20.12: completeness beats context — full scan findings in one call
_TOK = re.compile(r"[0-9a-zа-яё]+", re.I)
_one = asyncio.Lock()
_running: dict[str, tuple["asyncio.Task[dict[str, Any]]", dict[str, Any]]] = {}

READ_PROMPT = """Ты ищешь ответ на вопрос в автосубтитрах одного видео шоу «Мафия с нейросетями». Строка: [секунда] говорящий: текст.
Подпись говорящего может ошибаться на стыках реплик и у края кадра, имена внутри текста искажены: Гимини, Джимини, Гемени это Гемини; Кини, Тими, Ими это Кими;
Чаджи Пити, Чат Гопти это ЧатГПТ; Флш это Флэш. Не путай персонажей между собой.
Ночью рядовой маф говорит первым, дон после него решает, кого убить, проверяет на шерифа и пишет план; днём персонажи
врут о ролях. Справка о партиях собрана заранее и верна в большинстве случаев.
Прочитай видео до конца и выпиши КАЖДОЕ место, которое даёт ответ или его часть, пусть косвенно. Если видео прямо
отвечает «нет» (доном был другой), хватит одного такого места на партию. Слово без связи с вопросом не выписывай.
Верни только JSON: {"hits":[{"t":секунда строки,"speaker":"","quote":"дословно из строки, 4–16 слов",
"kind":"прямо|частично|косвенно|против","fact":"что это говорит по вопросу, до 14 слов"}],"also":[]}.
kind: «прямо» — место само подтверждает то, что ищут; «частично» — даёт часть ответа; «косвенно» — намёк или след;
«против» — показывает, что здесь это НЕ так (ищут, где дон Кими, а дон тут Мистраль), даже если сказано прямо. Дай все места с цитатами. Если не хватает места, дай оставшиеся секунды в also. Ничего нет: {"hits":[],"also":[]}."""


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
               date_to: str = "", live: Optional[dict[str, Any]] = None, checkpoint: Optional[Path] = None) -> dict[str, Any]:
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
    hints = await asyncio.to_thread(_hints, arch, lines, vecs, wordings)
    from .toster_archive import _date_h
    sem, unread, dropped = asyncio.Semaphore(READERS), [], 0
    hits: list[dict[str, Any]] = []
    cov = {**data["coverage"], "videos_read_whole": 0, "videos_asked": len(vids)}
    res = live if live is not None else {}
    res.update(task=task, hits=hits, games={v: games[v] for v in vids if v in games}, coverage=cov, videos=vids)

    done: set[str] = set()
    if checkpoint and checkpoint.is_file():
        for raw in checkpoint.read_text("utf-8").splitlines():
            try:
                entry = json.loads(raw)
            except ValueError:  # a power loss can tear the last record
                continue
            if entry["id"] in vids and entry["id"] not in done:
                hits.extend(entry["hits"])
                done.add(entry["id"])
                dropped += entry["dropped"]
    cov.update(videos_read_whole=len(done), resumed=len(done), lines_asked=sum(map(len, lines.values())),
               lines_read=sum(len(lines[v]) for v in done), vectors=len(vecs), quotes_dropped=dropped)

    async def read(v: str) -> None:
        nonlocal dropped
        if v in done:
            return
        if not lines[v]:
            unread.append(v)
            return
        cast = "\n".join(f"партия {g['n']} ({int(g['start'])}–{int(g['end'])} с): {g['cast']}" for g in games.get(v, []))
        body = (f"Видео «{vids[v]['title']}», {_date_h(vids[v]['date'])}\n" + (f"Справка о партиях:\n{cast}\n" if cast else "")
                + f"\n{_render(lines[v])}\n\nВОПРОС: {task}"
                + (f"\nДругие формулировки: {'; '.join(queries)}" if queries else "")
                + (f"\nПохожие места по смыслу и словам, проверь их, но читай всё: {', '.join(map(str, hints[v]))}" if hints.get(v) else ""))
        async with sem:
            try:
                got = await _ask(llm, LONG, READ_PROMPT, body, max_tokens=0, tries=2, timeout=READ_TIMEOUT)
                if not isinstance(got.get("hits"), list) or not isinstance(got.get("also", []), list):
                    raise ValueError("invalid scan result")
            except Exception as e:  # noqa: BLE001 - named in coverage, never silent
                log.warning("archive scan %s: %s", v, str(e)[:160])
                unread.append(v)
                return
        start, before = len(hits), dropped
        starts = [ln[0] for ln in lines[v]]
        from .archive_games import _words
        normalized = [(" " + " ".join(_words(line[2])) + " ", line) for line in lines[v]]
        for h in got.get("hits") or []:
            try:
                quote = str(h.get("quote") or "").strip()
                at = float(h.get("t") or 0)
                # Attribute the quote to its actual line. A near match across speakers is not a quote.
                needle = " " + " ".join(_words(quote)) + " "
                if not needle.strip():
                    raise ValueError()
                st, who, tx = min((line for text, line in normalized if needle in text),
                                  key=lambda line: abs(line[0] - at))
            except (AttributeError, TypeError, ValueError):
                dropped += 1
                continue
            hits.append({"video_id": v, "t": st, "speaker": who, "quote": quote,
                         "kind": str(h.get("kind") or "косвенно"), "fact": str(h.get("fact") or "")[:160]})

        for t in got.get("also") or []:
            if isinstance(t, (int, float)) and starts and int(starts[0]) <= t <= starts[-1] + 1:
                s, who, tx = lines[v][max(0, bisect.bisect_right(starts, float(t) + 0.99) - 1)]
                hits.append({"video_id": v, "t": s, "speaker": who, "quote": tx[:110], "kind": "косвенно", "fact": ""})

        cov["videos_read_whole"] += 1
        cov["lines_read"] += len(lines[v])
        cov["quotes_dropped"] = dropped
        if checkpoint:
            checkpoint.parent.mkdir(parents=True, exist_ok=True)
            with checkpoint.open("a", encoding="utf-8") as fp:
                fp.write("\n" + json.dumps(dict(id=v, hits=hits[start:], dropped=dropped-before), ensure_ascii=False) + "\n")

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
    from .archive_games import GAMES_DB
    def fingerprint(path: Path):
        return (s.st_mtime_ns, s.st_size, s.st_ino) if path.is_file() and (s := path.stat()) else None
    st = Path(arch.path).stat()
    args["version"] = [2, st.st_mtime_ns, st.st_ino, fingerprint(Path(arch.path).with_name(GAMES_DB))]
    key = hashlib.sha256(json.dumps([args, int(st.st_mtime), st.st_size], ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:20]
    kept = Path(root) / f"{key}.json"
    checkpoint = Path(root).with_name(Path(root).name + "_pending") / f"{key}.jsonl"
    if kept.is_file():
        return page(json.loads(kept.read_text("utf-8")), offset)

    async def work(live: dict[str, Any]) -> dict[str, Any]:
        async with _one:
            res = await scan(arch, llm, task, queries=queries, video=video, date_from=date_from, date_to=date_to, live=live, checkpoint=checkpoint)
        if not res.get("error") and not res["coverage"].get("not_read"):
            kept.parent.mkdir(parents=True, exist_ok=True)
            tmp = kept.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(res, ensure_ascii=False), "utf-8")
            tmp.replace(kept)
            checkpoint.unlink(missing_ok=True)
        return res

    if key not in _running:
        live: dict[str, Any] = {}
        _running[key] = (asyncio.create_task(work(live)), live)
    job, live = _running[key]
    await asyncio.wait({job}, timeout=WAIT_SEC)
    if not job.done():
        part = page(live, 0, in_progress=True) if live.get("videos") else {"task": task, "provisional": True, "pagination_stable": False}
        return {"status": "ещё читаю: ниже только найденное к этой минуте, это НЕ полный ответ",
                "hint": "вызови scan с теми же query и queries ещё раз (без сдвига offset), он дождётся остального", **part}
    if _running.get(key, (None,))[0] is job:
        _running.pop(key, None)
    res = job.result()
    return res if res.get("error") else page(res, offset, in_progress=False)


_RANK = {"прямо": 0, "частично": 1, "косвенно": 2, "против": 3}


def page(res: dict[str, Any], offset: int = 0, *, in_progress: bool = False) -> dict[str, Any]:
    """Hits grouped by game, the strongest games first; every page says how many groups are still ahead."""
    from .toster_archive import _clock, _date_h, _link
    groups: dict[tuple[str, int], list[dict[str, Any]]] = defaultdict(list)
    told = {(h["video_id"], int(h["t"])) for h in res["hits"] if h["fact"]}
    found = list({(h["video_id"], h["t"], h["speaker"], h["quote"], h["fact"]): h for h in res["hits"]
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
    chunks = [(key, sorted_hs[i:i+40]) for key, hs in order
              for sorted_hs in [sorted(hs, key=lambda h: (rank(h), not h["fact"], h["t"]))]
              for i in range(0, len(hs), 40)]
    cov_d = res.get("coverage") or {}
    incomplete = bool(cov_d.get("not_read"))
    in_progress = in_progress or incomplete
    eff_offset = 0 if in_progress else max(offset, 0)
    for (v, n), hs in chunks[eff_offset:]:
        g = next((x for x in res["games"].get(v, []) if x["n"] == n), None)
        item: dict[str, Any] = {
            "video": res["videos"][v]["title"], "video_id": v, "date": _date_h(res["videos"][v]["date"]),
            **({"game": f"партия {n}: {g['cast']}", "game_key": f"{v}#{n}",
                "game_link": _link(v, g["start"]), "end": _clock(g["end"])} if g else {"game_key": f"{v}#0"}),
            "places": len(hs),
            "hits": [{"at": _clock(h["t"]), "link": _link(v, h["t"] - 2), "who": h["speaker"], "quote": h["quote"],
                      **({"evidence_position": "after_game"} if g and h["t"] > g["end"] else {}),
                      "kind": h["kind"], "fact": h["fact"]} for h in hs]}
        size = len(json.dumps(item, ensure_ascii=False))
        if out and used + size > PAGE_CHARS:
            break
        out.append(item)
        used += size
    kinds = [h["kind"] for h in found]
    end = eff_offset + len(out)
    vids_total = int(cov_d.get("videos_asked", len(res.get("videos") or {})))
    vids_read = int(cov_d.get("videos_read_whole") or 0)
    remaining_blocks = max(0, len(chunks) - end)
    game_keys = [f"{v}#{n}" for (v, n), _ in order]
    ans: dict[str, Any] = {
        "task": res["task"],
        "coverage": cov_d,
        "provisional": bool(in_progress),
        "pagination_stable": not bool(in_progress),
        "found": {
            "places": len(kinds),
            **{k: kinds.count(k) for k in _RANK},
            "groups": len(order),
            "videos": len({v for v, _ in groups}),
            "game_keys": game_keys,
        },
        "total_blocks": len(chunks),
        "remaining_blocks": remaining_blocks,
        "remaining_videos": max(0, vids_total - vids_read),
        "shown": f"{eff_offset + 1}–{end} блоков из {len(chunks)}" if out else "0",
        "results": out,
        "note": "kind — как место отвечает на вопрос, «против» — прямо отвечает «нет»; game — справка о партии. Спорное сверь через read",
    }
    if incomplete:
        ans["pending_cursor_note"] = "Часть видео не прочитана. При повторном scan порядок может измениться, начни без offset."
    elif in_progress:
        ans["pending_cursor_note"] = (
            "Скан ещё выполняется — список и порядок блоков предварительные, курсор offset не зафиксирован. "
            "Повтори scan с теми же query/queries без offset, чтобы дождаться стабильной полной пагинации."
        )
    elif end < len(chunks):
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

    sem = asyncio.Semaphore(2)

    async def one_lim(b: list[dict[str, Any]]) -> dict[int, float]:
        async with sem:
            return await one(b)

    try:
        got = await asyncio.gather(*(one_lim(items[i:i + 10]) for i in range(0, len(items), 10)))
    except Exception as e:  # noqa: BLE001 - half of a ranking is worse than the plain one
        log.info("archive rerank skipped: %s", str(e)[:160])
        return {}
    return {k: p for d in got for k, p in d.items()}
