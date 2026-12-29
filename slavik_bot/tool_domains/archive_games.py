"""Index of the Mafia games played on the Toster show: who was who, who died when, who won.

The archive stores videos and lines, but one stream holds up to five games, so «все игры, где Кими дон» could only be
guessed from words. A model reads every stream once (scripts/build_toster_games.py), each fact keeps its second and a
quote checked against the subtitles, and the result lives in its own file next to toster.db. The archive opens it
read-only as extra tables, so a fresh toster.db never wipes the index and the index never touches the archive.
"""

from __future__ import annotations

import asyncio
import difflib
import hashlib
import json
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any, Optional

LONG = "subq"              # SubQ Savant: whole streams in one request, free; "subq-high" thinks longer
GAMES_DB = "toster_games.db"
CHUNK_CHARS = 450_000     # SubQ reads one stream whole; GLM as a fallback sees at most this much
ROLES = ("дон", "мафия", "шериф", "доктор", "маньяк", "мирный", "другое")
TEAM_ROLES: dict[str, tuple[str, ...]] = {
    "город": ("мирный", "шериф", "доктор"),
    "мафия": ("мафия", "дон"),
    "маньяк": ("маньяк",),
}
_TEAM_ALIASES: dict[str, str] = {
    "город": "город",
    "мирные": "город",
    "красные": "город",
    "мафия": "мафия",
    "чёрные": "мафия",
    "черные": "мафия",
    "маньяк": "маньяк",
}
_WORD = re.compile(r"[0-9a-zа-я]+")

DDL = """
CREATE TABLE IF NOT EXISTS games(game_id INTEGER PRIMARY KEY, video_id TEXT NOT NULL, n INTEGER NOT NULL,
 start REAL, end REAL, setting TEXT, winner TEXT, win_t REAL, players_n INTEGER, days_n INTEGER, ties_n INTEGER,
 check_note TEXT, UNIQUE(video_id, n));
CREATE TABLE IF NOT EXISTS game_players(game_id INTEGER NOT NULL, video_id TEXT NOT NULL, player TEXT NOT NULL,
 role TEXT, side TEXT, won INTEGER, basis TEXT, sure INTEGER, start REAL, quote TEXT, out_how TEXT, out_day INTEGER,
 out_t REAL, PRIMARY KEY(game_id, player));
CREATE TABLE IF NOT EXISTS game_days(game_id INTEGER NOT NULL, video_id TEXT NOT NULL, day INTEGER NOT NULL, start REAL,
 nominated TEXT, nominated_n INTEGER, voted_out TEXT, tie INTEGER, PRIMARY KEY(game_id, day));
CREATE TABLE IF NOT EXISTS game_nights(game_id INTEGER NOT NULL, video_id TEXT NOT NULL, night INTEGER NOT NULL,
 start REAL, killed TEXT, don_check TEXT, sheriff_check TEXT, healed TEXT, PRIMARY KEY(game_id, night));
CREATE TABLE IF NOT EXISTS game_notes(game_id INTEGER NOT NULL, video_id TEXT NOT NULL, start REAL, what TEXT);
CREATE TABLE IF NOT EXISTS games_read(video_id TEXT PRIMARY KEY, kind TEXT, games INTEGER, n_utterances INTEGER,
 built_at REAL, model TEXT, sig TEXT);
CREATE INDEX IF NOT EXISTS gp_player ON game_players(player, role);
"""

_SHOW = """Шоу «Мафия с нейросетями»: персонажи-нейросети играют в мафию, ведущий Тостер. Перед тобой автосубтитры: у строки
секунда от начала видео и говорящий; имена в тексте искажены (Гимини, Чаджи Пити, Кини), подпись говорящего надёжна.
Имена пиши так: {names}."""

FIND_PROMPT = _SHOW + """
Найди в этом куске каждую сыгранную партию мафии. Партия начинается с объявления первого дня или раздачи ролей и
заканчивается объявлением победы. Обсуждение прошлых игр, голосования зрителей, донаты и другие игры партиями не считай.
Если партия началась раньше куска, start=null; если не закончилась в нём, end=null.
Верни только JSON: {{"kind":"мафия|другое","games":[{{"start":сек|null,"end":сек|null,"setting":"место действия"}}]}}"""

READ_PROMPT = _SHOW + """
Это одна партия целиком. Восстанови её ход.
Как устроена ночь: рядовой маф говорит первым и предлагает цель, дон говорит после него и решает, кого убить. Только дон
ночью проверяет игрока на шерифство и пишет «план Дона» на завтра. Шериф проверяет, мафия ли игрок, доктор лечит,
маньяк убивает сам. Кого ведущий ночью зовёт решать и проверять на шерифа, тот и дон. Ночные речи зрители слышат, поэтому
они надёжнее дневных: днём персонажи врут, и «я шериф» за столом ничего не доказывает. Проверь роли друг о друга: дон
один, убитый мафией не из мафии, слова ведущего в финале важнее догадок.
Верни только JSON:
{{"players":["все участники"],"roles":[{{"player":"","role":"дон|мафия|шериф|доктор|маньяк|мирный|другое","t":сек,
"quote":"дословно из субтитров, 4–12 слов","basis":"ведущий|ночь|признание|вывод"}}],"winner":"мафия|мирные|маньяк|ничья|неизвестно","win_t":сек,
"days":[{{"n":1,"t":сек,"nominated":["кого выставили на голосование"],"out":["кого казнили"],"tie":true|false}}],
"nights":[{{"n":1,"t":сек,"killed":[""],"don_check":"кого: шериф|не шериф","sheriff_check":"кого: мафия|не мафия","healed":""}}],
"notes":[{{"t":сек,"what":"до 8 самых ярких или нелепых событий партии, по 8–18 слов, с именами"}}]}}
Если в этой партии состав чёрных ролей (дон и мафия, плюс маньяк только если он реально есть в этой партии) и реально присутствующие в этой партии мирные спецроли (шериф, доктор — учти, что в ранних играх 1-го сезона шерифа и доктора вообще нет!) уже установлены по тексту, ОБЯЗАТЕЛЬНО запиши каждого из оставшихся участников в roles с role="мирный" и basis="вывод" (а если ведущий прямо назвал его мирным — basis="ведущий"). Если состав чёрных ролей неполный или спорный, оставь невыясненных без роли — не придумывай. Выбывание тоже бери только из текста."""


def games_path(archive_path: str) -> Path:
    return Path(archive_path).with_name(GAMES_DB)


def attach(conn: sqlite3.Connection, archive_path: str) -> bool:
    """Open the index beside the archive as read-only tables (`games`, `game_players`, …) of the same connection."""
    p = games_path(archive_path)
    if not p.is_file():
        return False
    try:
        conn.execute("ATTACH DATABASE ? AS g", (f"file:{p}?mode=ro",))
        conn.execute("SELECT 1 FROM g.games LIMIT 1")
        return True
    except sqlite3.Error:
        return False


def games_by_video(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    """Games of every stream with a one-line cast, {} when the index is not there."""
    try:
        games = conn.execute("SELECT game_id, video_id, n, start, end, setting, winner, check_note FROM games ORDER BY video_id, n").fetchall()
        cast: dict[int, list[tuple[str, str]]] = {}
        for gid, player, role in conn.execute("SELECT game_id, player, role FROM game_players"):
            cast.setdefault(gid, []).append((role or "", player))
    except sqlite3.Error:
        return {}
    out: dict[str, list[dict[str, Any]]] = {}
    for gid, vid, n, st, en, setting, winner, note in games:
        who = [f"{r} {', '.join(p for x, p in cast.get(gid, []) if x == r)}" for r in ROLES[:5]
               if any(x == r for x, _ in cast.get(gid, []))]
        out.setdefault(vid, []).append({
            "game_id": gid, "n": n, "start": float(st or 0), "end": float(en or 0),
            "cast": "; ".join([setting or "без названия", *who, f"победили: {winner}"]) + (" (роли спорные)" if note else "")})
    return out


def _normalize_team(raw: str) -> str:
    return _TEAM_ALIASES.get(str(raw or "").strip().lower(), "")


def _player_matches_team(x: dict[str, Any], team: str) -> bool:
    if not team:
        return True
    r = str(x.get("role") or "").strip().lower()
    if r in TEAM_ROLES.get(team, ()):
        return True
    side = str(x.get("side") or "").strip().lower()
    if team == "город" and side in ("город", "мирные", "красные"):
        return True
    if team == "мафия" and side in ("мафия", "чёрные", "черные"):
        return True
    if team == "маньяк" and side == "маньяк":
        return True
    return False


def query_games(arch: Any, *, player: str = "", role: str = "", team: str = "", winner: str = "",
                player_won: Optional[bool] = None, survived: Optional[bool] = None,
                tie: bool = False, nominated_min: int = 0, video: str = "", date_from: str = "",
                date_to: str = "", order: str = "newest", offset: int = 0, limit: int = 25) -> dict[str, Any]:
    """Games by player, role/team, winner, individual outcome and survival, with pre-filter win denominators."""
    from .toster_archive import _clock, _date_h, _link
    role, winner = role.strip().lower(), winner.strip().lower()
    raw_team = str(team or "").strip().lower()
    norm_team = _normalize_team(raw_team) if raw_team else ""
    if raw_team and not norm_team:
        return {"error": f"команда «{raw_team}» не знаю, есть: город, мафия, маньяк"}
    if role and role not in ROLES:
        return {"error": f"роль «{role}» не знаю, есть: {', '.join(ROLES)}"}
    with arch._lock, closing(arch._conn()) as conn:
        try:
            games = [dict(r) for r in conn.execute("SELECT * FROM games")]
            people = [dict(r) for r in conn.execute("SELECT * FROM game_players")]
            read = {r[0] for r in conn.execute("SELECT video_id FROM games_read")}
            days: dict[int, list[dict[str, Any]]] = {}
            for r in conn.execute("SELECT * FROM game_days ORDER BY game_id, day") if tie or nominated_min else ():
                if (r["tie"] or not tie) and r["nominated_n"] >= nominated_min:
                    days.setdefault(r["game_id"], []).append(dict(r))
            notes_by_game: dict[int, list[dict[str, Any]]] = {}
            for r in conn.execute("SELECT game_id, start, what FROM game_notes ORDER BY game_id, start"):
                notes_by_game.setdefault(int(r["game_id"]), []).append(dict(r))
        except sqlite3.Error:
            return {"error": "справки по партиям ещё нет: ищи через scan или search"}
        vids = arch._videos(conn)
        allowed = set(arch._filter_videos(vids, video, date_from, date_to))
        casts = {g["game_id"]: g["cast"] for gs in games_by_video(conn).values() for g in gs}
    by_game: dict[int, list[dict[str, Any]]] = {}
    for x in people:
        by_game.setdefault(x["game_id"], []).append(x)
    # Denominators never inherit the role or winning-side filter.
    population: dict[str,Counter] = {}
    cohort = [g for g in games if g["video_id"] in allowed]
    roster = {x["player"] for g in cohort for x in by_game.get(g["game_id"], [])}
    for g in cohort:
        for x in by_game.get(g["game_id"], []):
            if player and not arch._speaker_match(player,x["player"]):
                continue
            counts = population.setdefault(x["player"],Counter())
            counts["played"] += 1
            counts[x["role"] or "unknown"] += 1
            counts["uncertain"] += int(not x["sure"] or bool(g["check_note"]))
            counts["black"] += int(x["role"] in ("дон","мафия","маньяк"))
    def _matches_role_or_team(x: dict[str, Any]) -> bool:
        if norm_team and not _player_matches_team(x, norm_team):
            return False
        if role:
            if norm_team:
                if x["role"] != role:
                    return False
            elif not (x["role"] == role or (role == "мафия" and x["role"] == "дон")):
                return False
        return True

    # Pre-filter player denominators for (player, role, team) BEFORE winner / player_won / survived filters!
    pre_filter_tbl: dict[str, dict[str, int]] = {}
    for g in cohort:
        for x in by_game.get(g["game_id"], []):
            if player and not arch._speaker_match(player, x["player"]):
                continue
            if not _matches_role_or_team(x):
                continue
            pt = pre_filter_tbl.setdefault(
                x["player"], {"games_total": 0, "known_outcomes": 0, "wins": 0, "losses": 0, "survived": 0}
            )
            pt["games_total"] += 1
            if x["won"] is not None:
                pt["known_outcomes"] += 1
                if int(x["won"]) == 1:
                    pt["wins"] += 1
                else:
                    pt["losses"] += 1
            if not x.get("out_how"):
                pt["survived"] += 1

    sel = []
    for g in cohort:
        if winner and g["winner"] != winner:
            continue
        who = [
            x for x in by_game.get(g["game_id"], [])
            if (not player or arch._speaker_match(player, x["player"]))
            and _matches_role_or_team(x)
            and (player_won is None or (x["won"] is not None and bool(int(x["won"])) is bool(player_won)))
            and (survived is None or ((not bool(x.get("out_how"))) is bool(survived)))
        ]
        if ((player or role or norm_team or player_won is not None or survived is not None) and not who) or (
            (tie or nominated_min) and g["game_id"] not in days
        ):
            continue
        sel.append((g, who))
    ord_low = str(order or "newest").strip().lower()
    if ord_low in ("alpha", "title", "az", "alphabetical"):
        sel.sort(key=lambda t: (str(vids[t[0]["video_id"]]["title"] or "").casefold(), t[0]["n"]))
    elif ord_low == "oldest":
        sel.sort(key=lambda t: (str(vids[t[0]["video_id"]]["upload_date"] or ""), t[0]["video_id"], t[0]["n"]))
    else:
        sel.sort(key=lambda t: (str(vids[t[0]["video_id"]]["upload_date"] or ""), t[0]["video_id"], t[0]["n"]), reverse=True)
    table: dict[str, dict[str, int]] = {}
    has_player_filter = bool(player or role or norm_team or player_won is not None or survived is not None)
    for g, who in sel:
        for x in (who if has_player_filter else by_game.get(g["game_id"], [])):
            t = table.setdefault(x["player"], {"games": 0, "known": 0, "wins": 0})
            t["games"] += 1
            if x["won"] is not None:
                t["known"] += 1
                t["wins"] += x["won"]
            if x["role"]:
                t[x["role"]] = t.get(x["role"], 0) + 1
                t[f"{x['role']}_wins"] = t.get(f"{x['role']}_wins", 0) + int(x["won"] or 0)
    stats = [{"player": k, "games": t["games"], "wins": t["wins"], "outcome_unknown": t["games"] - t["known"],
              "win_pct": round(100 * t["wins"] / t["known"]) if t["known"] else None,
              "by_role": {r: f"{t[r]} (побед {t[r + '_wins']})" for r in ROLES if t.get(r)}}
             for k, t in sorted(table.items(), key=lambda kv: -kv[1]["games"])]
    pre_filter_stats = [
        {
            "player": k,
            "games_total": pt["games_total"],
            "wins": pt["wins"],
            "losses": pt["losses"],
            "outcome_unknown": pt["games_total"] - pt["known_outcomes"],
            "survived_no_out_record": pt["survived"],
            "win_pct": round(100 * pt["wins"] / pt["known_outcomes"]) if pt["known_outcomes"] else None,
        }
        for k, pt in sorted(pre_filter_tbl.items(), key=lambda kv: -kv[1]["games_total"])
    ]
    out = []
    for g, who in sel[offset:offset + max(1, min(200, limit))]:
        v = vids[g["video_id"]]
        item: dict[str, Any] = {"date": _date_h(str(v["upload_date"] or "")), "video": v["title"], "video_id": g["video_id"],
                                "n": g["n"], "game_id": g["game_id"], "game_key": f"{g['video_id']}#{g['n']}",
                                "at": _clock(g["start"] or 0), "end": _clock(g["end"]) if g["end"] else None,
                                "link": _link(g["video_id"], g["start"] or 0),
                                "cast": casts.get(g["game_id"], "")}
        if has_player_filter:
            item["found"] = [{"player": x["player"], "role": x["role"], "survived": not bool(x.get("out_how")),
                              "link": _link(g["video_id"], (x["start"] or g["start"] or 0) - 2),
                              **({"evidence_position": "after_game"} if g["end"] and (x["start"] or 0) > g["end"] else {}),
                              "quote": x["quote"], "basis": x["basis"], "sure": bool(x["sure"]), "won": x["won"],
                              **({"out": f"{x['out_how']}, {x['out_day']}-й круг"} if x["out_how"] else {})} for x in who]
            if any(not x["role"] or x["won"] is None or not x["sure"] for x in who):
                # Expose other assignments for cross-checking. Never infer a missing result here.
                item["role_evidence"] = [
                    {"player": p["player"], "role": p["role"], "basis": p["basis"], "sure": bool(p["sure"]),
                     "quote": p["quote"], "link": _link(g["video_id"], p["start"] - 2)}
                    for p in by_game[g["game_id"]] if p["quote"] and p["start"] is not None
                ]
                if g["win_t"] is not None:
                    item["winner_link"] = _link(g["video_id"], g["win_t"] - 2)
        if g["game_id"] in days:
            item["days"] = [{"day": d["day"], "nominated": d["nominated"], "voted_out": d["voted_out"], "tie": bool(d["tie"]),
                             "link": _link(g["video_id"], d["start"] or g["start"] or 0)} for d in days[g["game_id"]]]
        if len(sel) <= 50 and g["game_id"] in notes_by_game:
            item["notes"] = [
                {"at": _clock(nt["start"] or 0), "link": _link(g["video_id"], (nt["start"] or g["start"] or 0) - 2),
                 "what": nt["what"]}
                for nt in notes_by_game[g["game_id"]]
            ]
        if g["check_note"]:
            item["doubt"] = g["check_note"]
        out.append(item)
    done = [x for x, v in vids.items() if v["stage"] == "done"]
    missing = [vids[x]["title"] for x in done if x in allowed and x not in read]
    ans: dict[str, Any] = {
        "coverage": {"games_total": len(games), "videos_indexed": len(read & set(done)), "videos_in_archive": len(done),
                     "before_player_role_outcome_filters": {"games": len(cohort), "players": sorted(roster)},
                     "unique_videos_matched": len({g["video_id"] for g, _ in sel}),
                     **({"not_indexed": missing} if missing else {})},
        "found": len(sel), "has_more": (offset + len(out)) < len(sel),
        "shown": f"{offset + 1}–{offset + len(out)} из {len(sel)}" if out else "0",
        "stats": stats,
        "pre_filter_player_stats": pre_filter_stats,
        "games": out,
        **({"filter_warning": (
            "ВНИМАНИЕ: выборка заранее отфильтрована по winner/player_won/survived! "
            "Не выдавай stats (вроде N/N) за общий процент побед игрока — для честного винрейта и общего числа партий используй pre_filter_player_stats."
        )} if (winner or player_won is not None or survived is not None) else {}),
        **({"role_hint": (
            "role='мирный' включает ТОЛЬКО обычных мирных жителей (без шерифа и доктора). "
            "Если нужны все игры за команду города (мирный + шериф + доктор), используй team='город'."
        )} if (role == "мирный" and not norm_team) else {}),
        "role_scope": "Все участия за выбранные видео и даты до фильтров партий. black = дон + мафия + маньяк. Интервал учитывает пустые роли, uncertain отдельно.",
        "role_table": [{"player":name, **counts,
                        "black_pct_range":[round(100*n/counts["played"],2) for n in
                                           (counts["black"],counts["black"]+counts["unknown"])]}
                       for name,counts in sorted(population.items())],
        "note": "Роли извлечены из субтитров. won=null — исход игрока не записан. Для сверки есть role_evidence, basis и ссылки. Игроки могут блефовать, сверяй заявления со словами ведущего и ночными действиями."
                + ("; ничьи и выставления собраны не все, для «найди все» добавь scan" if tie or nominated_min else "")}
    alias_pairs = [(a, b) for a, b in (("Клод", "Клод Опус"), ("Флэш", "Гемини Флэш")) if a in population and b in population]
    if alias_pairs:
        ans["same_character_labels"] = [list(p) for p in alias_pairs]
    if offset + len(out) < len(sel):
        ans["next_offset"] = offset + len(out)
    return ans


def _words(s: str) -> list[str]:
    return _WORD.findall((s or "").lower().replace("ё", "е"))


def find_quote(lines: list[tuple[float, str, str]], quote: str, t: float) -> Optional[float]:
    """Second of the line that really holds the quote (nearest to `t`), None when the subtitles do not have it."""
    q = _words(quote)
    if len(q) < 2:
        return None
    best: Optional[tuple[float, float]] = None
    for i, (st, _, tx) in enumerate(lines):
        w = _words(tx + " " + (lines[i + 1][2] if i + 1 < len(lines) else ""))
        if not w:
            continue
        m = difflib.SequenceMatcher(None, q, w, autojunk=False)
        if sum(b.size for b in m.get_matching_blocks()) >= max(2, 0.75 * len(q)):
            d = abs(st - t)
            if best is None or d < best[0]:
                best = (d, st)
    return best[1] if best else None


def _json(text: str) -> dict[str, Any]:
    m = re.search(r"\{.*\}", text or "", re.S)
    obj = json.loads(m.group(0)) if m else None
    if not isinstance(obj, dict):
        raise ValueError("нет JSON в ответе модели")
    return obj


async def _ask(llm: Any, model: str, system: str, body: str, *, max_tokens: int, tries: int = 3,
               timeout: float = 600.0) -> dict[str, Any]:
    err: Exception = RuntimeError("нет ответа")
    for k in range(max(1, int(tries))):
        try:
            if model.startswith(LONG):
                return _json(await llm.long_read(system, body, effort="high" if k or model.endswith("high") else "low", max_tokens=32000,
                                                 session_key=f"toster_{hash(body[:80]) & 0xffff}", timeout=timeout))
            r = await llm.chat_complete(
                [{"role": "system", "content": system}, {"role": "user", "content": body}], model=model, tools=None,
                temperature=0.1, reasoning_effort="low", max_tokens=max_tokens, session_key="toster_games",
                allow_fallback=False, timeout=300)
            return _json(r.get("content") or "")
        except Exception as e:  # noqa: BLE001 - a truncated or refused answer is asked again, then reported
            err = e
            if getattr(e, "retryable", True) is False:
                raise
            if k + 1 < tries:
                ra = float(getattr(e, "retry_after", 0.0) or 0.0)
                delay = min(max(4.0 * (k + 1), ra), 30.0)
                await asyncio.sleep(delay)
    raise err


def _render(lines: list[tuple[float, str, str]]) -> str:
    return "\n".join(f"[{int(s)}] {sp}: {tx}" for s, sp, tx in lines)


def _num(v: Any) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


async def find_games(llm: Any, model: str, names: str, title: str, lines: list[tuple[float, str, str]]) -> tuple[str, list[dict]]:
    chunks: list[list[tuple[float, str, str]]] = [[]]
    size = 0
    for ln in lines:
        if size > CHUNK_CHARS:
            chunks.append([])
            size = 0
        chunks[-1].append(ln)
        size += len(ln[2]) + 24
    found: list[dict[str, Any]] = []
    kinds: Counter = Counter()
    for ch in chunks:
        got = await _ask(llm, model, FIND_PROMPT.format(names=names), f"Видео «{title}»\n{_render(ch)}", max_tokens=3000)
        kinds[str(got.get("kind") or "другое")] += 1
        for g in got.get("games") or []:
            st, en = _num(g.get("start")), _num(g.get("end"))
            if st is None and found and found[-1]["end"] is None:
                found[-1]["end"] = en if en is not None else (None if ch is not chunks[-1] else ch[-1][0])
                continue
            found.append({"start": st if st is not None else ch[0][0], "end": en, "setting": str(g.get("setting") or "")})
    last = lines[-1][0] if lines else 0.0
    found.sort(key=lambda g: g["start"])
    for i, g in enumerate(found):
        nxt = found[i + 1]["start"] if i + 1 < len(found) else last
        if g["end"] is None or g["end"] <= g["start"] or g["end"] > nxt + 60:
            g["end"] = nxt
    return ("мафия" if kinds.get("мафия") else "другое"), [g for g in found if g["end"] - g["start"] > 240]


def check(got: dict[str, Any]) -> list[str]:
    """What contradicts the rules of the game. These readings are asked again, and what is left stays in `check_note`."""
    roles = {str(r.get("player") or ""): str(r.get("role") or "") for r in got.get("roles") or []}
    bad: list[str] = []
    dons = [p for p, r in roles.items() if r == "дон"]
    if len(dons) != 1:
        bad.append(f"донов {len(dons)}: {', '.join(dons) or 'не назван'}")
    mafia = {p for p, r in roles.items() if r in ("дон", "мафия")}
    people = {str(p) for p in got.get("players") or []} | set(roles)
    min_mafia = 1 if (people and len(people) <= 5) else 2
    if len(mafia) < min_mafia:
        bad.append(f"мафии всего {len(mafia)}")
    if len(mafia) > 2 and len(people) <= 9:
        bad.append(f"мафии {len(mafia)} на {len(people)} игроков: {', '.join(sorted(mafia))} (признание после финала бывает шуткой)")
    if sum(r == "шериф" for r in roles.values()) > 1:
        bad.append("шерифов больше одного")
    if "маньяк" not in roles.values():
        hit = {str(x) for n in got.get("nights") or [] for x in (n.get("killed") or [])} & mafia
        if hit:
            bad.append(f"мафия ночью убила своего: {', '.join(sorted(hit))}")
    out = [str(x) for d in got.get("days") or [] for x in (d.get("out") or [])]
    out += [str(x) for n in got.get("nights") or [] for x in (n.get("killed") or [])]
    alive_mafia = mafia - set(out)
    if got.get("winner") == "мирные" and mafia and alive_mafia:
        bad.append(f"мирные победили, а из мафии не выбыли: {', '.join(sorted(alive_mafia))}")
    if got.get("winner") == "мафия" and mafia and not alive_mafia:
        bad.append("мафия победила, но вся выбыла")
    return bad


def _named(got: dict[str, Any], canon: Any) -> dict[str, Any]:
    """The same character under one spelling everywhere, so two readings can be compared and counted."""
    def many(v: Any) -> list[str]:
        return list(dict.fromkeys(canon(x) for x in (v if isinstance(v, list) else [v] if v else []) if str(x or "").strip()))

    out = dict(got)
    out["players"] = many(got.get("players"))
    out["roles"] = [{**r, "player": canon(r.get("player")), "role": str(r.get("role") or "").strip().lower()}
                    for r in got.get("roles") or [] if isinstance(r, dict) and r.get("player")]
    out["days"] = [{**d, "nominated": many(d.get("nominated")), "out": many(d.get("out"))}
                   for d in got.get("days") or [] if isinstance(d, dict)]
    out["nights"] = [{**q, "killed": many(q.get("killed"))} for q in got.get("nights") or [] if isinstance(q, dict)]
    return out


def differ(a: dict[str, Any], b: dict[str, Any]) -> list[str]:
    ra, rb = ({r["player"]: r["role"] for r in x["roles"] if r["role"] not in ("", "мирный", "другое")} for x in (a, b))
    out = [f"{p}: {ra.get(p) or 'без роли'} или {rb.get(p) or 'без роли'}" for p in sorted({*ra, *rb}) if ra.get(p) != rb.get(p)]
    if a.get("winner") != b.get("winner"):
        out.append(f"победитель: {a.get('winner')} или {b.get('winner')}")
    return out


async def read_game(llm: Any, names: str, title: str, lines: list[tuple[float, str, str]], canon: Any, *,
                    first: str, second: str) -> dict[str, Any]:
    """Two models read the game apart; where they differ or break the rules, the long reader decides with both in view."""
    system = READ_PROMPT.format(names=names)
    body = f"Видео «{title}»\n{_render(lines)}"
    got = await asyncio.gather(*(_ask(llm, m, system, body, max_tokens=9000) for m in (first, second)), return_exceptions=True)
    ok = [_named(g, canon) for g in got if isinstance(g, dict)]
    if not ok:
        raise RuntimeError(f"партию не прочитала ни одна модель: {got[0]}")
    a, b = ok[0], ok[-1]
    diff = differ(a, b) if len(ok) == 2 else ["вторая модель не ответила"]
    best, bad = a, check(a)
    if diff or bad:
        keys = ("roles", "winner", "days", "nights")
        again = _named(await _ask(llm, first, system, body + "\n\nДва разбора этой партии:\n" + "\n".join(
            json.dumps({k: x.get(k) for k in keys}, ensure_ascii=False) for x in ok)
            + "\nРасходятся или нарушают правила: " + "; ".join([*diff, *bad])
            + ". Перечитай раздачу ролей, ночи и финал, реши каждый спор по тексту и верни исправленный JSON целиком. "
              "Если субтитры не дают ответа, не называй роль.", max_tokens=9000), canon)
        if len(check(again)) <= len(bad):
            best, bad = again, check(again)
    roles = [{r["player"]: r["role"] for r in x["roles"]} for x in (*ok, best)]
    best["agreed"] = {r["player"] for r in best["roles"] if sum(x.get(r["player"]) == r["role"] for x in roles) >= (
        3 if best is a else 2)} if len(ok) == 2 else set()
    best["check"] = bad
    return best


def text_sig(lines: list[tuple[float, str, str]]) -> str:
    """Who said what: a re-cut that only renames speakers keeps the number of lines but changes who was the don."""
    return hashlib.sha256("\n".join(f"{who}|{what}" for _, who, what in lines).encode()).hexdigest()[:16]


def store(db: sqlite3.Connection, video_id: str, kind: str, games: list[dict[str, Any]],
          lines: list[tuple[float, str, str]], model: str) -> None:
    for tbl in ("game_players", "game_days", "game_nights", "game_notes", "games", "games_read"):
        db.execute(f"DELETE FROM {tbl} WHERE video_id=?", (video_id,))
    for n, g in enumerate(games, 1):
        seg = [x for x in lines if g["start"] - 5 <= x[0] <= g["end"] + 420]
        r = g["read"]
        days, nights = r.get("days") or [], r.get("nights") or []
        gid = db.execute(
            "INSERT INTO games(video_id,n,start,end,setting,winner,win_t,days_n,ties_n,check_note) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (video_id, n, g["start"], g["end"], g["setting"], str(r.get("winner") or "неизвестно"), _num(r.get("win_t")),
             len(days), sum(bool(d.get("tie")) for d in days), "; ".join(r.get("check") or []))).lastrowid
        gone: dict[str, tuple[str, int, Optional[float]]] = {}
        for d in days:
            dn = int(_num(d.get("n")) or 0)
            nom = [str(x) for x in d.get("nominated") or [] if x]
            db.execute("INSERT OR REPLACE INTO game_days VALUES(?,?,?,?,?,?,?,?)",
                       (gid, video_id, dn, _num(d.get("t")), ", ".join(nom), len(set(nom)),
                        ", ".join(str(x) for x in d.get("out") or [] if x), int(bool(d.get("tie")))))
            for x in d.get("out") or []:
                gone.setdefault(str(x), ("голосование", dn, _num(d.get("t"))))
        for q in nights:
            qn = int(_num(q.get("n")) or 0)
            db.execute("INSERT OR REPLACE INTO game_nights VALUES(?,?,?,?,?,?,?,?)",
                       (gid, video_id, qn, _num(q.get("t")), ", ".join(str(x) for x in q.get("killed") or [] if x),
                        str(q.get("don_check") or ""), str(q.get("sheriff_check") or ""), str(q.get("healed") or "")))
            for x in q.get("killed") or []:
                gone.setdefault(str(x), ("ночь", qn, _num(q.get("t"))))
        roles = {str(x.get("player") or ""): x for x in r.get("roles") or [] if x.get("player")}
        people = list(dict.fromkeys([*(str(p) for p in r.get("players") or [] if p), *roles]))
        db.execute("UPDATE games SET players_n=? WHERE game_id=?", (len(people), gid))
        win = str(r.get("winner") or "")
        for p in people:
            x = roles.get(p) or {}
            role = str(x.get("role") or "") if str(x.get("role") or "") in ROLES else ""
            side = "мафия" if role in ("дон", "мафия") else "маньяк" if role == "маньяк" else "мирные" if role in (
                "шериф", "доктор", "мирный") else ""
            at = find_quote(seg, str(x.get("quote") or ""), _num(x.get("t")) or g["start"]) if x else None
            basis = str(x.get("basis") or "")
            how, day, ot = gone.get(p, ("", None, None))
            db.execute("INSERT OR REPLACE INTO game_players VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (gid, video_id, p, role, side, int(side == win) if side and win in ("мафия", "мирные", "маньяк") else None,
                        basis, int(p in (r.get("agreed") or ()) or (at is not None and basis in ("ведущий", "ночь") and not r.get("check"))),
                        at if at is not None else _num(x.get("t")), str(x.get("quote") or "") if at is not None else "",
                        how, day, ot))
        for x in (r.get("notes") or [])[:8]:
            if x.get("what"):
                db.execute("INSERT INTO game_notes VALUES(?,?,?,?)", (gid, video_id, _num(x.get("t")), str(x["what"])[:300]))
    db.execute("INSERT INTO games_read(video_id,kind,games,n_utterances,built_at,model,sig) VALUES(?,?,?,?,?,?,?)",
               (video_id, kind, len(games), len(lines), time.time(), model, text_sig(lines)))
    db.commit()


async def build(llm: Any, archive_path: str, out_path: str, *, first: str = LONG, second: str = LONG + "-high",
                videos: Optional[list[str]] = None, parallel: int = 4, log: Any = print) -> dict[str, Any]:
    """Read every finished video that is new or has changed since the last build."""
    with closing(sqlite3.connect(f"file:{archive_path}?mode=ro", uri=True)) as arch:
        vids = arch.execute("SELECT video_id,title FROM videos WHERE stage='done' ORDER BY upload_date").fetchall()
        known = [r[0] for r in arch.execute("SELECT name FROM characters WHERE bubbles>0 ORDER BY bubbles DESC")]
        text = {v: [(float(a), str(b or "?"), str(c)) for a, b, c in arch.execute(
            "SELECT start,speaker,text FROM utterances WHERE video_id=? ORDER BY start", (v,))] for v, _ in vids}
    from .toster_archive import _speaker_key
    names, by_key = ", ".join(known), {_speaker_key(n): n for n in known}

    def canon(x: Any) -> str:
        return by_key.get(_speaker_key(str(x or "")), str(x or "").strip())

    db = sqlite3.connect(out_path)
    db.executescript(DDL)
    if "sig" not in {r[1] for r in db.execute("PRAGMA table_info(games_read)")}:   # an index read before 15.12
        db.execute("ALTER TABLE games_read ADD COLUMN sig TEXT")
    have = {v: sig or text_sig(text.get(v, [])) if n == len(text.get(v, [])) else ""
            for v, n, sig in db.execute("SELECT video_id,n_utterances,sig FROM games_read")}
    db.executemany("UPDATE games_read SET sig=? WHERE video_id=? AND sig IS NULL", [(x, v) for v, x in have.items() if x])
    db.commit()
    todo = [(v, t) for v, t in vids if (v in videos if videos else have.get(v) != text_sig(text[v]))]
    sem, failed = asyncio.Semaphore(max(1, parallel)), []

    async def one(v: str, title: str) -> None:
        async with sem:
            lines, t0 = text[v], time.monotonic()
            try:
                kind, games = await find_games(llm, first, names, title, lines)
                for g in games:
                    seg = [x for x in lines if g["start"] - 5 <= x[0] <= g["end"] + 420]
                    g["read"] = await read_game(llm, names, title, seg, canon, first=first, second=second)
                store(db, v, kind, games, lines, f"{first}+{second}")
                notes = "; ".join("/".join(g["read"]["check"]) for g in games if g["read"]["check"])
                log(f"{v} {kind} партий {len(games)} {time.monotonic() - t0:.0f}с {('СПОРНО: ' + notes) if notes else ''}")
            except Exception as e:  # noqa: BLE001 - one unreadable video must not lose the others; it is reported
                failed.append(v)
                log(f"{v} СБОЙ {type(e).__name__}: {str(e)[:200]}")

    await asyncio.gather(*(one(v, t) for v, t in todo))
    total = db.execute("SELECT count(*),count(DISTINCT video_id),sum(check_note!='') FROM games").fetchone()
    db.close()
    return {"read": len(todo) - len(failed), "failed": failed, "games": total[0], "videos": total[1], "disputed": total[2]}
