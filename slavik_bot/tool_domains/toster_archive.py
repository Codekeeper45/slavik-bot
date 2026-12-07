"""Read-only search over the Toster Script show archive (toster-archive service, data/toster.db).

The archive holds YouTube auto-subtitles of every show video, split into utterances and signed with the speaking
character (read from the speech bubble over the speaker; lines without a bubble belong to the host Toster).
Search is hybrid: SQLite FTS5 over utterances (words, Russian prefixes) + cosine over gemini-embedding-2 vectors of
~45 s passages, fused with reciprocal rank. Filters: speaker, video (title words or id), upload date range; results
can be ordered by relevance or chronologically ("когда впервые…"). The tool is offered only in the chats listed in
`Settings.toster_archive_chats` and only when the archive file exists.
"""
from __future__ import annotations

import asyncio
import bisect
from contextlib import closing
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional

import numpy as np

TOOL_NAME = "toster_archive"

TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "КОГДА: вопросы про шоу Тостера (Нейромафия, таверна и др.): кто что сказал, в каком видео, когда. "
            "Архив субтитров всех видео канала с подписью говорящего. "
            "search: по смыслу и словам (+speaker, video, date_from/date_to, order); "
            "videos: список видео; read: стенограмма видео с секунды t. Ссылки ведут на момент."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["search", "videos", "read"]},
                "query": {"type": "string", "description": "что искать (фраза, тема, событие)"},
                "speaker": {"type": "string", "description": "персонаж: Гемини, Клод, Тостер…"},
                "video": {"type": "string", "description": "слова из названия или id"},
                "date_from": {"type": "string", "description": "YYYY, YYYY-MM или YYYY-MM-DD"},
                "date_to": {"type": "string"},
                "order": {"type": "string", "enum": ["relevance", "oldest", "newest"]},
                "t": {"type": "string", "description": "для read: секунда или мм:сс"},
                "limit": {"type": "integer"},
            },
        },
    },
}

RRF_K = 60.0
_TOKEN_RE = re.compile(r"[0-9a-zа-яё]+", re.I)


_LAT_TRANS = str.maketrans({
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и",
    "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р",
    "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "кс", "y": "й", "z": "з",
})
_SPEAKER_ALIASES: dict[str, str] = {
    "кхатгпт": "чатгпт", "гпт": "чатгпт", "чатгпт": "чатгпт",
    "клауде": "клод", "клод": "клод", "опус": "клодопус", "клодопус": "клодопус",
    "гемини": "гемини", "гимини": "гемини", "джемини": "гемини",
    "гемма": "гемма", "джемма": "гемма",
    "деепсеек": "дипсик", "дипсик": "дипсик",
    "мистрал": "мистраль", "мистраль": "мистраль",
    "квен": "квен", "квэн": "квен",
    "грок": "грок",
    "фласх": "флэш", "флеш": "флэш", "флэш": "флэш", "флош": "флэш",
    "фабле": "фэйбл", "фейбл": "фэйбл", "фэйбл": "фэйбл",
    "гигакхат": "гигачат", "гигачат": "гигачат",
    "минимакс": "минимакс", "кими": "кими", "кодекс": "кодекс", "мимо": "мимо",
    "зэя": "зая", "зея": "зая", "зая": "зая",
    "хаику": "хайку", "хайку": "хайку", "алиса": "алиса",
    "перплексити": "перплексити", "яндексгпт": "яндексгпт",
    "тостергпт": "тостергпт", "чаттвича": "чаттвича", "тостер": "тостер",
}


def _norm(s: str) -> str:
    return (s or "").lower().replace("ё", "е")


def _speaker_key(s: str) -> str:
    k = re.sub(r"[^а-я0-9]", "", _norm(s).translate(_LAT_TRANS))
    return _SPEAKER_ALIASES.get(k, k)


def _stem(tok: str) -> str:
    """Prefix used for Russian word forms: «мафией» -> «мафи», «голосование» -> «голосован»."""
    return tok if len(tok) <= 4 else tok[: max(4, len(tok) - 2)]


def _date_bound(s: str, upper: bool) -> str:
    d = re.sub(r"[^0-9]", "", s or "")
    if len(d) == 4:
        return d + ("1231" if upper else "0101")
    if len(d) == 6:
        return d + ("31" if upper else "01")
    return d[:8] if len(d) >= 8 else ""


def _clock(sec: float) -> str:
    s = int(max(0, sec))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _parse_t(s: Any) -> float:
    txt = str(s or "").strip().replace(",", ".")
    if not txt:
        return 0.0
    if re.fullmatch(r"\d+(?:\.\d+)?", txt):
        return max(0.0, float(txt))
    # Support mm:ss, hh:mm:ss, mm:ss.ms
    if ":" in txt:
        raw_parts = [p.strip() for p in txt.split(":") if p.strip() != ""]
        if raw_parts and all(re.fullmatch(r"\d+(?:\.\d+)?", p) for p in raw_parts[-3:]):
            val = 0.0
            for p in raw_parts[-3:]:
                val = val * 60.0 + float(p)
            return max(0.0, val)
    m = re.search(r"\d+(?:\.\d+)?", txt)
    return max(0.0, float(m.group(0))) if m else 0.0


def _link(video_id: str, sec: float) -> str:
    return f"https://youtu.be/{video_id}?t={int(max(0, sec))}"


def _date_h(d: str) -> str:
    return f"{d[6:8]}.{d[4:6]}.{d[:4]}" if len(d) == 8 else d


class TosterArchive:
    """One instance per db path; holds the passage-vector matrix in memory and reloads it when the archive grows."""

    _instances: dict[str, "TosterArchive"] = {}

    def __init__(self, path: str) -> None:
        self.path = str(path)
        self._lock = threading.Lock()
        self._vec_key: tuple[int, int, int, int] = (-1, -1, -1, -1)
        self._p_ids = np.zeros(0, dtype=np.int64)
        self._p_meta: list[tuple[str, float, float, str]] = []
        self._p_mat = np.zeros((0, 0), dtype=np.float32)

    @classmethod
    def get(cls, path: str) -> "TosterArchive":
        inst = cls._instances.get(str(path))
        if inst is None:
            inst = cls._instances[str(path)] = cls(path)
        return inst

    def available(self) -> bool:
        return bool(self.path) and Path(self.path).is_file()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    # ---- shared pieces ----
    @staticmethod
    def _videos(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        rows = conn.execute(
            "SELECT video_id, title, upload_date, duration_sec, stage, fmt, roster_json, n_utterances FROM videos"
        ).fetchall()
        return {r["video_id"]: dict(r) for r in rows}

    @staticmethod
    def _coverage(vids: dict[str, dict[str, Any]]) -> dict[str, Any]:
        done = sum(1 for v in vids.values() if v["stage"] == "done")
        cov: dict[str, Any] = {"videos_in_archive": done, "videos_known": len(vids)}
        if done < len(vids):
            cov["note"] = "архив ещё наполняется: нет в результатах ≠ не было в шоу"
        return cov

    @staticmethod
    def _filter_videos(vids: dict[str, dict[str, Any]], video: str, date_from: str, date_to: str) -> list[str]:
        lo, hi = _date_bound(date_from, False), _date_bound(date_to, True)
        v_raw = (video or "").strip()
        v_id = v_raw if re.fullmatch(r"[A-Za-z0-9_-]{11}", v_raw) else ""
        m = re.search(r"(?:youtu\.be/|v=)([A-Za-z0-9_-]{11})", v_raw)
        if m:
            v_id = m.group(1)
        stems = [_stem(t) for t in _TOKEN_RE.findall(_norm(v_raw))] if v_raw and not v_id else []
        out: list[str] = []
        for vid, v in vids.items():
            if v_id and vid != v_id:
                continue
            d = str(v["upload_date"] or "")
            if lo and (not d or d < lo):
                continue
            if hi and (not d or d > hi):
                continue
            if stems:
                title_words = _TOKEN_RE.findall(_norm(v["title"]))
                if not all(any(w.startswith(s) for w in title_words) for s in stems):
                    continue
            out.append(vid)
        return out

    @staticmethod
    def _speaker_match(speaker: str, cand: Optional[str]) -> bool:
        if not speaker:
            return True
        a = _speaker_key(speaker)
        b = _speaker_key(cand or "")
        if not a or not b:
            return False
        if a == b:
            return True
        # Match Russian case endings of the SAME speaker name (e.g. «Гемини»/«Дипсика»/«Мистраля»/«Клода»)
        # without ever conflating distinct names like «Гемма» vs «Гемини» or «Тостер» vs «ТостерГПТ».
        if a in ("гемма", "гемини", "тостер", "тостергпт", "чатгпт", "чаттвича"):
            return a == b
        if len(a) >= 5 and len(b) >= 5 and abs(len(a) - len(b)) <= 2:
            stem_len = min(len(a), len(b)) - 1
            if stem_len >= 4 and a[:stem_len] == b[:stem_len]:
                return True
        return False

    def _load_vectors(self, conn: sqlite3.Connection) -> None:
        st = Path(self.path).stat()
        key_row = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(MAX(p.id), 0) AS m "
            "FROM passages p JOIN videos v ON v.video_id = p.video_id "
            "WHERE p.vec IS NOT NULL AND v.stage = 'done'"
        ).fetchone()
        key = (int(key_row["n"]), int(key_row["m"]), int(st.st_mtime_ns), int(st.st_size))
        if key == self._vec_key:
            return
        rows = conn.execute(
            "SELECT p.id, p.video_id, p.start, p.end, p.speakers, p.vec "
            "FROM passages p JOIN videos v ON v.video_id = p.video_id "
            "WHERE p.vec IS NOT NULL AND v.stage = 'done' ORDER BY p.id"
        ).fetchall()
        vecs: list[np.ndarray] = []
        p_ids: list[int] = []
        p_meta: list[tuple[str, float, float, str]] = []
        dim: Optional[int] = None
        for r in rows:
            buf = r["vec"]
            if not buf or len(buf) % 2 != 0:
                continue
            arr = np.frombuffer(buf, dtype="<f2").astype(np.float32)
            if arr.size == 0 or not np.isfinite(arr).all():
                continue
            if dim is None:
                dim = int(arr.size)
            elif int(arr.size) != dim:
                continue
            nrm = float(np.linalg.norm(arr))
            if nrm <= 0.0:
                continue
            vecs.append(arr / nrm)
            p_ids.append(int(r["id"]))
            p_meta.append((r["video_id"], float(r["start"]), float(r["end"]), str(r["speakers"] or "")))
        if vecs:
            mat = np.stack(vecs).astype(np.float32)
        else:
            mat = np.zeros((0, 0), dtype=np.float32)
        self._p_ids = np.array(p_ids, dtype=np.int64)
        self._p_meta = p_meta
        self._p_mat = mat
        self._vec_key = key

    # ---- actions ----
    def search(self, query: str, qvec: Optional[list[float]], *, speaker: str = "", video: str = "",
               date_from: str = "", date_to: str = "", order: str = "relevance", limit: int = 6) -> dict[str, Any]:
        limit = max(1, min(12, int(limit or 6)))
        with self._lock, closing(self._conn()) as conn:
            # Single read snapshot prevents TOCTOU KeyError while background worker writes new passages
            conn.execute("BEGIN DEFERRED")
            try:
                vids = self._videos(conn)
                filtered = self._filter_videos(vids, video, date_from, date_to)
                allowed = {vid for vid in filtered if vids[vid]["stage"] == "done"}
                res: dict[str, Any] = {
                    "applied": {"action": "search", "query": query, "speaker": speaker, "video": video,
                                "date_from": date_from, "date_to": date_to, "order": order},
                    "coverage": self._coverage(vids),
                }
                if not allowed:
                    res["results"] = []
                    res["hint"] = (
                        "видео найдены, но ещё не обработаны в архиве (action=videos покажет статус)"
                        if filtered else "под фильтры video/date не попало ни одно видео (action=videos покажет список)"
                    )
                    return res

                # Lightweight passage time-bounds ONLY for allowed videos (no full text scan!)
                al_list = sorted(allowed)
                ph = ",".join("?" for _ in al_list)
                p_bounds = conn.execute(
                    f"SELECT id, video_id, start, end FROM passages WHERE video_id IN ({ph}) ORDER BY video_id, start",
                    al_list,
                ).fetchall()
                by_vid_starts: dict[str, list[float]] = {}
                by_vid_rows: dict[str, list[tuple[int, float, float]]] = {}
                p_vid_start: dict[int, tuple[str, float]] = {}
                for r in p_bounds:
                    vid_r = str(r["video_id"])
                    pid_r, st_r, en_r = int(r["id"]), float(r["start"]), float(r["end"])
                    by_vid_starts.setdefault(vid_r, []).append(st_r)
                    by_vid_rows.setdefault(vid_r, []).append((pid_r, st_r, en_r))
                    p_vid_start[pid_r] = (vid_r, st_r)

                def passage_of(vid: str, t: float) -> Optional[int]:
                    starts = by_vid_starts.get(vid)
                    if not starts:
                        return None
                    rows_v = by_vid_rows[vid]
                    idx = bisect.bisect_right(starts, t + 0.5) - 1
                    for cand_i in (idx, idx - 1, idx + 1):
                        if 0 <= cand_i < len(rows_v):
                            pid_c, st_c, en_c = rows_v[cand_i]
                            if st_c - 0.5 <= t <= en_c + 0.5:
                                return pid_c
                    return None

                fused: dict[int, float] = {}
                best_line: dict[int, sqlite3.Row] = {}
                modes: list[str] = []
                notes: list[str] = []
                toks = [t for t in _TOKEN_RE.findall(_norm(query)) if len(t) >= 2]
                if toks:
                    fts_q = " OR ".join(f'"{_stem(t)}"*' for t in dict.fromkeys(toks))
                    try:
                        # Filter allowed videos IN SQL before LIMIT so scoped searches never starve!
                        fts_lim = 2000 if order in ("oldest", "newest") else 600
                        hits = conn.execute(
                            f"SELECT u.id, u.video_id, u.start, u.end, u.speaker, u.source, u.text "
                            f"FROM utterances_fts f JOIN utterances u ON u.id = f.utt_id "
                            f"WHERE utterances_fts MATCH ? AND u.video_id IN ({ph}) "
                            f"ORDER BY bm25(utterances_fts) LIMIT ?",
                            (fts_q, *al_list, fts_lim),
                        ).fetchall()
                    except sqlite3.OperationalError:
                        hits = []
                    rank = 0
                    for h in hits:
                        if not self._speaker_match(speaker, h["speaker"]):
                            continue
                        pid = passage_of(h["video_id"], float(h["start"]))
                        if pid is None or pid in best_line:
                            continue
                        best_line[pid] = h
                        fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank)
                        rank += 1
                    modes.append("words")

                if qvec:
                    self._load_vectors(conn)
                    if self._p_mat.size:
                        if self._p_mat.shape[1] != len(qvec):
                            notes.append(
                                f"поиск по смыслу пропущен: размерность запроса ({len(qvec)}) != архива ({self._p_mat.shape[1]})"
                            )
                        else:
                            q = np.asarray(qvec, dtype=np.float32)
                            qn = float(np.linalg.norm(q))
                            if qn > 0.0 and np.isfinite(q).all():
                                q = q / qn
                                mask = np.array([
                                    (m[0] in allowed)
                                    and (not speaker or any(self._speaker_match(speaker, x) for x in m[3].split(",")))
                                    for m in self._p_meta
                                ], dtype=bool)
                                valid_idx = np.flatnonzero(mask)
                                if valid_idx.size:
                                    sims = self._p_mat[valid_idx] @ q
                                    top_k = min(int(valid_idx.size), 300)
                                    rel_ord = np.argsort(-sims)[:top_k]
                                    for rank, ri in enumerate(rel_ord):
                                        pid = int(self._p_ids[int(valid_idx[int(ri)])])
                                        if pid in p_vid_start:
                                            fused[pid] = fused.get(pid, 0.0) + 1.0 / (RRF_K + rank)
                                modes.append("meaning")

                if not query.strip() and speaker:
                    # Chronological SQL scan over ONLY allowed videos so order=oldest/newest is truly exact
                    ord_sql = "DESC" if order == "newest" else "ASC"
                    rows = conn.execute(
                        f"SELECT u.id, u.video_id, u.start, u.end, u.speaker, u.source, u.text "
                        f"FROM utterances u JOIN videos v ON v.video_id = u.video_id "
                        f"WHERE u.video_id IN ({ph}) "
                        f"ORDER BY v.upload_date {ord_sql}, u.start {ord_sql}",
                        al_list,
                    ).fetchall()
                    rank = 0
                    for h in rows:
                        if not self._speaker_match(speaker, h["speaker"]):
                            continue
                        pid = passage_of(h["video_id"], float(h["start"]))
                        if pid is not None and pid not in best_line:
                            best_line[pid] = h
                            fused[pid] = 1.0 / (RRF_K + rank)
                            rank += 1
                            if rank >= max(limit * 4, 48):
                                break
                    modes.append("speaker_lines")

                res["matched_by"] = modes
                if notes:
                    res["note"] = "; ".join(notes)

                all_pids = [pid for pid in fused if pid in p_vid_start]
                if order in ("oldest", "newest"):
                    # Sort ALL matched candidates chronologically BEFORE slicing [:limit]
                    all_pids.sort(
                        key=lambda p: (str(vids[p_vid_start[p][0]]["upload_date"] or ""), p_vid_start[p][1]),
                        reverse=(order == "newest"),
                    )
                    ranked = all_pids[:limit]
                else:
                    ranked = sorted(all_pids, key=lambda p: -fused[p])[:limit]

                p_by_id: dict[int, sqlite3.Row] = {}
                if ranked:
                    rph = ",".join("?" for _ in ranked)
                    for r in conn.execute(
                        f"SELECT id, video_id, start, end, speakers, text FROM passages WHERE id IN ({rph})",
                        ranked,
                    ).fetchall():
                        p_by_id[int(r["id"])] = r

                out: list[dict[str, Any]] = []
                for pid in ranked:
                    p = p_by_id.get(pid)
                    if p is None:
                        continue
                    v = vids.get(p["video_id"], {})
                    bl = best_line.get(pid)
                    at = float(bl["start"]) if bl is not None else float(p["start"])
                    item: dict[str, Any] = {
                        "video": v.get("title", ""),
                        "date": _date_h(str(v.get("upload_date") or "")),
                        "at": _clock(at),
                        "link": _link(p["video_id"], at - 2),
                        "speakers": p["speakers"],
                        "text": str(p["text"])[:650],
                    }
                    if bl is not None:
                        src_b = str(bl["source"] or "")
                        item["line"] = f"{bl['speaker'] or 'Неизвестно'}: {str(bl['text'])[:240]}"
                        if src_b == "host_no_bubble":
                            item["attribution_basis"] = "host_no_bubble"
                            item["attribution_confidence"] = "inferred"
                            item["line_note"] = "без облака: приписано ведущему (проверяй контекст)"
                        else:
                            item["attribution_basis"] = src_b or "speech_bubble"
                            item["attribution_confidence"] = "observed"
                    out.append(item)
                res["results"] = out
                if not out:
                    res["hint"] = "ничего не нашлось: попробуй другие слова, без фильтров или action=videos"
                return res
            finally:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass

    def videos(self, *, video: str = "", date_from: str = "", date_to: str = "", order: str = "newest",
               limit: int = 30) -> dict[str, Any]:
        limit = max(1, min(60, int(limit or 30)))
        with self._lock, closing(self._conn()) as conn:
            vids = self._videos(conn)
            ids = self._filter_videos(vids, video, date_from, date_to)
            ids.sort(key=lambda i: str(vids[i]["upload_date"] or ""), reverse=(order != "oldest"))
            out = []
            for i in ids[:limit]:
                v = vids[i]
                try:
                    roster = json.loads(v["roster_json"] or "[]")
                except Exception:
                    roster = []
                out.append({
                    "id": i, "title": v["title"], "date": _date_h(str(v["upload_date"] or "")),
                    "duration": _clock(float(v["duration_sec"] or 0)), "in_archive": v["stage"] == "done",
                    "players": ", ".join(str(x) for x in roster[:16]), "link": _link(i, 0),
                })
            return {"applied": {"action": "videos", "video": video, "date_from": date_from, "date_to": date_to,
                                "order": order},
                    "coverage": self._coverage(vids), "matched": len(ids), "videos": out}

    def read(self, *, video: str, t: Any = 0, window: float = 150.0) -> dict[str, Any]:
        with self._lock, closing(self._conn()) as conn:
            vids = self._videos(conn)
            ids = self._filter_videos(vids, video, "", "")
            base = {"applied": {"action": "read", "video": video, "t": str(t)}, "coverage": self._coverage(vids)}
            if not ids:
                return {**base, "error": "видео не найдено (action=videos покажет список)"}
            if len(ids) > 1:
                return {**base, "error": "под название подходит несколько видео, уточни",
                        "candidates": [{"id": i, "title": vids[i]["title"], "date": _date_h(str(vids[i]["upload_date"] or ""))}
                                       for i in ids[:8]]}
            vid = ids[0]
            t0 = _parse_t(t)
            rows = conn.execute(
                "SELECT start, end, speaker, source, text FROM utterances WHERE video_id = ? AND end >= ? AND start <= ? "
                "ORDER BY start", (vid, t0 - 5.0, t0 + window),
            ).fetchall()
            lines, used = [], 0
            for r in rows:
                src_tag = " [без облака→ведущий]" if str(r["source"] or "") == "host_no_bubble" else ""
                ln = f"[{_clock(r['start'])}] {r['speaker'] or 'Неизвестно'}{src_tag}: {r['text']}"
                if used + len(ln) > 3800:
                    lines.append("… (дальше: read с t=" + _clock(r["start"]) + ")")
                    break
                lines.append(ln)
                used += len(ln) + 1
            v = vids[vid]
            return {**base, "video": v["title"], "date": _date_h(str(v["upload_date"] or "")),
                    "link": _link(vid, t0), "in_archive": v["stage"] == "done", "transcript": "\n".join(lines)}


def chat_allowed(settings: Any, chat_id: int) -> bool:
    raw = str(getattr(settings, "toster_archive_chats", "") or "")
    ids = {int(x) for x in re.findall(r"-?\d+", raw)}
    owner_id = int(getattr(settings, "owner_id", 0) or 0)
    if owner_id and int(chat_id) == owner_id:
        return True
    return int(chat_id) in ids


def offered(settings: Any, chat_id: int) -> bool:
    return chat_allowed(settings, chat_id) and TosterArchive.get(str(getattr(settings, "toster_archive_db", ""))).available()


def _safe_int(v: Any, default: int) -> int:
    try:
        return int(v) if v is not None and str(v).strip() != "" else default
    except (TypeError, ValueError):
        return default


async def exec_toster_archive(ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    settings = ctx.settings
    if not chat_allowed(settings, int(ctx.chat_id)):
        return {"ok": False, "error": "архив Тостера доступен только в чатах Тостера и Светомафии"}
    arch = TosterArchive.get(str(getattr(settings, "toster_archive_db", "")))
    if not arch.available():
        return {"ok": False, "error": "архив Тостера сейчас недоступен (файл базы не найден)"}
    action = str(args.get("action") or "search").strip().lower()
    order = str(args.get("order") or "").strip().lower()
    try:
        if action == "videos":
            return {"ok": True, **await asyncio.to_thread(
                arch.videos, video=str(args.get("video") or ""), date_from=str(args.get("date_from") or ""),
                date_to=str(args.get("date_to") or ""), order=order or "newest", limit=_safe_int(args.get("limit"), 30))}
        if action == "read":
            out = await asyncio.to_thread(arch.read, video=str(args.get("video") or ""), t=args.get("t") or 0)
            return {"ok": not bool(out.get("error")), **out}
        query = str(args.get("query") or "").strip()[:300]
        qvec: Optional[list[float]] = None
        sem_note = ""
        if query and ctx.llm is not None:
            try:
                vecs = await ctx.llm.embed_texts([query])
                qvec = vecs[0] if vecs else None
            except Exception as e:  # noqa: BLE001
                sem_note = f"поиск по смыслу недоступен ({type(e).__name__}), искал только по словам"
            if qvec is None and not sem_note:
                sem_note = "поиск по смыслу недоступен (эмбеддинги не ответили), искал только по словам"
        res = await asyncio.to_thread(
            arch.search, query, qvec, speaker=str(args.get("speaker") or "").strip(),
            video=str(args.get("video") or ""), date_from=str(args.get("date_from") or ""),
            date_to=str(args.get("date_to") or ""), order=order or "relevance", limit=_safe_int(args.get("limit"), 6))
        if sem_note:
            res["note"] = f"{res['note']}; {sem_note}" if res.get("note") else sem_note
        return {"ok": True, **res}
    except sqlite3.Error as e:
        return {"ok": False, "error": f"ошибка чтения архива: {type(e).__name__}: {str(e)[:160]}"}
