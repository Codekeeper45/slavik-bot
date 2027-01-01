"""toster_archive(action="find"): every place a word or phrase was said, robust to subtitle errors (v11.9).

YouTube auto-subtitles garble names and words: «Гемини» is also «Гемени», «Эмини», «Геминигрок»; «Мистраль» is
«Мистераль». An exact search finds a part and the answer calls it «all» (08.12, #763225, #763255). find expands
every query word over the archive's own vocabulary (93k distinct words) before searching:

  exact  — the word itself (е/ё folded)
  form   — the same stem in another case or tense (Гемма, Гемму, Геммой)
  typo   — one or two letters off, by spelling or by sound (Гемени, Эмини, Мистераль)
  glued  — the word glued to a neighbour by the subtitles (геммаквен, гемагрок)

and reports every form it used with its count, so a false friend («даунтаун» for «даун») is easy to drop. A phrase
matches when its words come in order with at most two other words between them; one lost word of a 3+ word phrase
is reported as `partial`. Passage embeddings add `by_meaning`: retold or paraphrased moments, candidates only.
"""

from __future__ import annotations

import bisect
import os
import difflib
import re
import sqlite3
import threading
from collections import Counter, defaultdict
from contextlib import closing
from typing import Any, Optional

import numpy as np

_TOKEN_RE = re.compile(r"[0-9a-zа-яё]+", re.I)
SHOW_DEFAULT = 250          # Embro 20.12: all lines at once, completeness beats context
PHRASE_GAP = 2             # other words allowed between two words of a phrase

_PHON = str.maketrans({"о": "а", "ы": "и", "э": "и", "я": "а", "ю": "у", "е": "и", "б": "п", "в": "ф", "г": "к",
                       "д": "т", "ж": "ш", "з": "с", "щ": "ш", "й": "и"})


def _norm(s: str) -> str:
    return (s or "").lower().replace("ё", "е")


def phon(w: str) -> str:
    """A rough Russian sound key: reduced vowels, devoiced consonants, no soft signs, no doubled letters."""
    k = _norm(w).replace("ь", "").replace("ъ", "").replace("ц", "тс").translate(_PHON)
    return re.sub(r"(.)\1+", r"\1", k)


class _Vocab:
    """Distinct words of the archive with counts, a bigram index for fast near-spelling lookup and sound keys."""

    def __init__(self, counts: Counter) -> None:
        self.counts = counts
        self.by_bigram: dict[str, list[str]] = defaultdict(list)
        self.by_phon: dict[str, list[str]] = defaultdict(list)
        for w in counts:
            for bg in {w[i:i + 2] for i in range(len(w) - 1)}:
                self.by_bigram[bg].append(w)
            self.by_phon[phon(w)].append(w)
        self.sorted_words = sorted(counts)

    def variants(self, q: str) -> list[dict[str, Any]]:
        q = _norm(q)
        out: dict[str, str] = {}
        if q in self.counts:
            out[q] = "exact"
        n = len(q)
        if n <= 2:
            return [{"form": q, "kind": "exact", "count": self.counts.get(q, 0)}]
        if n == 3 and q[2] in "аяеуюиы":
            # 3-letter Russian nouns/names in another case («Асе» <-> «Ася»/«Асю»/«Аси»/«Асей», 08.12 #763723)
            pre2 = q[:2]
            j = bisect.bisect_left(self.sorted_words, pre2)
            while j < len(self.sorted_words) and self.sorted_words[j].startswith(pre2):
                w = self.sorted_words[j]
                if w not in out and w != q and (
                    (len(w) == 3 and w[2] in "аяеуюиы")
                    or (len(w) == 4 and w[2:] in ("ей", "ой", "ом", "ам", "ах"))
                ):
                    out[w] = "form"
                j += 1
        # forms: the same beginning (stem) — Гемма/Гемму/Геммой, мафия/мафией
        # «гем» is Gemma AND Gemini: a stem keeps all but the last two letters, at least four (08.12)
        stem = q[:n - 2] if n >= 6 else q[:4] if n == 5 else q
        i = bisect.bisect_left(self.sorted_words, stem)
        while i < len(self.sorted_words) and self.sorted_words[i].startswith(stem):
            w = self.sorted_words[i]
            if w in out or w == q:
                pass
            elif n >= 5 and len(w) >= n + 3 and w.startswith(q):
                out[w] = "glued"          # «геммаквен»: Gemma glued to the next name
            elif len(w) <= n + 3:
                out[w] = "form"
            i += 1
        if n >= 4:
            # spelling and sound neighbours: candidates share bigrams, then a similarity check
            bgs = {q[i:i + 2] for i in range(n - 1)}
            share: Counter = Counter()
            for bg in bgs:
                for w in self.by_bigram.get(bg, ()):
                    if abs(len(w) - n) <= (1 if n <= 6 else 2):     # «мини» is not «гемини»
                        share[w] += 1
            need = max(1, int(len(bgs) * 0.45))
            pq = phon(q)
            # On n=5 a 1-letter substitution («гемма»->«хемма») has ratio 4/5 = 0.80; 0.86 rejected ALL 1-char
            # substitutions on 5-letter words while n=4 keeps 0.86 so «даун» does not pull «таун» (0.75).
            thr = 0.86 if n <= 4 else 0.795
            sound = n >= 6          # a sound key of a short word is too coarse: «блядь» ~ «плот», «даун» ~ «таун»
            for w, k in share.items():
                if k < need or w in out:
                    continue
                r = difflib.SequenceMatcher(None, q, w).ratio()
                rp = difflib.SequenceMatcher(None, pq, phon(w)).ratio() if sound else 0.0
                if r >= thr or rp >= 0.9:
                    out[w] = "typo"
            if sound:
                for w in self.by_phon.get(pq, ()):
                    if abs(len(w) - n) <= 2:
                        out.setdefault(w, "typo")
            elif n == 5 and len(pq) >= 4:
                # Exact phonetic twins for 5-letter names/words, gated by spelling ratio >= 0.60 so unrelated short words never leak in.
                for w in self.by_phon.get(pq, ()):
                    if w not in out and abs(len(w) - n) <= 1 and difflib.SequenceMatcher(None, q, w).ratio() >= 0.60:
                        out[w] = "typo"
            # Double-consonant ASR drops in inflected & prefixed forms (e.g. «гемма» -> «гема» -> «гему»/«геми»/«джема»),
            # strictly keeping length <= len(dq)+1 so «гемини»/«гемени» never mix into «гемма».
            dq = re.sub(r"(.)\1+", r"\1", q)
            if dq != q and len(dq) >= 4:
                if dq in self.counts:
                    out.setdefault(dq, "typo")
                for bg in {dq[i:i + 2] for i in range(len(dq) - 1)}:
                    for w in self.by_bigram.get(bg, ()):
                        if w not in out and abs(len(w) - len(dq)) <= 1 and difflib.SequenceMatcher(None, dq, w).ratio() >= 0.85:
                            out[w] = "typo"
                if dq[-1] in "аяеуюиыо":
                    d_pre = dq[:-1]
                    j = bisect.bisect_left(self.sorted_words, d_pre)
                    while j < len(self.sorted_words) and self.sorted_words[j].startswith(d_pre):
                        w = self.sorted_words[j]
                        if w not in out and (
                            (len(w) == len(dq) and w[-1] in "аяеуюиы")
                            or (len(w) == len(dq) + 1 and w[-2:] in ("ой", "ей", "ом", "ем", "ам", "ах"))
                        ):
                            out[w] = "typo"
                        j += 1
        if n >= 5:
            # glued at the front: «игемма», «чатгемини» (rare, so a scan of words that contain q is fine)
            for w in self.by_bigram.get(q[:2], ()):
                if w not in out and len(w) >= n + 2 and w.endswith(q):
                    out[w] = "glued"
        rows = [{"form": w, "kind": k, "count": self.counts.get(w, 0)} for w, k in out.items()]
        order = {"exact": 0, "form": 1, "typo": 2, "glued": 3}
        rows.sort(key=lambda r: (order[r["kind"]], -r["count"]))
        return rows


def _revision(arch: Any) -> tuple[int, int]:
    st = os.stat(arch.path)
    return st.st_ino, st.st_mtime_ns


_VOCAB: dict[str, tuple[tuple[int, int], _Vocab]] = {}
_VOCAB_LOCK = threading.Lock()


def vocab_for(arch: Any, conn: sqlite3.Connection) -> _Vocab:
    key = _revision(arch)
    with _VOCAB_LOCK:
        hit = _VOCAB.get(arch.path)
        if hit and hit[0] == key:
            return hit[1]
    counts: Counter = Counter()
    for (tx,) in conn.execute("SELECT text FROM utterances"):
        counts.update(_TOKEN_RE.findall(_norm(tx)))
    v = _Vocab(counts)
    with _VOCAB_LOCK:
        _VOCAB[arch.path] = (key, v)
    return v


_SPK: dict[tuple[str, tuple[str, ...]], tuple[tuple[int, int], Counter]] = {}
_SPK_LOCK = threading.Lock()


def speaker_counts(arch: Any, speaker: str) -> Counter:
    """Every word `speaker` said in the archive with its count (their own vocabulary, for spliced words)."""
    with closing(arch._conn()) as conn:
        names = tuple(arch._speaker_names(conn, speaker)) if speaker else ()
        if not names:
            return Counter()
        key = _revision(arch)
        with _SPK_LOCK:
            hit = _SPK.get((arch.path, names))
            if hit and hit[0] == key:
                return hit[1]
        cnt: Counter = Counter()
        ph = ",".join("?" for _ in names)
        for (tx,) in conn.execute(f"SELECT text FROM utterances WHERE speaker IN ({ph})", names):
            cnt.update(_TOKEN_RE.findall(_norm(tx)))
        with _SPK_LOCK:
            _SPK[(arch.path, names)] = (key, cnt)
        return cnt


def _match_positions(toks: list[str], groups: list[set[str]]) -> tuple[list[int], bool]:
    """Positions of the query words in a line (in order, <= PHRASE_GAP words between); ([], _) if absent.
    For 3+ words one missing word is allowed (partial=True)."""
    n = len(groups)
    if n == 1:
        pos = [i for i, t in enumerate(toks) if t in groups[0]]
        return pos, False

    def chain(skip: int) -> list[int]:
        gs = [g for k, g in enumerate(groups) if k != skip]
        for i, t in enumerate(toks):
            if t not in gs[0]:
                continue
            got, j = [i], i
            for g in gs[1:]:
                nxt = next((k for k in range(j + 1, min(len(toks), j + 2 + PHRASE_GAP + (1 if skip >= 0 else 0)))
                            if toks[k] in g), -1)
                if nxt < 0:
                    break
                got.append(nxt)
                j = nxt
            if len(got) == len(gs):
                return got
        return []

    full = chain(-1)
    if full:
        return full, False
    if n >= 3:
        for skip in range(n):
            part = chain(skip)
            if part:
                return part, True
    return [], False


def find(arch: Any, query: str, qvec: Optional[list[float]] = None, *, speaker: str = "", video: str = "",
         date_from: str = "", date_to: str = "", exact_only: bool = False, offset: int = 0,
         show: int = SHOW_DEFAULT, link_fn: Any = None, clock_fn: Any = None, date_fn: Any = None) -> dict[str, Any]:
    q_toks = [t for t in _TOKEN_RE.findall(_norm(query))]
    if not q_toks:
        return {"error": "пустой query: передай слово или фразу"}
    offset = max(0, offset)
    show = max(1, min(600, int(show or SHOW_DEFAULT)))
    with closing(arch._conn()) as conn:
        vids = arch._videos(conn)
        allowed = {v for v in arch._filter_videos(vids, video, date_from, date_to) if vids[v]["stage"] == "done"}
        spk = arch._speaker_names(conn, speaker) if speaker else []
        if speaker and not spk:
            return {"error": f"говорящего «{speaker}» нет в архиве (точный список: action=schema)"}
        voc = vocab_for(arch, conn)
        variants: dict[str, list[dict[str, Any]]] = {}
        groups: list[set[str]] = []
        for t in q_toks:
            vs = [{"form": t, "kind": "exact", "count": voc.counts.get(t, 0)}] if (exact_only or len(t) <= 2) \
                else voc.variants(t)
            vs = [v for v in vs if v["count"] > 0] or [{"form": t, "kind": "exact", "count": 0}]
            variants[t] = vs
            groups.append({v["form"] for v in vs})
        # A single ASR token can span several words, e.g. «Асекуран».
        # Report it as a separate candidate. It never contributes to exact counts.
        joined_forms = set()
        joined_query = "".join(q_toks)
        if not exact_only and len(groups) > 1 and 6 <= len(joined_query) <= 42:
            joined_forms = {v["form"] for v in voc.variants(joined_query)
                            if len(v["form"]) >= 5 and abs(len(v["form"]) - len(joined_query)) <= 1
                            and v["form"] not in q_toks}
        # FTS5 does not fold ё into е (unlike _Vocab which folds ё->е): expand each form with its е/ё variants
        from .toster_archive import TosterArchive as _TA

        def _fts_group(forms_set: set[str]) -> str:
            expanded: set[str] = set()
            for fm in forms_set:
                expanded.update(_TA._fts_word_variants(fm))
            return "(" + " OR ".join(f'"{f}"' for f in sorted(expanded)) + ")"

        # An exact count has no preview cap. Phrases may cross a subtitle seam and
        # cannot be prefiltered with AND, even when speaker and all words are known.
        sph = ",".join("?" for _ in spk)
        select = "SELECT u.id,u.video_id,u.start,u.end,u.speaker,u.source,u.confidence,u.text "
        if len(groups) == 1 and len(groups[0]) < 250:
            sql = (select + "FROM utterances_fts f JOIN utterances u ON u.id=f.utt_id WHERE utterances_fts MATCH ?"
                   + (f" AND u.speaker IN ({sph})" if spk else ""))
            params = (_fts_group(groups[0]), *spk)
        else:
            clauses = []
            params_l: list[Any] = []
            if allowed and len(allowed) < len(vids):
                vph = ",".join("?" for _ in allowed)
                clauses.append(f"u.video_id IN ({vph})")
                params_l.extend(sorted(allowed))
            if spk:
                clauses.append(f"u.speaker IN ({sph})")
                params_l.extend(spk)
            where_s = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            sql = select + "FROM utterances u" + where_s + " ORDER BY video_id,start,id"
            params = tuple(params_l)
        hits: list[dict[str, Any]] = []
        prev = None
        tail: list[tuple[str, sqlite3.Row]] = []
        for r in conn.execute(sql, params):
            if r["video_id"] not in allowed or (spk and r["speaker"] not in spk):
                prev, tail = None, []
                continue
            toks = _TOKEN_RE.findall(_norm(r["text"]))
            if len(groups) > 1:
                if (not prev or prev["video_id"] != r["video_id"] or prev["speaker"] != r["speaker"]
                        or not -0.6 <= r["start"] - prev["end"] <= 2.0):
                    tail.clear()
                # Carry at most a phrase of context. Only count a match when its last token arrives.
                width = len(groups) - 1
                joined = tail + [(t, r) for t in toks[:width]]
                for i in range(len(tail)):
                    chunk = joined[i:i+len(groups)]
                    run = [t for t, _ in chunk]
                    if len(run) == len(groups) and all(t in g for t, g in zip(run, groups)):
                        lines = {row["id"]: row for _, row in chunk}
                        line = dict(chunk[0][1], text=" ".join(row["text"] for row in lines.values()),
                                    end=r["end"], confidence=min((row["confidence"] or 0) for row in lines.values()))
                        hits.append(dict(r=line, pos=[], partial=False, occ=1, forms=sorted(set(run)),
                                         exact=int(run == q_toks), seam=list(lines)))
                tail = (tail + [(t, r) for t in toks[-width:]])[-width:]
                prev = r
            if len(groups)==1:
                pos = [i for i,t in enumerate(toks) if t in groups[0]]
                occ, exact, partial = len(pos), toks.count(q_toks[0]), False
            else:
                starts = [i for i,t in enumerate(toks) if t in groups[0]]
                exact = sum(toks[i:i+len(groups)]==q_toks for i in starts)
                pos = []
                occ = 0
                partial = False
                for i in starts:
                    run = [i]
                    for g in groups[1:]:
                        j = run[-1]+1
                        nxt = next((k for k in range(j, min(len(toks),j+1+(0 if exact_only else PHRASE_GAP))) if toks[k] in g),None)
                        if nxt is None:
                            break
                        run.append(nxt)
                    if len(run)==len(groups):
                        pos.extend(run)
                        occ += 1
                if joined_forms:
                    glued = [i for i, t in enumerate(toks) if t in joined_forms and i not in pos]
                    pos.extend(glued)
                    occ += len(glued)
                if not pos and not exact_only and len(groups)>=3:
                    pos, partial = _match_positions(toks, groups)
                    occ = int(bool(pos))
            if pos:
                hits.append(dict(r=r, pos=pos, partial=partial, occ=occ, exact=exact,
                                 forms=sorted({toks[p] for p in pos})))
        hits.sort(key=lambda h: (not h["exact"], h["partial"], str(vids[h["r"]["video_id"]].get("upload_date") or ""), float(h["r"]["start"])))
        by_speaker: Counter = Counter()
        occ_speaker: Counter = Counter()
        by_video: Counter = Counter()
        used_forms: Counter = Counter()
        for h in hits:
            sp = str(h["r"]["speaker"] or "Неизвестно")
            by_speaker[sp] += 1
            occ_speaker[sp] += h["occ"]
            by_video[h["r"]["video_id"]] += 1
            used_forms.update(h["forms"])
        shown = hits[offset:offset + show]
        out_rows = []
        for h in shown:
            r = h["r"]
            forms = h["forms"] if len(groups) == 1 else list(groups[0] | joined_forms.intersection(h["forms"]))
            t_word = _word_time(conn, r, forms)
            if t_word is None:
                t_word = float(r["start"])
            text = str(r["text"] or "")
            low = _norm(text)
            first = h["forms"][0] if h["forms"] else ""
            k = low.find(first) if first else -1
            a0 = max(0, k - 90) if k >= 0 else 0
            snippet = ("…" if a0 else "") + text[a0:a0 + 240] + ("…" if a0 + 240 < len(text) else "")
            v = vids.get(r["video_id"], {})
            out_rows.append({
                "speaker": r["speaker"], "video": str(v.get("title") or ""),
                "date": date_fn(str(v.get("upload_date") or "")) if date_fn else str(v.get("upload_date") or ""),
                "at": clock_fn(t_word) if clock_fn else round(t_word, 1),
                "link": link_fn(r["video_id"], t_word - 2) if link_fn else "",
                "source": r["source"], "confidence": r["confidence"], "id": r["id"],
                "exact": h["exact"], **({"across_lines": True, "line_ids": h["seam"]} if h.get("seam") else {}),
                "said_as": h["forms"], **({"partial": True} if h["partial"] else {}), "text": snippet,
            })
        kinds = {v["form"]: v["kind"] for vs in variants.values() for v in vs}
        kinds.update({f: "glued" for f in joined_forms if f not in kinds})
        res: dict[str, Any] = {
            "coverage": {**arch._coverage(vids), "videos_searched": len(allowed), "source": "автосубтитры"},
            "exact_occurrences": sum(h["exact"] for h in hits),
            "exact_lines": sum(bool(h["exact"]) for h in hits),
            "total_lines": len(hits),
            "total_occurrences": sum(h["occ"] for h in hits),
            "partial_lines": sum(1 for h in hits if h["partial"]),
            "by_speaker": [{"speaker": s, "lines": n, "occurrences": occ_speaker[s]} for s, n in by_speaker.most_common()],
            "videos": len(by_video),
            "forms_found": [{"form": f, "kind": kinds.get(f, "?"), "lines": n} for f, n in used_forms.most_common()],
            "shown": f"{offset + 1}-{offset + len(shown)} из {len(hits)}" if hits else "0",
            "rows": out_rows,
        }
        # Resilient title-mismatch fallback: if `video` filter matched no episodes or yielded 0 hits,
        # probe the full archive for the same query/speaker so an approximate episode title never dead-ends.
        if video and not hits and offset == 0:
            fb = find(
                arch, query, qvec=None, speaker=speaker, video="",
                date_from=date_from, date_to=date_to, exact_only=exact_only,
                offset=0, show=min(show, 12), link_fn=link_fn, clock_fn=clock_fn, date_fn=date_fn,
            )
            if isinstance(fb, dict) and fb.get("total_lines", 0) > 0:
                res["video_filter_note"] = (
                    f"В выпуске с фильтром «{video}» совпадений нет (выпусков по фильтру: {len(allowed)}; "
                    f"возможно, название другое). Ниже совпадения по всему архиву ({fb['total_lines']} строк):"
                )
                res["fallback_other_videos"] = {
                    "total_lines": fb["total_lines"],
                    "videos": fb.get("videos", 0),
                    "by_speaker": fb.get("by_speaker", [])[:6],
                    "rows": fb.get("rows", [])[:12],
                }
        if offset + len(shown) < len(hits):
            res["next_offset"] = offset + len(shown)
            res["next"] = f"следующие строки: offset={offset + len(shown)}"
        if not exact_only and len(q_toks)==1 and spk:
            # Speaker-specific alternatives, including glued fragments, deduplicated stems and phonetic ASR typos.
            # Never treat them as literal occurrences or use them as audio automatically.
            word = q_toks[0]
            dword = re.sub(r"(.)\1+", r"\1", word)
            pword = phon(word)
            counts = speaker_counts(arch, speaker)
            other = [
                w for w in counts
                if w not in used_forms and len(word) >= 3 and (
                    word in w
                    or (len(dword) >= 4 and dword in w)
                    or phon(w) == pword
                    or (len(pword) >= 4 and abs(len(w) - len(word)) <= 2
                        and difflib.SequenceMatcher(None, pword, phon(w)).ratio() >= 0.78
                        and difflib.SequenceMatcher(None, word, w).ratio() >= 0.50)
                    or (len(dword) >= 4 and len(w) <= len(dword) + 2 and w.endswith(dword[1:]))
                    or (abs(len(w) - len(word)) <= 1
                        and difflib.SequenceMatcher(None, w, word).ratio() >= max(0.66, 1 - 1 / len(word) - 0.001))
                )
            ]
            if other:
                res["speaker_dictionary"] = {w: counts[w] for w in sorted(other, key=lambda t: -counts[t])[:40]}
                res["dictionary_scope"] = "Весь словарь персонажа, включая другие видео. Наводки вне счёта, сверь через find/read."
        if any(f["kind"] in ("typo", "glued") for f in res["forms_found"]):
            res["check_forms"] = ("typo/glued — написания субтитров, похожие на искомое: проверь по forms_found, нет ли "
                                  "ложных (другое слово), и вычти их строки из счёта")
        if qvec is not None:
            res["by_meaning"] = _by_meaning(arch, conn, qvec, allowed, spk, hits, link_fn, clock_fn)
        res["method"] = ("словарь архива: точные + формы + опечатки/звучание + склейки" if not exact_only else
                         "только точные формы") + ("; по смыслу — эмбеддинги фрагментов" if qvec is not None else "")
        return res


def _word_time(conn: sqlite3.Connection, r: sqlite3.Row, forms: list[str]) -> Optional[float]:
    try:
        ws = conn.execute("SELECT start, text FROM words WHERE video_id = ? AND start >= ? AND start <= ? ORDER BY idx",
                          (r["video_id"], float(r["start"]) - 0.35, float(r["end"]) + 0.05)).fetchall()
    except sqlite3.OperationalError:
        return None
    fs = set(forms)
    for w in ws:
        if fs & set(_TOKEN_RE.findall(_norm(str(w["text"] or "")))):
            return float(w["start"])
    return None


def _by_meaning(arch: Any, conn: sqlite3.Connection, qvec: list[float], allowed: set[str], spk: list[str],
                hits: list[dict[str, Any]], link_fn: Any, clock_fn: Any, top: int = 10) -> list[dict[str, Any]]:
    """Passages closest in meaning that the word search did not already cover. Embedding similarity is flat for
    single words (0.58 vs a 0.44 median for «Китай фабричный Китай», 08.12): candidates to read, never a count."""
    arch._load_vectors(conn)
    if not arch._p_mat.size or arch._p_mat.shape[1] != len(qvec):
        return []
    q = np.asarray(qvec, dtype=np.float32)
    q /= (np.linalg.norm(q) or 1.0)
    mask = np.array([
        (m[0] in allowed)
        and (not spk or any(s in (x.strip() for x in m[3].split(",")) for s in spk))
        for m in arch._p_meta
    ], dtype=bool)
    valid_idx = np.flatnonzero(mask)
    if not valid_idx.size:
        return []
    sims = arch._p_mat[valid_idx] @ q
    cut = float(np.percentile(sims, 99.5)) if sims.size >= 40 else float(np.percentile(sims, 80.0))
    covered = {(h["r"]["video_id"], int(float(h["r"]["start"]) // 30)) for h in hits}
    out: list[dict[str, Any]] = []
    for rel_i in np.argsort(-sims)[:200]:
        sim_v = float(sims[int(rel_i)])
        if sim_v < cut or len(out) >= top:
            break
        gi = int(valid_idx[int(rel_i)])
        vid, st, _end, _speakers = arch._p_meta[gi]
        if (vid, int(st // 30)) in covered:
            continue
        txt = conn.execute("SELECT text FROM passages WHERE id = ?", (int(arch._p_ids[gi]),)).fetchone()
        out.append({"similarity": round(sim_v, 3), "at": clock_fn(st) if clock_fn else st,
                    "link": link_fn(vid, st - 2) if link_fn else "", "text": str(txt[0] if txt else "")[:260]})
    return out
