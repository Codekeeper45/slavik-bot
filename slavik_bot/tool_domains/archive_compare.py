"""Read-only comparisons over the same game index used by games and sql."""

from collections import Counter
from contextlib import closing
import json
import sqlite3


def compare(arch, *, video="", date_from="", date_to="", players=None, offset=0, limit=25):
    from .toster_archive import _date_bound, _date_h, _link

    if players is not None and (not isinstance(players, list) or
                                any(not isinstance(x, str) or not x.strip() for x in players)):
        return {"error": "players — массив имён"}
    focus = list(dict.fromkeys(x.strip() for x in players or []))
    if any(t and not _date_bound(t, upper) for t, upper in [(date_from, False), (date_to, True)]):
        return {"error": "Даты публикации задаются как YYYY, YYYY-MM или YYYY-MM-DD"}
    offset, limit = max(0, offset), min(100, max(1, limit))
    scope = dict(action="compare", video=video, date_from=date_from, date_to=date_to,
                 players=focus, offset=offset, limit=limit)
    stats = {}
    evidence = []
    together = Counter()
    by_date = Counter()
    missing_start = 0
    try:
        with arch._lock, closing(arch._conn()) as conn:
            vids = arch._videos(conn)
            eligible = set(arch._filter_videos(vids, video, date_from, date_to))
            read = {r[0] for r in conn.execute("SELECT video_id FROM games_read")}
            games = conn.execute("""
                SELECT g.*, v.title, v.upload_date FROM games g JOIN videos v USING(video_id)
                ORDER BY v.upload_date, g.video_id, g.n""")
            for g in games:
                vid = g["video_id"]
                if vid not in eligible:
                    continue
                gid = g["game_id"]
                rows = conn.execute("""SELECT player, role, side, sure, won, out_how FROM game_players
                                    WHERE game_id=? ORDER BY player""", (gid,)).fetchall()
                roles = {p["player"]: p["role"] or "?" for p in rows}
                team = {p["player"] for p in rows if p["side"] == "мафия"}
                start, end = g["start"], g["end"]
                first = None
                if start is not None and end is not None:
                    first = conn.execute("""
                        SELECT u.speaker, u.start FROM utterances u
                        JOIN game_players p ON p.game_id=? AND p.player=u.speaker
                        WHERE u.video_id=? AND u.start>=? AND u.start<?
                        ORDER BY u.start, u.id LIMIT 1""", (gid, vid, start, end)).fetchone()
                if not first:
                    missing_start += 1
                by_date[g["upload_date"] or "?"] += 1
                if focus:
                    together[sum(name in roles for name in focus)] += 1
                for p in rows:
                    name = p["player"]
                    s = stats.setdefault(name, dict(played=0, wins=0, outcome_unknown=0, roles=Counter(),
                                                    uncertain=0, mafia_partners=Counter(), first_lines=0, exits=Counter()))
                    s["played"] += 1
                    s["wins"] += int(p["won"] == 1)
                    s["outcome_unknown"] += int(p["won"] is None)
                    s["roles"][roles[name]] += 1
                    s["uncertain"] += int(not p["sure"] or bool(g["check_note"]))
                    s["exits"][f"{p['side'] or '?'} / {p['out_how'] or '?'}"] += 1
                    if name in team:
                        s["mafia_partners"].update(sorted(team - {name}))
                    if first and first["speaker"] == name:
                        s["first_lines"] += 1
                item = dict(game_id=gid, video=g["title"], date=_date_h(g["upload_date"] or ""),
                            n=g["n"], link=_link(vid, start or 0), roles=roles, winner=g["winner"],
                            first_line=({"player": first["speaker"], "link": _link(vid, first["start"])}
                                        if first else None))
                if focus:
                    item["missing"] = [name for name in focus if name not in roles]
                if g["check_note"]:
                    item["doubt"] = g["check_note"]
                evidence.append(item)
    except sqlite3.Error as exc:
        return {"error": "Ошибка чтения индекса партий: " + str(exc)}
    result = {
        "applied": scope,
        "coverage": {"games": len(evidence), "players": len(stats), "no_first_line": missing_start,
                     "videos_without_index": len(eligible - read), "by_upload_date": by_date},
        "note": ("Сводка по всем отобранным партиям, страницы только у sources. Даты публикации, не номера сезонов. "
                 "Имена буквальные. ? — роль неизвестна, uncertain — сомнительные записи. "
                 "mafia_partners — совместные партии за мафию, включая дона. "
                 "exits — сторона / способ выбытия. ? означает отсутствие записи, в том числе у оставшихся в игре. "
                 "first_lines — первая подписанная реплика участника по субтитрам, возможна ошибка начала круга. "
                 "Пропуск в индексе не доказывает отсутствия события."),
        "by_player": {k: stats[k] for k in dict.fromkeys([*focus, *sorted(stats)]) if k in stats},
        "sources": [],
    }
    if focus:
        result["not_in_index"] = [x for x in focus if x not in stats]
        result["games_by_group_size"] = dict(sorted(together.items()))
    alias_pairs = [(a, b) for a, b in (("Клод", "Клод Опус"), ("Флэш", "Гемини Флэш")) if a in stats and b in stats]
    if alias_pairs:
        result["same_character_labels"] = [list(p) for p in alias_pairs]
    # Leave headroom for the tool envelope. Never truncate a source row or silently drop players.
    budget = 120000 - len(json.dumps(result, ensure_ascii=False))
    for row in evidence[offset:offset + limit]:
        budget -= len(json.dumps(row, ensure_ascii=False)) + 2
        if budget < 0:
            break
        result["sources"].append(row)
    if budget < 0 and not result["sources"]:
        return {"error": "Сводка слишком велика. Доступны даты, video и SQL.", "coverage": result["coverage"]}
    next_offset = offset + len(result["sources"])
    if next_offset < len(evidence):
        result["next_offset"] = next_offset
    return result
