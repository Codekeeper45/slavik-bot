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
        # chat_id -> {term: (weight, last_ts)}
        self._focus: "OrderedDict[int, dict[str, tuple[float, float]]]" = OrderedDict()
        # chat_id -> {cooldown_key: until_ts}
        self._cooldowns: "OrderedDict[int, dict[str, float]]" = OrderedDict()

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

    def mark_used(
        self,
        chat_id: int,
        result: Optional[AssociationResult] = None,
        *,
        self_lore_hits: Optional[Sequence[dict[str, Any]]] = None,
        now: Optional[float] = None,
    ) -> None:
        """Apply per-chat cooldown ONLY after Slavik actually replies (prevents repeating the same story)."""
        cid = int(chat_id)
        cur_ts = float(now if now is not None else time.time())
        cd = self._cooldowns.setdefault(cid, {})
        self._cooldowns.move_to_end(cid)
        while len(self._cooldowns) > self.max_chats:
            self._cooldowns.popitem(last=False)
        if result is not None:
            for k in result.surfaced_keys:
                ttl = self.self_lore_cooldown_sec if k.startswith("self:") else self.assoc_cooldown_sec
                cd[k] = cur_ts + ttl
            for sl in result.self_slugs:
                cd[f"self:{sl}"] = cur_ts + self.self_lore_cooldown_sec
        for sl_row in (self_lore_hits or ()):
            slug = str(sl_row.get("slug") or "").strip()
            if slug.startswith("self_"):
                cd[f"self:{slug}"] = cur_ts + self.self_lore_cooldown_sec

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
        max_items: int = 3,
        max_chars: int = 420,
        now: Optional[float] = None,
    ) -> AssociationResult:
        """Surface 0-3 subtle unconscious associations via focus + 1-2 hop graph/lore/episode activation."""
        cid = int(chat_id)
        cur_ts = float(now if now is not None else time.time())
        shown_ids = set(already_shown_ids or set())
        shown_slugs = set(already_shown_self_slugs or set())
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

        # --- Source 1: Memory Items + 1-hop Memory Graph spreading activation ---
        if memory_engine is not None:
            try:
                await memory_engine.ensure_schema()
                cur = await memory_engine.ro_conn.execute(
                    """SELECT id, family, kind, statement, associative_cues, salience, subject_user_id
                       FROM memory_items
                       WHERE scope_chat_id = ? AND status = 'active' AND superseded_by_id IS NULL
                         AND family IN ('atomic', 'situation', 'culture', 'experience')
                       ORDER BY salience DESC, modified_at DESC LIMIT 120""",
                    (cid,),
                )
                items_by_id: dict[int, dict[str, Any]] = {}
                direct_scores: dict[int, float] = {}
                for r in await cur.fetchall():
                    it = dict(r)
                    iid = int(it["id"])
                    items_by_id[iid] = it
                    blob = _norm(f"{it.get('statement') or ''} {it.get('associative_cues') or ''}")
                    blob_terms = set(extract_focus_terms(blob, max_terms=24))
                    sc = 0.0
                    hits = 0
                    for ft, fw in ranked_terms:
                        if ft in blob_terms or (len(ft) >= 4 and ft in blob):
                            sc += fw
                            hits += 1
                    if hits > 0:
                        direct_scores[iid] = sc * (1.0 + 0.04 * int(it.get("salience") or 5))

                # 1-hop graph propagation from both already_shown_ids and direct_scores
                seed_pool = set(shown_ids) | set(direct_scores.keys())
                graph_scores: dict[int, float] = {}
                if seed_pool:
                    ph = ",".join("?" for _ in seed_pool)
                    c_ed = await memory_engine.ro_conn.execute(
                        f"""SELECT src_version, dst_version, weight, direction
                            FROM memory_edges
                            WHERE chat_id = ? AND active = 1 AND suppressed_by_admin = 0
                              AND (src_version IN ({ph}) OR dst_version IN ({ph}))
                            LIMIT 120""",
                        (cid, *seed_pool, *seed_pool),
                    )
                    for er in await c_ed.fetchall():
                        s_id, d_id = int(er["src_version"]), int(er["dst_version"])
                        ew = float(er["weight"] or 0.35)
                        if s_id in seed_pool and d_id in items_by_id and d_id not in shown_ids:
                            base_act = direct_scores.get(s_id, 0.9)
                            graph_scores[d_id] = max(graph_scores.get(d_id, 0.0), base_act * ew * 0.78)
                        if er["direction"] == "symmetric" and d_id in seed_pool and s_id in items_by_id and s_id not in shown_ids:
                            base_act = direct_scores.get(d_id, 0.9)
                            graph_scores[s_id] = max(graph_scores.get(s_id, 0.0), base_act * ew * 0.78)

                for iid, it in items_by_id.items():
                    if iid in shown_ids:
                        continue
                    k = f"mem:{iid}"
                    if k in cooldowns:
                        continue
                    sc = max(direct_scores.get(iid, 0.0), graph_scores.get(iid, 0.0))
                    if direct_scores.get(iid, 0.0) > 0 and graph_scores.get(iid, 0.0) > 0:
                        sc = direct_scores[iid] + 0.4 * graph_scores[iid]
                    if sc >= 0.75:
                        stmt = re.sub(r"\s+", " ", str(it.get("statement") or "")).strip()[:130]
                        if stmt:
                            tag = "связь памяти" if iid in graph_scores and iid not in direct_scores else "вспомнилось из чата"
                            cands.append((sc, k, "memory", f"• ({tag}) {stmt}", "", iid))
            except Exception as e:
                log.debug("Association memory/graph scan skipped: %s", e)

            # --- Source 2: Relationship episodes overlapping focus ---
            try:
                cutoff = await memory_engine.get_erasure_cutoff(cid, int(sender_id or 0)) if int(sender_id or 0) > 0 else None
                cur_ep = await memory_engine.ro_conn.execute(
                    """SELECT id, user_id, kind, summary, msg_id, salience, created_at
                       FROM relationship_events
                       WHERE chat_id = ?
                       ORDER BY created_at DESC LIMIT 30""",
                    (cid,),
                )
                for ep in await cur_ep.fetchall():
                    ep_id = int(ep["id"])
                    k = f"rel:{ep_id}"
                    if k in cooldowns:
                        continue
                    if int(ep["user_id"]) == int(sender_id or 0) and cutoff is not None and float(ep["created_at"] or 0.0) <= cutoff:
                        continue
                    ep_txt = _norm(str(ep["summary"] or ""))
                    ep_terms = set(extract_focus_terms(ep_txt, max_terms=16))
                    sc = 0.0
                    for ft, fw in ranked_terms:
                        if ft in ep_terms or (len(ft) >= 4 and ft in ep_txt):
                            sc += fw
                    if sc > 0 and int(ep["user_id"]) == int(sender_id or 0):
                        sc *= 1.25
                    if sc >= 0.9:
                        mid = int(ep["msg_id"] or 0)
                        s_clean = re.sub(r"\s+", " ", str(ep["summary"] or "")).strip()[:120]
                        tail = f" (#{mid})" if mid > 0 else ""
                        cands.append((sc, k, "episode", f"• (эпизод) {s_clean}{tail}", "", 0))
            except Exception as e:
                log.debug("Association relationship scan skipped: %s", e)

        # --- Source 3: Secondary associative self_* lore (strictly respecting cooldown & already_shown) ---
        if db is not None and hasattr(db, "search_lore"):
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
                    content = re.sub(r"\s+", " ", str(sr.get("content") or "")).strip()[:145]
                    title = str(sr.get("title") or "").strip()[:36]
                    if content:
                        cands.append((1.15, f"self:{slug}", "self_lore", f"• (из своего опыта · {title}) {content}", slug, 0))
            except Exception as e:
                log.debug("Association self_lore scan skipped: %s", e)

        if not cands:
            return AssociationResult(focus_terms=focus_terms[:8])

        cands.sort(key=lambda x: -x[0])
        chosen_lines: list[str] = []
        chosen_keys: list[str] = []
        chosen_slugs: list[str] = []
        chosen_ids: list[int] = []
        used_chars = 0
        for _, key, _, line, slug, iid in cands:
            if len(chosen_lines) >= max(1, int(max_items)):
                break
            if used_chars + len(line) + 1 > max_chars and chosen_lines:
                break
            chosen_lines.append(line)
            chosen_keys.append(key)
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
        )
