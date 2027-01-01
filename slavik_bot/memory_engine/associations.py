"""Phase 4: Unconscious Association System (inspired by Yuna / «СВИНОПАС»).

Zero-LLM, fast (~2-8ms) associative layer that makes Slavik feel alive:
1. Per-chat decaying attention focus (tracks active topics/entities across recent chat messages
   with exponential decay, bounded LRU).
2. 1-2 hop spreading activation across:
   - active `memory_items` + `memory_edges` (excluding items already shown in System 1 recall);
   - `relationship_events` (shared history episodes with the speaker or chat);
   - secondary `self_*` canon/self_note lore not already injected.
3. Per-chat cooldown (6h for `self_*` lore, 8h for memory/episode associations) applied ONLY
   after Slavik actually replies, so he never repeats the same personal story twice in an evening.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional, Sequence

log = logging.getLogger("slavik.associations")

_WORD_RE = re.compile(r"[A-Za-zА-Яа-яЁё0-9]{3,}")
_QUOTE_RE = re.compile(r"[«\"]([^«»\"\n]{3,36})[»\"]")
_RU_END_RE = re.compile(
    r"(?:ами|ями|ому|ему|ого|его|ыми|ими|ою|ею|ах|ях|ом|ем|ым|им|ой|ей|ую|юю|ов|ев|ий|ый|ая|яя|ое|ее|ые|ие|а|я|у|ю|ы|и|е|о|ь|й)$"
)

_STOPWORDS: frozenset[str] = frozenset({
    "что", "как", "это", "вот", "так", "там", "тут", "где", "кто", "или", "для", "про", "при", "под",
    "над", "без", "уже", "еще", "ещё", "все", "всё", "вся", "они", "она", "оно", "мы", "вы", "его",
    "ее", "её", "них", "ним", "ней", "нам", "вам", "мне", "мной", "тебя", "тебе", "меня", "себя",
    "себе", "свой", "свои", "наш", "ваш", "этот", "эта", "эти", "того", "тому", "этим", "этой",
    "было", "была", "были", "быть", "будет", "буду", "есть", "нет", "даже", "тоже", "если", "когда",
    "потом", "пока", "только", "просто", "вообще", "конечно", "можно", "нужно", "надо", "очень",
    "славик", "слава", "слав", "slavik", "привет", "всем", "пожалуйста", "спасибо", "ладно",
    "короче", "типа", "кстати", "реально", "нормально", "хорошо", "плохо", "давай", "хочу", "могу",
    "знаю", "думаю", "кажется", "the", "and", "for", "that", "this", "with", "from", "you", "are",
})


def _norm(s: str) -> str:
    return str(s or "").lower().replace("ё", "е").strip()


def _stem(tok: str) -> str:
    t = _norm(tok)
    if len(t) >= 5 and any("а" <= ch <= "я" for ch in t):
        st = _RU_END_RE.sub("", t)
        if len(st) >= 3:
            return st
    if len(t) >= 4 and t[-1].isdigit() and any(ch.isalpha() for ch in t):
        return t
    return t


def extract_focus_terms(text: str, *, max_terms: int = 12) -> list[str]:
    """Extract compact normalized concept tokens/phrases from a message (zero LLM)."""
    raw = str(text or "").strip()
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    # 1. Quoted phrases (often game/film/meme titles)
    for m in _QUOTE_RE.finditer(raw):
        phrase = re.sub(r"\s+", " ", _norm(m.group(1))).strip()
        if len(phrase) >= 3 and phrase not in seen and phrase not in _STOPWORDS:
            seen.add(phrase)
            out.append(phrase)
            if len(out) >= max_terms:
                return out
    # 2. Meaningful words & stems
    for w in _WORD_RE.findall(raw):
        lw = _norm(w)
        if len(lw) < 3 or lw in _STOPWORDS or lw.isdigit():
            continue
        st = _stem(lw)
        if len(st) < 3 or st in _STOPWORDS:
            continue
        if st not in seen:
            seen.add(st)
            out.append(st)
            if len(out) >= max_terms:
                break
    return out


@dataclass
class AssociationResult:
    block_text: str = ""
    surfaced_keys: list[str] = field(default_factory=list)
    self_slugs: list[str] = field(default_factory=list)
    item_ids: list[int] = field(default_factory=list)
    focus_terms: list[str] = field(default_factory=list)
    key_texts: dict[str, str] = field(default_factory=dict)


class AssociationEngine:
    """In-memory decaying attention focus + spreading activation + per-chat cooldown."""

    def __init__(
        self,
        *,
        focus_half_life_sec: float = 900.0,
        self_lore_cooldown_sec: float = 6 * 3600.0,
        assoc_cooldown_sec: float = 8 * 3600.0,
        max_chats: int = 64,
        max_terms_per_chat: int = 40,
    ) -> None:
        self.focus_half_life_sec = max(60.0, float(focus_half_life_sec))
        self.self_lore_cooldown_sec = max(60.0, float(self_lore_cooldown_sec))
        self.assoc_cooldown_sec = max(60.0, float(assoc_cooldown_sec))
        self.max_chats = max(8, int(max_chats))
        self.max_terms_per_chat = max(10, int(max_terms_per_chat))
        # chat_id -> (memory engine and its revisions, when read, rows with their words)
        self._weightiest: dict[int, tuple[tuple[Any, int, int], float, list]] = {}
        # chat_id -> {term: (weight, last_ts)}
        self._focus: "OrderedDict[int, dict[str, tuple[float, float]]]" = OrderedDict()
        # chat_id -> {cooldown_key: until_ts}
        self._cooldowns: "OrderedDict[int, dict[str, float]]" = OrderedDict()
        # chat_id -> {"surfaced": int, "opened": int, "actually_used": int}
        self._usage_stats: "OrderedDict[int, dict[str, int]]" = OrderedDict()

    def _decay(self, weight: float, dt: float) -> float:
        if dt <= 0:
            return weight
        return weight * math.pow(0.5, dt / self.focus_half_life_sec)

    def observe_message(
        self,
        chat_id: int,
        text: str,
        *,
        sender_name: str = "",
        ts: Optional[float] = None,
    ) -> list[str]:
        """Update per-chat decaying attention focus on an incoming message (zero LLM)."""
        cid = int(chat_id)
        now = float(ts if ts is not None else time.time())
        terms = extract_focus_terms(text, max_terms=10)
        if not terms:
            return []
        bucket = self._focus.get(cid)
        if bucket is None:
            bucket = {}
            self._focus[cid] = bucket
        else:
            self._focus.move_to_end(cid)
        while len(self._focus) > self.max_chats:
            self._focus.popitem(last=False)

        # Gentle decay of existing focus on each new message + time decay
        pruned: dict[str, tuple[float, float]] = {}
        for k, (w, lts) in bucket.items():
            nw = self._decay(w, now - lts) * 0.92
            if nw >= 0.15:
                pruned[k] = (nw, now)
        for t in terms:
            old_w = pruned.get(t, (0.0, now))[0]
            pruned[t] = (min(5.0, old_w + 1.0), now)
        if len(pruned) > self.max_terms_per_chat:
            top = sorted(pruned.items(), key=lambda kv: -kv[1][0])[: self.max_terms_per_chat]
            pruned = dict(top)
        self._focus[cid] = pruned
        return terms

    def get_active_focus(self, chat_id: int, *, now: Optional[float] = None, limit: int = 12) -> list[tuple[str, float]]:
        """Return currently active focus terms sorted by decayed weight."""
        cid = int(chat_id)
        cur_ts = float(now if now is not None else time.time())
        bucket = self._focus.get(cid)
        if not bucket:
            return []
        scored: list[tuple[str, float]] = []
        for k, (w, lts) in bucket.items():
            dw = self._decay(w, cur_ts - lts)
            if dw >= 0.2:
                scored.append((k, round(dw, 3)))
        scored.sort(key=lambda kv: -kv[1])
        return scored[:limit]

    def _active_cooldown_map(self, chat_id: int, now: float) -> dict[str, float]:
        cid = int(chat_id)
        cd = self._cooldowns.get(cid)
        if not cd:
            return {}
        alive = {k: u for k, u in cd.items() if u > now}
        if alive:
            self._cooldowns[cid] = alive
        else:
            self._cooldowns.pop(cid, None)
        return alive

    def get_cooldown_self_slugs(self, chat_id: int, *, now: Optional[float] = None) -> set[str]:
        cur_ts = float(now if now is not None else time.time())
        alive = self._active_cooldown_map(chat_id, cur_ts)
        return {k[5:] for k in alive if k.startswith("self:")}

    def get_usage_stats(self, chat_id: int) -> dict[str, int]:
        """Return cumulative usage counters (surfaced / opened / actually_used + cited / likely_used / lexical_only)."""
        st = self._usage_stats.get(int(chat_id)) or {}
        return {
            "surfaced": int(st.get("surfaced") or 0),
            "opened": int(st.get("opened") or 0),
            "actually_used": int(st.get("actually_used") or 0),
            "cited": int(st.get("cited") or 0),
            "likely_used": int(st.get("likely_used") or 0),
            "lexical_only": int(st.get("lexical_only") or 0),
        }

    @classmethod
    def _classify_usage_match(
        cls,
        candidate_text: str,
        delivered_text: str,
        *,
        key: str = "",
        opened: bool = False,
    ) -> str:
        """Classify how a surfaced memory/lore relates to Slavik's delivered reply:

        - `cited`: explicit M-id / #msg_id citation, or opened via `memory_open` AND referenced in reply.
        - `likely_used`: >= 2 distinct overlapping stems, or an exact multi-word quoted phrase match.
        - `lexical_only`: single common word overlap (1 stem, not cited, not opened) — NEVER puts memory on cooldown!
        - `unused`: no meaningful overlap.
        """
        deliv = str(delivered_text or "").strip()
        cand = str(candidate_text or "").strip()
        if not deliv or not cand:
            return "unused"
        # 1. Explicit M-id / S-id / L-id / O-id / P-id citation match
        if key.startswith("mem:"):
            iid = key[4:]
            if iid.isdigit() and re.search(rf"\b[MSLOP]-{iid}\b", deliv):
                return "cited"
        # 1b. Explicit #msg_id citation shared between candidate and delivered reply
        cand_mids = set(re.findall(r"#(\d{2,10})\b", cand))
        if cand_mids:
            deliv_mids = set(re.findall(r"#(\d{2,10})\b", deliv))
            if cand_mids & deliv_mids:
                return "cited"

        deliv_stems = set(extract_focus_terms(deliv, max_terms=48))
        cand_stems = set(extract_focus_terms(cand, max_terms=32))
        overlap = deliv_stems & cand_stems

        # 1c. Explicitly opened via `memory_open` AND echoed by at least 1 content stem in reply
        if opened and len(overlap) >= 1:
            return "cited"

        # 2. Likely used: >= 2 distinct non-stopword concept stems overlap
        if len(overlap) >= 2:
            return "likely_used"

        # 2b. Multi-word quoted phrase from candidate reproduced verbatim in delivered reply
        norm_deliv = re.sub(r"\s+", " ", _norm(deliv))
        for qm in _QUOTE_RE.finditer(cand):
            phrase = re.sub(r"\s+", " ", _norm(qm.group(1))).strip()
            if len(phrase) >= 6 and " " in phrase and phrase in norm_deliv:
                return "likely_used"

        # 3. Single-word overlap -> strictly lexical_only (NO cooldown!)
        if len(overlap) == 1:
            return "lexical_only"
        return "unused"

    @classmethod
    def _is_text_actually_used(
        cls,
        candidate_text: str,
        delivered_text: str,
        *,
        key: str = "",
        opened: bool = False,
    ) -> bool:
        """Return True ONLY for `cited` or `likely_used` matches (NEVER single-word `lexical_only`)."""
        return cls._classify_usage_match(candidate_text, delivered_text, key=key, opened=opened) in ("cited", "likely_used")

    def mark_used(
        self,
        chat_id: int,
        result: Optional[AssociationResult] = None,
        *,
        self_lore_hits: Optional[Sequence[dict[str, Any]]] = None,
        delivered_text: Optional[str] = None,
        opened_refs: Optional[Sequence[Any]] = None,
        now: Optional[float] = None,
    ) -> dict[str, list[str]]:
        """v11.1 3-stage + 3-tier memory usage tracking (`surfaced` / `opened` / `actually_used`,
        separating `cited`, `likely_used`, and `lexical_only`).

        When `delivered_text` or `opened_refs` is supplied, ONLY `cited` and `likely_used` memories/lore
        are placed on reuse cooldown — single common-word `lexical_only` coincidences NEVER trigger cooldown!
        (When both are None, preserves legacy cooldown-all behavior for older callers.)
        """
        cid = int(chat_id)
        cur_ts = float(now if now is not None else time.time())
        cd = self._cooldowns.setdefault(cid, {})
        self._cooldowns.move_to_end(cid)
        while len(self._cooldowns) > self.max_chats:
            self._cooldowns.popitem(last=False)

        stats = self._usage_stats.setdefault(
            cid, {"surfaced": 0, "opened": 0, "actually_used": 0, "cited": 0, "likely_used": 0, "lexical_only": 0}
        )
        self._usage_stats.move_to_end(cid)
        while len(self._usage_stats) > self.max_chats:
            self._usage_stats.popitem(last=False)

        # Collect all surfaced candidates (key -> representative text)
        surfaced_map: dict[str, str] = {}
        if result is not None:
            kt = getattr(result, "key_texts", None) or {}
            for k in result.surfaced_keys:
                surfaced_map[k] = str(kt.get(k) or "")
            for sl in result.self_slugs:
                sk = f"self:{sl}"
                surfaced_map.setdefault(sk, str(kt.get(sk) or sl))
        for sl_row in (self_lore_hits or ()):
            slug = str(sl_row.get("slug") or "").strip()
            if slug.startswith("self_"):
                sk = f"self:{slug}"
                sl_txt = f"{sl_row.get('title') or ''} {sl_row.get('content') or ''}".strip()
                surfaced_map[sk] = sl_txt or surfaced_map.get(sk, slug)

        surfaced_keys = list(surfaced_map.keys())
        opened_ids: set[int] = set()
        for rr in (opened_refs or ()):
            digits = re.sub(r"[^0-9]", "", str(rr or ""))
            if digits.isdigit() and int(digits) > 0:
                opened_ids.add(int(digits))

        opened_keys: list[str] = []
        for k in surfaced_keys:
            if k.startswith("mem:") and k[4:].isdigit() and int(k[4:]) in opened_ids:
                opened_keys.append(k)
        opened_key_set = set(opened_keys)

        selective = (delivered_text is not None) or (opened_refs is not None)
        cited_keys: list[str] = []
        likely_keys: list[str] = []
        lexical_only_keys: list[str] = []
        used_keys: list[str] = []
        if not selective:
            # Legacy compatibility mode when caller didn't pass delivered_text/opened_refs
            used_keys = list(surfaced_keys)
            likely_keys = list(surfaced_keys)
        else:
            deliv = str(delivered_text or "").strip()
            for k, cand_txt in surfaced_map.items():
                tier = self._classify_usage_match(cand_txt, deliv, key=k, opened=(k in opened_key_set))
                if tier == "cited":
                    cited_keys.append(k)
                    used_keys.append(k)
                elif tier == "likely_used":
                    likely_keys.append(k)
                    used_keys.append(k)
                elif tier == "lexical_only":
                    lexical_only_keys.append(k)

        for k in used_keys:
            ttl = self.self_lore_cooldown_sec if k.startswith("self:") else self.assoc_cooldown_sec
            cd[k] = cur_ts + ttl

        stats["surfaced"] += len(surfaced_keys)
        stats["opened"] += len(opened_keys)
        stats["actually_used"] += len(used_keys)
        stats["cited"] = int(stats.get("cited") or 0) + len(cited_keys)
        stats["likely_used"] = int(stats.get("likely_used") or 0) + len(likely_keys)
        stats["lexical_only"] = int(stats.get("lexical_only") or 0) + len(lexical_only_keys)
        return {
            "surfaced": surfaced_keys,
            "opened": opened_keys,
            "actually_used": used_keys,
            "cited": cited_keys,
            "likely_used": likely_keys,
            "lexical_only": lexical_only_keys,
        }

    async def _weightiest_memories(self, memory_engine: Any, cid: int) -> list[tuple[dict[str, Any], str, set[str]]]:
        """Top 180 memories of the chat with their words. Read again when the chat's memory changes, or after 5 minutes:
        sorting thousands of rows for this took 37 ms of every turn. What is finally shown is read from the base anew."""
        rev = (memory_engine, memory_engine._fence_rev, memory_engine._corpus_revs.get(cid, 0))
        kept = self._weightiest.get(cid)
        if kept and kept[0] == rev and time.monotonic() - kept[1] < 300.0:
            return kept[2]
        cur = await memory_engine.ro_conn.execute(
            """SELECT id, family, kind, statement, associative_cues, salience, subject_user_id
               FROM memory_items
               WHERE scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
                 AND family IN ('atomic', 'situation', 'culture', 'experience')
               ORDER BY salience DESC, modified_at DESC LIMIT 180""",
            (cid,),
        )
        out = []
        for row in await cur.fetchall():
            it = dict(row)
            blob = _norm(f"{it.get('statement') or ''} {it.get('associative_cues') or ''}")
            out.append((it, blob, set(extract_focus_terms(blob, max_terms=24))))
        if len(self._weightiest) >= 16:
            self._weightiest.clear()
        self._weightiest[cid] = (rev, time.monotonic(), out)
        return out

    async def surface_associations(
        self,
        db: Any,
        memory_engine: Any,
        chat_id: int,
        *,
        trigger_text: str,
        recent_texts: Sequence[str] = (),
        sender_id: int = 0,
        already_shown_ids: Optional[set[int]] = None,
        already_shown_self_slugs: Optional[set[str]] = None,
        visible_msg_ids: Optional[set[int]] = None,
        include_self_lore: bool = True,
        toster_archive_path: str = "",
        max_items: int = 4,
        max_chars: int = 620,
        now: Optional[float] = None,
    ) -> AssociationResult:
        """Surface 0-4 vivid unconscious associations via focus + local dense + 1-2 hop graph/lore/episodes."""
        cid = int(chat_id)
        cur_ts = float(now if now is not None else time.time())
        shown_ids = set(already_shown_ids or set())
        shown_slugs = set(already_shown_self_slugs or set())
        vis_mids = {int(x) for x in (visible_msg_ids or ()) if int(x or 0) > 0}
        cooldowns = self._active_cooldown_map(cid, cur_ts)

        # Build weighted focus vector: current trigger (1.0) + decaying chat focus (0.55x) + recent tail (0.35x)
        weights: dict[str, float] = {}
        for t in extract_focus_terms(trigger_text, max_terms=10):
            weights[t] = max(weights.get(t, 0.0), 1.0)
        for t, w in self.get_active_focus(cid, now=cur_ts, limit=12):
            weights[t] = max(weights.get(t, 0.0), min(1.2, w * 0.55))
        for rt in list(recent_texts or [])[-4:]:
            for t in extract_focus_terms(rt, max_terms=6):
                weights[t] = max(weights.get(t, 0.0), 0.35)

        if not weights:
            return AssociationResult()

        ranked_terms = sorted(weights.items(), key=lambda kv: -kv[1])[:14]
        focus_terms = [t for t, _ in ranked_terms]
        # Scored candidates: (score, key, kind, text, self_slug, item_id)
        cands: list[tuple[float, str, str, str, str, int]] = []

        # --- Source 1: Memory Items + Local Semantic Dense + 1-2 hop Memory Graph spreading activation ---
        if memory_engine is not None:
            try:
                await memory_engine.ensure_schema()
                items_by_id: dict[int, dict[str, Any]] = {}
                direct_scores: dict[int, float] = {}
                for it, blob, blob_terms in await self._weightiest_memories(memory_engine, cid):
                    iid = int(it["id"])
                    items_by_id[iid] = it
                    sc = 0.0
                    hits = 0
                    for ft, fw in ranked_terms:
                        if ft in blob_terms or (len(ft) >= 4 and ft in blob):
                            sc += fw
                            hits += 1
                    if hits > 0:
                        fam_boost = 1.18 if (it.get("family") in ("culture", "situation") or it.get("kind") == "event") else 1.0
                        direct_scores[iid] = sc * fam_boost * (1.0 + 0.04 * int(it.get("salience") or 5))

                # Semantic local-dense lane (zero network, pure NumPy subword cosine -> surfaces parallels even when exact words differ!)
                dense_scores: dict[int, float] = {}
                if hasattr(memory_engine, "local_dense") and hasattr(memory_engine, "_ensure_local_dense_built"):
                    try:
                        await memory_engine._ensure_local_dense_built(cid)
                        dense_q = " ".join(filter(None, [trigger_text[:220], " ".join(focus_terms[:10])])).strip()
                        if dense_q:
                            el_set = set(items_by_id.keys()) - shown_ids
                            d_hits = await asyncio.to_thread(
                                memory_engine.local_dense.score_chat, cid, dense_q, el_set, 16
                            )
                            for d_iid, d_sim in d_hits:
                                if float(d_sim) >= 0.24:
                                    it_d = items_by_id.get(int(d_iid)) or {}
                                    fam_b = 1.18 if (it_d.get("family") in ("culture", "situation") or it_d.get("kind") == "event") else 1.0
                                    dense_scores[int(d_iid)] = float(d_sim) * 3.1 * fam_b
                    except Exception as _de:
                        log.debug("Association local_dense skipped: %s", _de)

                # 1-2 hop graph propagation from shown_ids, direct_scores, and strong dense_scores
                from .equations import EDGE_PRUNE_THRESHOLD, EDGE_WEIGHTS, decayed_edge_weight

                now_g = time.time()
                seed_pool = set(shown_ids) | set(direct_scores.keys()) | set(list(dense_scores.keys())[:8])
                graph_scores: dict[int, float] = {}
                if seed_pool:
                    ph = ",".join("?" for _ in seed_pool)
                    c_ed = await memory_engine.ro_conn.execute(
                        f"""SELECT src_version, dst_version, edge_type, weight, direction, created_at,
                                   COALESCE(NULLIF(last_used_at, 0), created_at) AS last_used_at,
                                   COALESCE(use_count, 0) AS use_count
                            FROM memory_edges
                            WHERE chat_id = ? AND active = 1 AND suppressed_by_admin = 0
                              AND (src_version IN ({ph}) OR dst_version IN ({ph}))
                            LIMIT 160""",
                        (cid, *seed_pool, *seed_pool),
                    )
                    hop1_seeds: set[int] = set()
                    for er in await c_ed.fetchall():
                        s_id, d_id = int(er["src_version"]), int(er["dst_version"])
                        et_1 = str(er["edge_type"] or "cooccurrence")
                        base_w1 = float(er["weight"] or EDGE_WEIGHTS.get(et_1, 0.35))
                        age_d1 = max(0.0, (now_g - float(er["last_used_at"] or er["created_at"] or now_g)) / 86400.0)
                        ew = decayed_edge_weight(base_w1, et_1, age_d1, int(er["use_count"] or 0))
                        if ew < EDGE_PRUNE_THRESHOLD:
                            continue
                        if s_id in seed_pool and d_id in items_by_id and d_id not in shown_ids:
                            base_act = max(direct_scores.get(s_id, 0.0), dense_scores.get(s_id, 0.0), 0.9)
                            val = base_act * ew * 0.80
                            if val > graph_scores.get(d_id, 0.0):
                                graph_scores[d_id] = val
                            if val >= 0.65:
                                hop1_seeds.add(d_id)
                        if er["direction"] == "symmetric" and d_id in seed_pool and s_id in items_by_id and s_id not in shown_ids:
                            base_act = max(direct_scores.get(d_id, 0.0), dense_scores.get(d_id, 0.0), 0.9)
                            val = base_act * ew * 0.80
                            if val > graph_scores.get(s_id, 0.0):
                                graph_scores[s_id] = val
                            if val >= 0.65:
                                hop1_seeds.add(s_id)
                    # Bounded 2nd hop from strongest 1-hop bridges (unexpected associative jump!)
                    hop2_pool = hop1_seeds - seed_pool
                    if hop2_pool:
                        ph2 = ",".join("?" for _ in hop2_pool)
                        c_ed2 = await memory_engine.ro_conn.execute(
                            f"""SELECT src_version, dst_version, edge_type, weight, direction, created_at,
                                       COALESCE(NULLIF(last_used_at, 0), created_at) AS last_used_at,
                                       COALESCE(use_count, 0) AS use_count
                                FROM memory_edges
                                WHERE chat_id = ? AND active = 1 AND suppressed_by_admin = 0
                                  AND (src_version IN ({ph2}) OR dst_version IN ({ph2}))
                                LIMIT 80""",
                            (cid, *hop2_pool, *hop2_pool),
                        )
                        for er2 in await c_ed2.fetchall():
                            s2, d2 = int(er2["src_version"]), int(er2["dst_version"])
                            et_2 = str(er2["edge_type"] or "cooccurrence")
                            base_w2 = float(er2["weight"] or EDGE_WEIGHTS.get(et_2, 0.35))
                            age_d2 = max(0.0, (now_g - float(er2["last_used_at"] or er2["created_at"] or now_g)) / 86400.0)
                            ew2 = decayed_edge_weight(base_w2, et_2, age_d2, int(er2["use_count"] or 0))
                            if ew2 < EDGE_PRUNE_THRESHOLD:
                                continue
                            if s2 in hop2_pool and d2 in items_by_id and d2 not in shown_ids and d2 not in seed_pool:
                                graph_scores[d2] = max(graph_scores.get(d2, 0.0), graph_scores.get(s2, 0.0) * ew2 * 0.68)
                            if er2["direction"] == "symmetric" and d2 in hop2_pool and s2 in items_by_id and s2 not in shown_ids and s2 not in seed_pool:
                                graph_scores[s2] = max(graph_scores.get(s2, 0.0), graph_scores.get(d2, 0.0) * ew2 * 0.68)

                scored: list[tuple[float, int, str]] = []
                for iid, it in items_by_id.items():
                    if iid in shown_ids:
                        continue
                    k = f"mem:{iid}"
                    if k in cooldowns:
                        continue
                    d_sc = direct_scores.get(iid, 0.0)
                    sem_sc = dense_scores.get(iid, 0.0)
                    g_sc = graph_scores.get(iid, 0.0)
                    sc = max(d_sc, sem_sc, g_sc)
                    if d_sc > 0 and (sem_sc > 0 or g_sc > 0):
                        sc = d_sc + 0.35 * max(sem_sc, g_sc)
                    elif sem_sc > 0 and g_sc > 0:
                        sc = sem_sc + 0.35 * g_sc
                    if sc >= 0.72:
                        fam_i = str(it.get("family") or "")
                        knd_i = str(it.get("kind") or "")
                        if fam_i == "culture" or knd_i == "meme":
                            tag = "мем чата"
                        elif fam_i == "situation" or knd_i == "event":
                            tag = "история чата"
                        elif iid in graph_scores and d_sc == 0:
                            tag = "связь памяти"
                        elif sem_sc > 0 and d_sc == 0:
                            tag = "похожий случай"
                        else:
                            tag = "вспомнилось из чата"
                        scored.append((sc, iid, tag))
                if scored:
                    c_now = await memory_engine.ro_conn.execute(
                        f"""SELECT id, statement FROM memory_items WHERE id IN ({",".join("?" for _ in scored)})
                            AND status IN ('active', 'cooling') AND superseded_by_id IS NULL""",
                        [iid for _, iid, _ in scored],
                    )
                    now_says = {int(r["id"]): r["statement"] for r in await c_now.fetchall()}
                    for sc, iid, tag in scored:
                        stmt = re.sub(r"\s+", " ", str(now_says.get(iid) or "")).strip()[:150]
                        if stmt:
                            cands.append((sc, f"mem:{iid}", "memory", f"• ({tag}) {stmt}", "", iid))
            except Exception as e:
                log.debug("Association memory/graph scan skipped: %s", e)

            # --- Source 2: Relationship episodes overlapping focus (plus subtle speaker flashback) ---
            try:
                cutoffs_by_uid: dict[int, float] = {}
                try:
                    cur_cf = await memory_engine.ro_conn.execute(
                        "SELECT user_id, MAX(cutoff_ts) AS mc FROM memory_erasure_fences WHERE chat_id IN (0, ?) GROUP BY user_id",
                        (cid,),
                    )
                    for cr in await cur_cf.fetchall():
                        cutoffs_by_uid[int(cr["user_id"])] = float(cr["mc"] or 0.0)
                except Exception:
                    pass
                # v13 Pair-First episode scan: load current speaker's accepted episodes FIRST so quiet older
                # shared stories with this person are NEVER drowned out by loud chat-wide activity!
                ep_rows: list[dict[str, Any]] = []
                seen_ep_ids: set[int] = set()
                if int(sender_id or 0) > 0:
                    cur_ep_sp = await memory_engine.ro_conn.execute(
                        """SELECT id, user_id, kind, summary, msg_id, salience, created_at,
                                  slavik_action, human_reaction, unresolved_note, author
                           FROM relationship_events
                           WHERE chat_id = ? AND user_id = ? AND status = 'accepted'
                           ORDER BY CASE WHEN author = 'legacy' THEN 1 ELSE 0 END, created_at DESC LIMIT 15""",
                        (cid, int(sender_id)),
                    )
                    for r_sp in await cur_ep_sp.fetchall():
                        ep_rows.append(dict(r_sp))
                        seen_ep_ids.add(int(r_sp["id"]))
                cur_ep = await memory_engine.ro_conn.execute(
                    """SELECT id, user_id, kind, summary, msg_id, salience, created_at,
                              slavik_action, human_reaction, unresolved_note, author
                       FROM relationship_events
                       WHERE chat_id = ? AND status = 'accepted'
                       ORDER BY CASE WHEN author = 'legacy' THEN 1 ELSE 0 END, salience DESC, created_at DESC LIMIT 30""",
                    (cid,),
                )
                for r_ch in await cur_ep.fetchall():
                    if int(r_ch["id"]) not in seen_ep_ids:
                        ep_rows.append(dict(r_ch))
                speaker_best_ep: Optional[tuple[float, str, str]] = None
                for ep in ep_rows:
                    ep_id = int(ep["id"])
                    k = f"rel:{ep_id}"
                    if k in cooldowns:
                        continue
                    ep_uid = int(ep["user_id"] or 0)
                    ep_cut = cutoffs_by_uid.get(ep_uid)
                    if ep_cut is not None and float(ep["created_at"] or 0.0) <= ep_cut:
                        continue
                    is_cur_sp = int(sender_id or 0) > 0 and ep_uid == int(sender_id or 0)
                    ep_txt = _norm(str(ep["summary"] or ""))
                    ep_terms = set(extract_focus_terms(ep_txt, max_terms=16))
                    sc = 0.0
                    for ft, fw in ranked_terms:
                        if ft in ep_terms or (len(ft) >= 4 and ft in ep_txt):
                            sc += fw
                    if sc > 0 and is_cur_sp:
                        sc *= 1.30
                    mid = int(ep["msg_id"] or 0)
                    if mid > 0 and mid in vis_mids:
                        continue
                    s_clean = re.sub(r"\s+", " ", str(ep["summary"] or "")).strip()[:135]
                    tail = f" (#{mid})" if mid > 0 else ""
                    if sc >= 0.85 and s_clean:
                        cands.append((sc, k, "episode", f"• (эпизод) {s_clean}{tail}", "", 0))
                    elif is_cur_sp and s_clean and int(ep["salience"] or 0) >= 7:
                        # High-salience shared story with the current speaker can surface as a light callback
                        fb_sc = 0.78 + 0.03 * int(ep["salience"] or 7)
                        if speaker_best_ep is None or fb_sc > speaker_best_ep[0]:
                            speaker_best_ep = (fb_sc, k, f"• (помнишь про собеседника) {s_clean}{tail}")
                if speaker_best_ep is not None and not any(c[2] == "episode" for c in cands):
                    cands.append((speaker_best_ep[0], speaker_best_ep[1], "episode", speaker_best_ep[2], "", 0))
            except Exception as e:
                log.debug("Association relationship scan skipped: %s", e)

        # --- Source 3: Secondary associative self_* lore (only for Slavik persona; strictly respecting cooldown) ---
        if include_self_lore and db is not None and hasattr(db, "search_lore"):
            try:
                skip_slugs = shown_slugs | self.get_cooldown_self_slugs(cid, now=cur_ts)
                focus_q = " ".join(focus_terms[:10])
                sl_hits = await db.search_lore(
                    focus_q,
                    limit=2,
                    chat_id=cid,
                    kind="self",
                    focus_text=trigger_text,
                    cooldown_slugs=skip_slugs,
                )
                for sr in sl_hits[:1]:
                    slug = str(sr.get("slug") or "").strip()
                    if not slug or slug in skip_slugs:
                        continue
                    content = re.sub(r"\s+", " ", str(sr.get("content") or "")).strip()[:150]
                    title = str(sr.get("title") or "").strip()[:36]
                    if content:
                        cands.append((1.15, f"self:{slug}", "self_lore", f"• (из своего опыта · {title}) {content}", slug, 0))
            except Exception as e:
                log.debug("Association self_lore scan skipped: %s", e)

        # --- Source 4: Optional local FTS5 flashback from Toster show archive (ONLY in Toster/Svetomafia chats!) ---
        if toster_archive_path and len(focus_terms) >= 1:
            try:
                from ..tool_domains.toster_archive import TosterArchive
                arch = TosterArchive.get(toster_archive_path)
                if arch.available():
                    ta_q = " ".join(focus_terms[:6])
                    ta_res = await asyncio.wait_for(
                        asyncio.to_thread(arch.search, ta_q, None, limit=2),
                        timeout=0.35,
                    )
                    for hit in (ta_res.get("results") or [])[:1]:
                        link_t = str(hit.get("link") or "").strip()
                        v_title = str(hit.get("video") or "").strip()[:45]
                        at_t = str(hit.get("at") or "").strip()[:12]
                        tk = f"toster:{link_t or v_title}:{at_t}"
                        if tk in cooldowns:
                            continue
                        raw_line = str(hit.get("line") or hit.get("text") or "").strip()
                        quote_t = re.sub(r"\s+", " ", raw_line).strip()[:135]
                        if quote_t and len(quote_t) >= 16:
                            lbl = f"{v_title} · {at_t}".strip(" ·") if v_title else at_t
                            head = f"из шоу Тостера ({lbl})" if lbl else "из шоу Тостера"
                            cands.append((0.92, tk, "toster_archive", f"• ({head}) {quote_t}", "", 0))
            except Exception as _tae:
                log.debug("Association toster_archive scan skipped: %s", _tae)

        # --- Source 5: Cross-domain associative bridge from Slavik's self_evolution (curiosity / tastes / community notes) ---
        if include_self_lore and db is not None and len(focus_terms) >= 1:
            try:
                from .evolution import list_curiosity_bookmarks
                evo_marks = await list_curiosity_bookmarks(db, chat_id=cid, limit=6)
                for evm in evo_marks:
                    ev_key = f"evo:{int(evm.get('id') or 0)}"
                    if ev_key in cooldowns:
                        continue
                    ev_txt = _norm(f"{evm.get('topic') or ''} {evm.get('statement') or ''}")
                    ev_terms = set(extract_focus_terms(ev_txt, max_terms=14))
                    ev_sc = 0.0
                    for ft, fw in ranked_terms:
                        if ft in ev_terms or (len(ft) >= 4 and ft in ev_txt):
                            ev_sc += fw
                    # Cross-domain bridge: even a subtle conceptual spark (1 shared focus term) can surface a curiosity note
                    if ev_sc >= 0.75:
                        cat_e = str(evm.get("category") or "curiosity")
                        top_e = str(evm.get("topic") or "").strip()[:36]
                        st_e = re.sub(r"\s+", " ", str(evm.get("statement") or "")).strip()[:135]
                        if st_e:
                            cands.append((
                                min(1.35, ev_sc + 0.15),
                                ev_key,
                                "self_evolution",
                                f"• (параллель из твоего опыта · {cat_e}: {top_e}) {st_e}",
                                "",
                                0,
                            ))
            except Exception as _eve:
                log.debug("Association self_evolution scan skipped: %s", _eve)

        if not cands:
            return AssociationResult(focus_terms=focus_terms[:8])

        cands.sort(key=lambda x: -x[0])
        chosen_lines: list[str] = []
        chosen_keys: list[str] = []
        chosen_slugs: list[str] = []
        chosen_ids: list[int] = []
        chosen_key_texts: dict[str, str] = {}
        used_chars = 0
        for _, key, _, line, slug, iid in cands:
            if len(chosen_lines) >= max(1, int(max_items)):
                break
            if used_chars + len(line) + 1 > max_chars and chosen_lines:
                break
            chosen_lines.append(line)
            chosen_keys.append(key)
            chosen_key_texts[key] = line
            if slug:
                chosen_slugs.append(slug)
            if iid > 0:
                chosen_ids.append(iid)
            used_chars += len(line) + 1

        return AssociationResult(
            block_text="\n".join(chosen_lines),
            surfaced_keys=chosen_keys,
            self_slugs=chosen_slugs,
            item_ids=chosen_ids,
            focus_terms=focus_terms[:8],
            key_texts=chosen_key_texts,
        )
