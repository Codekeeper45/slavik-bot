"""Single-Authority Cognitive Memory 3.0 Engine (L0–L3 + System 1 + System 2 + Graph + Policy).

All memory reads/writes/edits/supersedes/forgets from the bot, commands, tools, and Admin Panel 2.0
MUST pass through `MemoryEngine` — zero shadow copies, zero drift.
"""
from __future__ import annotations

import asyncio
from contextlib import nullcontext
import hashlib
import json
import logging
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import aiosqlite

from .equations import (
    AuthorityTier,
    EDGE_PRUNE_THRESHOLD,
    EDGE_WEIGHTS,
    GraphEdge,
    GraphHit,
    SlotCandidate,
    admit_candidate,
    assign_tier,
    beta_evidence_score,
    bounded_max_path_beam,
    compute_chat_overlap,
    compute_heat,
    compute_story_continuity_score,
    conformal_p_value,
    decayed_edge_weight,
    next_situation_stage,
    rrf_rank_key,
    score_relationship_event,
    select_slot_winner,
)
from .local_dense import LocalStaticDenseIndex
from . import maintenance as _maint
from . import relationships as _rel
from .relationships import compute_relationship_stage
from .schema import LEGACY_MEMORY_TABLES, MEMORY3_DDL, ensure_source_schema, source_revision, save_story_state
from ..db_core import open_connection
from ..telemetry import emit_event

log = logging.getLogger("slavik.memory3")

_TOKEN_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}")
_DEFAULT_POLICY: dict[str, Any] = {
    "mode": "pro",  # legacy | lite | pro | ultra
    "l1_char_budget": 1600,
    "l2_char_budget": 950,
    "l3_portrait_char_budget": 2200,
    "l3_culture_char_budget": 1450,
    "l2_index_char_budget": 1300,
    "open_loops_char_budget": 400,
    "alpha": 0.005,
    "system1_deadline_ms": 50,
    "snapshot_interval_hours": 6,
    "enable_graph": True,
    "enable_local_dense": True,
    # Strided 50-message dialogue sliding window (KV-cache friendly!)
    "dialogue_window_size": 50,
    "dialogue_window_stride": 16,
    "dialogue_window_char_budget": 42000,
    # Overlap-gated cross-chat federation (strictly non-DM, bilateral, non-transitive)
    "federation_mode": "auto_overlap",  # isolated | manual_only | auto_overlap
    "federation_min_shared": 3,
    "federation_min_active_each": 3,
    "federation_min_overlap": 0.50,
    "federation_min_jaccard": 0.15,
    "federation_window_days": 60,
    "federation_max_peers": 6,
}

# Rare domain-specific held-out null probes for Eq. 1 conformal calibration.
# Avoids everyday Russian words (e.g. баклажаны/бумага/фильтр/монета/пингвин) that appear in real chats!
_NULL_QUERY_SEED_PHRASES: tuple[str, ...] = (
    "халькопирит пирротин габбро",
    "трилобит кембрийский сланец",
    "гидропоника орхидея сфагнум",
    "синхрофазотрон ускоритель мюон",
    "астролябия секстант пеленгация",
    "палеонтология аммонит юрский",
    "виолончель арпеджио партитура",
    "спектроскопия дифракция призма",
    "гляциология морена фирн",
    "нумизматика тетрадрахма статер",
    "спелеология сталактит карстовый",
    "термодинамика энтропия энтальпия",
    "кристаллография дислокация симметрия",
    "тектоника литосфера субдукция",
    "стратиграфия палеозой девонский",
    "петрография базальт андезит",
    "ихтиология латимерия целокант",
    "бриология печёночник гаметофит",
    "геральдика блазонирование тинктура",
    "сфрагистика булла матрица",
    "дендрохронология камбий флоэма",
    "палинология спорополленин экзина",
    "лимнология гиполимнион термоклин",
    "картография локсодромия ортодромия",
    "малакология наутилус цефалопод",
    "энтомология жесткокрылые надкрылья",
    "орнитология маховые рулевые",
    "гистология эндотелий паренхима",
    "фонология аллофон супрасегментный",
    "метрика гекзаметр цезура",
)


def _norm_fts_text(s: str) -> str:
    """Normalize Cyrillic ё/Ё -> е/Е for SQLite FTS5 unicode61(remove_diacritics 0) parity with query terms."""
    return str(s or "").replace("ё", "е").replace("Ё", "Е")


def _norm_alias(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower().replace("ё", "е").lstrip("@"))


def _same_statement(a: str, b: str) -> bool:
    """Exact normalized match within a scoped bucket: ignores only case, ё/е, whitespace, and punctuation.
    Strictly preserves every word (including 'не') and every number ('18' vs '19')."""
    na = re.sub(r"\s+", " ", re.sub(r"[^\w\s+±−-]+", " ", str(a or "").lower().replace("ё", "е"))).strip()
    nb = re.sub(r"\s+", " ", re.sub(r"[^\w\s+±−-]+", " ", str(b or "").lower().replace("ё", "е"))).strip()
    return bool(na) and na == nb


_NEG_TOKENS = frozenset({"не", "ни", "нет", "никогда", "без", "запрещено", "нельзя", "not", "never", "no"})
_STOP_TOKENS = frozenset({
    "и", "в", "во", "на", "по", "с", "со", "к", "ко", "от", "до", "из", "за", "про", "при", "для", "или", "а", "но",
    "что", "как", "это", "то", "же", "ли", "бы", "если", "когда", "чтобы", "чтоб", "все", "всё", "свой", "свои",
    "своих", "тут", "там", "уже", "еще", "ещё", "так", "очень", "просто", "лишь", "только", "ситуация", "обобщение",
})


def _experience_content_stems(s: str) -> tuple[set[str], bool]:
    norm = re.sub(r"[^\w\s]+", " ", str(s or "").lower().replace("ё", "е"))
    toks = [t for t in norm.split() if len(t) >= 2]
    has_neg = any(t in _NEG_TOKENS for t in toks)
    stems = {t[:6] for t in toks if len(t) >= 3 and t not in _STOP_TOKENS and t not in _NEG_TOKENS}
    return stems, has_neg


def _similar_experience_statement(a: str, b: str) -> bool:
    """Lightweight paraphrase deduplication for experience lessons: requires same polarity, identical number sets, and Jaccard >= 0.68 on >= 4 stems."""
    if _same_statement(a, b):
        return True
    if set(re.findall(r"\d+", str(a or ""))) != set(re.findall(r"\d+", str(b or ""))):
        return False
    sa, na = _experience_content_stems(a)
    sb, nb = _experience_content_stems(b)
    if na != nb or len(sa) < 4 or len(sb) < 4:
        return False
    inter = len(sa & sb)
    union = len(sa | sb)
    return union > 0 and (inter / union) >= 0.68


_CODE_EXP_STMT_RE = re.compile(
    r"(?:python_repl|matplotlib|keyerror|dataframe|traceback|seaborn|pillow|\bplt\.|\bdf\[|агрегаци|рендер\w*\s+график)",
    re.I,
)
_CODE_QUERY_RE = re.compile(
    r"(?:код|скрипт|python|питон|график|диаграм|таблиц|чарт|рендер|ошибк|баг|трейс|статистик|аналитик|matplotlib|sql|файл|csv|json|pdf|репл|repl|датафрейм|инфографик)",
    re.I,
)


def _scope_token(chat_id: int) -> str:
    cid = int(chat_id)
    return f"scope_chat_{abs(cid)}_{'n' if cid < 0 else 'p'}"


_RU_CASE_SUFFIX_RE = re.compile(
    r"(?:ами|ями|ому|ему|ого|его|ыми|ими|ою|ею|ах|ях|ом|ем|ым|им|ой|ей|ую|юю|ов|ев|ий|ый|ая|яя|ое|ее|ые|ие|а|я|у|ю|ы|и|е|о|ь|й)$"
)
_FORWARD_ENVELOPE_RE = re.compile(
    r"^\s*\[(?:переслано\s*\([^\]]{0,320}\)|ответ\s+на\s+#\d+)\]\s*",
    re.I,
)
_URL_TOKEN_RE = re.compile(r"https?://\S+|(?:t\.me|telegram\.me)/\S+", re.I)
_FTS_STOPWORDS = frozenset({
    # Telegram/forward metadata boilerplate that polluted BM25 on forwarded posts (v34.0)
    "переслано", "переслал", "переслала", "оригинал", "цитата", "канала", "канал",
    "просм", "просмотров", "репост", "ответ", "сообщение", "http", "https", "www", "com", "org",
    "славик", "славика", "славику", "славиком", "слав", "slavik",
    # High-frequency Russian function words that waste the max_terms FTS budget
    "из", "от", "на", "по", "за", "до", "для", "при", "под", "про", "над", "без", "через", "между",
    "как", "что", "чем", "это", "этот", "эта", "эти", "этого", "этом", "вот", "так", "уже", "еще",
    "или", "чтобы", "чтоб", "если", "когда", "где", "тут", "там", "сюда", "туда", "здесь",
    "меня", "тебя", "мне", "тебе", "его", "ее", "их", "они", "мы", "вы", "ты", "он", "она", "оно",
    "было", "был", "была", "были", "будет", "будут", "есть", "нет", "да", "но", "же", "бы", "ли",
    "только", "просто", "вообще", "типа", "короче", "очень", "тоже", "даже", "теперь", "потом", "пока",
    "надо", "нужно", "можно", "все", "всё", "вся", "весь", "всех", "всем", "сам", "сама", "сами",
})


def clean_recall_query(query: str) -> str:
    """Strip Telegram envelopes without rewriting user references or URLs."""
    s = _FORWARD_ENVELOPE_RE.sub("", str(query or ""))
    return re.sub(r"(?<!\S)(?:\[#\d+\]|#\d{5,}\b)", " ", s).strip()


def _fts_content_terms(query: str, max_terms: int = 14) -> list[str]:
    low = clean_recall_query(query).lower().replace("ё", "е")
    # URLs are single quoted FTS phrases, never a bag of domain fragments.
    urls = _URL_TOKEN_RE.findall(low)
    plain = _URL_TOKEN_RE.sub(" ", low)
    names = re.findall(r'[«"]([^»"\n]+)[»"]', plain)
    toks = re.findall(r"[a-zа-я0-9]{2,}|\b\d\b", plain)
    filtered = [t for t in toks if t not in _FTS_STOPWORDS]
    use_toks = urls + names + (filtered or toks)
    seen: list[str] = []
    for t in use_toks:
        if t not in seen:
            seen.append(t)
        if t not in urls and t not in names and len(t) >= 5 and any("а" <= ch <= "я" for ch in t):
            st = _RU_CASE_SUFFIX_RE.sub("", t)
            if len(st) >= 4 and st != t and st not in _FTS_STOPWORDS and st not in seen:
                seen.append(st)
        if len(seen) >= max_terms:
            break
    return seen[:max_terms]


def _dedup_admitted_facts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep distinct evidence, even when the wording is identical."""
    fields = ("family", "kind", "scope_chat_id", "source_chat_id", "subject_user_id", "origin_chat_id",
              "visibility_scope", "share_scope", "authority_tier",
              "series_id", "version_num", "authored_at", "author_id", "speaker_user_id", "source_msg_id", "statement")
    seen = set()
    kept = []
    for item in facts:
        key = tuple(item.get(k) for k in fields) + (str(item.get("provenance")),)
        if key not in seen:
            kept.append(item)
            seen.add(key)
    return kept


def _build_scoped_fts_match(chat_id: int, query: str) -> str:
    return _build_multi_scope_fts_match([int(chat_id)], query)


def _build_multi_scope_fts_match(chat_ids: Sequence[int], query: str) -> str:
    terms = _fts_content_terms(query)
    if not terms:
        return ""
    uniq_scopes = list(dict.fromkeys(_scope_token(int(c)) for c in chat_ids))
    if not uniq_scopes:
        return ""
    scope_expr = (
        f"scope:{uniq_scopes[0]}"
        if len(uniq_scopes) == 1
        else f"scope:({' OR '.join(uniq_scopes)})"
    )
    or_terms = " OR ".join('"' + t.replace('"', '""') + '"*' for t in terms)
    return f"{scope_expr} AND ({or_terms})"


class VersionConflictError(RuntimeError):
    """Raised when optimistic concurrency `expected_version` fails (mapped to HTTP 409 Conflict)."""

    def __init__(self, message: str, *, current_item: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.current_item = current_item or {}


STORY_KINDS = ("open_loop", "storyline")


@dataclass(frozen=True, slots=True)
class EligibleBundle:
    revision: int
    fence_revision: int
    items: dict[int, dict[str, Any]]
    by_subject: dict[int, list[int]]
    local_loops: list[int]
    stories_by_user: Mapping[int, tuple[int, ...]]
    skill_routes: tuple[dict[str, Any], ...] = ()

    def __iter__(self):
        return iter((self.items, self.by_subject, self.local_loops))

    def __getitem__(self, index):
        return (self.items, self.by_subject, self.local_loops)[index]


def _story_index(items, cid):
    by_user = {}
    for iid, row in items.items():
        if (row["scope_chat_id"] != cid or row["kind"] not in STORY_KINDS
                or row["status"] != "active" or row["story_state"] != "open"):
            continue
        for uid in {row["subject_user_id"], *row.get("_participants", ())}:
            if uid > 0:
                by_user.setdefault(uid, set()).add(iid)
    # A participant sees the derived version when both ends are eligible for them.
    result = {}
    for uid, ids in by_user.items():
        parents = {pid for iid in ids for pid in items[iid].get("_parents", ())}
        result[uid] = tuple(sorted(ids - parents))
    return result


async def _load_story_links(conn, items):
    ids = [i for i, row in items.items() if row["kind"] in STORY_KINDS]
    if not ids:
        return
    links = await conn.execute("""WITH stories AS (SELECT value FROM json_each(?))
        SELECT item_version_id, user_id, '_participants' FROM memory_item_people
        WHERE item_version_id IN stories AND role IN ('subject','participant')
        UNION ALL SELECT derived_version_id,parent_version_id,'_parents' FROM memory_derivations
        WHERE derived_version_id IN stories ORDER BY 1,2""", (json.dumps(ids),))
    for iid, key, field_name in await links.fetchall():
        items[iid].setdefault(field_name, []).append(key)


@dataclass
class ContinuityView:
    ingress_facts: dict[str, Any] = field(default_factory=dict)
    stories: list[dict[str, Any]] = field(default_factory=list)
    dynamic_note: str = ""
    episodes: list[dict[str, Any]] = field(default_factory=list)


def build_continuity_view(bundle, sender_id, *, now_ts, ingress_facts=None, portrait=None, episodes=()):
    facts = ingress_facts or {}
    numeric = {k: facts[k] for k in ("msg_seq", "gap_before_series_sec", "truncated")
               if isinstance(facts.get(k), (int, float))}
    if isinstance(facts.get("msg_ids"), (list, tuple)):
        numeric["msg_ids"] = [i for i in facts["msg_ids"] if type(i) is int]
    ranked = []
    for iid in bundle.stories_by_user.get(sender_id, ()):
        row = bundle.items[iid]
        score = compute_story_continuity_score(
            now_ts=now_ts, kind=row["kind"], salience=row["salience"],
            last_activity_at=row["last_activity_at"], last_verified_use_at=row["last_verified_use_at"],
            verified_uses=row["verified_use_count"])
        ranked.append((score, row["last_activity_at"], iid))
    stories = []
    for score, _, iid in sorted(ranked, reverse=True)[:3]:
        row = bundle.items[iid]
        ref = ("O-" if row["kind"] == "open_loop" else "S-") + str(iid)
        stories.append(dict(id=iid, ref=ref, version_num=row["version_num"], statement=row["statement"],
                            story_state=row["story_state"], last_activity_at=row["last_activity_at"],
                            kind=row["kind"], continuity_score=score))
    p = portrait or {}
    note = "" if p.get("is_federated") else str(p.get("dynamic_note") or "")
    return ContinuityView(numeric, stories, note, list(episodes[:2]))


@dataclass
class System1Result:
    chat_id: int
    query: str
    mode: str
    elapsed_ms: float
    timed_out: bool = False
    facts_situations: list[dict[str, Any]] = field(default_factory=list)
    portraits: list[dict[str, Any]] = field(default_factory=list)
    open_loops: list[dict[str, Any]] = field(default_factory=list)
    graph_pointers: list[dict[str, Any]] = field(default_factory=list)
    stable_world_block: str = ""
    rendered_dynamic_block: str = ""
    shown_refs: list[str] = field(default_factory=list)
    trace: dict[str, Any] = field(default_factory=dict)
    continuity: Optional[ContinuityView] = None

    def render_continuity(self) -> str:
        view = self.continuity
        if not view:
            return ""
        seen = {x["id"] for x in self.open_loops + self.facts_situations}
        lines = []
        if view.ingress_facts:
            lines.append("Серия сообщений " + json.dumps(view.ingress_facts))
        for row in view.stories:
            if row["id"] not in seen:
                lines.append(f"[{row['ref']}] v{row['version_num']} open "
                             f"last_activity_at={row['last_activity_at']} {row['statement']}")
        if view.dynamic_note:
            lines.append("Динамика в этом чате — " + view.dynamic_note)
        for ep in view.episodes:
            parts = [str(ep[k]) for k in ("summary", "slavik_action", "human_reaction") if ep.get(k)]
            if ep.get("unresolved_note"):
                parts.append("незакрыто — " + ep["unresolved_note"])
            lines.append(f"[E-{ep['id']}] " + " | ".join(parts))
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "query": self.query,
            "mode": self.mode,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "timed_out": self.timed_out,
            "counts": {
                "facts_situations": len(self.facts_situations),
                "portraits": len(self.portraits),
                "open_loops": len(self.open_loops),
                "graph_pointers": len(self.graph_pointers),
            },
            "facts_situations": self.facts_situations,
            "portraits": self.portraits,
            "open_loops": self.open_loops,
            "continuity": vars(self.continuity) if self.continuity else None,
            "graph_pointers": self.graph_pointers,
            "trace": self.trace,
        }


def _visible_to(row, user_id: int) -> bool:
    return row.get("kind") != "operational_skill" and (
        row.get("family") != "experience" or int(row.get("subject_user_id") or 0) in (0, user_id)
    )


class MemoryEngine:
    """Single-Authority Unified Cognitive Memory Engine over Slavik's SQLite database."""

    def __init__(
        self,
        db: Any,
        *,
        local_dense: Optional[LocalStaticDenseIndex] = None,
        vec_mem: Any = None,
    ) -> None:
        self.db = db
        self._own_conn: Optional[aiosqlite.Connection] = None
        self._own_ro_conn: Optional[aiosqlite.Connection] = None
        self._null_refresh_inflight: set[tuple[str, str]] = set()
        self._dense_refresh_inflight: set[int] = set()
        self._dense_built_at: dict[int, float] = {}
        self.local_dense = local_dense or LocalStaticDenseIndex()
        self.vec_mem = vec_mem
        self._corpus_revs: dict[int, int] = {}
        self._vec_sem_cache: dict[int, tuple[int, int, int, float, list[int], Any]] = {}
        self._null_cache: dict[tuple[str, str], tuple[int, float, int, list[float]]] = {}
        self._fed_peers_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
        self._alias_cache: dict[tuple[int, ...], tuple[float, list[tuple[str, int]]]] = {}
        self._policy_cache: dict[int, tuple[float, dict[str, Any]]] = {}
        self._snapshot_cache: dict[int, tuple[float, str, set[int]]] = {}
        self._edges_cache: dict[int, tuple[float, list[dict[str, Any]]]] = {}
        self._eligible_refresh_inflight: set[tuple[int, tuple[int, ...]]] = set()
        self._eligible_cache: dict[
            tuple[int, tuple[int, ...]],
            EligibleBundle,
        ] = {}
        self._fence_rev: int = 0
        self._prefer_bg_cold_dense: bool = False
        self._bg_vec_tasks: set[asyncio.Task] = set()
        self._portrait_nudge_lock = asyncio.Lock()
        self._lesson_writer = None
        self._schema_ready = False
        from .operational_skills import SkillStore, SkillResolver
        self._skills_ready = False
        self._skill_revision = 0
        self.skills = SkillStore(self)
        self.skill_resolver = SkillResolver(self)

    def _schedule_vec_index(
        self,
        *,
        chat_id: int,
        item_id: int,
        family: str,
        kind: str,
        statement: str,
        associative_cues: str = "",
        authored_at: Optional[float] = None,
    ) -> None:
        if self.vec_mem is None or not hasattr(self.vec_mem, "index_memory_item"):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        async def _run() -> None:
            try:
                await self.vec_mem.index_memory_item(
                    chat_id=chat_id,
                    item_id=item_id,
                    family=family,
                    kind=kind,
                    statement=statement,
                    associative_cues=associative_cues,
                    authored_at=authored_at,
                )
            except Exception as e:
                log.debug("bg vec index memory_item #%s skipped: %s", item_id, e)
        task = loop.create_task(_run())
        self._bg_vec_tasks.add(task)
        task.add_done_callback(self._bg_vec_tasks.discard)

    async def _delete_vec_items(self, item_ids: Sequence[int]) -> None:
        ids = [int(x) for x in item_ids if int(x) > 0]
        if not ids:
            return
        try:
            if self.vec_mem is not None and hasattr(self.vec_mem, "delete_memory_items"):
                await self.vec_mem.delete_memory_items(ids)
            elif hasattr(self.db, "_delete_vec_by_query"):
                ph = ",".join("?" for _ in ids)
                await self.db._delete_vec_by_query(f"kind = 'memory_item' AND ref_id IN ({ph})", ids, commit=True)
        except Exception as e:
            log.debug("vec_index memory_item cleanup skipped: %s", e)

    async def get_erasure_cutoff(self, chat_id: int, user_id: int) -> Optional[float]:
        """Return max erasure fence cutoff_ts for user_id in global(0) or chat_id, or None if never erased."""
        await self.ensure_schema()
        uid = int(user_id or 0)
        if uid <= 0:
            return None
        cur = await self.conn.execute(
            "SELECT MAX(cutoff_ts) AS mx FROM memory_erasure_fences WHERE user_id = ? AND chat_id IN (0, ?)",
            (uid, int(chat_id)),
        )
        row = await cur.fetchone()
        if row and row["mx"] is not None:
            return float(row["mx"])
        return None

    async def get_memory_epoch(self, chat_id: int, user_id: int) -> tuple[int, int]:
        return await self.get_epoch_pair(chat_id, user_id)

    async def get_epoch_pair(self, chat_id: int, user_id: int) -> tuple[int, int]:
        return (await self.capture_subject_epochs(chat_id, [user_id]))[int(user_id)]

    async def capture_subject_epochs(self, chat_id: int, user_ids: Sequence[int]) -> dict[int, tuple[int, int]]:
        await self.ensure_schema()
        pairs = {int(uid): (0, 0) for uid in user_ids}
        if pairs:
            cur = await self.conn.execute(
                """SELECT user_id,chat_id,epoch FROM memory_epochs WHERE chat_id IN (0,?)
                   AND user_id IN (SELECT value FROM json_each(?))""",
                (int(chat_id), json.dumps(list(pairs))),
            )
            for uid, scope, epoch in await cur.fetchall():
                g, c = pairs[uid]
                pairs[uid] = (g, epoch) if scope else (epoch, c)
        return pairs

    async def epochs_unchanged(self, chat_id: int, snapshot: dict[int, tuple[int, int]]) -> bool:
        return snapshot == await self.capture_subject_epochs(chat_id, list(snapshot))

    async def _bump_memory_epoch_locked(self, chat_id: int, user_id: int, *, all_chats: bool, now: float) -> tuple[int, int]:
        """Atomically bump pair-epoch inside caller's write lock."""
        uid = int(user_id)
        cid = int(chat_id)
        if all_chats:
            await self.conn.execute(
                """INSERT INTO memory_epochs(chat_id, user_id, epoch, updated_at) VALUES(0, ?, 1, ?)
                   ON CONFLICT(chat_id, user_id) DO UPDATE SET epoch = epoch + 1, updated_at = excluded.updated_at""",
                (uid, now),
            )
        else:
            await self.conn.execute(
                """INSERT INTO memory_epochs(chat_id, user_id, epoch, updated_at) VALUES(?, ?, 1, ?)
                   ON CONFLICT(chat_id, user_id) DO UPDATE SET epoch = epoch + 1, updated_at = excluded.updated_at""",
                (cid, uid, now),
            )
        cur = await self.conn.execute(
            "SELECT chat_id, epoch FROM memory_epochs WHERE user_id = ? AND chat_id IN (0, ?)",
            (uid, cid),
        )
        g_ep, c_ep = 0, 0
        for r in await cur.fetchall():
            if int(r["chat_id"]) == 0:
                g_ep = int(r["epoch"] or 0)
            else:
                c_ep = int(r["epoch"] or 0)
        return (g_ep, c_ep)

    @property
    def conn(self):
        return self._own_conn if self._own_conn is not None else self.db.conn

    @property
    def ro_conn(self):
        """v38.5 (P1.1): Use Database's 6-connection least-busy live WAL RO pool instead of serializing on 1 connection."""
        db_ro = getattr(self.db, "ro_conn", None)
        if db_ro is not None:
            return db_ro
        if self._own_ro_conn is not None:
            return self._own_ro_conn
        return self.conn

    @property
    def bg_ro_conn(self):
        """Isolated background read-only WAL pool for heavy S2/dream/afterthought scans."""
        db_bg = getattr(self.db, "bg_ro_conn", None)
        if db_bg is not None:
            return db_bg
        return self.ro_conn

    async def ensure_schema(self) -> None:
        if self._schema_ready:
            return
        async with self.db._write_lock:
            if self._schema_ready:
                return
            db_path = getattr(self.db, "path", None)
            # Only open fallback _own_ro_conn if db doesn't already provide a pooled ro_conn
            if (
                getattr(self.db, "ro_conn", None) is None
                and self._own_ro_conn is None
                and db_path is not None
                and str(db_path) != ":memory:"
            ):
                try:
                    p_obj = Path(db_path)
                    if p_obj.exists():
                        ro = await open_connection(f"{p_obj.resolve().as_uri()}?mode=ro", uri=True, timeout=15.0)
                        ro.row_factory = aiosqlite.Row
                        await ro.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
                        await ro.execute("PRAGMA query_only = ON")
                        await ro.execute("PRAGMA busy_timeout = 15000")
                        await ro.execute("PRAGMA temp_store = MEMORY")
                        await ro.execute("PRAGMA cache_size = -8000")
                        self._own_ro_conn = ro
                        if hasattr(self.db, "register_extra_conn"):
                            self.db.register_extra_conn(ro)
                except Exception:
                    self._own_ro_conn = None
            await ensure_source_schema(self.conn)
            await self.conn.executescript(MEMORY3_DDL)
            # Discard pre-v39 snapshots containing private lessons before the first S1 read.
            await self.conn.execute(
                """DELETE FROM memory_snapshots WHERE NOT json_valid(included_ids) OR EXISTS (
                   SELECT 1 FROM json_each(CASE WHEN json_valid(included_ids) THEN included_ids ELSE '[]' END) j
                   JOIN memory_items m ON m.id=j.value
                   WHERE COALESCE(m.subject_user_id,0)<>0 OR m.kind IN ('operational_skill','open_loop')
                      OR (m.kind='storyline' AND EXISTS (SELECT 1 FROM memory_item_people p
                          WHERE p.item_version_id=m.id AND p.role IN ('subject','participant'))))"""
            )
            # Safe idempotent migration for pre-federation memory_items tables
            cur_cols = await self.conn.execute("PRAGMA table_info(memory_items)")
            cols = {str(r["name"]) for r in await cur_cols.fetchall()}
            if "story_state" not in cols:
                await self.conn.execute("ALTER TABLE memory_items ADD COLUMN story_state TEXT NOT NULL DEFAULT 'unknown'")
            if "last_activity_at" not in cols:
                await self.conn.execute("ALTER TABLE memory_items ADD COLUMN last_activity_at REAL NOT NULL DEFAULT 0.0")
            await self.conn.execute("""UPDATE memory_items SET story_state='open'
                WHERE kind IN ('open_loop','storyline') AND story_state='unknown'
                AND status='active' AND superseded_by_id IS NULL""")
            await self.conn.execute("""UPDATE memory_items SET last_activity_at=COALESCE(NULLIF(last_confirmed_at,0),authored_at)
                WHERE kind IN ('open_loop','storyline') AND last_activity_at=0""")
            if "origin_chat_id" not in cols:
                await self.conn.execute(
                    "ALTER TABLE memory_items ADD COLUMN origin_chat_id INTEGER NOT NULL DEFAULT 0"
                )
                await self.conn.execute(
                    "UPDATE memory_items SET origin_chat_id = scope_chat_id WHERE origin_chat_id = 0"
                )
            if "share_scope" not in cols:
                await self.conn.execute(
                    "ALTER TABLE memory_items ADD COLUMN share_scope TEXT NOT NULL DEFAULT 'federated'"
                )
            # Idempotent privacy fix: pre-migration open_loop rows must stay local to their chat
            await self.conn.execute(
                "UPDATE memory_items SET share_scope = 'local' WHERE kind = 'open_loop' AND share_scope = 'federated'"
            )
            # Safe idempotent migration for Phase 2 relationship stage column on portrait_details
            cur_pd_cols = await self.conn.execute("PRAGMA table_info(portrait_details)")
            pd_cols = {str(r["name"]) for r in await cur_pd_cols.fetchall()}
            if "stage" not in pd_cols:
                await self.conn.execute(
                    "ALTER TABLE portrait_details ADD COLUMN stage TEXT NOT NULL DEFAULT ''"
                )
            # v11.0 idempotent migration: grounded episode anchors on relationship_events
            cur_re_cols = await self.conn.execute("PRAGMA table_info(relationship_events)")
            re_cols = {str(r["name"]) for r in await cur_re_cols.fetchall()}
            for _col, _ddl in (
                ("slavik_action", "TEXT NOT NULL DEFAULT ''"),
                ("human_reaction", "TEXT NOT NULL DEFAULT ''"),
                ("unresolved_note", "TEXT NOT NULL DEFAULT ''"),
                ("reaction_msg_id", "INTEGER NOT NULL DEFAULT 0"),
                ("evidence_kind", "TEXT NOT NULL DEFAULT 'observation'"),
                ("turn_id", "TEXT NOT NULL DEFAULT ''"),
                ("bot_msg_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("refs_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("author", "TEXT NOT NULL DEFAULT 'legacy'"),
                ("status", "TEXT NOT NULL DEFAULT 'accepted'"),
                ("note_revision", "INTEGER NOT NULL DEFAULT 1"),
                ("resolved_by_msg_id", "INTEGER NOT NULL DEFAULT 0"),
                ("resolved_at", "REAL NOT NULL DEFAULT 0.0"),
                ("used_at", "REAL NOT NULL DEFAULT 0.0"),
                ("last_recalled_at", "REAL NOT NULL DEFAULT 0.0"),
                ("recall_count", "INTEGER NOT NULL DEFAULT 0"),
            ):
                if _col not in re_cols:
                    await self.conn.execute(f"ALTER TABLE relationship_events ADD COLUMN {_col} {_ddl}")
            if "used_at" not in re_cols:
                # Historical counts measured prompt displays, not delivered uses.
                await self.conn.execute("UPDATE relationship_events SET recall_count=0")
            await self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rel_events_chat_user_status ON relationship_events(chat_id, user_id, status, created_at DESC)"
            )
            # v13.1 Memory 3.1 synaptic plasticity columns on memory_edges
            cur_me_cols = await self.conn.execute("PRAGMA table_info(memory_edges)")
            me_cols = {str(r["name"]) for r in await cur_me_cols.fetchall()}
            if "last_used_at" not in me_cols:
                await self.conn.execute("ALTER TABLE memory_edges ADD COLUMN last_used_at REAL NOT NULL DEFAULT 0.0")
                await self.conn.execute("UPDATE memory_edges SET last_used_at = created_at WHERE last_used_at = 0.0")
            # v38.0 idempotent migration: multi-endpoint veto tracking on entity_relations
            cur_erl_cols = await self.conn.execute("PRAGMA table_info(entity_relations)")
            erl_cols = {str(r["name"]) for r in await cur_erl_cols.fetchall()}
            if "epistemic_stance" not in erl_cols:
                await self.conn.execute("ALTER TABLE entity_relations ADD COLUMN epistemic_stance TEXT NOT NULL DEFAULT 'peer_report'")
            if "vetoed_by_uids_json" not in erl_cols:
                await self.conn.execute(
                    "ALTER TABLE entity_relations ADD COLUMN vetoed_by_uids_json TEXT NOT NULL DEFAULT '[]'"
                )
                await self.conn.execute(
                    "UPDATE entity_relations SET vetoed_by_uids_json = '[' || vetoed_by_uid || ']' WHERE vetoed_by_uid > 0 AND vetoed_by_uids_json = '[]'"
                )
            if "use_count" not in me_cols:
                await self.conn.execute("ALTER TABLE memory_edges ADD COLUMN use_count INTEGER NOT NULL DEFAULT 0")
            await self.conn.commit()
            self._schema_ready = True

    def _bump_corpus_rev(
        self,
        chat_id: int,
        *,
        inc_sup_id: Optional[int] = None,
        removed_ids: Sequence[int] = (),
        inc_new_row: Optional[dict[str, Any]] = None,
    ) -> int:
        cid = int(chat_id)
        old_rev = self._corpus_revs.get(cid, 0)
        rev = old_rev + 1
        self._corpus_revs[cid] = rev
        self._edges_cache.pop(cid, None)
        if cid == 0:
            self._snapshot_cache.clear()
        else:
            self._snapshot_cache.pop(cid, None)
        has_inc = bool(removed_ids) or (inc_sup_id is not None) or (inc_new_row is not None)
        # Keep resident dense matrix for stale-while-revalidate on large chats (>=60 items);
        # patch local `_eligible_cache` entries incrementally in O(1) on single upserts so hot
        # System 1 recall stays <15ms even on 1,400+ item corpora without a 60-180ms SQLite rescan!
        for ck in [k for k in self._eligible_cache if k[0] == cid or cid in k[1]]:
            entry = self._eligible_cache.get(ck)
            if entry is None:
                continue
            ecid, epeers = ck
            if has_inc and ecid == cid and entry.fence_revision == self._fence_rev:
                old_sig = old_rev + sum(self._corpus_revs.get(p, 0) * (idx + 2) for idx, p in enumerate(epeers))
                if entry.revision == old_sig:
                    res_map = dict(entry.items)
                    by_subject = dict(entry.by_subject)
                    local_open_loops = list(entry.local_loops)
                    changed_story = bool(inc_new_row and inc_new_row["kind"] in STORY_KINDS)
                    retired = [*removed_ids]
                    if inc_sup_id is not None:
                        retired.append(inc_sup_id)
                    for sid in retired:
                        old_row = res_map.pop(sid, None)
                        if old_row is not None:
                            changed_story |= old_row["kind"] in STORY_KINDS
                            ouid = int(old_row.get("subject_user_id") or 0)
                            if ouid > 0 and ouid in by_subject:
                                by_subject[ouid] = [x for x in by_subject[ouid] if x != sid]
                                if not by_subject[ouid]:
                                    del by_subject[ouid]
                            if sid in local_open_loops:
                                local_open_loops = [x for x in local_open_loops if x != sid]
                    if (
                        inc_new_row is not None
                        and str(inc_new_row.get("status") or "") in ("active", "cooling")
                        and inc_new_row.get("superseded_by_id") is None
                    ):
                        nid = int(inc_new_row["id"])
                        res_map[nid] = inc_new_row
                        nuid = int(inc_new_row.get("subject_user_id") or 0)
                        if nuid > 0 and (
                            inc_new_row.get("family") == "portrait"
                            or (
                                inc_new_row.get("family") == "atomic"
                                and inc_new_row.get("kind") in ("fact", "preference")
                            )
                            or (
                                inc_new_row.get("family") == "experience"
                                and inc_new_row.get("kind") in ("correction", "mistake", "lesson")
                            )
                        ):
                            cur_list = list(by_subject.get(nuid) or ())
                            if nid not in cur_list:
                                cur_list.append(nid)
                            by_subject[nuid] = sorted(cur_list)
                        if (
                            int(inc_new_row.get("scope_chat_id") or 0) == ecid
                            and inc_new_row.get("kind") == "open_loop"
                            and inc_new_row.get("status") == "active"
                            and nid not in local_open_loops
                        ):
                            local_open_loops.append(nid)
                    index = _story_index(res_map, ecid) if changed_story else entry.stories_by_user
                    self._eligible_cache[ck] = EligibleBundle(
                        old_sig + 1, entry.fence_revision, res_map, by_subject, sorted(local_open_loops), index, entry.skill_routes)
                    continue
            # Never serve a stale note or a closed story while rebuilding a federated bundle.
            self._eligible_cache.pop(ck, None)
            if self._prefer_bg_cold_dense and len(entry.items) >= 400:
                self._schedule_bg_eligible_refresh(ecid, epeers)
        return rev

    def _schedule_bg_eligible_refresh(self, cid: int, peers_t: tuple[int, ...]) -> None:
        ck = (int(cid), tuple(peers_t))
        if ck in self._eligible_refresh_inflight:
            return
        self._eligible_refresh_inflight.add(ck)

        async def _bg_el() -> None:
            try:
                await self._load_eligible_bundle(ck[0], peer_chat_ids=ck[1], force_refresh=True)
            except Exception:
                pass
            finally:
                self._eligible_refresh_inflight.discard(ck)

        try:
            t_el = asyncio.get_running_loop().create_task(_bg_el())
            self._bg_vec_tasks.add(t_el)
            t_el.add_done_callback(self._bg_vec_tasks.discard)
        except Exception:
            self._eligible_refresh_inflight.discard(ck)

    # ==========================================================================
    # Policy (Inheritable: global scope=0 -> per-chat override)
    # ==========================================================================

    async def get_effective_policy(self, chat_id: int) -> dict[str, Any]:
        await self.ensure_schema()
        cid = int(chat_id)
        now_m = time.monotonic()
        cached_p = self._policy_cache.get(cid)
        if cached_p is not None and (now_m - cached_p[0]) < 30.0:
            return {"effective": dict(cached_p[1]["effective"]), "sources": dict(cached_p[1]["sources"]), "scope_chat_id": cid}
        eff = dict(_DEFAULT_POLICY)
        sources: dict[str, str] = {k: "default" for k in _DEFAULT_POLICY}
        for scope, lbl in ((0, "global"), (cid, f"chat:{cid}")):
            if scope == cid and cid == 0 and lbl != "global":
                continue
            cur = await self.ro_conn.execute(
                "SELECT mode, config_json, policy_ver, updated_at FROM memory_policy WHERE scope_chat_id = ?",
                (scope,),
            )
            row = await cur.fetchone()
            if not row:
                continue
            if row["mode"]:
                raw_m = str(row["mode"]).strip().lower()
                eff["mode"] = "lite" if raw_m == "legacy" else raw_m
                sources["mode"] = lbl
            try:
                cfg = json.loads(row["config_json"] or "{}")
            except Exception:
                cfg = {}
            for k, v in cfg.items():
                if k in _DEFAULT_POLICY:
                    eff[k] = v
                    sources[k] = lbl
        # Derive graph/dense defaults cleanly from mode unless explicitly overridden
        if eff["mode"] == "ultra":
            if sources.get("enable_graph") == "default":
                eff["enable_graph"] = True
            if sources.get("enable_local_dense") == "default":
                eff["enable_local_dense"] = True
        elif eff["mode"] == "lite":
            eff["enable_graph"] = False
            eff["enable_local_dense"] = False
        res_p = {"effective": eff, "sources": sources, "scope_chat_id": cid}
        if len(self._policy_cache) >= 64:
            self._policy_cache.clear()
        self._policy_cache[cid] = (time.monotonic(), {"effective": dict(eff), "sources": dict(sources)})
        return res_p

    async def set_policy(self, scope_chat_id: int, *, mode: Optional[str] = None, patch: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        await self.ensure_schema()
        now = time.time()
        async with self.db._write_lock:
            cur = await self.conn.execute(
                "SELECT mode, config_json, policy_ver FROM memory_policy WHERE scope_chat_id = ?",
                (int(scope_chat_id),),
            )
            row = await cur.fetchone()
            cur_mode = (row["mode"] if row else "pro") or "pro"
            cur_cfg = json.loads(row["config_json"] or "{}") if row else {}
            ver = (int(row["policy_ver"]) + 1) if row else 1
            if mode is not None:
                if mode not in ("lite", "pro", "ultra"):
                    raise ValueError(f"Invalid memory mode: {mode} (allowed: lite, pro, ultra)")
                cur_mode = mode
            if patch:
                _INT_BOUNDS = {
                    "l1_char_budget": (200, 12000),
                    "l2_char_budget": (150, 8000),
                    "l3_portrait_char_budget": (200, 12000),
                    "l3_culture_char_budget": (150, 8000),
                    "l2_index_char_budget": (150, 8000),
                    "open_loops_char_budget": (100, 4000),
                    "system1_deadline_ms": (15, 2000),
                    "snapshot_interval_hours": (1, 168),
                    "dialogue_window_size": (10, 160),
                    "dialogue_window_stride": (1, 80),
                    "dialogue_window_char_budget": (4000, 180000),
                    "federation_min_shared": (1, 50),
                    "federation_min_active_each": (1, 50),
                    "federation_window_days": (1, 365),
                    "federation_max_peers": (1, 25),
                }
                _FLOAT_BOUNDS = {
                    "alpha": (0.0005, 0.25),
                    "federation_min_overlap": (0.05, 1.0),
                    "federation_min_jaccard": (0.01, 1.0),
                }
                for k, v in patch.items():
                    if k not in _DEFAULT_POLICY or k == "mode":
                        continue
                    if k in _INT_BOUNDS:
                        lo, hi = _INT_BOUNDS[k]
                        cur_cfg[k] = max(lo, min(hi, int(v)))
                    elif k in _FLOAT_BOUNDS:
                        lo, hi = _FLOAT_BOUNDS[k]
                        cur_cfg[k] = round(max(lo, min(hi, float(v))), 4)
                    elif k in ("enable_graph", "enable_local_dense"):
                        cur_cfg[k] = bool(v)
                    elif k == "federation_mode":
                        fm = str(v or "").strip().lower()
                        if fm not in ("isolated", "manual_only", "auto_overlap"):
                            raise ValueError(f"Invalid federation_mode: {v}")
                        cur_cfg[k] = fm
                    else:
                        cur_cfg[k] = v
            await self.conn.execute(
                """INSERT INTO memory_policy(scope_chat_id, mode, config_json, policy_ver, updated_at)
                   VALUES(?, ?, ?, ?, ?)
                   ON CONFLICT(scope_chat_id) DO UPDATE SET
                     mode=excluded.mode, config_json=excluded.config_json,
                     policy_ver=excluded.policy_ver, updated_at=excluded.updated_at""",
                (int(scope_chat_id), cur_mode, json.dumps(cur_cfg, ensure_ascii=False), ver, now),
            )
            await self.conn.commit()
        self._fed_peers_cache.clear()
        self._policy_cache.clear()
        self.skills.invalidate_sources()
        return await self.get_effective_policy(int(scope_chat_id))

    async def reset_policy(self, scope_chat_id: int) -> dict[str, Any]:
        """Clear per-chat policy overrides so `scope_chat_id` cleanly inherits global `scope=0` settings."""
        await self.ensure_schema()
        sc = int(scope_chat_id)
        async with self.db._write_lock:
            await self.conn.execute("DELETE FROM memory_policy WHERE scope_chat_id = ?", (sc,))
            await self.conn.commit()
        self._fed_peers_cache.clear()
        self._policy_cache.clear()
        self.skills.invalidate_sources()
        return await self.get_effective_policy(sc)

    # ==========================================================================
    # Core Canonical Writes, Eq. 4 Authority Lattice & Atomic Supersession
    # ==========================================================================

    async def _sync_fts_row(self, item_id: int) -> None:
        """Keep `memory_fts_v3` strictly synchronized with active `memory_items` (called inside write lock)."""
        await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(item_id),))
        cur = await self.conn.execute("SELECT * FROM memory_items WHERE id = ?", (int(item_id),))
        row = await cur.fetchone()
        if not row or row["status"] not in ("active", "cooling"):
            return
        cid = int(row["scope_chat_id"] or 0)
        # Collect entity aliases associated with item's people
        aliases_parts: list[str] = []
        if row["subject_user_id"]:
            c_al = await self.conn.execute(
                "SELECT display, alias_norm FROM entity_aliases WHERE chat_id = ? AND user_id = ? AND (valid_to IS NULL OR valid_to > ?)",
                (cid, int(row["subject_user_id"]), time.time()),
            )
            for ar in await c_al.fetchall():
                aliases_parts.append(str(ar["display"] or ar["alias_norm"] or ""))
        if row["family"] == "situation":
            c_sd = await self.conn.execute("SELECT title FROM situation_details WHERE item_version_id = ?", (int(item_id),))
            sd = await c_sd.fetchone()
            if sd and sd["title"]:
                aliases_parts.append(str(sd["title"]))
        elif row["family"] == "portrait":
            c_pd = await self.conn.execute("SELECT display_name, username FROM portrait_details WHERE item_version_id = ?", (int(item_id),))
            pd = await c_pd.fetchone()
            if pd:
                aliases_parts.extend([str(pd["display_name"] or ""), str(pd["username"] or "")])
        alias_str = " ".join(p for p in aliases_parts if p).strip()
        await self.conn.execute(
            "INSERT INTO memory_fts_v3(scope, entity_aliases, body, associative_cues, item_id) VALUES(?, ?, ?, ?, ?)",
            (
                _scope_token(cid),
                _norm_fts_text(alias_str),
                _norm_fts_text(str(row["statement"] or "")),
                _norm_fts_text(str(row["associative_cues"] or "")),
                int(item_id),
            ),
        )

    async def _cache_row(self, cid, iid):
        if not any(k[0] == cid for k in self._eligible_cache):
            return None
        row = await (await self.conn.execute("""SELECT m.* FROM memory_items m
            WHERE m.id=? AND NOT EXISTS (SELECT 1 FROM memory_item_people p JOIN memory_erasure_fences f
              ON p.user_id=f.user_id AND f.chat_id IN (0,m.scope_chat_id)
              WHERE p.item_version_id=m.id AND m.authored_at<=f.cutoff_ts)""", (iid,))).fetchone()
        if not row:
            return None
        row = dict(row)
        await _load_story_links(self.conn, {iid: row})
        return row

    async def _story_sources(self, cid, mids, epochs):
        if epochs is not None and not await self.epochs_unchanged(cid, epochs):
            raise PermissionError("epochs_changed")
        rows = await (await self.conn.execute("""SELECT m.msg_id,m.sender_id,m.ts,m.content_rev FROM messages m
            LEFT JOIN memory_source_state s ON s.chat_id=m.chat_id AND s.msg_id=m.msg_id
            WHERE m.chat_id=? AND m.msg_id IN (SELECT value FROM json_each(?))
            AND COALESCE(s.availability,'available') NOT IN ('expired','erased')
            AND NOT EXISTS (SELECT 1 FROM memory_erasure_fences f WHERE f.chat_id IN (0,m.chat_id)
                            AND f.user_id=m.sender_id AND f.cutoff_ts>=m.ts)""",
            (cid, json.dumps(list(mids))))).fetchall()
        if len(rows) != len(mids):
            raise ValueError("unavailable story evidence")
        return {row["msg_id"]: row for row in rows}

    async def _add_story_evidence(self, iid, cid, sources, participants, tier, now):
        await self.conn.executemany(
            "INSERT OR IGNORE INTO memory_item_people VALUES(?,?,'participant')",
            [(iid, uid) for uid in set(participants) if uid > 0])
        for mid, source in sources.items():
            rev = await source_revision(self.conn, cid, mid, now)
            await self.conn.execute("""INSERT OR IGNORE INTO memory_evidence(
                item_version_id,chat_id,msg_id,content_rev,speaker_user_id,authority_tier,source_event_key,created_at)
                SELECT ?,?,?,?,?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM memory_evidence
                    WHERE item_version_id=? AND msg_id=? AND content_rev=?)""",
                (iid, cid, mid, rev, source["sender_id"], tier, f"story:{mid}:{rev}", now, iid, mid, rev))
            if source["sender_id"] > 0:
                await self.conn.execute("INSERT OR IGNORE INTO memory_item_people VALUES(?,?,'speaker')",
                                        (iid, source["sender_id"]))

    async def apply_story_mutation(
        self, *, chat_id: int, action: str, target_ids: Sequence[int] = (),
        expected_versions: Mapping[int, int] | Sequence[int] = (), evidence_msg_ids: Sequence[int] = (),
        statement: str = "", participant_user_ids: Sequence[int] = (), salience: Optional[int] = None,
        kind: str = "open_loop", subject_user_id: int = 0, expected_epochs=None,
    ) -> dict[str, Any]:
        """Model-selected operation. All parent versions and evidence are checked under the write lock."""
        ids = tuple(int(i) for i in target_ids)
        mids = tuple(dict.fromkeys(int(m) for m in evidence_msg_ids))
        people = tuple(int(u) for u in participant_user_ids)
        if not mids or min(mids) <= 0 or kind not in STORY_KINDS or len(ids) != len(set(ids)):
            raise ValueError("invalid story or evidence")
        if action not in ("create", "update", "merge", "resolve", "supersede"):
            raise ValueError("invalid story operation")
        if not isinstance(statement, str) or (salience is not None and type(salience) is not int):
            raise ValueError("invalid story fields")
        if action != "resolve" and not statement.strip():
            raise ValueError("missing statement")
        if action == "create":
            if ids or expected_versions:
                raise ValueError("create has no target")
            return await self.upsert_memory_item(
                chat_id=chat_id, family="situation" if kind == "storyline" else "atomic",
                kind=kind, subject_user_id=subject_user_id, participant_user_ids=people,
                statement=statement, salience=salience or 5, share_scope="local",
                source_msg_id=mids[0], _story_mids=mids, _epochs=expected_epochs)
        if (action == "merge" and len(ids) < 2) or (action != "merge" and len(ids) != 1):
            raise ValueError("wrong number of story targets")
        versions = ({int(i): int(v) for i, v in expected_versions.items()} if isinstance(expected_versions, Mapping)
                    else dict(zip(ids, map(int, expected_versions), strict=True)))
        if set(versions) != set(ids):
            raise ValueError("missing expected version")
        result = await self.change_item(
            item_id=ids[0], merge_ids=ids[1:], expected_version=versions[ids[0]], expected_chat_id=chat_id,
            op={"resolve": "resolve_loop", "update": "supersede"}.get(action, action),
            statement=statement, source_msg_id=mids[0], authority_tier=int(AuthorityTier.PEER_ASSERTION),
            _story_versions=versions, _story_mids=mids, _epochs=expected_epochs,
            _participants=people, _salience=salience)
        result.setdefault("id", result.get("new_id"))
        return result

    async def upsert_memory_item(
        self,
        *,
        chat_id: int,
        family: str,
        statement: str,
        kind: str = "fact",
        subject_user_id: int = 0,
        speaker_user_id: int = 0,
        mentioned_user_ids: Sequence[int] = (),
        participant_user_ids: Sequence[int] = (),
        _story_mids: Sequence[int] = (),
        _epochs=None,
        slot_key: str = "",
        associative_cues: Sequence[str] = (),
        provenance: str = "inferred",
        authority_tier: int = int(AuthorityTier.INFERRED_OR_JOKE),
        salience: int = 5,
        pinned: bool = False,
        authored_at: Optional[float] = None,
        valid_from: Optional[float] = None,
        source_msg_id: int = 0,
        source_event_key: str = "",
        snippet: str = "",
        title: str = "",
        portrait_meta: Optional[dict[str, Any]] = None,
        parent_version_ids: Sequence[int] = (),
        legacy_ref: Optional[str] = None,
        expected_version: Optional[int] = None,
        origin_chat_id: Optional[int] = None,
        share_scope: str = "federated",
        status: Optional[str] = None,
    ) -> dict[str, Any]:
        """Single-authority write with Eq. 4 authority/slot protection & atomic supersession."""
        await self.ensure_schema()
        now = time.time()
        if str(slot_key or "").strip().startswith("operational:"):
            raise ValueError("reserved skill slot")
        if kind == "operational_skill":
            # Legacy free-text imports have no typed execution contract or authority.
            # Keep them unavailable to recall and ineligible for execution.
            if family != "experience":
                raise ValueError("skill family")
            await self.skills.ensure_schema()
        eff_authored = float(authored_at if authored_at is not None else now)
        eff_valid_from = float(valid_from if valid_from is not None else eff_authored)
        cid = int(chat_id)
        sub_uid = int(subject_user_id or 0)
        spk_uid = int(speaker_user_id or 0)
        a_tier = max(0, min(4, int(authority_tier)))
        # Multi-speaker attribution guard: self authority (2/3) ONLY applies when speaker == subject!
        if a_tier in (2, 3) and sub_uid > 0 and spk_uid > 0 and spk_uid != sub_uid:
            a_tier = int(AuthorityTier.PEER_ASSERTION)
            if provenance in ("self_confirmed", "self_asserted"):
                provenance = "peer_report"

        # Deduplicate up to 8 cue phrases
        clean_cues = " | ".join(list(dict.fromkeys(str(c).strip()[:64] for c in associative_cues if str(c).strip()))[:8])
        ev_key = source_event_key or (
            f"msg:{cid}:{source_msg_id}:{spk_uid}" if source_msg_id else f"ev:{uuid.uuid4().hex[:12]}"
        )

        batching = self._lesson_writer is asyncio.current_task()
        if batching and (family != "experience" or slot_key or kind not in ("insight", "correction")):
            raise ValueError("Invalid lesson batch")
        async with (nullcontext() if batching else self.db._write_lock):
            sources = await self._story_sources(cid, _story_mids, _epochs) if _story_mids else {}
            if sources:
                eff_authored = eff_valid_from = max(x["ts"] for x in sources.values())
                spk_uid = sources[source_msg_id]["sender_id"]
            # Privacy fence check INSIDE write transaction: refuse writing pre-cutoff data for erased users!
            check_uids = {u for u in [sub_uid, spk_uid, *(int(x) for x in (*mentioned_user_ids, *participant_user_ids))] if u > 0}
            for u in check_uids:
                cur_f = await self.conn.execute(
                    "SELECT MAX(cutoff_ts) AS mx FROM memory_erasure_fences WHERE user_id = ? AND chat_id IN (0, ?)",
                    (u, cid),
                )
                frow = await cur_f.fetchone()
                if frow and frow["mx"] is not None and eff_authored <= float(frow["mx"]):
                    emit_event(
                        "memory_write",
                        chat_id=cid,
                        user_id=u,
                        msg_id=int(source_msg_id or 0),
                        ok=False,
                        echo_info=False,
                        data={
                            "action": "blocked_fence",
                            "family": family,
                            "kind": kind,
                            "subject_user_id": sub_uid,
                            "provenance": provenance,
                            "authority_tier": a_tier,
                            "statement": statement.strip()[:200],
                        },
                    )
                    return {"ok": False, "rejected": "erasure_fence", "user_id": u}

            if legacy_ref:
                cur_lg = await self.conn.execute("SELECT id, version_num, status FROM memory_items WHERE legacy_ref = ?", (legacy_ref,))
                ex_lg = await cur_lg.fetchone()
                if ex_lg:
                    return {"ok": True, "id": int(ex_lg["id"]), "version_num": int(ex_lg["version_num"]), "deduped": True}

            if kind in STORY_KINDS:
                # A replay is not a new observation. The model owns all non-exact merges.
                dup = await (await self.conn.execute("""SELECT m.*, EXISTS(
                    SELECT 1 FROM memory_evidence e WHERE e.item_version_id=m.id AND e.source_event_key=?
                ) AS replay FROM memory_items m WHERE scope_chat_id=? AND kind=? AND subject_user_id=?
                AND slot_key=? AND ((statement=? AND status='active' AND superseded_by_id IS NULL)
                   OR replay) ORDER BY replay DESC,id DESC LIMIT 1""",
                    (ev_key, cid, kind, sub_uid, slot_key, statement.strip()[:1200]))).fetchone()
                if dup:
                    iid = dup["id"]
                    if expected_version is not None and dup["version_num"] != expected_version:
                        raise VersionConflictError("stale story")
                    if not dup["replay"] and source_msg_id:
                        rev = await source_revision(self.conn, cid, source_msg_id, now)
                        await save_story_state(self.conn, dup, source_msg_id, now)
                        await self.conn.execute("""INSERT OR IGNORE INTO memory_evidence(
                            item_version_id,chat_id,msg_id,content_rev,speaker_user_id,authority_tier,source_event_key,created_at)
                            VALUES(?,?,?,?,?,?,?,?)""", (iid,cid,source_msg_id,rev,spk_uid,a_tier,ev_key,now))
                        await self._add_story_evidence(iid, cid, sources, participant_user_ids, a_tier, now)
                        if spk_uid > 0:
                            await self.conn.execute("INSERT OR IGNORE INTO memory_item_people VALUES(?,?,'speaker')",
                                                    (iid, spk_uid))
                        await self.conn.execute("""UPDATE memory_items SET last_activity_at=max(last_activity_at,?),
                            last_confirmed_at=max(last_confirmed_at,?), modified_at=?,version_num=version_num+1,
                            salience=max(salience,?) WHERE id=?""",
                            (eff_authored, eff_authored, now, min(10,int(salience)), iid))
                        updated = await self._cache_row(cid, iid)
                        await self.conn.commit()
                        self._bump_corpus_rev(cid, inc_sup_id=iid, inc_new_row=updated)
                    elif not dup["replay"] and min(10, int(salience)) > int(dup["salience"] or 0):
                        await self.conn.execute(
                            "UPDATE memory_items SET salience = max(salience, ?), modified_at = ? WHERE id = ?",
                            (min(10, int(salience)), now, iid),
                        )
                        updated = await self._cache_row(cid, iid)
                        await self.conn.commit()
                        self._bump_corpus_rev(cid, inc_sup_id=iid, inc_new_row=updated)
                    return dict(ok=True, id=iid, series_id=dup["series_id"], status=dup["status"], deduped=True,
                                version_num=dup["version_num"] + int(bool(not dup["replay"] and source_msg_id)))

            # Slot conflict & Eq. 4 authority resolution (atomic inside write lock!)
            incumbent = None
            if slot_key:
                cur_inc = await self.conn.execute(
                    "SELECT * FROM memory_items WHERE scope_chat_id = ? AND subject_user_id = ? AND slot_key = ? AND status = 'active' LIMIT 1",
                    (cid, sub_uid, slot_key),
                )
                incumbent = await cur_inc.fetchone()
                if incumbent is not None:
                    if expected_version is not None and int(incumbent["version_num"]) != int(expected_version):
                        raise VersionConflictError(
                            f"stale_ref: expected version {expected_version}, got {incumbent['version_num']}",
                            current_item=dict(incumbent),
                        )
                    # Count deduplicated evidence for incumbent at its tier
                    c_ev = await self.conn.execute(
                        "SELECT SUM(CASE WHEN polarity > 0 THEN 1 ELSE 0 END) AS p, SUM(CASE WHEN polarity < 0 THEN 1 ELSE 0 END) AS n "
                        "FROM memory_evidence WHERE item_version_id = ? AND authority_tier = ?",
                        (int(incumbent["id"]), int(incumbent["authority_tier"])),
                    )
                    ev_row = await c_ev.fetchone()
                    inc_cand = SlotCandidate(
                        version_id=int(incumbent["id"]),
                        authority_tier=int(incumbent["authority_tier"]),
                        t_effective=float(incumbent["valid_from"]),
                        o_source=int(incumbent["id"]),
                        n_pos=max(1, int((ev_row["p"] if ev_row else 1) or 1)),
                        n_neg=int((ev_row["n"] if ev_row else 0) or 0),
                    )
                    new_cand = SlotCandidate(
                        version_id=int(incumbent["id"]) + 1,
                        authority_tier=a_tier,
                        t_effective=eff_valid_from,
                        o_source=int(source_msg_id or 0) or (int(incumbent["id"]) + 1),
                        n_pos=1,
                        n_neg=0,
                    )
                    winner = select_slot_winner([inc_cand, new_cand])
                    if winner is not None and winner.version_id == inc_cand.version_id:
                        # New claim loses Eq. 4 (e.g. joke or peer cannot overwrite self_confirmed!): store as shadow!
                        status_new = "shadow"
                        series_id = str(incumbent["series_id"])
                        ver_num = int(incumbent["version_num"]) + 1
                    else:
                        status_new = "active"
                        series_id = str(incumbent["series_id"])
                        ver_num = int(incumbent["version_num"]) + 1
                else:
                    status_new = "active"
                    series_id = f"{family}:{cid}:{sub_uid}:{slot_key}"
                    ver_num = 1
            else:
                if kind != "operational_skill" and kind not in STORY_KINDS and family in ("atomic", "situation", "culture", "experience"):
                    cur_dup = await self.conn.execute(
                        """SELECT id, series_id, version_num, salience, authority_tier, pinned, statement, associative_cues
                           FROM memory_items
                           WHERE scope_chat_id = ? AND family = ? AND kind = ? AND subject_user_id = ?
                             AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
                           ORDER BY pinned DESC, authority_tier DESC, id DESC LIMIT 200""",
                        (cid, family, kind, sub_uid),
                    )
                    for row_d in await cur_dup.fetchall():
                        is_exact = _same_statement(row_d["statement"], statement)
                        is_sem_dup = (not batching and family == "experience" and _similar_experience_statement(row_d["statement"], statement))
                        if is_exact or is_sem_dup:
                            if batching:
                                raise ValueError("Merged lesson already exists")
                            new_sal = max(int(row_d["salience"] or 5), max(1, min(10, int(salience))))
                            old_cues = [x.strip() for x in str(row_d["associative_cues"] or "").split("|") if x.strip()]
                            merged_cues = list(dict.fromkeys([*old_cues, *(str(c).strip()[:64] for c in (associative_cues or ()) if str(c).strip())]))[:10]
                            merged_cues_str = " | ".join(merged_cues)
                            await self.conn.execute(
                                "UPDATE memory_items SET salience = ?, associative_cues = ?, last_confirmed_at = ?, modified_at = ? WHERE id = ?",
                                (new_sal, merged_cues_str, now, now, int(row_d["id"])),
                            )
                            await self.conn.commit()
                            self._bump_corpus_rev(cid)
                            emit_event(
                                "memory_write",
                                chat_id=cid,
                                user_id=sub_uid,
                                msg_id=int(source_msg_id or 0),
                                ok=True,
                                echo_info=False,
                                data={
                                    "action": "dedup_refreshed",
                                    "item_id": int(row_d["id"]),
                                    "series_id": str(row_d["series_id"]),
                                    "family": family,
                                    "kind": kind,
                                    "salience": new_sal,
                                    "statement": statement.strip()[:240],
                                },
                            )
                            return {
                                "ok": True,
                                "id": int(row_d["id"]),
                                "series_id": str(row_d["series_id"]),
                                "version_num": int(row_d["version_num"]),
                                "status": "active",
                                "authority_tier": int(row_d["authority_tier"]),
                                "superseded_id": None,
                                "deduped": True,
                            }
                status_new = (
                    str(status).strip().lower()
                    if str(status or "").strip().lower() in ("active", "shadow", "cooling")
                    else "active"
                )
                series_id = f"{family}:{cid}:{uuid.uuid4().hex[:10]}"
                ver_num = 1

            if kind == "operational_skill":
                status_new = "quarantined"
            _, _, _, conf_val = beta_evidence_score(a_tier, 1, 0)

            # If replacing incumbent actively, supersede incumbent FIRST so partial unique slot index stays clean!
            if incumbent is not None and status_new == "active":
                await save_story_state(self.conn, incumbent, source_msg_id, now)
                await self.conn.execute(
                    "UPDATE memory_items SET status = 'superseded', story_state=CASE WHEN kind IN ('open_loop','storyline') THEN 'superseded' ELSE story_state END, valid_to = ?, modified_at = ? WHERE id = ?",
                    (eff_valid_from, now, int(incumbent["id"])),
                )
                await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(incumbent["id"]),))

            eff_origin_cid = int(origin_chat_id) if origin_chat_id is not None else cid
            eff_share_scope = "local" if (str(share_scope or "").lower() == "local" or cid > 0) else "federated"

            cur_ins = await self.conn.execute(
                """INSERT INTO memory_items(
                     series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope, family, kind, subject_user_id, slot_key,
                     statement, associative_cues, provenance, authority_tier, status, superseded_by_id,
                     confidence, salience, pinned, authored_at, valid_from, valid_to, recorded_at,
                     modified_at, last_confirmed_at, last_verified_use_at, verified_use_count, version_num, legacy_ref
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,NULL,?,?,?,?,0,?,?)""",
                (
                    series_id, cid, eff_origin_cid, ("global" if cid == 0 else "chat"), eff_share_scope,
                    family, kind, sub_uid, slot_key,
                    statement.strip()[:1200], clean_cues, provenance, a_tier, status_new,
                    round(conf_val, 4), max(1, min(10, int(salience))), 1 if pinned else 0,
                    eff_authored, eff_valid_from, now, now, now, eff_authored, ver_num, legacy_ref,
                ),
            )
            new_id = int(cur_ins.lastrowid or 0)

            if incumbent is not None and status_new == "active":
                await self.conn.execute(
                    "UPDATE memory_items SET superseded_by_id = ? WHERE id = ?",
                    (new_id, int(incumbent["id"])),
                )
                # Link same_series edge automatically (zero LLM!), reviving if previously pruned (never overriding admin suppression)
                await self.conn.execute(
                    """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, active, suppressed_by_admin, created_at, last_used_at, use_count)
                       VALUES(?, ?, ?, 'same_series', 'directed', ?, 'slot_supersession', 1, 0, ?, ?, 1)
                       ON CONFLICT(chat_id, src_version, dst_version, edge_type) DO UPDATE SET
                           active = CASE WHEN memory_edges.suppressed_by_admin = 1 THEN 0 ELSE 1 END,
                           last_used_at = MAX(COALESCE(memory_edges.last_used_at, 0), excluded.last_used_at),
                           use_count = COALESCE(memory_edges.use_count, 0) + 1""",
                    (cid, new_id, int(incumbent["id"]), EDGE_WEIGHTS["same_series"], now, now),
                )

            # Record evidence
            await self.conn.execute(
                """INSERT OR IGNORE INTO memory_evidence(
                     item_version_id, chat_id, msg_id, content_rev, speaker_user_id, polarity, authority_tier, source_event_key, snippet, created_at
                   ) VALUES(?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (new_id, cid, int(source_msg_id or 0), await source_revision(self.conn, cid, source_msg_id, now),
                     spk_uid, a_tier, ev_key, (snippet or statement)[:240], now),
            )

            if kind in STORY_KINDS:
                await self.conn.execute("""UPDATE memory_items SET story_state='open',
                    last_activity_at=authored_at,last_confirmed_at=authored_at WHERE id=?""", (new_id,))
                await self._add_story_evidence(new_id, cid, sources, participant_user_ids, a_tier, now)
                if incumbent is not None and status_new == "active":
                    await self.conn.execute("""INSERT OR IGNORE INTO memory_item_people
                        SELECT ?,user_id,role FROM memory_item_people WHERE item_version_id=? AND role='participant'""",
                        (new_id, incumbent["id"]))
            # Record multi-speaker people roles for full forget_me safety
            if sub_uid > 0:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) VALUES(?, ?, 'subject')",
                    (new_id, sub_uid),
                )
            if spk_uid > 0:
                await self.conn.execute(
                    "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) VALUES(?, ?, 'speaker')",
                    (new_id, spk_uid),
                )
            for muid in mentioned_user_ids:
                if int(muid) > 0:
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) VALUES(?, ?, 'mentioned')",
                        (new_id, int(muid)),
                    )

            # Typed detail rows
            if family == "situation":
                await self.conn.execute(
                    """INSERT OR REPLACE INTO situation_details(item_version_id, title, stage, heat, last_obs_at, last_use_at, open_topic_key)
                       VALUES(?, ?, 'active', 1.0, ?, ?, ?)""",
                    (new_id, (title or statement[:80]).strip()[:120], eff_authored, eff_authored, slot_key),
                )
            elif family == "portrait" and portrait_meta:
                _pr = max(-10, min(10, int(portrait_meta.get("respect") or 0)))
                _pt = max(-10, min(10, int(portrait_meta.get("trust") or 0)))
                _pf = max(0, min(10, int(portrait_meta.get("friction") or 0)))
                _p_st = str(portrait_meta.get("stage") or "").strip()
                if not _p_st:
                    _p_st, _ = _rel.compute_relationship_stage(_pr, _pt, _pf, 0)
                await self.conn.execute(
                    """INSERT OR REPLACE INTO portrait_details(item_version_id, display_name, username, respect, trust, friction, debate_style, dynamic_note, stage)
                       VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        new_id,
                        str(portrait_meta.get("display_name") or "")[:80],
                        str(portrait_meta.get("username") or "").lstrip("@")[:64],
                        _pr,
                        _pt,
                        _pf,
                        str(portrait_meta.get("debate_style") or "")[:200],
                        str(portrait_meta.get("dynamic_note") or "")[:240],
                        _p_st,
                    ),
                )

            if kind == "operational_skill":
                await self.conn.execute("""INSERT INTO operational_skills(item_version_id,capability,
                    task_family,schema_version,source_content_rev,mutation_key,created_at)
                    SELECT ?, '', '', 0, content_rev, ?, ? FROM memory_evidence WHERE item_version_id=? LIMIT 1""",
                    (new_id, f"legacy:{new_id}", now, new_id))
            # Bidirectional derivations + zero-LLM explicit_reference edges (only within same/global chat scope!)
            for pid in parent_version_ids:
                pid_i = int(pid)
                if pid_i > 0 and pid_i != new_id:
                    p_chk = await self.conn.execute(
                        "SELECT 1 FROM memory_items WHERE id = ? AND scope_chat_id IN (0, ?) AND status NOT IN ('erased', 'quarantined') LIMIT 1",
                        (pid_i, cid),
                    )
                    if (await p_chk.fetchone()) is None:
                        continue
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO memory_derivations(parent_version_id, derived_version_id, kind, created_at) VALUES(?, ?, 'derived_from', ?)",
                        (pid_i, new_id, now),
                    )
                    await self.conn.execute(
                        """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, active, suppressed_by_admin, created_at, last_used_at, use_count)
                           VALUES(?, ?, ?, 'explicit_reference', 'directed', ?, 'derivation', 1, 0, ?, ?, 1)
                           ON CONFLICT(chat_id, src_version, dst_version, edge_type) DO UPDATE SET
                               active = CASE WHEN memory_edges.suppressed_by_admin = 1 THEN 0 ELSE 1 END,
                               last_used_at = MAX(COALESCE(memory_edges.last_used_at, 0), excluded.last_used_at),
                               use_count = COALESCE(memory_edges.use_count, 0) + 1""",
                        (cid, new_id, pid_i, EDGE_WEIGHTS["explicit_reference"], now, now),
                    )
                    await self.conn.execute(
                        """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, active, suppressed_by_admin, created_at, last_used_at, use_count)
                           VALUES(?, ?, ?, 'verified_relation', 'directed', ?, 'derivation_fwd', 1, 0, ?, ?, 1)
                           ON CONFLICT(chat_id, src_version, dst_version, edge_type) DO UPDATE SET
                               active = CASE WHEN memory_edges.suppressed_by_admin = 1 THEN 0 ELSE 1 END,
                               last_used_at = MAX(COALESCE(memory_edges.last_used_at, 0), excluded.last_used_at),
                               use_count = COALESCE(memory_edges.use_count, 0) + 1""",
                        (cid, pid_i, new_id, EDGE_WEIGHTS["verified_relation"], now, now),
                    )

            await self._sync_fts_row(new_id)
            if batching:
                # The batch owns commit, cache invalidation and post-commit vector writes.
                return {"ok": True, "id": new_id, "status": status_new}
            inc_new_row = await self._cache_row(cid, new_id)
            await self.conn.commit()
            sup_id_tx = int(incumbent["id"]) if (incumbent is not None and status_new == "active") else None
            new_rev = self._bump_corpus_rev(cid, inc_sup_id=sup_id_tx, inc_new_row=inc_new_row)

        sup_id = int(incumbent["id"]) if (incumbent is not None and status_new == "active") else None
        old_stmt = str(incumbent["statement"] or "")[:240] if incumbent is not None else ""
        if sup_id:
            await self._delete_vec_items([sup_id])
            try:
                self.local_dense.remove_item(cid, new_rev, sup_id)
            except Exception:
                pass
        if status_new == "active":
            try:
                self.local_dense.upsert_item(cid, new_rev, new_id, f"{statement.strip()[:1200]} {clean_cues}")
            except Exception:
                pass
            self._schedule_vec_index(
                chat_id=cid,
                item_id=new_id,
                family=family,
                kind=kind,
                statement=statement.strip()[:1200],
                associative_cues=clean_cues,
                authored_at=eff_authored,
            )

        action_lbl = (
            "shadow_lost_eq4"
            if (incumbent is not None and status_new == "shadow")
            else ("superseded" if sup_id else "created")
        )
        emit_event(
            "memory_write",
            chat_id=cid,
            user_id=sub_uid or spk_uid,
            msg_id=int(source_msg_id or 0),
            ok=True,
            echo_info=False,
            data={
                "action": action_lbl,
                "item_id": new_id,
                "series_id": series_id,
                "version_num": ver_num,
                "status": status_new,
                "superseded_id": sup_id,
                "family": family,
                "kind": kind,
                "subject_user_id": sub_uid,
                "speaker_user_id": spk_uid,
                "slot_key": slot_key,
                "provenance": provenance,
                "authority_tier": a_tier,
                "salience": max(1, min(10, int(salience))),
                "pinned": bool(pinned),
                "share_scope": eff_share_scope,
                "statement": statement.strip()[:300],
                "old_statement": old_stmt,
                "cues": clean_cues[:160],
                "parent_version_ids": [int(p) for p in parent_version_ids if int(p) > 0][:8],
            },
        )

        return {
            "ok": True,
            "id": new_id,
            "series_id": series_id,
            "version_num": ver_num,
            "status": status_new,
            "authority_tier": a_tier,
            "superseded_id": sup_id,
        }

    # ==========================================================================
    # Unified Portrait, User-Fact & Lesson Helpers (Best of v1 Soul + v2 Canonical)
    # ==========================================================================

    async def upsert_portrait(
        self,
        *,
        chat_id: int,
        user_id: int,
        display_name: str = "",
        username: str = "",
        portrait: str = "",
        debate_style: str = "",
        dynamic_note: str = "",
        respect: int = 0,
        trust: int = 0,
        friction: int = 0,
        authority_tier: int = int(AuthorityTier.PEER_ASSERTION),
        provenance: str = "inferred",
        source_msg_id: int = 0,
        authored_at: Optional[float] = None,
    ) -> dict[str, Any]:
        """Single-authority versioned relational portrait write (`family='portrait'` + `portrait_details` + `entity_aliases`)."""
        await self.ensure_schema()
        cid = int(chat_id)
        uid = int(user_id)
        if uid <= 0:
            return {"ok": False, "error": "invalid user_id"}
        stmt = (portrait or dynamic_note or display_name or f"участник id={uid}").strip()[:1200]
        p_meta = {
            "display_name": str(display_name or "")[:80],
            "username": str(username or "").lstrip("@")[:64],
            "respect": max(-10, min(10, int(respect or 0))),
            "trust": max(-10, min(10, int(trust or 0))),
            "friction": max(0, min(10, int(friction or 0))),
            "debate_style": str(debate_style or "")[:200],
            "dynamic_note": str(dynamic_note or "")[:240],
        }
        cues = [x for x in (p_meta["display_name"], p_meta["username"]) if len(x) >= 2]
        res = await self.upsert_memory_item(
            chat_id=cid,
            family="portrait",
            kind="portrait",
            subject_user_id=uid,
            speaker_user_id=0,
            slot_key=f"portrait_{uid}",
            statement=stmt,
            associative_cues=cues,
            provenance=provenance,
            authority_tier=authority_tier,
            salience=7,
            authored_at=authored_at,
            source_msg_id=source_msg_id,
            portrait_meta=p_meta,
            share_scope="federated" if portrait.strip() else "local",
        )
        if res.get("ok") and not res.get("rejected"):
            now = time.time()
            async with self.db._write_lock:
                for alias_raw in (p_meta["display_name"], p_meta["username"]):
                    an = _norm_alias(alias_raw)
                    if len(an) >= 2:
                        await self.conn.execute(
                            """INSERT OR IGNORE INTO entity_aliases(chat_id, alias_norm, display, user_id, valid_from, confidence)
                               VALUES(?, ?, ?, ?, ?, 0.9)""",
                            (cid, an, alias_raw[:64], uid, now),
                        )
                await self.conn.commit()
            self.invalidate_alias_cache(cid)
            emit_event(
                "portrait_write",
                chat_id=cid,
                user_id=uid,
                msg_id=int(source_msg_id or 0),
                ok=True,
                echo_info=False,
                data={
                    "action": "upsert",
                    "item_id": int(res.get("id") or 0),
                    "version_num": int(res.get("version_num") or 1),
                    "status": str(res.get("status") or ""),
                    "authority_tier": int(authority_tier),
                    "display_name": p_meta["display_name"],
                    "after_vec": {
                        "r": p_meta["respect"],
                        "t": p_meta["trust"],
                        "f": p_meta["friction"],
                    },
                    "dynamic_note": p_meta["dynamic_note"],
                    "debate_style": p_meta["debate_style"],
                    "portrait_preview": stmt[:240],
                },
            )
        return res

    async def nudge_portrait(
        self,
        *,
        chat_id: int,
        user_id: int,
        display_name: str = "",
        username: str = "",
        dynamic_note: str = "",
        respect_delta: int = 0,
        trust_delta: int = 0,
        friction_delta: int = 0,
        only_if_exists: bool = False,
        authority_tier: int = int(AuthorityTier.PEER_ASSERTION),
    ) -> dict[str, Any]:
        """Atomic delta update for relational portrait vector (`respect`/`trust`/`friction` + optional `dynamic_note`).
        Serialized with `_portrait_nudge_lock` so concurrent reactions/reflections never lose updates.
        Updates `portrait_details` in-place when an active portrait exists (preserving T4 admin edits
        and avoiding redundant version churn & vector re-embedding when statement text is unchanged)."""
        await self.ensure_schema()
        cid = int(chat_id)
        uid = int(user_id)
        if uid <= 0:
            return {"ok": False, "error": "invalid user_id"}
        async with self._portrait_nudge_lock:
            cur_p = await self.get_user_portrait(cid, uid)
            if only_if_exists and not cur_p:
                return {"ok": False, "skipped": True}
            if cur_p:
                item_id = int(cur_p["id"])
                new_dn = (display_name or str(cur_p.get("display_name") or ""))[:80]
                new_un = (username or str(cur_p.get("username") or "")).lstrip("@")[:64]
                new_dyn = (dynamic_note or str(cur_p.get("dynamic_note") or ""))[:240]
                old_r = int(cur_p.get("respect") or 0)
                old_t = int(cur_p.get("trust") or 0)
                old_f = int(cur_p.get("friction") or 0)
                new_r = max(-10, min(10, old_r + int(respect_delta or 0)))
                new_t = max(-10, min(10, old_t + int(trust_delta or 0)))
                new_f = max(0, min(10, old_f + int(friction_delta or 0)))
                prev_stage = str(cur_p.get("stage") or "")
                now = time.time()
                async with self.db._write_lock:
                    cur_ec = await self.conn.execute(
                        "SELECT COUNT(*) AS n FROM relationship_events WHERE chat_id = ? AND user_id = ?",
                        (cid, uid),
                    )
                    ev_row = await cur_ec.fetchone()
                    ev_cnt = int((ev_row["n"] if ev_row else 0) or 0)
                    new_stage, _ = compute_relationship_stage(
                        new_r, new_t, new_f, ev_cnt, prev_stage=prev_stage
                    )
                    await self.conn.execute(
                        """INSERT INTO portrait_details(item_version_id, display_name, username, respect, trust, friction, debate_style, dynamic_note, stage)
                           VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(item_version_id) DO UPDATE SET
                             display_name=excluded.display_name, username=excluded.username,
                             respect=excluded.respect, trust=excluded.trust, friction=excluded.friction,
                             dynamic_note=excluded.dynamic_note, stage=excluded.stage""",
                        (item_id, new_dn, new_un, new_r, new_t, new_f, str(cur_p.get("debate_style") or "")[:200], new_dyn, new_stage),
                    )
                    await self.conn.execute(
                        "UPDATE memory_items SET modified_at = ?, version_num = version_num + 1 WHERE id = ?",
                        (now, item_id),
                    )
                    await self.conn.commit()
                new_ver = int(cur_p.get("version_num") or 1) + 1
                emit_event(
                    "portrait_write",
                    chat_id=cid,
                    user_id=uid,
                    ok=True,
                    echo_info=False,
                    data={
                        "action": "nudge_in_place",
                        "item_id": item_id,
                        "version_num": new_ver,
                        "display_name": new_dn,
                        "before_vec": {"r": old_r, "t": old_t, "f": old_f},
                        "after_vec": {"r": new_r, "t": new_t, "f": new_f},
                        "delta": {
                            "r": int(respect_delta or 0),
                            "t": int(trust_delta or 0),
                            "f": int(friction_delta or 0),
                        },
                        "dynamic_note": new_dyn,
                    },
                )
                return {
                    "ok": True,
                    "id": item_id,
                    "in_place": True,
                    "version_num": new_ver,
                    "respect": new_r,
                    "trust": new_t,
                    "friction": new_f,
                }
            return await self.upsert_portrait(
                chat_id=cid,
                user_id=uid,
                display_name=display_name,
                username=username,
                portrait="",
                debate_style="",
                dynamic_note=dynamic_note,
                respect=int(respect_delta or 0),
                trust=int(trust_delta or 0),
                friction=int(friction_delta or 0),
                authority_tier=authority_tier,
                provenance="inferred",
            )

    async def get_user_portrait(self, chat_id: int, user_id: int) -> Optional[dict[str, Any]]:
        """Return active canonical portrait + relational vector for (chat_id, user_id)."""
        await self.ensure_schema()
        cur = await self.ro_conn.execute(
            """SELECT m.id, m.scope_chat_id AS chat_id, m.subject_user_id AS user_id,
                      m.statement AS portrait, m.modified_at AS updated_at, m.version_num,
                      m.authority_tier, m.pinned,
                      COALESCE(pd.display_name, '') AS display_name,
                      COALESCE(pd.username, '') AS username,
                      COALESCE(pd.respect, 0) AS respect,
                      COALESCE(pd.trust, 0) AS trust,
                      COALESCE(pd.friction, 0) AS friction,
                      COALESCE(pd.debate_style, '') AS debate_style,
                      COALESCE(pd.dynamic_note, '') AS dynamic_note,
                      COALESCE(pd.stage, '') AS stage
               FROM memory_items m
               LEFT JOIN portrait_details pd ON pd.item_version_id = m.id
               WHERE m.scope_chat_id = ? AND m.subject_user_id = ?
                 AND m.family = 'portrait' AND m.status = 'active' AND m.superseded_by_id IS NULL
               ORDER BY m.id DESC LIMIT 1""",
            (int(chat_id), int(user_id)),
        )
        r = await cur.fetchone()
        return dict(r) if r else None

    async def get_active_facts_for_user(
        self,
        chat_id: int,
        user_id: int,
        *,
        limit: int = 24,
        kinds: Sequence[str] = ("fact", "preference"),
    ) -> list[dict[str, Any]]:
        """Return active canonical L1 atomic user facts/preferences (strictly excluding open_loops & agenda reminders!)."""
        await self.ensure_schema()
        k_list = [str(k) for k in kinds if str(k)] or ["fact", "preference"]
        ph = ",".join("?" for _ in k_list)
        cur = await self.ro_conn.execute(
            f"""SELECT id, statement, kind, salience, pinned, provenance, authority_tier, authored_at
                FROM memory_items
                WHERE scope_chat_id = ? AND subject_user_id = ?
                  AND family = 'atomic' AND kind IN ({ph})
                  AND status = 'active' AND superseded_by_id IS NULL
                ORDER BY pinned DESC, salience DESC, id DESC LIMIT ?""",
            (int(chat_id), int(user_id), *k_list, max(1, min(60, int(limit)))),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def archive_slot(self, chat_id: int, slot_key: str) -> int:
        """Archive all active memory items matching `(chat_id, slot_key)` (e.g. completed/cancelled `agenda_{id}`)."""
        await self.ensure_schema()
        sk = str(slot_key or "").strip()
        if sk.startswith("operational:"):
            raise PermissionError("reserved skill slot")
        if not sk:
            return 0
        cid = int(chat_id)
        now = time.time()
        ids: list[int] = []
        async with self.db._write_lock:
            if cid != 0:
                cur = await self.conn.execute(
                    "SELECT id, scope_chat_id FROM memory_items WHERE scope_chat_id = ? AND slot_key = ? AND status IN ('active', 'cooling')",
                    (cid, sk),
                )
            else:
                cur = await self.conn.execute(
                    "SELECT id, scope_chat_id FROM memory_items WHERE slot_key = ? AND status IN ('active', 'cooling')",
                    (sk,),
                )
            rows = await cur.fetchall()
            touched_cids: set[int] = set()
            for r in rows:
                iid = int(r["id"])
                ids.append(iid)
                touched_cids.add(int(r["scope_chat_id"]))
                await self.conn.execute(
                    "UPDATE memory_items SET status = 'archived', modified_at = ? WHERE id = ?",
                    (now, iid),
                )
                await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (iid,))
            if ids:
                await self.conn.commit()
        if ids:
            await self._delete_vec_items(ids)
            for tc in touched_cids:
                self._bump_corpus_rev(tc)
        return len(ids)

    async def refresh_global_snapshots(self) -> int:
        """Republish world snapshots for all known chats after a scope_chat_id=0 (global) lesson/rule change."""
        await self.ensure_schema()
        cur = await self.conn.execute(
            """SELECT chat_id FROM memory_snapshots
               UNION
               SELECT chat_id FROM chats WHERE chat_id != 0"""
        )
        cids = [int(r["chat_id"]) for r in await cur.fetchall()]
        for tc in cids:
            try:
                await self.publish_world_snapshot(tc, force=True)
            except Exception:
                pass
        return len(cids)

    async def list_active_lessons(
        self, chat_id: int, *, include_global: bool = True, limit: int = 8
    ) -> list[dict[str, Any]]:
        """Return active experiential/Hermes lessons (`family='experience'`) for chat_id (+ optional global scope=0)."""
        await self.ensure_schema()
        scopes = [0, int(chat_id)] if (include_global and int(chat_id) != 0) else [int(chat_id)]
        ph = ",".join("?" for _ in scopes)
        cur = await self.ro_conn.execute(
            f"""SELECT id, scope_chat_id, kind, statement, salience, pinned, authored_at, version_num
                FROM memory_items
                WHERE scope_chat_id IN ({ph}) AND family = 'experience'
                  AND COALESCE(subject_user_id,0)=0 AND kind<>'operational_skill'
                  AND status = 'active' AND superseded_by_id IS NULL
                ORDER BY pinned DESC, salience DESC, id DESC LIMIT ?""",
            (*scopes, max(1, min(30, int(limit)))),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def replace_lessons(self, chat_id: int, shown: dict[int, dict], replacements: list[dict]) -> None:
        """Publish all children, their derivations and parent retirements as one SQLite unit."""
        await self.ensure_schema()
        new_items = []
        parents = set()
        now = time.time()
        async with self.db._write_lock:
            await self.conn.execute("SAVEPOINT lesson_replacement")
            self._lesson_writer = asyncio.current_task()
            try:
                for proposal in replacements:
                    ids = proposal["parent_version_ids"]
                    if not ids or parents.intersection(ids) or len(set(ids)) != len(ids):
                        raise ValueError("Missing or overlapping parents")
                    parents.update(ids)
                    people = set()
                    subjects = set()
                    local = False
                    for pid in ids:
                        cur = await self.conn.execute(
                            """SELECT subject_user_id, share_scope, statement, version_num FROM memory_items
                               WHERE id=? AND scope_chat_id=? AND family='experience' AND status='active'
                               AND kind!='operational_skill' AND superseded_by_id IS NULL AND pinned=0 AND authority_tier < ?""",
                            (pid, chat_id, int(AuthorityTier.ADMIN_POLICY)),
                        )
                        row = await cur.fetchone()
                        if (not row or pid not in shown or row["statement"] != shown[pid]["statement"]
                                or row["version_num"] != shown[pid]["version_num"]):
                            raise ValueError("Stale or protected lesson")
                        subjects.add(int(row["subject_user_id"] or 0))
                        local |= row["share_scope"] == "local"
                        cur = await self.conn.execute(
                            "SELECT user_id FROM memory_item_people WHERE item_version_id=?", (pid,))
                        people.update(int(p[0]) for p in await cur.fetchall())
                    # Archive this proposal's own parents inside the SAVEPOINT before upsert so consolidating
                    # into a phrasing matching one of the proposal's OWN parents does not self-dedup and abort
                    # the batch, while external duplicates still raise and roll back the SAVEPOINT cleanly.
                    await self.conn.executemany(
                        """UPDATE memory_items SET status='archived', valid_to=?, modified_at=?,
                           version_num=version_num+1 WHERE id=?""", [(now, now, pid) for pid in ids])
                    await self.conn.executemany("DELETE FROM memory_fts_v3 WHERE item_id=?", [(pid,) for pid in ids])
                    result = await self.upsert_memory_item(
                        chat_id=chat_id, family="experience", provenance="inferred",
                        authority_tier=int(AuthorityTier.PEER_ASSERTION), mentioned_user_ids=sorted(people),
                        subject_user_id=next(iter(subjects)) if len(subjects) == 1 else 0,
                        share_scope="local" if local else "federated", **proposal,
                    )
                    if not result.get("ok") or result.get("status") != "active" or result.get("deduped"):
                        raise ValueError("Lesson not saved")
                    new_items.append((result["id"], proposal))
                await self.conn.execute("RELEASE lesson_replacement")
            except BaseException:
                await self.conn.execute("ROLLBACK TO lesson_replacement")
                await self.conn.execute("RELEASE lesson_replacement")
                raise
            finally:
                self._lesson_writer = None
            self._bump_corpus_rev(chat_id)
        await self._delete_vec_items(list(parents))
        for item_id, proposal in new_items:
            self._schedule_vec_index(chat_id=chat_id, item_id=item_id, family="experience",
                                     kind=proposal["kind"], statement=proposal["statement"], authored_at=now)

    async def update_inferred_item(self, *, item_id: int, expected_chat_id: int, statement: str,
                                   source_msg_id: int, associative_cues=None):
        """Only the compressor can create a low-authority revision of a situation."""
        return await self.change_item(
            item_id=item_id, op="supersede", expected_chat_id=expected_chat_id,
            statement=statement, source_msg_id=source_msg_id, associative_cues=associative_cues,
            authority_tier=int(AuthorityTier.PEER_ASSERTION),
            reason="compress_situation_update", _inferred=True,
        )

    async def change_item(
        self,
        *,
        item_id: int,
        op: str,
        expected_version: Optional[int] = None,
        statement: str = "",
        associative_cues: Optional[Sequence[str]] = None,
        source_msg_id: int = 0,
        actor_user_id: int = 0,
        authority_tier: int = int(AuthorityTier.ADMIN_POLICY),
        reason: str = "",
        expected_chat_id: Optional[int] = None,
        merge_ids: Optional[Sequence[int]] = None,
        _inferred: bool = False,
        _story_versions: Optional[dict[int, int]] = None,
        _story_mids: Sequence[int] = (),
        _participants: Sequence[int] = (),
        _salience: Optional[int] = None,
        _epochs=None,
    ) -> dict[str, Any]:
        """Exact-version mutation (`pin`, `unpin`, `supersede`, `archive`, `resolve_loop`, `merge`)
        with 409 Conflict & scope/authority guards."""
        await self.ensure_schema()
        now = time.time()
        op_l = str(op or "").strip().lower()
        ret_val: Optional[dict[str, Any]] = None
        vec_del_ids: list[int] = []
        vec_add_spec: Optional[dict[str, Any]] = None
        touched_world_family = False
        touched_world_cid = 0
        mut_meta: dict[str, Any] = {}
        async with self.db._write_lock:
            cur = await self.conn.execute("SELECT * FROM memory_items WHERE id = ?", (int(item_id),))
            row = await cur.fetchone()
            if not row:
                raise KeyError(f"Memory item #{item_id} not found")
            if row["kind"] == "operational_skill":
                raise PermissionError("reserved skill mutation")
            if str(row["status"]) in ("erased", "quarantined"):
                raise KeyError(f"Memory item #{item_id} unavailable")
            cid = int(row["scope_chat_id"])
            touched_world_family = str(row["family"] or "") in ("culture", "situation", "experience")
            touched_world_cid = cid
            mut_meta = {
                "chat_id": cid,
                "family": str(row["family"] or ""),
                "kind": str(row["kind"] or ""),
                "old_status": str(row["status"] or ""),
                "old_statement": str(row["statement"] or "")[:240],
                "old_pinned": bool(row["pinned"]),
            }
            # Reject fenced/erased items BEFORE expected_version check so stale 409 never leaks erased text!
            cur_f = await self.conn.execute(
                """SELECT 1 FROM memory_item_people p
                   JOIN memory_erasure_fences f ON f.user_id = p.user_id AND f.chat_id IN (0, ?)
                   WHERE p.item_version_id = ? AND ? <= f.cutoff_ts LIMIT 1""",
                (cid, int(item_id), float(row["authored_at"])),
            )
            if await cur_f.fetchone():
                raise KeyError(f"Memory item #{item_id} unavailable (erased)")
            if expected_chat_id is not None and cid != int(expected_chat_id):
                raise PermissionError(f"Cross-chat mutation blocked: item #{item_id} belongs to chat {cid}")
            sub_uid = int(row["subject_user_id"] or 0)
            eff_tier = int(authority_tier)
            if _inferred:
                if (op_l != "supersede" or row["family"] != "situation"
                        or row["status"] not in ("active", "cooling") or row["pinned"]
                        or row["superseded_by_id"] or eff_tier > int(AuthorityTier.PEER_ASSERTION)):
                    raise PermissionError("ineligible automatic revision")
            if op_l == "archive" and row["pinned"] and eff_tier < int(AuthorityTier.ADMIN_POLICY):
                raise PermissionError("pinned memory")
            if eff_tier < int(AuthorityTier.ADMIN_POLICY):
                # Self-authority (T2/T3) applies ONLY to items whose subject is the actor themselves!
                # Chat-level items (sub_uid == 0: culture/situation/experience/open_loop) downgrade to PEER_ASSERTION.
                if eff_tier in (2, 3) and (sub_uid <= 0 or (int(actor_user_id or 0) > 0 and int(actor_user_id) != sub_uid)):
                    eff_tier = int(AuthorityTier.PEER_ASSERTION)
                if op_l in ("pin", "unpin"):
                    raise PermissionError("Only owner/admin policy can pin or unpin memory items")
            if eff_tier < int(row["authority_tier"]) and eff_tier < int(AuthorityTier.ADMIN_POLICY):
                raise PermissionError(
                    f"Authority tier {eff_tier} cannot mutate item #{item_id} (tier {row['authority_tier']})"
                )
            if expected_version is not None and int(row["version_num"]) != int(expected_version):
                raise VersionConflictError(
                    f"stale_ref: expected version {expected_version}, got {row['version_num']}",
                    current_item=dict(row),
                )
            sources = {}
            if _story_versions:
                sources = await self._story_sources(cid, _story_mids, _epochs)
                actor_user_id = sources[source_msg_id]["sender_id"]
                for target, version in _story_versions.items():
                    match = await (await self.conn.execute("""SELECT 1 FROM memory_items
                        WHERE id=? AND scope_chat_id=? AND version_num=? AND status='active'
                        AND kind IN ('open_loop','storyline') AND story_state='open'
                        AND pinned=0 AND superseded_by_id IS NULL AND authority_tier<=?""",
                        (target, cid, version, eff_tier))).fetchone()
                    if not match:
                        raise VersionConflictError("stale or protected story")
                for uid in _participants:
                    if await (await self.conn.execute("""SELECT 1 FROM memory_erasure_fences
                        WHERE user_id=? AND chat_id IN (0,?) AND cutoff_ts>=?""",
                        (uid, cid, row["authored_at"]))).fetchone():
                        raise PermissionError("erasure_fence")
            activity = max((x["ts"] for x in sources.values()), default=now)
            if not sources and source_msg_id and row["kind"] in STORY_KINDS:
                message = await (await self.conn.execute("SELECT ts FROM messages WHERE chat_id=? AND msg_id=?",
                                                         (cid,source_msg_id))).fetchone()
                if message:
                    activity = message["ts"]
            if op_l in ("pin", "unpin"):
                new_pin = 1 if op_l == "pin" else 0
                new_ver = int(row["version_num"]) + 1
                await self.conn.execute(
                    "UPDATE memory_items SET pinned = ?, version_num = ?, modified_at = ? WHERE id = ?",
                    (new_pin, new_ver, now, int(item_id)),
                )
                updated = await self._cache_row(cid, item_id)
                await self.conn.commit()
                self._bump_corpus_rev(cid, inc_sup_id=item_id, inc_new_row=updated)
                ret_val = {"ok": True, "id": int(item_id), "pinned": bool(new_pin), "version_num": new_ver}
            elif op_l in ("archive", "resolve_loop"):
                new_ver = int(row["version_num"]) + 1
                await save_story_state(self.conn, row, source_msg_id, now)
                if op_l == "resolve_loop" and source_msg_id:
                    await self.conn.execute(
                        """INSERT OR IGNORE INTO memory_evidence(
                        item_version_id,chat_id,msg_id,content_rev,speaker_user_id,polarity,authority_tier,
                        source_event_key,snippet,created_at) VALUES(?,?,?,?,?,1,?,?,?,?)""",
                        (item_id,cid,source_msg_id,await source_revision(self.conn, cid, source_msg_id, now),
                         actor_user_id,eff_tier,
                         f"resolve_loop:{item_id}:{new_ver}",reason[:240],now))
                await self.conn.execute(
                    "UPDATE memory_items SET status = 'archived', valid_to = COALESCE(valid_to, ?), version_num = ?, modified_at = ? WHERE id = ?",
                    (now, new_ver, now, int(item_id)),
                )
                if op_l == "resolve_loop" and row["kind"] in STORY_KINDS:
                    await self.conn.execute("""UPDATE memory_items SET story_state='resolved',
                        last_activity_at=max(last_activity_at,?) WHERE id=?""", (activity, item_id))
                    await self._add_story_evidence(item_id, cid, sources, (), eff_tier, now)
                await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(item_id),))
                if row["family"] == "situation":
                    await self.conn.execute(
                        "UPDATE situation_details SET stage = 'archived', heat = 0.0 WHERE item_version_id = ?",
                        (int(item_id),),
                    )
                await self.conn.commit()
                self._bump_corpus_rev(cid, inc_sup_id=item_id)
                vec_del_ids.append(int(item_id))
                ret_val = {
                    "ok": True,
                    "id": int(item_id),
                    "status": "resolved" if op_l == "resolve_loop" else "archived",
                    "version_num": new_ver,
                }
            elif op_l not in ("supersede", "merge"):
                raise ValueError(f"Unsupported op: {op}")
            else:
                if not statement.strip():
                    raise ValueError(f"{op_l} requires non-empty statement")
                valid_merge_ids: list[int] = []
                if op_l == "merge":
                    raw_mids = [int(x) for x in (merge_ids or ()) if int(x) > 0 and int(x) != int(item_id)]
                    targets = list(dict.fromkeys(raw_mids))
                    for mid in (targets if _story_versions else targets[:12]):
                        cur_m = await self.conn.execute("SELECT * FROM memory_items WHERE id = ?", (mid,))
                        mrow = await cur_m.fetchone()
                        if not mrow or str(mrow["status"]) not in ("active", "cooling"):
                            continue
                        if mrow["kind"] == "operational_skill":
                            raise PermissionError("reserved skill mutation")
                        if int(mrow["scope_chat_id"]) != cid:
                            raise PermissionError(f"Cross-chat merge blocked: item #{mid} belongs to chat {mrow['scope_chat_id']}")
                        if eff_tier < int(mrow["authority_tier"]) and eff_tier < int(AuthorityTier.ADMIN_POLICY):
                            raise PermissionError(f"Authority tier {eff_tier} cannot merge item #{mid} (tier {mrow['authority_tier']})")
                        valid_merge_ids.append(mid)

                await save_story_state(self.conn, row, source_msg_id, now)
                for mid in valid_merge_ids:
                    parent = await (await self.conn.execute("SELECT * FROM memory_items WHERE id=?", (mid,))).fetchone()
                    await save_story_state(self.conn, parent, source_msg_id, now)
                # Mark old version superseded & insert exact replacement preserving authored_at unless newer
                new_ver = int(row["version_num"]) + 1
                cues_str = (
                    " | ".join(str(c).strip()[:64] for c in associative_cues if str(c).strip())
                    if associative_cues is not None
                    else str(row["associative_cues"] or "")
                )
                await self.conn.execute(
                    "UPDATE memory_items SET status = 'superseded', story_state=CASE WHEN kind IN ('open_loop','storyline') THEN 'superseded' ELSE story_state END, valid_to = ?, modified_at = ? WHERE id = ?",
                    (now, now, int(item_id)),
                )
                await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (int(item_id),))
                row_origin = int(row["origin_chat_id"]) if "origin_chat_id" in row.keys() and row["origin_chat_id"] else cid
                row_share = str(row["share_scope"]) if "share_scope" in row.keys() and row["share_scope"] else "federated"
                cur_n = await self.conn.execute(
                    """INSERT INTO memory_items(
                         series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope, family, kind, subject_user_id, slot_key,
                         statement, associative_cues, provenance, authority_tier, status, superseded_by_id,
                         confidence, salience, pinned, authored_at, valid_from, valid_to, recorded_at,
                         modified_at, last_confirmed_at, last_verified_use_at, verified_use_count, version_num
                       ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,?,?,?,?,?,NULL,?,?,?,?,?,?)""",
                    (
                        row["series_id"], cid, row_origin, row["visibility_scope"], row_share, row["family"], row["kind"],
                        int(row["subject_user_id"]), row["slot_key"], statement.strip()[:1200], cues_str,
                        "inferred" if _inferred else (
                            "admin_policy" if eff_tier >= 4 else ("self_confirmed" if eff_tier >= 3 else "peer_report")
                        ),
                        int(eff_tier), "active", min(float(row["confidence"]), 0.9) if _inferred else 0.9, int(row["salience"]), int(row["pinned"]),
                        float(row["authored_at"]), now, now, now, now, float(row["last_verified_use_at"]),
                        int(row["verified_use_count"]), new_ver,
                    ),
                )
                new_id = int(cur_n.lastrowid or 0)
                await self.conn.execute("UPDATE memory_items SET superseded_by_id = ? WHERE id = ?", (new_id, int(item_id)))
                if row["kind"] in STORY_KINDS:
                    await self.conn.execute("""UPDATE memory_items SET story_state='open',
                        last_activity_at=max(?,?), last_confirmed_at=max(?,?), salience=? WHERE id=?""",
                        (activity if source_msg_id else row["last_activity_at"], row["last_activity_at"],
                         activity if source_msg_id else row["last_confirmed_at"], row["last_confirmed_at"],
                         max(1,min(10,int(_salience or row["salience"]))),new_id))
                    await self._add_story_evidence(new_id, cid, {k:v for k,v in sources.items() if k != source_msg_id},
                                                   _participants, eff_tier, now)
                    await self.conn.executemany("""INSERT OR IGNORE INTO memory_derivations
                        VALUES(?,?,'derived_from',?)""", [(i,new_id,now) for i in (item_id,*valid_merge_ids)])
                for mid in valid_merge_ids:
                    await self.conn.execute(
                        "UPDATE memory_items SET status = 'archived', story_state=CASE WHEN kind IN ('open_loop','storyline') THEN 'superseded' ELSE story_state END, valid_to = COALESCE(valid_to, ?), superseded_by_id = ?, modified_at = ? WHERE id = ?",
                        (now, new_id, now, mid),
                    )
                    await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (mid,))
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) "
                        "SELECT ?, user_id, role FROM memory_item_people WHERE item_version_id = ?",
                        (new_id, mid),
                    )
                    vec_del_ids.append(mid)
                if row["family"] == "portrait":
                    await self.conn.execute(
                        """INSERT OR REPLACE INTO portrait_details(item_version_id, display_name, username, respect, trust, friction, debate_style, dynamic_note, stage)
                           SELECT ?, display_name, username, respect, trust, friction, debate_style, dynamic_note, stage
                           FROM portrait_details WHERE item_version_id = ?""",
                        (new_id, int(item_id)),
                    )
                elif row["family"] == "situation":
                    await self.conn.execute(
                        """INSERT OR REPLACE INTO situation_details(item_version_id, title, stage, heat, last_obs_at, last_use_at, open_topic_key)
                           SELECT ?, title, stage, heat, last_obs_at, last_use_at, open_topic_key
                           FROM situation_details WHERE item_version_id = ?""",
                        (new_id, int(item_id)),
                    )
                await self.conn.execute(
                    """INSERT OR IGNORE INTO memory_evidence(
                         item_version_id, chat_id, msg_id, content_rev, speaker_user_id, polarity, authority_tier, source_event_key, snippet, created_at
                       ) VALUES(?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                    (new_id, cid, int(source_msg_id or 0), await source_revision(self.conn, cid, source_msg_id, now),
                     int(actor_user_id or 0), int(eff_tier), f"{op_l}:{item_id}->{new_id}", (reason or statement)[:240], now),
                )
                # Copy people linkage & mark downstream derived items as needing refresh
                await self.conn.execute(
                    "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) "
                    "SELECT ?, user_id, role FROM memory_item_people WHERE item_version_id = ?",
                    (new_id, int(item_id)),
                )
                if int(actor_user_id or 0) > 0:
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO memory_item_people(item_version_id, user_id, role) VALUES(?, ?, 'speaker')",
                        (new_id, int(actor_user_id)),
                    )
                cur_der = await self.conn.execute(
                    "SELECT derived_version_id FROM memory_derivations WHERE parent_version_id = ?",
                    (int(item_id),),
                )
                stale_derived = [int(r["derived_version_id"]) for r in await cur_der.fetchall()]
                await self._sync_fts_row(new_id)
                new_row = await self._cache_row(cid, new_id)
                await self.conn.commit()
                self._bump_corpus_rev(cid, inc_sup_id=item_id, removed_ids=valid_merge_ids, inc_new_row=new_row)
                vec_del_ids.append(int(item_id))
                vec_add_spec = {
                    "chat_id": cid,
                    "item_id": new_id,
                    "family": str(row["family"]),
                    "kind": str(row["kind"]),
                    "statement": statement.strip()[:1200],
                    "associative_cues": cues_str,
                    "authored_at": float(row["authored_at"]),
                }
                ret_val = {
                    "ok": True,
                    "old_id": int(item_id),
                    "new_id": new_id,
                    "version_num": new_ver,
                    "stale_derived_ids": stale_derived,
                }
                if op_l == "merge":
                    ret_val["merged_ids"] = valid_merge_ids

        if vec_del_ids:
            await self._delete_vec_items(vec_del_ids)
        if vec_add_spec is not None:
            self._schedule_vec_index(**vec_add_spec)
        if touched_world_family and ret_val and ret_val.get("ok"):
            try:
                if touched_world_cid == 0:
                    await self.refresh_global_snapshots()
                else:
                    await self.publish_world_snapshot(touched_world_cid, force=True)
            except Exception:
                pass
        if ret_val and ret_val.get("ok"):
            emit_event(
                "memory_mutate",
                chat_id=int(mut_meta.get("chat_id", touched_world_cid)),
                user_id=int(actor_user_id or 0),
                msg_id=int(source_msg_id or 0),
                ok=True,
                echo_info=True,
                data={
                    "op": op_l,
                    "item_id": int(item_id),
                    "new_id": ret_val.get("new_id"),
                    "family": mut_meta.get("family", ""),
                    "kind": mut_meta.get("kind", ""),
                    "authority_tier": int(authority_tier),
                    "reason": str(reason or "")[:160],
                    "old_status": mut_meta.get("old_status", ""),
                    "new_status": ret_val.get("status", "active" if op_l == "supersede" else mut_meta.get("old_status", "")),
                    "old_statement": mut_meta.get("old_statement", ""),
                    "new_statement": statement.strip()[:240] if op_l == "supersede" else "",
                    "pinned": ret_val.get("pinned"),
                    "stale_derived_ids": ret_val.get("stale_derived_ids") or [],
                },
            )
        return ret_val or {"ok": False}

    # ==========================================================================
    # Eq. 5 — Cross-Chat Overlap Federation & Cache-Preserving 50-Msg Window
    # ==========================================================================

    @staticmethod
    def _canonical_pair(chat_a: int, chat_b: int) -> tuple[int, int]:
        a, b = int(chat_a), int(chat_b)
        return (a, b) if a < b else (b, a)

    async def _get_active_human_sets(
        self,
        *,
        window_days: int = 60,
        min_msgs: int = 2,
        bot_self_id: int = 0,
    ) -> tuple[dict[int, dict[str, Any]], dict[int, set[int]]]:
        """Return (eligible_group_chats_by_id, active_human_user_ids_by_chat).
        Strictly excludes DMs (chat_id > 0 or chat_type == 'dm'), disabled chats, bots, and anonymous admins.
        """
        await self.ensure_schema()
        cur_c = await self.ro_conn.execute(
            "SELECT chat_id, title, chat_type, enabled FROM chats WHERE chat_id < 0 AND COALESCE(chat_type, 'group') != 'dm'"
        )
        chats_meta: dict[int, dict[str, Any]] = {}
        for r in await cur_c.fetchall():
            cid = int(r["chat_id"])
            chats_meta[cid] = {
                "chat_id": cid,
                "title": str(r["title"] or f"chat_{cid}"),
                "chat_type": str(r["chat_type"] or "group"),
                "enabled": bool(r["enabled"]),
            }

        cutoff_ts = time.time() - max(1, int(window_days)) * 86400.0
        active_by_chat: dict[int, set[int]] = {cid: set() for cid in chats_meta}
        cur_m = await self.ro_conn.execute(
            """SELECT chat_id, sender_id, COUNT(*) AS cnt
               FROM messages
               WHERE chat_id < 0 AND is_bot = 0 AND sender_id > 0 AND ts >= ?
               GROUP BY chat_id, sender_id
               HAVING COUNT(*) >= ?""",
            (cutoff_ts, max(1, int(min_msgs))),
        )
        for r in await cur_m.fetchall():
            cid = int(r["chat_id"])
            uid = int(r["sender_id"])
            if bot_self_id and uid == int(bot_self_id):
                continue
            if cid in active_by_chat:
                active_by_chat[cid].add(uid)
        return chats_meta, active_by_chat

    async def recompute_chat_federation(self, *, bot_self_id: int = 0) -> dict[str, Any]:
        """Recompute pairwise Eq. 5 overlap metrics across all non-DM group chats.
        Preserves admin 'linked' and 'blocked' overrides; updates or expires 'auto' links as the 60d window moves.
        """
        await self.ensure_schema()
        pol = (await self.get_effective_policy(0))["effective"]
        win_days = int(pol.get("federation_window_days", 60))
        min_sh = int(pol.get("federation_min_shared", 3))
        min_each = int(pol.get("federation_min_active_each", 3))
        min_ov = float(pol.get("federation_min_overlap", 0.50))
        min_jac = float(pol.get("federation_min_jaccard", 0.15))

        chats_meta, active_by_chat = await self._get_active_human_sets(
            window_days=win_days, min_msgs=2, bot_self_id=bot_self_id
        )
        # Load per-chat effective federation policies upfront (bilateral strictest thresholds win!)
        policies_by_chat: dict[int, dict[str, Any]] = {}
        modes: dict[int, str] = {}
        for cid in chats_meta:
            p_c = (await self.get_effective_policy(cid))["effective"]
            policies_by_chat[cid] = p_c
            modes[cid] = str(p_c.get("federation_mode") or "auto_overlap")

        cids = sorted(chats_meta.keys())
        now = time.time()
        auto_qualified = 0
        expired_auto = 0
        evaluated_pairs: list[dict[str, Any]] = []

        async with self.db._write_lock:
            cur_ex = await self.conn.execute("SELECT chat_a, chat_b, status, origin FROM chat_federation_links")
            existing = {(int(r["chat_a"]), int(r["chat_b"])): dict(r) for r in await cur_ex.fetchall()}
            seen_pairs: set[tuple[int, int]] = set()

            for i in range(len(cids)):
                for j in range(i + 1, len(cids)):
                    ca, cb = self._canonical_pair(cids[i], cids[j])
                    seen_pairs.add((ca, cb))
                    ua, ub = active_by_chat.get(ca, set()), active_by_chat.get(cb, set())
                    pa, pb = policies_by_chat.get(ca, pol), policies_by_chat.get(cb, pol)
                    m = compute_chat_overlap(
                        ua, ub,
                        min_shared=max(int(pa.get("federation_min_shared", min_sh)), int(pb.get("federation_min_shared", min_sh))),
                        min_active_each=max(int(pa.get("federation_min_active_each", min_each)), int(pb.get("federation_min_active_each", min_each))),
                        min_overlap=max(float(pa.get("federation_min_overlap", min_ov)), float(pb.get("federation_min_overlap", min_ov))),
                        min_jaccard=max(float(pa.get("federation_min_jaccard", min_jac)), float(pb.get("federation_min_jaccard", min_jac))),
                    )
                    shared_ids = sorted(ua & ub)[:50]
                    ex = existing.get((ca, cb))
                    both_enabled_auto = (
                        chats_meta[ca]["enabled"]
                        and chats_meta[cb]["enabled"]
                        and modes.get(ca) == "auto_overlap"
                        and modes.get(cb) == "auto_overlap"
                    )
                    if m.shared_count > 0 or ex is not None:
                        evaluated_pairs.append({
                            "chat_a": ca,
                            "chat_b": cb,
                            "shared_users": m.shared_count,
                            "overlap": round(m.overlap_ratio, 4),
                            "jaccard": round(m.jaccard, 4),
                            "qualified": bool(m.qualified and both_enabled_auto),
                            "reason": m.reason,
                            "existing_status": ex["status"] if ex else "",
                        })
                    if ex and ex["status"] in ("linked", "blocked"):
                        # Keep admin override status, refresh live overlap stats for visibility
                        await self.conn.execute(
                            """UPDATE chat_federation_links
                               SET overlap_ratio = ?, jaccard = ?, shared_users = ?, shared_user_ids_json = ?, updated_at = ?
                               WHERE chat_a = ? AND chat_b = ?""",
                            (m.overlap_ratio, m.jaccard, m.shared_count, json.dumps(shared_ids), now, ca, cb),
                        )
                    elif m.qualified and both_enabled_auto:
                        auto_qualified += 1
                        await self.conn.execute(
                            """INSERT INTO chat_federation_links(
                                 chat_a, chat_b, status, overlap_ratio, jaccard, shared_users, shared_user_ids_json, origin, updated_at
                               ) VALUES(?, ?, 'auto', ?, ?, ?, ?, 'auto_overlap', ?)
                               ON CONFLICT(chat_a, chat_b) DO UPDATE SET
                                 status='auto', overlap_ratio=excluded.overlap_ratio, jaccard=excluded.jaccard,
                                 shared_users=excluded.shared_users, shared_user_ids_json=excluded.shared_user_ids_json,
                                 origin='auto_overlap', updated_at=excluded.updated_at""",
                            (ca, cb, m.overlap_ratio, m.jaccard, m.shared_count, json.dumps(shared_ids), now),
                        )
                    elif ex and ex["status"] == "auto":
                        # Expired auto link (e.g. 60-day window shifted or chat switched mode/disabled)
                        await self.conn.execute(
                            "DELETE FROM chat_federation_links WHERE chat_a = ? AND chat_b = ? AND status = 'auto'",
                            (ca, cb),
                        )
                        expired_auto += 1

            # Also expire any orphaned 'auto' links whose chats were removed
            for (ca, cb), ex in existing.items():
                if ex["status"] == "auto" and (ca, cb) not in seen_pairs:
                    await self.conn.execute(
                        "DELETE FROM chat_federation_links WHERE chat_a = ? AND chat_b = ? AND status = 'auto'",
                        (ca, cb),
                    )
                    expired_auto += 1
            await self.conn.commit()
        self._fence_rev += 1
        self._eligible_cache.clear()
        self._fed_peers_cache.clear()
        emit_event(
            "federation_recompute",
            ok=True,
            echo_info=False,
            data={
                "chats_scanned": len(cids),
                "auto_qualified": auto_qualified,
                "expired_auto": expired_auto,
                "evaluated_pairs": evaluated_pairs[:16],
            },
        )
        return {
            "ok": True,
            "chats_scanned": len(cids),
            "auto_qualified": auto_qualified,
            "expired_auto": expired_auto,
        }

    async def set_federation_link(self, chat_a: int, chat_b: int, status: str) -> dict[str, Any]:
        """Admin explicit override for a non-DM chat pair: linked | blocked | auto (clears manual override & recomputes)."""
        await self.ensure_schema()
        st = str(status or "").strip().lower()
        if st not in ("linked", "blocked", "auto"):
            raise ValueError(f"Invalid federation link status: {status}")
        ca, cb = self._canonical_pair(chat_a, chat_b)
        if ca == cb or ca >= 0 or cb >= 0:
            raise ValueError("Federation is only allowed between two distinct non-DM group chats (chat_id < 0)")

        now = time.time()
        pol = (await self.get_effective_policy(0))["effective"]
        _, active_by_chat = await self._get_active_human_sets(window_days=int(pol.get("federation_window_days", 60)))
        ua, ub = active_by_chat.get(ca, set()), active_by_chat.get(cb, set())
        m = compute_chat_overlap(
            ua, ub,
            min_shared=int(pol.get("federation_min_shared", 3)),
            min_active_each=int(pol.get("federation_min_active_each", 3)),
            min_overlap=float(pol.get("federation_min_overlap", 0.50)),
            min_jaccard=float(pol.get("federation_min_jaccard", 0.15)),
        )
        shared_ids = sorted(ua & ub)[:50]
        if st == "auto":
            async with self.db._write_lock:
                await self.conn.execute("DELETE FROM chat_federation_links WHERE chat_a = ? AND chat_b = ?", (ca, cb))
                await self.conn.commit()
            # Recompute strictly OUTSIDE _write_lock to prevent asyncio.Lock re-entry deadlock!
            await self.recompute_chat_federation()
            return {"ok": True, "chat_a": ca, "chat_b": cb, "status": "auto", "qualified": m.qualified}

        async with self.db._write_lock:
            await self.conn.execute(
                """INSERT INTO chat_federation_links(
                     chat_a, chat_b, status, overlap_ratio, jaccard, shared_users, shared_user_ids_json, origin, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, 'admin', ?)
                   ON CONFLICT(chat_a, chat_b) DO UPDATE SET
                     status=excluded.status, overlap_ratio=excluded.overlap_ratio, jaccard=excluded.jaccard,
                     shared_users=excluded.shared_users, shared_user_ids_json=excluded.shared_user_ids_json,
                     origin='admin', updated_at=excluded.updated_at""",
                (ca, cb, st, m.overlap_ratio, m.jaccard, m.shared_count, json.dumps(shared_ids), now),
            )
            await self.conn.commit()
        self._fence_rev += 1
        self._eligible_cache.clear()
        self._fed_peers_cache.clear()
        return {
            "ok": True,
            "chat_a": ca,
            "chat_b": cb,
            "status": st,
            "overlap_ratio": m.overlap_ratio,
            "jaccard": m.jaccard,
            "shared_users": m.shared_count,
        }

    async def get_federated_peers(
        self,
        chat_id: int,
        *,
        pol_self: Optional[dict[str, Any]] = None,
        use_cache: bool = True,
    ) -> list[dict[str, Any]]:
        """Return strictly verified 1-hop federated peers for `chat_id`.
        Bilateral precedence invariants:
          1. DMs (chat_id >= 0 or chat_type == 'dm') NEVER federate -> [].
          2. `isolated` on EITHER endpoint vetoes ALL links (even 'linked').
          3. `blocked` link vetoes ALL federation for that pair.
          4. `manual_only` on EITHER endpoint vetoes 'auto' links (only explicit 'linked' allowed).
        """
        await self.ensure_schema()
        cid = int(chat_id)
        if cid >= 0:
            return []
        now_m = time.monotonic()
        if use_cache:
            c_fed = self._fed_peers_cache.get(cid)
            if c_fed is not None and (now_m - c_fed[0]) < 30.0:
                return [dict(p) for p in c_fed[1]]
        ro = self.ro_conn
        cur_self = await ro.execute("SELECT chat_id, chat_type, enabled FROM chats WHERE chat_id = ?", (cid,))
        self_row = await cur_self.fetchone()
        if self_row and str(self_row["chat_type"] or "group") == "dm":
            self._fed_peers_cache[cid] = (now_m, [])
            return []
        eff_pol = pol_self if pol_self is not None else (await self.get_effective_policy(cid))["effective"]
        mode_self = str(eff_pol.get("federation_mode") or "auto_overlap")
        if mode_self == "isolated":
            self._fed_peers_cache[cid] = (now_m, [])
            return []
        max_peers = max(1, min(12, int(eff_pol.get("federation_max_peers", 6))))

        cur_l = await ro.execute(
            """SELECT chat_a, chat_b, status, overlap_ratio, jaccard, shared_users, origin
               FROM chat_federation_links
               WHERE (chat_a = ? OR chat_b = ?) AND status IN ('auto', 'linked')""",
            (cid, cid),
        )
        rows = [dict(r) for r in await cur_l.fetchall()]
        if not rows:
            self._fed_peers_cache[cid] = (now_m, [])
            return []

        peers: list[dict[str, Any]] = []
        for r in rows:
            peer_id = int(r["chat_b"]) if int(r["chat_a"]) == cid else int(r["chat_a"])
            if peer_id >= 0:
                continue
            cur_p = await ro.execute("SELECT chat_id, title, chat_type, enabled FROM chats WHERE chat_id = ?", (peer_id,))
            prow = await cur_p.fetchone()
            if not prow or str(prow["chat_type"] or "group") == "dm":
                continue
            pol_peer = (await self.get_effective_policy(peer_id))["effective"]
            mode_peer = str(pol_peer.get("federation_mode") or "auto_overlap")
            # Bilateral veto: either isolated -> deny!
            if mode_peer == "isolated":
                continue
            # Bilateral manual_only veto: auto link requires BOTH sides in auto_overlap + enabled!
            if r["status"] == "auto":
                if mode_self != "auto_overlap" or mode_peer != "auto_overlap":
                    continue
                if not prow["enabled"] or (self_row and not self_row["enabled"]):
                    continue
            peers.append({
                "chat_id": peer_id,
                "title": str(prow["title"] or f"chat_{peer_id}"),
                "status": str(r["status"]),
                "overlap_ratio": float(r["overlap_ratio"] or 0.0),
                "jaccard": float(r["jaccard"] or 0.0),
                "shared_users": int(r["shared_users"] or 0),
                "origin": str(r["origin"] or "auto_overlap"),
            })
        peers.sort(key=lambda p: (0 if p["status"] == "linked" else 1, -p["overlap_ratio"], -p["shared_users"], p["chat_id"]))
        res_peers = peers[:max_peers]
        self._fed_peers_cache[cid] = (now_m, [dict(p) for p in res_peers])
        return res_peers

    async def list_federation_overview(self, chat_id: int) -> dict[str, Any]:
        """Full inspection matrix for Admin Panel 2.0: active peers + candidate sibling chats with live Eq. 5 metrics."""
        await self.ensure_schema()
        cid = int(chat_id)
        pol = (await self.get_effective_policy(cid))["effective"]
        win_days = int(pol.get("federation_window_days", 60))
        min_sh = int(pol.get("federation_min_shared", 3))
        min_each = int(pol.get("federation_min_active_each", 3))
        min_ov = float(pol.get("federation_min_overlap", 0.50))
        min_jac = float(pol.get("federation_min_jaccard", 0.15))

        chats_meta, active_by_chat = await self._get_active_human_sets(window_days=win_days, min_msgs=2)
        active_peers = await self.get_federated_peers(cid)
        active_peer_ids = {p["chat_id"] for p in active_peers}

        cur_l = await self.ro_conn.execute(
            "SELECT chat_a, chat_b, status, origin, updated_at FROM chat_federation_links WHERE chat_a = ? OR chat_b = ?",
            (cid, cid),
        )
        link_map: dict[int, dict[str, Any]] = {}
        for r in await cur_l.fetchall():
            pid = int(r["chat_b"]) if int(r["chat_a"]) == cid else int(r["chat_a"])
            link_map[pid] = dict(r)

        ua = active_by_chat.get(cid, set())
        candidates: list[dict[str, Any]] = []
        for other_id, meta in sorted(chats_meta.items()):
            if other_id == cid:
                continue
            ub = active_by_chat.get(other_id, set())
            m = compute_chat_overlap(
                ua, ub,
                min_shared=min_sh,
                min_active_each=min_each,
                min_overlap=min_ov,
                min_jaccard=min_jac,
            )
            lk = link_map.get(other_id)
            pol_o = (await self.get_effective_policy(other_id))["effective"]
            candidates.append({
                "chat_id": other_id,
                "title": meta["title"],
                "enabled": meta["enabled"],
                "peer_mode": str(pol_o.get("federation_mode") or "auto_overlap"),
                "active_humans_self": len(ua),
                "active_humans_peer": len(ub),
                "shared_users": m.shared_count,
                "overlap_ratio": m.overlap_ratio,
                "jaccard": m.jaccard,
                "auto_qualified": m.qualified,
                "auto_reason": m.reason,
                "link_status": lk["status"] if lk else "none",
                "link_origin": lk["origin"] if lk else "",
                "effective_federated": other_id in active_peer_ids,
            })
        candidates.sort(key=lambda x: (0 if x["effective_federated"] else 1, -x["shared_users"], -x["overlap_ratio"], x["chat_id"]))
        return {
            "chat_id": cid,
            "is_dm": cid >= 0,
            "federation_mode": str(pol.get("federation_mode") or "auto_overlap"),
            "active_humans_self": len(ua),
            "active_peers": active_peers,
            "candidates": candidates,
        }

    async def resolve_sliding_window(
        self,
        *,
        chat_id: int,
        thread_id: int = 0,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        from .dialogue_window import resolve_sliding_window
        return await resolve_sliding_window(self, chat_id=chat_id, thread_id=thread_id, dry_run=dry_run)

    # ==========================================================================
    # Eq. 1 Calibration & System 1 Local Fast Recall (0 Network RTT)
    # ==========================================================================

    async def _get_or_build_null_maxima(
        self,
        chat_id: int,
        lane: str,
        *,
        scope_chat_ids: Optional[Sequence[int]] = None,
        corpus_size: int = 0,
    ) -> list[float]:
        cid = int(chat_id)
        scopes = tuple(sorted({int(c) for c in (scope_chat_ids or [cid])}))
        scope_key = "|".join(_scope_token(c) for c in scopes)
        rev_sig = sum(self._corpus_revs.get(c, 0) * (idx + 1) for idx, c in enumerate(scopes))
        now_m = time.monotonic()
        cached = self._null_cache.get((scope_key, lane))
        if cached:
            c_rev, c_ts, c_sz, c_max = cached
            if c_rev == rev_sig:
                return c_max
            # For live corpora (>= 10 active items), return calibrated null distribution immediately
            # (stale-while-revalidate!) and trigger an async background refresh if expired so recall_system1 stays <20ms!
            if corpus_size >= 10 and c_sz >= 10:
                if abs(rev_sig - c_rev) >= 25 or (now_m - c_ts) >= 600.0:
                    rkey = (scope_key, lane)
                    if rkey not in self._null_refresh_inflight:
                        self._null_refresh_inflight.add(rkey)
                        async def _bg_refresh_null() -> None:
                            try:
                                await self._compute_null_maxima(scopes, scope_key, lane, rev_sig, corpus_size)
                            except Exception:
                                pass
                            finally:
                                self._null_refresh_inflight.discard(rkey)
                        try:
                            asyncio.get_running_loop().create_task(_bg_refresh_null())
                        except Exception:
                            self._null_refresh_inflight.discard(rkey)
                return c_max
        return await self._compute_null_maxima(scopes, scope_key, lane, rev_sig, corpus_size)

    async def _compute_null_maxima(
        self,
        scopes: tuple[int, ...],
        scope_key: str,
        lane: str,
        rev_sig: int,
        corpus_size: int,
    ) -> list[float]:
        now_m = time.monotonic()
        maxima: list[float] = []
        if lane == "lexical":
            # Evaluate held-out no-answer probes over the EXACT SAME scope union (post-federation calibration).
            # CRITICAL: NEVER tile 30 probes x34! Each probe appears AT MOST ONCE in M=999 (padded with 0.0)
            # so a single accidental domain-word collision yields p=2/1000 instead of 34/1000 blackout!
            raw_scores: list[float] = []
            # Keep 30 sequential FTS5 null-calibration probes strictly off the live RO pool (bg_ro_conn)
            # so background/first-turn calibration never starves concurrent live pre-turn gather queries!
            null_ro = getattr(self.db, "bg_ro_conn", None) or self.ro_conn
            for nq in _NULL_QUERY_SEED_PHRASES:
                m_q = _build_multi_scope_fts_match(scopes, nq)
                if not m_q:
                    raw_scores.append(0.0)
                    continue
                try:
                    cur = await null_ro.execute(
                        """SELECT (-bm25(memory_fts_v3, 0.0, 6.0, 3.0, 1.0)) AS s
                           FROM memory_fts_v3
                           WHERE memory_fts_v3 MATCH ?
                           ORDER BY bm25(memory_fts_v3, 0.0, 6.0, 3.0, 1.0)
                           LIMIT 1""",
                        (m_q,),
                    )
                    r = await cur.fetchone()
                    await cur.close()
                    raw_scores.append(float(r["s"]) if r and r["s"] is not None else 0.0)
                except Exception:
                    raw_scores.append(0.0)
            pad = max(0, 999 - len(raw_scores))
            maxima = sorted(([0.0] * pad) + raw_scores)[:999]
        elif lane == "dense":
            # Build 180 distinct deterministic 3-term null probes by recombining rare domain vocabulary
            # so empirical dense tail quantiles are smooth without 34x single-probe cliff jumps.
            vocab = [w for ph in _NULL_QUERY_SEED_PHRASES for w in ph.split()]
            n_v = len(vocab)
            probes: list[str] = list(_NULL_QUERY_SEED_PHRASES)
            for k in range(150):
                w1 = vocab[(k * 7) % n_v]
                w2 = vocab[(k * 13 + 5) % n_v]
                w3 = vocab[(k * 19 + 11) % n_v]
                probes.append(f"{w1} {w2} {w3}")

            raw_scores = await asyncio.to_thread(
                self.local_dense.score_chat_batch_max, scopes, probes
            )
            if raw_scores:
                reps = (999 // len(raw_scores)) + 1
                maxima = sorted((raw_scores * reps)[:999])
            else:
                maxima = [0.0] * 999
        self._null_cache[(scope_key, lane)] = (rev_sig, now_m, max(0, int(corpus_size or 0)), maxima)
        return maxima

    async def _rebuild_local_dense(self, cid: int, rev: int) -> None:
        # Capture corpus revision BEFORE reading SQLite so any write landing mid-rebuild
        # leaves `self._corpus_revs[cid] > rev_snap` and is never hidden as up-to-date!
        rev_snap = self._corpus_revs.get(cid, rev)
        bg_ro = getattr(self.db, "bg_ro_conn", None) or self.ro_conn
        cur = await bg_ro.execute(
            """SELECT id, statement, associative_cues FROM memory_items
               WHERE scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
               ORDER BY authored_at DESC LIMIT 2500""",
            (cid,),
        )
        rows = [(int(r["id"]), f"{r['statement']} {r['associative_cues'] or ''}") for r in await cur.fetchall()]
        await cur.close()
        await asyncio.to_thread(self.local_dense.build_chat_matrix, cid, rev_snap, rows)
        self._dense_built_at[cid] = time.monotonic()

    def _schedule_bg_dense_rebuild(self, cid: int, rev: int, *, warm_scopes: Optional[Sequence[int]] = None) -> None:
        if cid in self._dense_refresh_inflight:
            return
        self._dense_refresh_inflight.add(cid)
        scopes_t = tuple(warm_scopes or (cid,))

        async def _bg_dense() -> None:
            try:
                # Defer GIL-bound pure-Python matrix rebuild briefly so an active System 1 recall
                # NEVER stalls for 1.4s on ARM64 waiting on the Python GIL!
                await asyncio.sleep(2.5)
                await self._rebuild_local_dense(cid, self._corpus_revs.get(cid, rev))
                # Also refresh vectorized dense null calibration right inside bg task (~3ms)
                # so the very next live turn is 100% warm!
                cached_d = self.local_dense.get_cached(cid)
                csz = len(cached_d[1]) if cached_d else 0
                await self._get_or_build_null_maxima(cid, "dense", scope_chat_ids=scopes_t, corpus_size=csz)
            except Exception:
                pass
            finally:
                self._dense_refresh_inflight.discard(cid)

        try:
            t_d = asyncio.get_running_loop().create_task(_bg_dense())
            self._bg_vec_tasks.add(t_d)
            t_d.add_done_callback(self._bg_vec_tasks.discard)
        except Exception:
            self._dense_refresh_inflight.discard(cid)

    async def _ensure_local_dense_built(
        self, chat_id: int, *, non_blocking_cold: bool = False, warm_scopes: Optional[Sequence[int]] = None
    ) -> bool:
        """Ensure resident dense matrix is ready. Returns True if cached matrix is available right now."""
        cid = int(chat_id)
        rev = self._corpus_revs.get(cid, 0)
        cached = self.local_dense.get_cached(cid)
        if cached and cached[0] == rev:
            return True
        # Stale-while-revalidate on live corpora (>=10 items): single writes already update incrementally via
        # `local_dense.upsert_item`, so full background compaction only runs every >=60 writes or >=60m!
        if cached and len(cached[1]) >= 10:
            age_s = time.monotonic() - self._dense_built_at.get(cid, 0.0)
            if abs(rev - cached[0]) >= 60 or age_s >= 3600.0:
                self._schedule_bg_dense_rebuild(cid, rev, warm_scopes=warm_scopes)
            return True
        if cached is None and non_blocking_cold:
            # Live cold turn on a large chat: build dense + null calibration in background instead of blocking ~1s!
            self._schedule_bg_dense_rebuild(cid, rev, warm_scopes=warm_scopes)
            return False
        await self._rebuild_local_dense(cid, rev)
        return True

    async def warm_active_chats(self, *, limit: int = 8) -> int:
        """Pre-warm System 1 caches (eligible map, local dense, null calibration) for top active chats at startup."""
        await self.ensure_schema()
        cur = await self.ro_conn.execute(
            """SELECT scope_chat_id, COUNT(*) AS cnt
               FROM memory_items
               WHERE status IN ('active', 'cooling') AND superseded_by_id IS NULL
               GROUP BY scope_chat_id
               ORDER BY cnt DESC LIMIT ?""",
            (max(1, int(limit or 8)),),
        )
        rows = await cur.fetchall()
        warmed = 0
        for r in rows:
            cid = int(r["scope_chat_id"])
            if cid == 0:
                continue
            try:
                fed_peers = await self.get_federated_peers(cid)
                peer_ids = [int(p["chat_id"]) for p in fed_peers]
                scopes = [cid, *peer_ids]
                em, _, _ = await self._load_eligible_bundle(cid, peer_chat_ids=peer_ids)
                for sc in scopes:
                    await self._ensure_local_dense_built(sc, non_blocking_cold=False)
                await self._get_or_build_null_maxima(cid, "lexical", scope_chat_ids=scopes, corpus_size=len(em))
                await self._get_or_build_null_maxima(cid, "dense", scope_chat_ids=scopes, corpus_size=len(em))
                warmed += 1
                await asyncio.sleep(0.02)
            except Exception as e:
                log.debug("warm_active_chats skipped chat=%s: %s", cid, e)
        if warmed:
            log.info("System 1 startup warmup complete for %d active chat(s)", warmed)
        return warmed

    def invalidate_alias_cache(self, chat_id: Optional[int] = None) -> None:
        if chat_id is None:
            self._alias_cache.clear()
            return
        cid = int(chat_id)
        for k in [key for key in self._alias_cache if cid in key]:
            self._alias_cache.pop(k, None)

    async def _load_entity_aliases(self, scopes: Sequence[int]) -> list[tuple[str, int]]:
        key = tuple(sorted({int(c) for c in scopes}))
        now_m = time.monotonic()
        cached = self._alias_cache.get(key)
        if cached is not None and (now_m - cached[0]) < 120.0:
            return cached[1]
        ph_sc = ",".join("?" for _ in key)
        cur_al = await self.ro_conn.execute(
            f"SELECT alias_norm, user_id FROM entity_aliases WHERE chat_id IN ({ph_sc}) AND (valid_to IS NULL OR valid_to > ?)",
            (*key, time.time()),
        )
        rows = [(str(ar["alias_norm"] or ""), int(ar["user_id"])) for ar in await cur_al.fetchall()]
        if len(self._alias_cache) >= 64:
            self._alias_cache.clear()
        self._alias_cache[key] = (now_m, rows)
        return rows

    async def _load_eligible_bundle(
        self,
        chat_id: int,
        *,
        peer_chat_ids: Sequence[int] = (),
        force_refresh: bool = False,
    ) -> EligibleBundle:
        """SQL-baked eligibility predicate + pre-indexed (by_subject_uid, local_open_loop_ids).
        Enforces:
          - Local items: all active/cooling non-superseded items in `chat_id`
          - Federated peer items: ONLY share_scope='federated' AND origin_chat_id=scope_chat_id (NO 2-hop bleed!)
            AND family IN ('atomic', 'situation', 'portrait')
          - Bilateral erasure fences: blocks if user erased in global (0), source chat, OR target chat!
        """
        cid = int(chat_id)
        peers = sorted({int(p) for p in peer_chat_ids if int(p) < 0 and int(p) != cid})
        peers_t = tuple(peers)
        scopes = (cid, *peers_t)

        def revision():
            return sum(self._corpus_revs.get(c, 0) * (idx + 1) for idx, c in enumerate(scopes))

        skill_revision = self._skill_revision
        rev_sig_before, fence_rev_before = revision(), self._fence_rev
        ckey = (cid, peers_t)
        cached_el = self._eligible_cache.get(ckey)
        if (not force_refresh and cached_el and cached_el.fence_revision == self._fence_rev
                and cached_el.revision == rev_sig_before):
            return cached_el

        # Fast-path: check if ANY erasure fence exists (<0.05ms); avoids 2k correlated subqueries when empty!
        cur_f = await self.ro_conn.execute("SELECT 1 FROM memory_erasure_fences LIMIT 1")
        has_fences = (await cur_f.fetchone()) is not None

        if not peers:
            if has_fences:
                cur = await self.ro_conn.execute(
                    """SELECT m.*
                       FROM memory_items m
                       WHERE m.scope_chat_id = ?
                         AND m.status IN ('active', 'cooling')
                         AND m.superseded_by_id IS NULL
                         AND NOT EXISTS (
                             SELECT 1
                             FROM memory_item_people p
                             JOIN memory_erasure_fences f
                               ON f.user_id = p.user_id AND f.chat_id IN (0, m.scope_chat_id)
                             WHERE p.item_version_id = m.id
                               AND m.authored_at <= f.cutoff_ts
                         )""",
                    (cid,),
                )
            else:
                cur = await self.ro_conn.execute(
                    """SELECT m.*
                       FROM memory_items m
                       WHERE m.scope_chat_id = ?
                         AND m.status IN ('active', 'cooling')
                         AND m.superseded_by_id IS NULL""",
                    (cid,),
                )
            res_map = {int(r["id"]): dict(r) for r in await cur.fetchall()}
        else:
            ph = ",".join("?" for _ in peers)
            fence_clause = (
                """AND NOT EXISTS (
                       SELECT 1
                       FROM memory_item_people p
                       JOIN memory_erasure_fences f
                         ON f.user_id = p.user_id AND f.chat_id IN (0, m.scope_chat_id, ?)
                       WHERE p.item_version_id = m.id
                         AND m.authored_at <= f.cutoff_ts
                   )"""
                if has_fences
                else ""
            )
            params_q = (cid, *peers, cid) if has_fences else (cid, *peers)
            cur = await self.ro_conn.execute(
                f"""SELECT m.*
                    FROM memory_items m
                    WHERE m.status IN ('active', 'cooling')
                      AND m.superseded_by_id IS NULL
                      AND (
                          m.scope_chat_id = ?
                          OR (
                              m.scope_chat_id IN ({ph})
                              AND COALESCE(m.origin_chat_id, m.scope_chat_id) = m.scope_chat_id
                              AND COALESCE(m.share_scope, 'federated') = 'federated'
                              AND m.family IN ('atomic', 'situation', 'portrait')
                              AND NOT EXISTS (SELECT 1 FROM portrait_details pd
                                  WHERE pd.item_version_id=m.id AND pd.dynamic_note!=''
                                  AND m.statement=pd.dynamic_note)
                          )
                      )
                      {fence_clause}""",
                params_q,
            )
            res_map = {int(r["id"]): dict(r) for r in await cur.fetchall()}

        by_subject: dict[int, list[int]] = {}
        local_open_loops: list[int] = []
        await _load_story_links(self.ro_conn, res_map)
        for iid, row in sorted(res_map.items()):
            uid_p = int(row["subject_user_id"] or 0)
            if uid_p > 0 and (
                row["family"] == "portrait"
                or (row["family"] == "atomic" and row["kind"] in ("fact", "preference"))
                or (row["family"] == "experience" and row["kind"] in ("correction", "mistake", "lesson"))
            ):
                by_subject.setdefault(uid_p, []).append(iid)
            if int(row["scope_chat_id"]) == cid and row["kind"] == "open_loop" and row["status"] == "active":
                local_open_loops.append(iid)

        routes = await self.skills.routes(cid) if self._skills_ready else ()
        if self._fence_rev != fence_rev_before:
            return EligibleBundle(rev_sig_before, fence_rev_before, {}, {}, [], {})
        if revision() != rev_sig_before or skill_revision != self._skill_revision:
            return await self._load_eligible_bundle(cid, peer_chat_ids=peers_t)
        if len(self._eligible_cache) >= 32 and ckey not in self._eligible_cache:
            self._eligible_cache.pop(next(iter(self._eligible_cache)), None)
        bundle = EligibleBundle(rev_sig_before, fence_rev_before, res_map, by_subject,
                                local_open_loops, _story_index(res_map, cid), routes)
        self._eligible_cache[ckey] = bundle
        return bundle

    async def _load_eligible_items_map(
        self,
        chat_id: int,
        *,
        peer_chat_ids: Sequence[int] = (),
    ) -> dict[int, dict[str, Any]]:
        res_map, _, _ = await self._load_eligible_bundle(chat_id, peer_chat_ids=peer_chat_ids)
        return dict(res_map)

    async def _supplement_vec_semantic(
        self,
        cid: int,
        query: str,
        eligible_map: dict[int, dict[str, Any]],
        already_rendered_ids: set[int],
        *,
        limit: int = 4,
        min_sim: float = 0.38,
        timeout_sec: float = 0.45,
        admitted_count: int = 0,
        strong_s1_hits: Optional[int] = None,
        force: bool = False,
        sender_id: int = 0,
    ) -> tuple[list[tuple[int, float, dict[str, Any]]], dict[str, Any]]:
        """Fast fail-open cosine recall over local-chat memory_item vectors (768d float16) with RAM cache & smart gating."""
        st: dict[str, Any] = {
            "embed_ms": 0.0,
            "db_ms": 0.0,
            "score_ms": 0.0,
            "cache_hit": False,
            "ram_hit": False,
            "candidates": 0,
            "available": False,
            "skipped_reason": "",
        }
        vec_mem = getattr(self, "vec_mem", None)
        if vec_mem is None or not hasattr(vec_mem, "_get_query_vector"):
            st["skipped_reason"] = "no_vec_mem"
            return [], st
        q_raw = (query or "").strip()
        q_focus = re.split(r"\s+\[#\d+|\s+\[msg\s+#\d+|\n", q_raw, maxsplit=1)[0].strip()
        if len(q_focus) < 8:
            q_focus = q_raw
        q_focus = q_focus[:200]
        if len(q_focus) < 4:
            st["skipped_reason"] = "short_query"
            return [], st
        norm_q = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", q_focus.lower().replace("ё", "е"))).strip()[:240]
        if len(norm_q) < 4:
            st["skipped_reason"] = "short_norm_query"
            return [], st
        q_cache = getattr(vec_mem, "_query_embed_cache", None)
        cached_q = q_cache.get(norm_q) if isinstance(q_cache, dict) else None
        is_q_cached = bool(cached_q is not None and (time.monotonic() - float(cached_q[0] or 0.0)) < 3600.0)
        st["cache_hit"] = is_q_cached
        # Smart gating: skip remote embed only when S1 already found strong focus-aligned hits
        # (not merely 4 weak single-word background matches), unless query vector is hot in RAM or forced.
        if not is_q_cached and not force:
            eff_strong = admitted_count if strong_s1_hits is None else int(strong_s1_hits)
            if eff_strong >= 2 or (admitted_count >= 5 and eff_strong >= 1):
                st["skipped_reason"] = "sufficient_s1"
                return [], st
            llm_ref = getattr(vec_mem, "llm", None)
            if llm_ref is not None:
                if hasattr(llm_ref, "has_embeddings_available"):
                    if not llm_ref.has_embeddings_available():
                        st["skipped_reason"] = "embeddings_unavailable"
                        return [], st
                elif hasattr(llm_ref, "is_opencode_go_cooled") and llm_ref.is_opencode_go_cooled():
                    st["skipped_reason"] = "opencode_cooled"
                    return [], st
        try:
            import numpy as np
            from ..vector_memory import EMBED_DIM
            t_emb0 = time.monotonic()
            q_vec = await asyncio.wait_for(vec_mem._get_query_vector(q_focus), timeout=timeout_sec)
            st["embed_ms"] = round((time.monotonic() - t_emb0) * 1000.0, 2)
            if q_vec is None:
                st["skipped_reason"] = "embed_none"
                return [], st
            t_db0 = time.monotonic()
            cur_sig = await self.ro_conn.execute(
                "SELECT COUNT(*), COALESCE(MAX(ref_id), 0) FROM vec_index WHERE chat_id=? AND kind='memory_item' AND dim=? AND vec IS NOT NULL",
                (cid, EMBED_DIM),
            )
            sig_row = await cur_sig.fetchone()
            row_cnt = int(sig_row[0] or 0) if sig_row else 0
            max_rid = int(sig_row[1] or 0) if sig_row else 0
            if row_cnt == 0:
                st["db_ms"] = round((time.monotonic() - t_db0) * 1000.0, 2)
                st["skipped_reason"] = "no_vectors"
                return [], st
            rev = self._corpus_revs.get(cid, 0)
            cached_mat = self._vec_sem_cache.get(cid)
            if (
                cached_mat is not None
                and cached_mat[0] == rev
                and cached_mat[1] == row_cnt
                and cached_mat[2] == max_rid
                and (time.monotonic() - cached_mat[3]) < 300.0
            ):
                st["ram_hit"] = True
                all_ids, mat_unit = cached_mat[4], cached_mat[5]
                st["db_ms"] = round((time.monotonic() - t_db0) * 1000.0, 2)
            else:
                cur = await self.ro_conn.execute(
                    "SELECT ref_id, vec FROM vec_index WHERE chat_id=? AND kind='memory_item' AND dim=? AND vec IS NOT NULL",
                    (cid, EMBED_DIM),
                )
                rows = await cur.fetchall()
                st["db_ms"] = round((time.monotonic() - t_db0) * 1000.0, 2)
                want_bytes = 2 * EMBED_DIM
                all_ids_tmp: list[int] = []
                bufs: list[bytes] = []
                for r in rows:
                    blob = r[1]
                    if blob and len(blob) == want_bytes:
                        all_ids_tmp.append(int(r[0]))
                        bufs.append(blob)
                if not all_ids_tmp:
                    st["skipped_reason"] = "empty_blobs"
                    return [], st
                mat = np.frombuffer(b"".join(bufs), dtype=np.float16).reshape(len(all_ids_tmp), EMBED_DIM).astype(np.float32)
                norms = np.linalg.norm(mat, axis=1)
                valid = np.isfinite(norms) & (norms > 1e-8)
                if not np.any(valid):
                    st["skipped_reason"] = "zero_norms"
                    return [], st
                valid_idx = np.flatnonzero(valid)
                all_ids = [all_ids_tmp[int(i)] for i in valid_idx]
                mat_unit = mat[valid_idx] / norms[valid_idx, None]
                self._vec_sem_cache[cid] = (rev, row_cnt, max_rid, time.monotonic(), all_ids, mat_unit)
            t_sc0 = time.monotonic()
            sims = mat_unit @ q_vec
            order = np.argsort(sims)[::-1]
            out: list[tuple[int, float, dict[str, Any]]] = []
            eligible_cands = 0
            for idx in order:
                iid = all_ids[int(idx)]
                item = eligible_map.get(iid)
                if not item or not _visible_to(item, sender_id) or int(item.get("scope_chat_id") or 0) != cid:
                    continue
                if item.get("family") not in ("atomic", "experience", "culture", "situation"):
                    continue
                eligible_cands += 1
                if len(out) >= limit or iid in already_rendered_ids:
                    continue
                s = float(sims[idx])
                if np.isfinite(s) and s >= min_sim:
                    out.append((iid, s, item))
            st["candidates"] = eligible_cands
            st["available"] = eligible_cands > 0
            st["score_ms"] = round((time.monotonic() - t_sc0) * 1000.0, 2)
            return out, st
        except asyncio.TimeoutError:
            st["skipped_reason"] = "embed_timeout"
            return [], st
        except Exception as exc:
            st["skipped_reason"] = f"err:{type(exc).__name__}"
            log.debug("vec_semantic recall skipped: %s", exc)
            return [], st

    async def recall_system1(
        self,
        *,
        chat_id: int,
        query: str,
        semantic_query: str = "",
        ingress_facts: Optional[dict[str, Any]] = None,
        sender_id: int = 0,
        thread_id: int = 0,
        mode_override: Optional[str] = None,
        dry_run: bool = False,
        focused_user_ids: Sequence[int] = (),
        owner_id: int = 0,
        extra_peer_chats: Sequence[dict[str, Any]] = (),
        include_remote_vec: bool = False,
    ) -> System1Result:
        """Fast local-only System 1 recall (0 network RTT, target p95 <= 50ms).

        Implements:
          - 3 independent channels: facts/situations/culture/lessons, rich HuntYourMind portraits+speaker facts, open_loops
          - Indexed `scope:chat_X` FTS5 BM25F (aliases:6, body:3, cues:1)
          - Eq. 1 conformal p-value admission (`p <= 0.005`) + post-admission RRF & HOT/WARM/COLD tiering
          - Optional Eq. 2 bounded 2-hop Max-Path Beam & pure-NumPy local dense when mode='ultra'
          - Cache-stable `stable_world_block` from `memory_snapshots` (NO volatile heat inside bytes!)
        """
        t0 = time.monotonic()
        await self.ensure_schema()
        cid = int(chat_id)
        pol_wrap = await self.get_effective_policy(cid)
        pol = dict(pol_wrap["effective"])
        mode = str(mode_override or pol["mode"] or "pro")
        alpha = float(pol.get("alpha", 0.005))

        # Resolve active 1-hop federated peer chats (bilateral & non-DM verified!)
        fed_peers = await self.get_federated_peers(cid, pol_self=pol)
        peer_ids = [int(p["chat_id"]) for p in fed_peers]
        peer_titles = {int(p["chat_id"]): str(p["title"]) for p in fed_peers}
        # In private DMs (cid > 0), merge caller-verified shared active group chats (< 0 only; NEVER other DMs!).
        if cid > 0 and extra_peer_chats:
            for ep in extra_peer_chats:
                if not isinstance(ep, dict):
                    continue
                ep_id = int(ep.get("chat_id") or 0)
                if ep_id < 0 and ep_id not in peer_ids:
                    peer_ids.append(ep_id)
                    peer_titles[ep_id] = str(ep.get("title") or ep_id)[:64]
        allowed_scopes = [cid, *peer_ids]

        fence_before = self._fence_rev

        async def _load_world_snapshot_cached() -> tuple[str, set[int]]:
            if mode not in ("pro", "ultra"):
                return "", set()
            now_sn = time.monotonic()
            csn = self._snapshot_cache.get(cid)
            if csn is not None and (now_sn - csn[0]) < 30.0:
                return csn[1], set(csn[2])
            cur_sn = await self.ro_conn.execute(
                "SELECT world_text, included_ids FROM memory_snapshots WHERE chat_id = ?",
                (cid,),
            )
            sn = await cur_sn.fetchone()
            wt = str(sn["world_text"]) if (sn and sn["world_text"]) else ""
            inc_s: set[int] = set()
            if sn and sn["included_ids"]:
                try:
                    inc_s = {int(x) for x in json.loads(sn["included_ids"] or "[]")}
                except Exception:
                    inc_s = set()
            if fence_before != self._fence_rev:
                return "", set()
            if len(self._snapshot_cache) >= 64:
                self._snapshot_cache.clear()
            self._snapshot_cache[cid] = (time.monotonic(), wt, set(inc_s))
            return wt, inc_s

        # Batch 1: parallel read of eligible corpus, entity aliases, and cached world snapshot
        bundle, alias_rows, (stable_world_block, snapshot_included_ids) = await asyncio.gather(
            self._load_eligible_bundle(cid, peer_chat_ids=peer_ids),
            self._load_entity_aliases(allowed_scopes),
            _load_world_snapshot_cached(),
        )
        # The cached corpus is shared between speakers. Filter a request-local view only.
        eligible_map, by_subject_idx, local_open_loop_ids = bundle
        eligible_map = {iid: row for iid, row in eligible_map.items() if _visible_to(row, sender_id)}
        eligible_ids = eligible_map.keys()

        # Resolve focused + mentioned participants across local + federated scopes
        q_low = _norm_alias(query)
        mentioned_uids: set[int] = set()
        if sender_id:
            mentioned_uids.add(int(sender_id))
        for fuid in focused_user_ids:
            if int(fuid or 0) > 0:
                mentioned_uids.add(int(fuid))
        ph_sc = ",".join("?" for _ in allowed_scopes)
        q_toks = set(_TOKEN_RE.findall(q_low))
        for an, a_uid in alias_rows:
            if len(an) < 2:
                continue
            if " " in an:
                if an in q_low and re.search(rf"(?<!\w){re.escape(an)}(?!\w)", q_low):
                    mentioned_uids.add(a_uid)
            elif len(an) >= 4:
                if an in q_toks or any(tok.startswith(an) for tok in q_toks):
                    mentioned_uids.add(a_uid)
            elif an in q_toks:
                mentioned_uids.add(a_uid)

        # --- Channel 1: Facts, Situations, Culture & Lessons (Multi-scope FTS5 + optional Local Dense + Eq. 1 in parallel!) ---
        search_q = clean_recall_query(query)
        fts_match = _build_multi_scope_fts_match(allowed_scopes, search_q)
        deadline_ms = max(20.0, float(pol.get("system1_deadline_ms", 50)))
        timed_out = False
        graph_skipped_deadline = False
        use_dense = (mode_override == "ultra") or (mode != "lite" and bool(pol.get("enable_local_dense")))

        async def _run_fts_leg() -> list[tuple[int, float]]:
            if not (fts_match and eligible_ids):
                return []
            out_lex: list[tuple[int, float]] = []
            try:
                cur_fts = await self.ro_conn.execute(
                    """SELECT item_id, (-bm25(memory_fts_v3, 0.0, 6.0, 3.0, 1.0)) AS score
                       FROM memory_fts_v3
                       WHERE memory_fts_v3 MATCH ?
                       ORDER BY bm25(memory_fts_v3, 0.0, 6.0, 3.0, 1.0), item_id ASC
                       LIMIT 48""",
                    (fts_match,),
                )
                for r in await cur_fts.fetchall():
                    iid = int(r["item_id"])
                    if iid in eligible_ids:
                        out_lex.append((iid, float(r["score"])))
            except Exception as e:
                log.debug("FTS5 v3 search error: %s", e)
            return out_lex

        async def _run_dense_leg() -> tuple[bool, list[tuple[int, float]]]:
            if not (use_dense and eligible_ids):
                return False, []
            non_blocking_cold = (
                bool(self._prefer_bg_cold_dense)
                and (not dry_run)
                and (mode_override is None)
                and (len(eligible_ids) >= 60)
            )
            dense_merged: list[tuple[int, float]] = []
            d_ready = False
            eligible_id_set = set(eligible_ids)
            for sc in allowed_scopes:
                ready_sc = await self._ensure_local_dense_built(
                    sc, non_blocking_cold=non_blocking_cold, warm_scopes=allowed_scopes
                )
                if ready_sc:
                    d_ready = True
                    dense_merged.extend(
                        await asyncio.to_thread(self.local_dense.score_chat, sc, search_q, eligible_ids=eligible_id_set, top_k=24)
                    )
            dense_merged.sort(key=lambda x: (-x[1], x[0]))
            return d_ready, dense_merged[:24]

        lex_hits, (dense_ready, dense_hits), null_lex = await asyncio.gather(
            _run_fts_leg(),
            _run_dense_leg(),
            self._get_or_build_null_maxima(cid, "lexical", scope_chat_ids=allowed_scopes, corpus_size=len(eligible_ids)),
        )
        null_dense = (
            await self._get_or_build_null_maxima(
                cid, "dense", scope_chat_ids=allowed_scopes, corpus_size=len(eligible_ids)
            )
            if (use_dense and dense_ready)
            else []
        )

        lex_by_id = {iid: (rank, sc) for rank, (iid, sc) in enumerate(lex_hits, 1)}
        dense_by_id = {iid: (rank, sc) for rank, (iid, sc) in enumerate(dense_hits, 1)}
        cand_ids = list(dict.fromkeys([iid for iid, _ in lex_hits] + [iid for iid, _ in dense_hits]))

        # Focus-aware discrimination (v34.5): extract specific content stems from the actual trigger/quote
        # (ignoring generic chat/media container words like "гифка/скинь/славик") so topic-aligned memories
        # outrank generic single-word background noise and quality-based vec_semantic gating stays accurate.
        _GENERIC_FOCUS_STOP = frozenset({
            "гифк", "гифка", "гифку", "стикер", "картинк", "фото", "видео", "скин", "скинь",
            "найд", "найди", "покаж", "скаж", "славик", "слава", "привет", "давай", "можно",
            "нужно", "просто", "вообще", "короче", "походу", "кстати", "реально", "через",
            "потому", "почему", "когда", "будет", "может", "ладно", "вроде", "кажется",
        })
        focus_src = (semantic_query or "").strip() or re.split(r"\s+\[#\d+|\s+\[msg\s+#\d+|\n", query or "", maxsplit=1)[0].strip()
        focus_clean = clean_recall_query(focus_src)
        focus_stems: set[str] = set()
        for ftok in _TOKEN_RE.findall(_norm_alias(focus_clean)):
            if ftok.isdigit():
                if len(ftok) >= 2:
                    focus_stems.add(ftok)
                continue
            if len(ftok) < 4 or ftok in _GENERIC_FOCUS_STOP:
                continue
            fstem = ftok[:5] if len(ftok) >= 6 else ftok[:4]
            if fstem not in _GENERIC_FOCUS_STOP:
                focus_stems.add(fstem)

        admitted_facts: list[dict[str, Any]] = []
        rejected_trace: list[dict[str, Any]] = []
        for iid in cand_ids:
            row = eligible_map.get(iid)
            if not row or row["family"] not in ("atomic", "situation", "experience", "culture"):
                continue
            r_l, s_l = lex_by_id.get(iid, (None, None))
            r_d, s_d = dense_by_id.get(iid, (None, None))
            p_l = conformal_p_value(s_l, null_lex) if s_l is not None else 1.0
            p_d = conformal_p_value(s_d, null_dense) if (use_dense and s_d is not None) else 1.0
            sk = str(row.get("slot_key") or "").lower()
            exact_hit = bool(sk and len(sk) >= 3 and sk in q_low and (int(row["subject_user_id"]) in mentioned_uids or int(row["subject_user_id"]) == 0))
            ok_adm = admit_candidate(eligible=True, exact_hit=exact_hit, p_lex=p_l, p_dense=p_d, alpha=alpha)
            if not ok_adm:
                rejected_trace.append({
                    "id": iid,
                    "family": row["family"],
                    "p_lex": round(p_l, 4),
                    "p_dense": round(p_d, 4),
                    "reason": "below_conformal_gate",
                    "statement": str(row.get("statement") or "")[:100],
                })
                continue
            rkey = rrf_rank_key(
                exact_hit=exact_hit, rank_lex=r_l, p_lex=p_l, rank_dense=r_d, p_dense=p_d, alpha=alpha
            )
            item_blob = _norm_alias(f"{row.get('statement') or ''} {row.get('associative_cues') or ''}")
            focus_overlap = sum(1 for fs in focus_stems if fs in item_blob) if focus_stems else 0
            sub_uid_i = int(row["subject_user_id"] or 0)
            if sub_uid_i > 0 and sub_uid_i in mentioned_uids:
                focus_overlap += 1
            dual_support = bool(p_l <= alpha and use_dense and p_d <= alpha)
            is_strong_hit = bool(exact_hit or dual_support or focus_overlap >= 2)
            # Mild focus-alignment boost so memories matching specific focus terms outrank generic background hits.
            boosted_rkey = (rkey[0], rkey[1] + 0.008 * min(3, focus_overlap))
            src_cid = int(row["scope_chat_id"])
            is_fed = src_cid != cid
            admitted_facts.append({
                "id": iid,
                "version_num": int(row.get("version_num") or 1),
                "series_id": row["series_id"],
                "family": row["family"],
                "kind": row["kind"],
                "subject_user_id": sub_uid_i,
                "statement": row["statement"],
                "provenance": row["provenance"],
                "authority_tier": int(row["authority_tier"]),
                "pinned": bool(row["pinned"]),
                "verified_use_count": int(row["verified_use_count"]),
                "salience": int(row["salience"]),
                "authored_at": float(row["authored_at"]),
                "source_chat_id": src_cid,
                "source_chat_title": peer_titles.get(src_cid, "") if is_fed else "",
                "is_federated": is_fed,
                "exact_hit": exact_hit,
                "focus_overlap": focus_overlap,
                "is_strong_hit": is_strong_hit,
                "rank_lex": r_l,
                "score_lex": round(s_l, 4) if s_l is not None else None,
                "p_lex": round(p_l, 4),
                "rank_dense": r_d,
                "score_dense": round(s_d, 4) if s_d is not None else None,
                "p_dense": round(p_d, 4),
                "rrf_key": boosted_rkey,
            })

        # Local chat truth ALWAYS has tie-break priority over federated sibling memories!
        admitted_facts.sort(key=lambda x: (-x["rrf_key"][0], 1 if x["is_federated"] else 0, -x["rrf_key"][1], x["id"]))
        admitted_facts = _dedup_admitted_facts(admitted_facts)
        for pos, item in enumerate(admitted_facts, 1):
            item["tier"] = assign_tier(
                rank_pos=pos,
                pinned=item["pinned"],
                verified_uses=item["verified_use_count"],
                salience=item["salience"],
            )
        admitted_facts = admitted_facts[:10]

        # Lift up to 2 high-signal active work lessons/corrections bound to the current speaker (`sender_id`),
        # so ultra-short follow-up commands ("Славик, давай", "переделай") never miss that requester's learned corrections.
        # Kept strictly non-destructive: never evicts search hits, never inflates `strong_s1_hits` / `admitted_count`
        # (so vector semantic supplement still runs), and renders in its own dedicated block.
        author_lessons_lifted: list[dict[str, Any]] = []
        if int(sender_id or 0) > 0:
            _adm_ids = {int(f["id"]) for f in admitted_facts}
            _author_lessons: list[dict[str, Any]] = []
            for iid_al in by_subject_idx.get(int(sender_id), ()):
                if iid_al in _adm_ids:
                    continue
                row_al = eligible_map.get(iid_al)
                if not row_al or row_al["family"] != "experience":
                    continue
                if str(row_al.get("kind") or "").lower() not in ("correction", "mistake", "lesson"):
                    continue
                if int(row_al.get("salience") or 0) < 6:
                    continue
                src_cid_al = int(row_al["scope_chat_id"])
                is_fed_al = src_cid_al != cid
                _author_lessons.append({
                    "id": iid_al,
                    "version_num": int(row_al.get("version_num") or 1),
                    "series_id": row_al["series_id"],
                    "family": row_al["family"],
                    "kind": row_al["kind"],
                    "subject_user_id": int(sender_id),
                    "statement": row_al["statement"],
                    "provenance": row_al["provenance"],
                    "authority_tier": int(row_al["authority_tier"]),
                    "pinned": bool(row_al["pinned"]),
                    "verified_use_count": int(row_al["verified_use_count"]),
                    "salience": int(row_al["salience"]),
                    "authored_at": float(row_al["authored_at"]),
                    "source_chat_id": src_cid_al,
                    "source_chat_title": peer_titles.get(src_cid_al, "") if is_fed_al else "",
                    "is_federated": is_fed_al,
                    "exact_hit": False,
                    "focus_overlap": 0,
                    "is_strong_hit": False,
                    "rank_lex": None,
                    "score_lex": None,
                    "p_lex": 0.0,
                    "rank_dense": None,
                    "score_dense": None,
                    "p_dense": 0.0,
                    "rrf_key": (0, 0.0),
                    "tier": "HOT" if (bool(row_al["pinned"]) or int(row_al["salience"]) >= 8) else "WARM",
                    "author_lesson_lift": True,
                })
            if _author_lessons:
                _author_lessons.sort(
                    key=lambda x: (
                        0 if not x["is_federated"] else 1,
                        -int(x["pinned"]),
                        -int(x["salience"]),
                        -float(x["authored_at"]),
                        -int(x["verified_use_count"]),
                    )
                )
                author_lessons_lifted = _author_lessons[:2]
                admitted_facts = admitted_facts + author_lessons_lifted

        # Recent-Window Bridge (v42.0): non-destructively lift up to 2 freshest local situations/memes
        # created within the last 45 minutes so revelations that just rolled above the `recent` tail
        # never fall into the crack between live dialogue and long-term memory.
        _adm_ids_rec = {int(f["id"]) for f in admitted_facts}
        _recent_cutoff = time.time() - 2700.0
        _recent_local: list[dict[str, Any]] = []
        for iid_r, row_r in eligible_map.items():
            if iid_r in _adm_ids_rec or int(row_r["scope_chat_id"]) != cid:
                continue
            if row_r["family"] not in ("situation", "culture"):
                continue
            if str(row_r.get("kind") or "") not in ("situation", "meme", "event"):
                continue
            if int(row_r.get("salience") or 0) < 5:
                continue
            auth_ts = float(row_r.get("authored_at") or 0.0)
            if auth_ts < _recent_cutoff:
                continue
            _recent_local.append({
                "id": iid_r,
                "version_num": int(row_r.get("version_num") or 1),
                "series_id": row_r["series_id"],
                "family": row_r["family"],
                "kind": row_r["kind"],
                "subject_user_id": int(row_r.get("subject_user_id") or 0),
                "statement": row_r["statement"],
                "provenance": row_r["provenance"],
                "authority_tier": int(row_r["authority_tier"]),
                "pinned": bool(row_r["pinned"]),
                "verified_use_count": int(row_r["verified_use_count"]),
                "salience": int(row_r["salience"]),
                "authored_at": auth_ts,
                "source_chat_id": cid,
                "source_chat_title": "",
                "is_federated": False,
                "exact_hit": False,
                "focus_overlap": 0,
                "is_strong_hit": False,
                "rank_lex": None,
                "score_lex": None,
                "p_lex": 0.0,
                "rank_dense": None,
                "score_dense": None,
                "p_dense": 0.0,
                "rrf_key": (0, 0.0),
                "tier": "HOT",
                "recent_bridge_lift": True,
            })
        recent_bridge_lifted: list[dict[str, Any]] = []
        if _recent_local:
            _recent_local.sort(key=lambda x: (-float(x["authored_at"]), -int(x["salience"]), -int(x["id"])))
            recent_bridge_lifted = _recent_local[:2]
            admitted_facts = admitted_facts + recent_bridge_lifted

        # --- Batch 3 (v38.5 P1.1): Parallelize independent Channel 2 / Dossiers / Relations / Visual / Graph SQL hops ---
        portrait_rows_by_uid: dict[int, tuple[int, dict[str, Any], bool, int]] = {}
        speaker_facts_by_uid: dict[int, list[dict[str, Any]]] = {}
        if mentioned_uids:
            for uid_p in mentioned_uids:
                for iid in by_subject_idx.get(uid_p, ()):
                    row = eligible_map.get(iid)
                    if not row:
                        continue
                    src_cid = int(row["scope_chat_id"])
                    is_fed = src_cid != cid
                    if row["family"] == "portrait":
                        existing_p = portrait_rows_by_uid.get(uid_p)
                        if existing_p is not None and not existing_p[2] and is_fed:
                            continue  # Local portrait strictly beats federated portrait!
                        portrait_rows_by_uid[uid_p] = (iid, row, is_fed, src_cid)
                    elif row["family"] == "atomic" and row["kind"] in ("fact", "preference"):
                        speaker_facts_by_uid.setdefault(uid_p, []).append({
                            "id": iid,
                            "version_num": int(row.get("version_num") or 1),
                            "statement": str(row["statement"] or ""),
                            "salience": int(row["salience"] or 5),
                            "pinned": int(row["pinned"] or 0),
                            "is_federated": is_fed,
                        })
        portrait_item_ids = [t[0] for t in portrait_rows_by_uid.values()]
        missing_p_uids = [u for u in mentioned_uids if u not in portrait_rows_by_uid and speaker_facts_by_uid.get(u)]
        target_p_uids = sorted({int(u) for u in mentioned_uids if int(u or 0) > 0} | {int(u) for u in portrait_rows_by_uid if int(u or 0) > 0})
        _all_speaker_uids_pre: list[int] = list(dict.fromkeys(
            ([int(sender_id)] if int(sender_id or 0) > 0 else []) + target_p_uids
        ))
        use_graph = (mode_override == "ultra") or (mode != "lite" and bool(pol.get("enable_graph")))

        async def _fetch_portrait_details() -> dict[int, dict[str, Any]]:
            if not portrait_item_ids:
                return {}
            ph_pd = ",".join("?" for _ in portrait_item_ids)
            c_pd = await self.ro_conn.execute(
                f"SELECT * FROM portrait_details WHERE item_version_id IN ({ph_pd})",
                portrait_item_ids,
            )
            return {int(pdr["item_version_id"]): dict(pdr) for pdr in await c_pd.fetchall()}

        async def _fetch_missing_aliases() -> dict[int, str]:
            if not missing_p_uids:
                return {}
            ph_mu = ",".join("?" for _ in missing_p_uids)
            c_al_u = await self.ro_conn.execute(
                f"SELECT user_id, display FROM entity_aliases WHERE chat_id IN ({ph_sc}) AND user_id IN ({ph_mu})",
                (*allowed_scopes, *missing_p_uids),
            )
            out_al: dict[int, str] = {}
            for ar_u in await c_al_u.fetchall():
                u_k = int(ar_u["user_id"])
                if u_k not in out_al and ar_u["display"]:
                    out_al[u_k] = str(ar_u["display"])
            return out_al

        async def _fetch_rel_events() -> list[dict[str, Any]]:
            if not target_p_uids:
                return []
            ph_re = ",".join("?" for _ in target_p_uids)
            try:
                c_re = await self.ro_conn.execute(
                    f"""SELECT id, user_id, kind, summary, msg_id, salience, created_at,
                               slavik_action, human_reaction, unresolved_note, reaction_msg_id,
                               evidence_kind, refs_json, author, status, used_at, note_revision,
                               COALESCE(last_recalled_at, 0.0) AS last_recalled_at,
                               COALESCE(recall_count, 0) AS recall_count
                        FROM relationship_events
                        WHERE chat_id = ? AND user_id IN ({ph_re}) AND status = 'accepted'
                        ORDER BY (unresolved_note!='') DESC, CASE WHEN author = 'legacy' THEN 1 ELSE 0 END, created_at DESC LIMIT 120""",
                    (cid, *target_p_uids),
                )
                return [dict(r) for r in await c_re.fetchall()]
            except Exception:
                return []

        async def _fetch_visual_mems() -> list[dict[str, Any]]:
            if not target_p_uids:
                return []
            try:
                from .visual_memory import list_personal_visual_memories
                return await list_personal_visual_memories(self, cid, query=query, user_id=int(sender_id or 0), limit=6)
            except Exception:
                return []

        async def _fetch_dossiers_and_rels() -> tuple[dict[int, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
            if not _all_speaker_uids_pre:
                return {}, {}
            from .dossiers import _parse_dossier_row
            d_by_u: dict[int, dict[str, Any]] = {}
            r_by_k: dict[str, list[dict[str, Any]]] = {}
            try:
                _u_keys = [f"u:{u}" for u in _all_speaker_uids_pre]
                _ph_u = ",".join("?" for _ in _u_keys)
                cur_ds = await self.ro_conn.execute(
                    f"SELECT * FROM entity_dossiers WHERE scope_chat_id = ? AND entity_key IN ({_ph_u})",
                    (cid, *_u_keys),
                )
                for dr in await cur_ds.fetchall():
                    dd = _parse_dossier_row(dr)
                    duid = int(dd.get("user_id") or 0)
                    if duid > 0:
                        d_by_u[duid] = dd
                _missing_keys = [k for k in _u_keys if int(k.split(":", 1)[1]) not in d_by_u]
                if _missing_keys and peer_ids:
                    _ph_m = ",".join("?" for _ in _missing_keys)
                    _ph_p = ",".join("?" for _ in peer_ids)
                    cur_df = await self.ro_conn.execute(
                        f"""SELECT * FROM entity_dossiers
                            WHERE scope_chat_id IN ({_ph_p}) AND share_scope = 'federated' AND entity_key IN ({_ph_m})
                            ORDER BY updated_at DESC""",
                        (*peer_ids, *_missing_keys),
                    )
                    for dr in await cur_df.fetchall():
                        dd = _parse_dossier_row(dr)
                        duid = int(dd.get("user_id") or 0)
                        if duid > 0 and duid not in d_by_u:
                            d_by_u[duid] = dd
                cur_rl = await self.ro_conn.execute(
                    f"""SELECT src_key, dst_key, src_label, dst_label, rel_type, status, ship_name, note
                        FROM entity_relations
                        WHERE scope_chat_id = ? AND (src_key IN ({_ph_u}) OR dst_key IN ({_ph_u}))
                        ORDER BY CASE status WHEN 'vetoed_by_target' THEN 0 WHEN 'canon' THEN 1 WHEN 'mutual' THEN 2 ELSE 3 END, updated_at DESC
                        LIMIT 40""",
                    (cid, *_u_keys, *_u_keys),
                )
                for rr in await cur_rl.fetchall():
                    rd = dict(rr)
                    r_by_k.setdefault(str(rd["src_key"]).lower(), []).append(rd)
                    r_by_k.setdefault(str(rd["dst_key"]).lower(), []).append(rd)
            except Exception:
                pass
            return d_by_u, r_by_k

        async def _fetch_edges_cached() -> list[dict[str, Any]]:
            if not (use_graph and admitted_facts):
                return []
            now_ec = time.monotonic()
            cec = self._edges_cache.get(cid)
            if cec is not None and (now_ec - cec[0]) < 30.0:
                return cec[1]
            cur_ed = await self.ro_conn.execute(
                """SELECT id, src_version, dst_version, edge_type, direction, weight, created_at,
                          COALESCE(NULLIF(last_used_at, 0), created_at) AS last_used_at,
                          COALESCE(use_count, 0) AS use_count
                   FROM memory_edges
                   WHERE chat_id = ? AND active = 1 AND suppressed_by_admin = 0""",
                (cid,),
            )
            rows_e = [dict(r) for r in await cur_ed.fetchall()]
            if len(self._edges_cache) >= 64:
                self._edges_cache.clear()
            self._edges_cache[cid] = (time.monotonic(), rows_e)
            return rows_e

        (
            pd_by_id,
            al_by_uid,
            raw_rel_rows,
            vis_hits_raw,
            (_dossiers_by_uid, _rels_by_key),
            cached_edge_rows,
        ) = await asyncio.gather(
            _fetch_portrait_details(),
            _fetch_missing_aliases(),
            _fetch_rel_events(),
            _fetch_visual_mems(),
            _fetch_dossiers_and_rels(),
            _fetch_edges_cached(),
        )

        portraits_by_uid: dict[int, dict[str, Any]] = {}
        for uid_p, (iid, row, is_fed, src_cid) in portrait_rows_by_uid.items():
            pd = pd_by_id.get(iid, {})
            portraits_by_uid[uid_p] = {
                "id": iid,
                "version_num": int(row.get("version_num") or 1),
                "user_id": uid_p,
                "statement": row["statement"],
                "is_federated": is_fed,
                "source_chat_title": peer_titles.get(src_cid, "") if is_fed else "",
                **pd,
                "dynamic_note": "" if is_fed else pd.get("dynamic_note", ""),
            }
        for uid_f in missing_p_uids:
            portraits_by_uid[uid_f] = {
                "id": speaker_facts_by_uid[uid_f][0]["id"],
                "user_id": uid_f,
                "statement": "",
                "display_name": al_by_uid.get(uid_f, ""),
                "username": "",
                "respect": 0,
                "trust": 0,
                "friction": 0,
                "debate_style": "",
                "dynamic_note": "",
                "is_federated": all(x["is_federated"] for x in speaker_facts_by_uid[uid_f]),
                "source_chat_title": "",
            }
        q_sig_toks = {t for t in q_toks if len(t) >= 4}
        for uid_f, flist in speaker_facts_by_uid.items():
            for fx in flist:
                f_toks = {t for t in _TOKEN_RE.findall(_norm_alias(fx["statement"])) if len(t) >= 4}
                fx["_q_overlap"] = len(q_sig_toks & f_toks) if q_sig_toks else 0
            flist.sort(key=lambda x: (-int(x["_q_overlap"] > 0), -x["_q_overlap"], 1 if x["is_federated"] else 0, -x["pinned"], -x["salience"], -x["id"]))
            if uid_f in portraits_by_uid:
                relevant_f = [x for x in flist if x["_q_overlap"] > 0 or x["pinned"]][:5]
                if len(relevant_f) < 2:
                    seen_fids = {x["id"] for x in relevant_f}
                    for x in flist:
                        if x["id"] not in seen_fids:
                            relevant_f.append(x)
                            seen_fids.add(x["id"])
                            if len(relevant_f) >= 2:
                                break
                top_f = relevant_f[:5]
                portraits_by_uid[uid_f]["facts"] = [x["statement"] for x in top_f]
                portraits_by_uid[uid_f]["fact_ids"] = [int(x["id"]) for x in top_f]
                portraits_by_uid[uid_f]["fact_versions"] = [int(x.get("version_num") or 1) for x in top_f]

        rel_events_by_uid: dict[int, list[dict[str, Any]]] = {}
        rel_counts_by_uid: dict[int, int] = {}
        visual_by_uid: dict[int, list[dict[str, Any]]] = {}
        if target_p_uids:
            raw_re_by_uid: dict[int, list[dict[str, Any]]] = {}
            for d_re in raw_rel_rows:
                u_re = int(d_re["user_id"])
                rel_counts_by_uid[u_re] = rel_counts_by_uid.get(u_re, 0) + 1
                b_raw = raw_re_by_uid.setdefault(u_re, [])
                if len(b_raw) < 20:
                    b_raw.append(d_re)
            now_re = time.time()
            for u_re, pool_re in raw_re_by_uid.items():
                picked_re = _rel.rank_relationship_episodes(pool_re, query=query, limit=4, now_ts=now_re)
                rel_events_by_uid[u_re] = picked_re
            for vh in vis_hits_raw:
                vuid = int(vh.get("subject_user_id") or 0)
                if vuid in target_p_uids:
                    visual_by_uid.setdefault(vuid, []).append(vh)
            ep_only_uids = [u for u in target_p_uids if u not in portraits_by_uid and (rel_events_by_uid.get(u) or visual_by_uid.get(u))]
            if ep_only_uids:
                name_by_u: dict[int, str] = {}
                ph_eu = ",".join("?" for _ in ep_only_uids)
                try:
                    c_nm = await self.ro_conn.execute(
                        f"SELECT user_id, display FROM entity_aliases WHERE chat_id IN ({ph_sc}) AND user_id IN ({ph_eu})",
                        (*allowed_scopes, *ep_only_uids),
                    )
                    for rnm in await c_nm.fetchall():
                        uk = int(rnm["user_id"])
                        if uk not in name_by_u and rnm["display"]:
                            name_by_u[uk] = str(rnm["display"])
                except Exception:
                    pass
                still_nameless = [u for u in ep_only_uids if u not in name_by_u]
                if still_nameless:
                    try:
                        ph_sn = ",".join("?" for _ in still_nameless)
                        c_ms = await self.ro_conn.execute(
                            f"SELECT sender_id, sender_name FROM messages WHERE chat_id = ? AND sender_id IN ({ph_sn}) AND sender_name != '' ORDER BY id DESC LIMIT 30",
                            (cid, *still_nameless),
                        )
                        for rms in await c_ms.fetchall():
                            uk = int(rms["sender_id"])
                            if uk not in name_by_u and rms["sender_name"]:
                                name_by_u[uk] = str(rms["sender_name"])
                    except Exception:
                        pass
                for u_ep in ep_only_uids:
                    portraits_by_uid[u_ep] = {
                        "id": 0,
                        "user_id": u_ep,
                        "statement": "",
                        "display_name": name_by_u.get(u_ep, ""),
                        "username": "",
                        "respect": 0,
                        "trust": 0,
                        "friction": 0,
                        "debate_style": "",
                        "dynamic_note": "",
                        "is_federated": False,
                        "source_chat_title": "",
                    }

        portraits_out = sorted(
            portraits_by_uid.values(),
            key=lambda x: (0 if x["user_id"] == int(sender_id) else 1, 1 if x.get("is_federated") else 0, -int(x.get("id") or 0)),
        )[:6]

        if getattr(self, "_shadow_without_portraits", False):
            portraits_out = []
        for p in portraits_out:
            uid_p = int(p["user_id"])
            is_own_p = bool(owner_id and uid_p == int(owner_id))
            st_code, st_lbl = compute_relationship_stage(
                p.get("respect", 0),
                p.get("trust", 0),
                p.get("friction", 0),
                rel_counts_by_uid.get(uid_p, 0),
                prev_stage=str(p.get("stage") or ""),
                is_owner=is_own_p,
            )
            p["stage"] = st_code
            p["stage_label"] = st_lbl
            p["episodes"] = rel_events_by_uid.get(uid_p, [])
            p["visual_memories"] = visual_by_uid.get(uid_p, [])[:2]

        # --- Channel 3: Open Loops / Promises (STRICTLY local to THIS chat — pair-scoped when user-bound!) ---
        open_loops_out: list[dict[str, Any]] = []
        for iid in local_open_loop_ids:
            row = eligible_map.get(iid)
            if not row:
                continue
            l_uid = int(row["subject_user_id"] or 0)
            # A familiar author alone is not evidence that this promise concerns today's question.
            # Reuse System 1's calibrated admission, plus explicit references and lexical evidence.
            ref = f"O-{iid}"
            explicit = ref.lower() in {token.strip("[](),.") for token in q_low.split()}
            l_toks = set(_TOKEN_RE.findall(_norm_alias(str(row["statement"] or ""))))
            overlap = len(q_sig_toks & l_toks)
            admitted = any(f["id"] == iid for f in admitted_facts)
            if not (explicit or admitted or overlap):
                continue
            open_loops_out.append({
                "match": (int(explicit), int(admitted), overlap, int(l_uid in mentioned_uids)),
                "id": iid,
                "version_num": int(row.get("version_num") or 1),
                "statement": row["statement"],
                "subject_user_id": l_uid,
                "authored_at": float(row["authored_at"]),
            })
        open_loops_out.sort(key=lambda x: (x["match"], x["authored_at"]), reverse=True)
        open_loops_out = open_loops_out[:4]

        # --- Optional Eq. 2 Associative Graph Expansion (uses pre-fetched cached_edge_rows from Batch 3!) ---
        graph_pointers: list[dict[str, Any]] = []
        if use_graph and admitted_facts:
            elapsed_pre_graph = (time.monotonic() - t0) * 1000.0
            if (not dry_run) and (mode_override is None) and elapsed_pre_graph > max(deadline_ms * 12.0, 900.0):
                graph_skipped_deadline = True
            else:
                seed_ids = [x["id"] for x in admitted_facts[:8]]
                now_eg = time.time()
                outgoing: dict[int, list[GraphEdge]] = {}
                for er in cached_edge_rows:
                    s_id, d_id = int(er["src_version"]), int(er["dst_version"])
                    if s_id not in eligible_ids or d_id not in eligible_ids:
                        continue
                    et = str(er["edge_type"])
                    base_w = float(er["weight"] or EDGE_WEIGHTS.get(et, 0.25))
                    age_d = max(0.0, (now_eg - float(er["last_used_at"] or er["created_at"] or now_eg)) / 86400.0)
                    w = decayed_edge_weight(base_w, et, age_d, int(er["use_count"] or 0))
                    if w < EDGE_PRUNE_THRESHOLD:
                        continue
                    eid = int(er["id"])
                    outgoing.setdefault(s_id, []).append(GraphEdge(s_id, d_id, et, w, eid))
                    if er["direction"] == "symmetric" or et in ("cooccurrence", "co_occurs", "contrasts", "same_series", "shared_specific_entity"):
                        outgoing.setdefault(d_id, []).append(GraphEdge(d_id, s_id, et, w, eid))
                full_deg = {u: len({e.dst for e in es}) for u, es in outgoing.items()}
                ghits = bounded_max_path_beam(seed_ids, outgoing, full_deg)
                for gh in ghits[:8]:
                    row_g = eligible_map.get(gh.node_id)
                    if not row_g:
                        continue
                    graph_pointers.append({
                        "id": gh.node_id,
                        "family": row_g["family"],
                        "role": gh.role,
                        "activation": gh.activation,
                        "depth": gh.depth,
                        "path": list(gh.path),
                        "edge_types": list(gh.edge_types),
                        "preview": row_g["statement"][:140] if gh.role == "fact_candidate" else row_g["statement"][:70],
                    })

        # --- Render Dynamic Block within policy char budgets (ZERO triple-injection; M-id/O-id/P-id + vN anchors!) ---
        already_rendered_ids: set[int] = set(snapshot_included_ids)
        shown_refs: list[str] = []
        dyn_sections: list[str] = []
        from .dossiers import format_dossier_compact_segments
        _all_speaker_uids: list[int] = list(_all_speaker_uids_pre)
        # Synthesize compact portrait cards for speakers who have a structured dossier/relation but no legacy portrait row yet
        _existing_p_uids = {int(p["user_id"]) for p in portraits_out if int(p.get("user_id") or 0) > 0}
        for _duid in _all_speaker_uids:
            if _duid in _existing_p_uids:
                continue
            _d_only = _dossiers_by_uid.get(_duid)
            _r_only = _rels_by_key.get(f"u:{_duid}")
            if _d_only or _r_only:
                portraits_out.append({
                    "id": 0,
                    "user_id": _duid,
                    "display_name": str((_d_only or {}).get("display_name") or f"id={_duid}"),
                    "username": str((_d_only or {}).get("username") or ""),
                    "statement": "",
                    "dynamic_note": "",
                    "respect": 0,
                    "trust": 0,
                    "friction": 0,
                })
                _existing_p_uids.add(_duid)
        if portraits_out:
            from ..persona import format_relationship_vector
            p_lines = []
            used_p = 0
            cap_p = max(250, int(pol.get("l3_portrait_char_budget", 2200)))
            for p_idx, p in enumerate(portraits_out):
                uid_p = int(p["user_id"])
                is_own = bool(owner_id and uid_p == int(owner_id))
                is_primary = (p_idx == 0)
                uname = f"@{p['username']}" if p.get("username") else f"id={uid_p}"
                nm = "Embro" if is_own else (p.get("display_name") or uname)
                fed_tag = f" [из чата «{p['source_chat_title']}»]" if p.get("is_federated") and p.get("source_chat_title") else ""
                rel = format_relationship_vector(
                    p.get("respect", 0), p.get("trust", 0), p.get("friction", 0), is_owner=is_own
                )
                st_lbl = str(p.get("stage_label") or "").strip()
                if st_lbl and st_lbl != "почти незнакомы" and st_lbl not in rel:
                    rel = f"{st_lbl}; {rel}" if rel else st_lbl
                rel_part = f" [{rel}]" if rel else ""
                p_ref_tag = f" [P-{p['id']} v{int(p.get('version_num') or 1)}]" if p.get("statement") else ""
                segs: list[str] = []
                # Inject compact dossier header (⛔ boundaries ALWAYS first!)
                _dos_row = _dossiers_by_uid.get(uid_p)
                _dos_rels = _rels_by_key.get(f"u:{uid_p}", ())
                if _dos_row or _dos_rels:
                    segs.extend(
                        format_dossier_compact_segments(
                            _dos_row or {"entity_key": f"u:{uid_p}", "sections": {}},
                            _dos_rels,
                            is_primary=is_primary,
                        )
                    )
                _stmt_clean = str(p.get("statement") or "").strip()
                _dn_clean = str(p.get("dynamic_note") or "").strip()
                if _stmt_clean:
                    segs.append(f"В твоих глазах: {_stmt_clean[:(300 if is_primary else 160)]}")
                if p.get("debate_style") and is_primary:
                    segs.append(f"Манера: {str(p['debate_style']).strip()[:120]}")
                if uid_p != sender_id and _dn_clean and _dn_clean.lower() != _stmt_clean.lower():
                    _p_upd = float(p.get("modified_at") or p.get("authored_at") or 0.0)
                    _stale_lbl = " (давно, пересматриваемо)" if (_p_upd > 0 and (time.time() - _p_upd) > 14 * 86400.0) else ""
                    segs.append(f"Моё впечатление{_stale_lbl}: {_dn_clean[:(160 if is_primary else 90)]}")
                if uid_p != sender_id and p.get("episodes"):
                    ep_cap = 3 if is_primary else 1
                    ep_bits: list[str] = []
                    for ep in list(p["episodes"])[:ep_cap]:
                        s_ep = str(ep.get("summary") or "").strip()[:95]
                        if not s_ep:
                            continue
                        ep_tag = "[архив] " if str(ep.get("author") or "") == "legacy" else ""
                        mid_s = f" (#{int(ep['msg_id'])})" if int(ep.get("msg_id") or 0) > 0 else ""
                        piece = f"{ep_tag}{s_ep}{mid_s}"
                        if is_primary:
                            if str(ep.get("slavik_action") or "").strip():
                                piece += f" | ты: {str(ep['slavik_action']).strip()[:70]}"
                            if str(ep.get("human_reaction") or "").strip():
                                rmid_s = f" (#{int(ep['reaction_msg_id'])})" if int(ep.get("reaction_msg_id") or 0) > 0 else ""
                                piece += f" | реакция: {str(ep['human_reaction']).strip()[:70]}{rmid_s}"
                            if str(ep.get("unresolved_note") or "").strip():
                                piece += f" | незакрыто: {str(ep['unresolved_note']).strip()[:75]}"
                        ep_bits.append(piece)
                    if ep_bits:
                        segs.append("Общая история: " + "; ".join(ep_bits))
                if is_primary and p.get("visual_memories"):
                    vm_bits = []
                    for vm in list(p["visual_memories"])[:2]:
                        vkeys = ",".join(f"{ml['source']}:{ml['key'].split(':')[-1]}" for ml in (vm.get("media_links") or ())[:2])
                        vm_bits.append(f"[M-{vm['id']}] {str(vm.get('statement') or '')[:80]}" + (f" ({vkeys})" if vkeys else ""))
                    if vm_bits:
                        segs.append("Визуальная память с ним: " + "; ".join(vm_bits))
                if p.get("facts"):
                    f_ids = list(p.get("fact_ids") or [])
                    f_vers = list(p.get("fact_versions") or [])
                    f_cap = 5 if is_primary else 3
                    f_chunks = []
                    for idx_f, f_stmt in enumerate(p["facts"][:f_cap]):
                        if idx_f < len(f_ids):
                            fv = f_vers[idx_f] if idx_f < len(f_vers) else 1
                            f_chunks.append(f"[M-{f_ids[idx_f]} v{fv}] {str(f_stmt)[:(110 if is_primary else 85)]}")
                        else:
                            f_chunks.append(str(f_stmt)[:(110 if is_primary else 85)])
                    segs.append("Факты: " + "; ".join(f_chunks))
                if not segs:
                    continue
                uname_bit = f" ({uname})" if (uname and uname != nm) else ""
                ln = f"• {nm}{uname_bit}{p_ref_tag}{fed_tag}{rel_part}: " + " | ".join(segs)
                if used_p + len(ln) > cap_p and p_lines:
                    break
                p_lines.append(ln)
                used_p += len(ln)
                if p.get("statement") and int(p.get("id") or 0) > 0:
                    shown_refs.append(f"P-{int(p['id'])}")
                visible = []
                if is_primary and p.get("visual_memories"):
                    visible.extend(vm["id"] for vm in p["visual_memories"][:2])
                if p.get("facts"):
                    visible.extend(f_ids[:min(f_cap, len(p["facts"]))])
                for fid_r in visible:
                    already_rendered_ids.add(int(fid_r))
                    shown_refs.append(f"M-{int(fid_r)}")
            if p_lines:
                dyn_sections.append("### ЛЮДИ В ЭТОМ РАЗГОВОРЕ (портреты и факты L1/L3 — учитывай естественно)\n" + "\n".join(p_lines))

        rendered_open_loops: list[dict[str, Any]] = []
        if open_loops_out:
            cap_o = max(120, int(pol.get("open_loops_char_budget", 350)))
            o_lines = []
            used_o = 0
            for o in open_loops_out[:4]:
                age = max(0, int((time.time() - o["authored_at"]) / 86400))
                ln = f"• [O-{o['id']} v{int(o.get('version_num') or 1)}] ({age} д. назад, исход неизвестен) {o['statement'][:100]}"
                if used_o + len(ln) > cap_o and o_lines:
                    break
                o_lines.append(ln)
                used_o += len(ln)
                rendered_open_loops.append(o)
                already_rendered_ids.add(int(o["id"]))
                shown_refs.append(f"O-{int(o['id'])}")
            if o_lines:
                # Appended after relevant memory below so order stays clean
                pass
        else:
            o_lines = []

        if author_lessons_lifted:
            al_lines = []
            used_al = 0
            cap_al = 520
            for it_al in author_lessons_lifted:
                iid_al = int(it_al["id"])
                if iid_al in already_rendered_ids:
                    continue
                age_al = max(0, int((time.time() - it_al["authored_at"]) / 86400))
                v_al = int(it_al.get("version_num") or 1)
                ln_al = f"• [M-{iid_al} v{v_al} · {it_al['kind']}, {age_al} д. назад] {str(it_al['statement'])[:220]}"
                if used_al + len(ln_al) > cap_al and al_lines:
                    break
                al_lines.append(ln_al)
                used_al += len(ln_al)
                already_rendered_ids.add(iid_al)
                shown_refs.append(f"M-{iid_al}")
            if al_lines:
                dyn_sections.append("### УРОКИ И ПОПРАВКИ ПО РАБОТЕ С ЭТИМ СОБЕСЕДНИКОМ\n" + "\n".join(al_lines))

        deduped_in_render = 0
        if admitted_facts:
            f_lines = []
            used_f = 0
            cap_f = int(pol.get("l1_char_budget", 1200)) + int(pol.get("l2_char_budget", 700))
            for it in admitted_facts:
                if int(it["id"]) in already_rendered_ids:
                    deduped_in_render += 1
                    continue
                fed_tag = f" · из чата «{it['source_chat_title']}»" if it.get("is_federated") and it.get("source_chat_title") else ""
                age = max(0, int((time.time() - it["authored_at"]) / 86400))
                fed_tag += f" · {it['kind']}, {age} д. назад"
                v_num = int(it.get("version_num") or 1)
                if it["tier"] == "HOT":
                    ln = f"• [M-{it['id']} v{v_num} {it['family']}/{it['provenance']}{fed_tag}] {it['statement'][:240]}"
                elif it["tier"] == "WARM":
                    ln = f"• [M-{it['id']} v{v_num}{fed_tag}] {it['statement'][:120]}"
                else:
                    continue
                if used_f + len(ln) > cap_f and f_lines:
                    break
                f_lines.append(ln)
                used_f += len(ln)
                already_rendered_ids.add(int(it["id"]))
                shown_refs.append(f"M-{int(it['id'])}")
            if f_lines:
                dyn_sections.append("### РЕЛЕВАНТНАЯ ПАМЯТЬ (L1/L2, System 1)\n" + "\n".join(f_lines))

        if o_lines:
            dyn_sections.append("### ОТКРЫТЫЕ ВЕТКИ И ОБЕЩАНИЯ\n" + "\n".join(o_lines))

        if graph_pointers:
            g_lines = []
            for g in graph_pointers:
                gid = int(g["id"])
                if gid in already_rendered_ids:
                    continue
                g_lines.append(f"• [M-{gid} via {'→'.join(g['edge_types'])} A={g['activation']:.2f}] {g['preview']}")
                shown_refs.append(f"M-{gid}")
                already_rendered_ids.add(gid)
                if len(g_lines) == 4:
                    break
            if g_lines:
                dyn_sections.append("### АССОЦИАТИВНЫЕ СВЯЗИ (memory_open для деталей)\n" + "\n".join(g_lines))

        vec_semantic_ids: list[int] = []
        vec_sem_stats: dict[str, Any] = {}
        search_admitted_count = sum(1 for x in admitted_facts if not x.get("author_lesson_lift"))
        strong_s1_hits = sum(1 for x in admitted_facts if x.get("is_strong_hit") and not x.get("author_lesson_lift"))
        if mode != "lite" and not timed_out and not getattr(self, "_disable_vec_semantic", False):
            _force_sem = bool(getattr(self, "_force_vec_semantic", False))
            _vec_mem_ref = getattr(self, "vec_mem", None)
            _q_for_sem = (semantic_query or query).strip()
            _q_focus = re.split(r"\s+\[#\d+|\s+\[msg\s+#\d+|\n", _q_for_sem, maxsplit=1)[0].strip()
            if len(_q_focus) < 8:
                _q_focus = _q_for_sem
            _norm_q = re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", _q_focus[:200].lower().replace("ё", "е"))).strip()[:240]
            _qc = getattr(_vec_mem_ref, "_query_embed_cache", None) if _vec_mem_ref is not None else None
            _qc_entry = _qc.get(_norm_q) if isinstance(_qc, dict) else None
            _is_hot_ram_vec = bool(_qc_entry is not None and (time.monotonic() - float(_qc_entry[0] or 0.0)) < 3600.0)
            if include_remote_vec or _force_sem or _is_hot_ram_vec:
                sem_hits, vec_sem_stats = await self._supplement_vec_semantic(
                    cid,
                    _q_for_sem,
                    eligible_map,
                    already_rendered_ids,
                    limit=4,
                    min_sim=0.38,
                    timeout_sec=(1.2 if _force_sem else 0.45),
                    admitted_count=search_admitted_count,
                    strong_s1_hits=strong_s1_hits,
                    force=_force_sem, sender_id=sender_id,
                )
                if sem_hits:
                    s_lines = []
                    for sid_m, sim_v, item_m in sem_hits:
                        s_lines.append(f"• [M-{sid_m}] {str(item_m.get('statement') or '')[:180]}")
                        shown_refs.append(f"M-{sid_m}")
                        already_rendered_ids.add(sid_m)
                        vec_semantic_ids.append(sid_m)
                    if s_lines:
                        dyn_sections.append("### СЕМАНТИЧЕСКАЯ ПАМЯТЬ (по смыслу)\n" + "\n".join(s_lines))
            else:
                vec_sem_stats = {"skipped_reason": "deferred_async"}

        elapsed_ms = (time.monotonic() - t0) * 1000.0
        rendered_dyn = "\n\n".join(dyn_sections)
        if not dry_run:
            emit_event(
                "memory_recall",
                chat_id=cid,
                user_id=int(sender_id or 0),
                ok=not timed_out,
                echo_info=False,
                max_str=2500,
                data={
                    "query": query[:300],
                    "mode": mode,
                    "elapsed_ms": round(elapsed_ms, 2),
                    "timed_out": timed_out,
                    "alpha": alpha,
                    "graph_enabled": use_graph, "graph_skipped_deadline": graph_skipped_deadline,
                    "dense_enabled": use_dense,
                    "strong_s1_hits": strong_s1_hits,
                    "vec_semantic_added": len(vec_semantic_ids),
                    "vec_sem_embed_ms": vec_sem_stats.get("embed_ms", 0.0),
                    "vec_sem_db_ms": vec_sem_stats.get("db_ms", 0.0),
                    "vec_sem_score_ms": vec_sem_stats.get("score_ms", 0.0),
                    "vec_sem_cache_hit": bool(vec_sem_stats.get("cache_hit", False)),
                    "vec_sem_ram_hit": bool(vec_sem_stats.get("ram_hit", False)),
                    "vec_sem_skipped_reason": str(vec_sem_stats.get("skipped_reason") or ""),
                    "sender_id": sender_id,
                "eligible_count": len(eligible_ids),
                    "lex_candidates": len(lex_hits),
                    "dense_candidates": len(dense_hits),
                    "deduped_in_render": deduped_in_render,
                    "mentioned_uids": sorted(mentioned_uids)[:12],
                    "admitted": [
                        {
                            "id": x["id"],
                            "family": x["family"],
                            "kind": x["kind"],
                            "tier": x["tier"],
                            "p_lex": x.get("p_lex", 0.0),
                            "p_dense": x.get("p_dense", 0.0),
                            "exact": x.get("exact_hit", False),
                            "fed": x.get("is_federated", False),
                            "stmt": str(x["statement"])[:160],
                        }
                        for x in admitted_facts
                    ],
                    "rejected_sample": rejected_trace[:8],
                    "graph_pointers": [
                        {
                            "id": g["id"],
                            "activation": round(float(g["activation"]), 4),
                            "edges": g["edge_types"],
                            "path": g["path"],
                            "preview": str(g["preview"])[:100],
                        }
                        for g in graph_pointers
                    ],
                    "portrait_uids": [int(p["user_id"]) for p in portraits_out],
                    "open_loop_ids": [int(o["id"]) for o in rendered_open_loops],
                    "stable_world_chars": len(stable_world_block),
                    "rendered_dynamic_chars": len(rendered_dyn),
                    "federated_peers": [int(p["chat_id"]) for p in fed_peers],
                },
            )
        if self._fence_rev != fence_before:
            return System1Result(chat_id=cid, query=query, mode=mode, elapsed_ms=elapsed_ms,
                                 trace={"invalidated": "erasure_fence"})
        continuity = None
        if sender_id > 0:
            continuity = build_continuity_view(
                bundle, sender_id, now_ts=time.time(), ingress_facts=ingress_facts,
                portrait=portraits_by_uid.get(sender_id), episodes=rel_events_by_uid.get(sender_id, ()))
            seen = {x["id"] for x in admitted_facts + rendered_open_loops}
            shown_refs.extend(x["ref"] for x in continuity.stories if x["id"] not in seen)
        return System1Result(
            continuity=continuity,
            chat_id=cid,
            query=query,
            mode=mode,
            elapsed_ms=elapsed_ms,
            timed_out=timed_out,
            facts_situations=admitted_facts,
            portraits=portraits_out,
            open_loops=rendered_open_loops,
            graph_pointers=graph_pointers,
            stable_world_block=stable_world_block,
            rendered_dynamic_block=rendered_dyn,
            shown_refs=list(dict.fromkeys(shown_refs)),
            trace={
                "dry_run": dry_run,
                "sender_id": sender_id,
                "eligible_count": len(eligible_ids),
                "lex_candidates": len(lex_hits),
                "dense_candidates": len(dense_hits),
                "admitted_count": search_admitted_count,
                "author_lessons_lifted": len(author_lessons_lifted),
                "author_lesson_ids": [int(x["id"]) for x in author_lessons_lifted],
                "recent_bridge_lifted": len(recent_bridge_lifted),
                "recent_bridge_ids": [int(x["id"]) for x in recent_bridge_lifted],
                "dossiers_hit": len(_dossiers_by_uid),
                "deduped_in_render": deduped_in_render,
                "rejected_sample": rejected_trace[:12],
                "encoder_id": self.local_dense.encoder_id if use_dense else None,
                "alpha": alpha,
                "graph_enabled": use_graph, "graph_skipped_deadline": graph_skipped_deadline,
                "dense_enabled": use_dense,
                "strong_s1_hits": strong_s1_hits,
                "vec_semantic_ids": vec_semantic_ids,
                "vec_sem_stats": vec_sem_stats,
                "federated_peers": fed_peers,
            },
        )

    async def supplement_vec_semantic_for_s1(
        self,
        s1_res: System1Result,
        *,
        semantic_query: str = "",
        timeout_sec: float = 0.65,
    ) -> tuple[str, list[int]]:
        """Post-S1 async semantic memory supplement (runs outside S1 deadline so recall_ms stays <=35ms)."""
        if s1_res is None or s1_res.mode == "lite" or s1_res.timed_out or getattr(self, "_disable_vec_semantic", False):
            return "", []
        tr = s1_res.trace if isinstance(s1_res.trace, dict) else {}
        if tr.get("vec_semantic_ids"):
            return "", []
        strong_s1 = int(tr.get("strong_s1_hits") or 0)
        admitted_n = int(tr.get("admitted_count") or len(s1_res.facts_situations or ()))
        if strong_s1 >= 2 or (admitted_n >= 5 and strong_s1 >= 1):
            return "", []
        cid = int(s1_res.chat_id)
        fed_peers = tr.get("federated_peers") or ()
        peer_ids = [int(p["chat_id"]) for p in fed_peers if isinstance(p, dict) and p.get("chat_id")]
        eligible_map, _, _ = await self._load_eligible_bundle(cid, peer_chat_ids=peer_ids)
        already_ids: set[int] = set()
        for ref in (s1_res.shown_refs or ()):
            digits = re.sub(r"[^0-9]", "", str(ref or ""))
            if digits.isdigit():
                already_ids.add(int(digits))
        sem_hits, _ = await self._supplement_vec_semantic(
            cid,
            (semantic_query or s1_res.query),
            eligible_map,
            already_ids,
            limit=4,
            min_sim=0.38,
            timeout_sec=timeout_sec,
            admitted_count=admitted_n,
            strong_s1_hits=strong_s1,
            force=False, sender_id=int(tr.get("sender_id") or 0),
        )
        if not sem_hits:
            return "", []
        lines: list[str] = []
        ids_out: list[int] = []
        for sid_m, _, item_m in sem_hits:
            lines.append(f"• [M-{sid_m}] {str(item_m.get('statement') or '')[:180]}")
            ids_out.append(int(sid_m))
        return ("### СЕМАНТИЧЕСКАЯ ПАМЯТЬ (по смыслу)\n" + "\n".join(lines)), ids_out

    # ==========================================================================
    # Progressive Drill-Down (memory_open) & Verified-Use Feedback
    # ==========================================================================

    async def memory_open(
        self,
        *,
        chat_id: int,
        ref: str,
        view: str = "summary",
        extra_peer_chat_ids: Sequence[int] = (),
        user_id: int = 0,
    ) -> dict[str, Any]:
        """Lossless progressive drill-down: summary | sources | versions | related.
        Always re-checks bilateral federation & erasure fences + reports honest source_expired / edited / erased!
        """
        await self.ensure_schema()
        cid = int(chat_id)
        m_id = int(re.sub(r"[^0-9]", "", str(ref or "")) or 0)
        if not m_id:
            return {"ok": False, "error": f"Некорректный ref: {ref}"}
        fed_peers = await self.get_federated_peers(cid)
        peer_ids = {int(p["chat_id"]) for p in fed_peers}
        if cid > 0 and extra_peer_chat_ids:
            for ep_id in extra_peer_chat_ids:
                epi = int(ep_id or 0)
                if epi < 0:
                    peer_ids.add(epi)
        allowed_scopes = [0, cid, *sorted(peer_ids)]
        ph_sc = ",".join("?" for _ in allowed_scopes)
        cur = await self.ro_conn.execute(f"SELECT * FROM memory_items WHERE id = ? AND scope_chat_id IN ({ph_sc})", (m_id, *allowed_scopes))
        row = await cur.fetchone()
        if not row or not _visible_to(dict(row), user_id):
            return {"ok": False, "error": "Запись не найдена в этом чате"}
        d = dict(row)
        if d["status"] in ("erased", "quarantined"):
            return {"ok": False, "status": d["status"], "error": "Запись недоступна"}
        item_cid = int(d["scope_chat_id"])
        # Federated access guard: peer item MUST be share_scope='federated' and natively originated in that peer!
        if item_cid not in (0, cid):
            if str(d.get("share_scope") or "federated") != "federated":
                return {"ok": False, "error": "Запись локальна для другого чата"}
            if int(d.get("origin_chat_id") or item_cid) != item_cid:
                return {"ok": False, "error": "Запись недоступна по правилу 1-hop федерации"}
            if str(d.get("family") or "") not in ("atomic", "situation", "portrait"):
                return {"ok": False, "error": "Этот слой памяти не передаётся между чатами"}
        # Re-check bilateral erasure fences (global 0 + source chat + requesting chat)!
        cur_f = await self.ro_conn.execute(
            """SELECT 1 FROM memory_item_people p
               JOIN memory_erasure_fences f ON f.user_id = p.user_id AND f.chat_id IN (0, ?, ?)
               WHERE p.item_version_id = ? AND ? <= f.cutoff_ts LIMIT 1""",
            (cid, item_cid, m_id, float(d["authored_at"])),
        )
        if await cur_f.fetchone():
            return {"ok": False, "status": "erased", "error": "Запись недоступна (удалена по запросу приватности)"}

        v = str(view or "summary").lower()
        out: dict[str, Any] = {
            "ok": True,
            "id": m_id,
            "series_id": d["series_id"],
            "family": d["family"],
            "kind": d["kind"],
            "status": d["status"],
            "version_num": int(d["version_num"]),
            "authority_tier": int(d["authority_tier"]),
            "provenance": d["provenance"],
            "statement": d["statement"],
            "associative_cues": d["associative_cues"],
            "authored_at": d["authored_at"],
            "valid_from": d["valid_from"],
            "valid_to": d["valid_to"],
            "pinned": bool(d["pinned"]),
        }
        if v in ("sources", "summary"):
            c_ev = await self.ro_conn.execute(
                "SELECT e.msg_id,e.content_rev,e.speaker_user_id,e.polarity,e.authority_tier,e.snippet,e.created_at,"
                " s.availability FROM memory_evidence e LEFT JOIN memory_source_state s USING(chat_id,msg_id)"
                " WHERE e.item_version_id = ? ORDER BY e.id ASC",
                (m_id,),
            )
            sources = []
            for er in await c_ev.fetchall():
                mid = int(er["msg_id"] or 0)
                avail = er["availability"] or "available"
                if mid > 0 and avail != "erased":
                    c_ms = await self.ro_conn.execute(
                        "SELECT text,sender_id,ts,thread_id,reply_to_msg_id FROM messages WHERE chat_id = ? AND msg_id = ?",
                        (item_cid or cid, mid),
                    )
                    mrow = await c_ms.fetchone()
                    if not mrow:
                        avail = "source_expired"
                source = {**dict(er), "availability": avail}
                if v == "sources" and item_cid == cid and mid > 0 and avail != "erased" and mrow:
                    source["message"] = {**dict(mrow), "text": str(mrow["text"] or "")[:1600]}
                if avail == "erased":
                    source["snippet"] = ""
                sources.append(source)
            out["sources"] = sources
            try:
                from .visual_memory import get_media_links_for_items
                ml_map = await get_media_links_for_items(self, [m_id], allowed_chat_ids=[0, cid])
                if ml_map.get(m_id):
                    out["media_links"] = [
                        {"source": x["media_source"], "key": x["media_key"], "role": x["role_in_memory"]}
                        for x in ml_map[m_id]
                    ]
            except Exception:
                pass
        if v == "versions":
            fed_filter = (
                "AND COALESCE(m.share_scope, 'federated') = 'federated' AND COALESCE(m.origin_chat_id, m.scope_chat_id) = m.scope_chat_id"
                if item_cid not in (0, cid)
                else ""
            )
            c_vs = await self.ro_conn.execute(
                f"""SELECT m.id, m.version_num, m.status, m.authority_tier, m.provenance, m.statement, m.valid_from, m.valid_to, m.recorded_at
                    FROM memory_items m
                    WHERE m.series_id = ? AND m.scope_chat_id = ?
                      AND m.status NOT IN ('erased', 'quarantined') {fed_filter}
                      AND m.kind<>'operational_skill' AND (m.family<>'experience' OR COALESCE(m.subject_user_id,0) IN (0,?))
                      AND NOT EXISTS (
                          SELECT 1 FROM memory_item_people p
                          JOIN memory_erasure_fences f ON f.user_id = p.user_id AND f.chat_id IN (0, ?, ?)
                          WHERE p.item_version_id = m.id AND m.authored_at <= f.cutoff_ts
                      )
                    ORDER BY m.version_num DESC LIMIT 20""",
                (d["series_id"], item_cid, user_id, cid, item_cid),
            )
            out["versions"] = [dict(r) for r in await c_vs.fetchall()]
        if v == "related":
            c_ed = await self.ro_conn.execute(
                f"""SELECT e.id, e.src_version, e.dst_version, e.edge_type, e.weight, e.basis,
                          m.id AS target_id, m.family, m.statement
                   FROM memory_edges e
                   JOIN memory_items m ON m.id = CASE WHEN e.src_version = ? THEN e.dst_version ELSE e.src_version END
                   WHERE e.chat_id = ? AND e.active = 1 AND e.suppressed_by_admin = 0
                     AND (e.src_version = ? OR e.dst_version = ?)
                     AND m.status IN ('active', 'cooling')
                     AND m.kind<>'operational_skill' AND (m.family<>'experience' OR COALESCE(m.subject_user_id,0) IN (0,?))
                     AND m.scope_chat_id IN ({ph_sc})
                     AND (
                         m.scope_chat_id IN (0, ?)
                         OR (
                             m.share_scope = 'federated'
                             AND m.origin_chat_id = m.scope_chat_id
                             AND m.family IN ('atomic', 'situation', 'portrait')
                         )
                     )
                     AND NOT EXISTS (
                         SELECT 1 FROM memory_item_people p
                         JOIN memory_erasure_fences f ON f.user_id = p.user_id AND f.chat_id IN (0, ?, m.scope_chat_id)
                         WHERE p.item_version_id = m.id AND m.authored_at <= f.cutoff_ts
                     )
                   LIMIT 16""",
                (m_id, cid, m_id, m_id, user_id, *allowed_scopes, cid, cid),
            )
            out["related"] = [dict(r) for r in await c_ed.fetchall()]
        return out

    async def citation_eligible(self, item_version_id):
        cur = await self.conn.execute("""SELECT 1 FROM memory_items WHERE id=? AND kind!='operational_skill'
            AND NOT (family='experience' AND kind IN ('lesson','correction','mistake','insight'))""",
            (item_version_id,))
        return bool(await cur.fetchone())

    async def record_verified_use(self, *, turn_id: str, item_version_id: int, use_kind: str = "delivered_reference") -> bool:
        """Credit verified use ONCE per (turn_id, item_version_id, use_kind) — refreshes Eq. 3 use clock ONLY."""
        await self.ensure_schema()
        now = time.time()
        async with self.db._write_lock:
            if not await self.citation_eligible(item_version_id):
                return False
            if use_kind == "used_in_reply":
                seen = await self.conn.execute(
                    "SELECT 1 FROM memory_verified_uses WHERE turn_id=? AND item_version_id=?",
                    (turn_id, item_version_id))
                if await seen.fetchone():
                    return False
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO memory_verified_uses(turn_id, item_version_id, use_kind, created_at) VALUES(?, ?, ?, ?)",
                (str(turn_id), int(item_version_id), str(use_kind), now),
            )
            if (cur.rowcount or 0) <= 0:
                await self.conn.rollback()
                return False
            changed = await self.conn.execute(
                "UPDATE memory_items SET verified_use_count = verified_use_count + 1, last_verified_use_at = ? WHERE id = ? RETURNING scope_chat_id",
                (now, int(item_version_id)),
            )
            scope = await changed.fetchone()
            await self.conn.execute(
                "UPDATE situation_details SET last_use_at = ? WHERE item_version_id = ?",
                (now, int(item_version_id)),
            )
            # Memory 3.1 Hebbian strengthening: corroborated use refreshes incident active graph edges in item's chat
            await self.conn.execute(
                """UPDATE memory_edges
                   SET last_used_at = ?, use_count = COALESCE(use_count, 0) + 1
                   WHERE active = 1 AND suppressed_by_admin = 0
                     AND chat_id = (SELECT scope_chat_id FROM memory_items WHERE id = ?)
                     AND (src_version = ? OR dst_version = ?)""",
                (now, int(item_version_id), int(item_version_id), int(item_version_id)),
            )
            updated = await self._cache_row(scope[0], item_version_id) if scope else None
            await self.conn.commit()
            if scope:
                self._bump_corpus_rev(scope[0], inc_sup_id=item_version_id, inc_new_row=updated)
        emit_event(
            "memory_verified_use",
            ok=True,
            echo_info=False,
            data={
                "turn_id": str(turn_id),
                "item_version_id": int(item_version_id),
                "use_kind": str(use_kind),
            },
        )
        return True

    # ==========================================================================
    # v6.0 Artifact Versioning (surgical edits of charts/images/PDFs/HTML/video)
    # ==========================================================================

    async def record_artifact_version(
        self,
        *,
        chat_id: int,
        artifact_key: str,
        file_path: str,
        recipe_code: str = "",
        msg_id: int = 0,
        meta: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        await self.ensure_schema()
        cid = int(chat_id)
        key = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(artifact_key or "artifact").strip())[:64] or "artifact"
        now = time.time()
        async with self.db._write_lock:
            cur_v = await self.conn.execute(
                "SELECT COALESCE(MAX(version_num), 0) AS mv FROM artifact_versions WHERE chat_id = ? AND artifact_key = ?",
                (cid, key),
            )
            row_v = await cur_v.fetchone()
            vnum = int(row_v["mv"] if row_v else 0) + 1
            cur = await self.conn.execute(
                """INSERT INTO artifact_versions(chat_id, msg_id, artifact_key, version_num, file_path, recipe_code, meta_json, created_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    cid,
                    int(msg_id or 0),
                    key,
                    vnum,
                    str(file_path)[:300],
                    str(recipe_code or "")[:24000],
                    json.dumps(meta or {}, ensure_ascii=False)[:2000],
                    now,
                ),
            )
            await self.conn.commit()
            aid = int(cur.lastrowid or 0)
        return {"ok": True, "id": aid, "artifact_key": key, "version_num": vnum, "file_path": str(file_path)}

    async def list_artifact_versions(
        self, chat_id: int, *, artifact_key: str = "", limit: int = 20, include_owner_only: bool = True
    ) -> list[dict[str, Any]]:
        await self.ensure_schema()
        cid = int(chat_id)
        lim = max(1, min(100, int(limit)))
        if artifact_key.strip():
            cur = await self.ro_conn.execute(
                "SELECT id, chat_id, msg_id, artifact_key, version_num, file_path, meta_json, created_at "
                "FROM artifact_versions WHERE chat_id = ? AND artifact_key = ? ORDER BY version_num DESC LIMIT ?",
                (cid, artifact_key.strip(), lim * 2),
            )
        else:
            cur = await self.ro_conn.execute(
                "SELECT id, chat_id, msg_id, artifact_key, version_num, file_path, meta_json, created_at "
                "FROM artifact_versions WHERE chat_id = ? ORDER BY created_at DESC LIMIT ?",
                (cid, lim * 2),
            )
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
            except Exception:
                d["meta"] = {}
            if not include_owner_only and bool(d["meta"].get("owner_only")):
                continue
            out.append(d)
            if len(out) >= lim:
                break
        return out

    async def get_artifact_version(
        self, chat_id: int, key_or_id: Any, *, include_owner_only: bool = True
    ) -> Optional[dict[str, Any]]:
        await self.ensure_schema()
        cid = int(chat_id)
        raw = str(key_or_id or "").strip()
        if raw.isdigit():
            cur = await self.ro_conn.execute(
                "SELECT * FROM artifact_versions WHERE chat_id = ? AND id = ?",
                (cid, int(raw)),
            )
            row = await cur.fetchone()
            rows = [row] if row else []
        else:
            cur = await self.ro_conn.execute(
                "SELECT * FROM artifact_versions WHERE chat_id = ? AND artifact_key = ? ORDER BY version_num DESC LIMIT 10",
                (cid, raw),
            )
            rows = list(await cur.fetchall())
        for row in rows:
            d = dict(row)
            try:
                d["meta"] = json.loads(d.pop("meta_json", "{}") or "{}")
            except Exception:
                d["meta"] = {}
            if not include_owner_only and bool(d["meta"].get("owner_only")):
                continue
            return d
        return None

    async def consolidate_chat_system2(self, chat_id: int) -> dict[str, Any]:
        """Zero-LLM System 2 consolidation:
          1. Deduplicates identical normalized active statements (archives redundant copies).
          2. Synthesizes zero-LLM `shared_specific_entity` associative edges between active items
             sharing a participant or specific cue — strictly honoring `suppressed_by_admin = 1`!
          3. Recomputes Eq. 3 situation heat/hysteresis & publishes cache-stable world snapshot.
        """
        await self.ensure_schema()
        cid = int(chat_id)
        now = time.time()
        edges_added = 0
        elaborates_added = 0
        stale_edges_deactivated = 0
        deduped_ids: list[int] = []

        async with self.db._write_lock:
            # 0. Deactivate stale edges touching superseded/archived/erased nodes so graph stays clean
            cur_stale = await self.conn.execute(
                """UPDATE memory_edges
                   SET active = 0
                   WHERE chat_id = ? AND active = 1
                     AND (
                         src_version IN (SELECT id FROM memory_items WHERE status NOT IN ('active', 'cooling'))
                         OR dst_version IN (SELECT id FROM memory_items WHERE status NOT IN ('active', 'cooling'))
                     )""",
                (cid,),
            )
            stale_edges_deactivated = int(cur_stale.rowcount or 0)

            cur = await self.conn.execute(
                """SELECT id, family, kind, subject_user_id, statement, associative_cues, pinned, salience, authority_tier
                   FROM memory_items
                   WHERE scope_chat_id = ? AND status IN ('active', 'cooling') AND superseded_by_id IS NULL
                     AND family IN ('atomic', 'situation', 'experience', 'culture')
                   ORDER BY pinned DESC, authority_tier DESC, salience DESC, id DESC""",
                (cid,),
            )
            rows = [dict(r) for r in await cur.fetchall()]

            # 1. Exact statement dedup (archive duplicates, keep strongest/newest row)
            kept_by_bucket: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
            kept_rows: list[dict[str, Any]] = []
            for r in rows:
                bkey = (str(r["family"]), str(r.get("kind") or ""), int(r["subject_user_id"] or 0))
                prev_list = kept_by_bucket.setdefault(bkey, [])
                is_dup = False
                if not int(r.get("pinned") or 0):
                    for prev_r in prev_list:
                        if _same_statement(prev_r["statement"], r["statement"]):
                            is_dup = True
                            break
                if is_dup:
                    dup_id = int(r["id"])
                    await self.conn.execute(
                        "UPDATE memory_items SET status = 'archived', valid_to = COALESCE(valid_to, ?), modified_at = ? WHERE id = ?",
                        (now, now, dup_id),
                    )
                    await self.conn.execute("DELETE FROM memory_fts_v3 WHERE item_id = ?", (dup_id,))
                    deduped_ids.append(dup_id)
                    continue
                prev_list.append(r)
                kept_rows.append(r)

            # 2. Group by subject_user_id (>0) and by rare cues (appearing in 2..6 items to avoid hub creation!)
            by_uid: dict[int, list[int]] = {}
            by_cue: dict[str, list[int]] = {}
            fam_by_id: dict[int, str] = {}
            for r in kept_rows[:160]:
                iid = int(r["id"])
                fam_by_id[iid] = str(r["family"] or "")
                suid = int(r["subject_user_id"] or 0)
                if suid > 0:
                    by_uid.setdefault(suid, []).append(iid)
                for c in str(r["associative_cues"] or "").split("|"):
                    cn = _norm_alias(c)
                    if len(cn) >= 4:
                        by_cue.setdefault(cn, []).append(iid)

            candidate_pairs: list[tuple[int, int, str, str, str]] = []
            for suid, iids in by_uid.items():
                if 2 <= len(iids) <= 8:
                    for a, b in zip(iids[:6], iids[1:6]):
                        if a != b:
                            candidate_pairs.append((min(a, b), max(a, b), "shared_specific_entity", "symmetric", f"subject_uid:{suid}"))
            for cue, iids in by_cue.items():
                if 2 <= len(iids) <= 5:
                    for a, b in zip(iids[:5], iids[1:5]):
                        if a != b:
                            fa, fb = fam_by_id.get(a, ""), fam_by_id.get(b, "")
                            # Situation <-> atomic/experience/culture sharing a specific cue -> `elaborates` (w=0.80)
                            if ("situation" in (fa, fb)) and (fa != fb):
                                src_e, dst_e = (a, b) if fa == "situation" else (b, a)
                                candidate_pairs.append((src_e, dst_e, "elaborates", "symmetric", f"sit_cue:{cue[:40]}"))
                            else:
                                candidate_pairs.append((min(a, b), max(a, b), "shared_specific_entity", "symmetric", f"cue:{cue[:40]}"))

            # Revive naturally pruned edges on renewed corroboration while NEVER overriding suppressed_by_admin=1!
            for s_id, d_id, etype, ed_dir, basis in candidate_pairs[:100]:
                cur_in = await self.conn.execute(
                    """INSERT INTO memory_edges(
                         chat_id, src_version, dst_version, edge_type, direction, weight, basis, active, suppressed_by_admin, created_at, last_used_at, use_count
                       ) VALUES(?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, 1)
                       ON CONFLICT(chat_id, src_version, dst_version, edge_type) DO UPDATE SET
                           active = CASE WHEN memory_edges.suppressed_by_admin = 1 THEN 0 ELSE 1 END,
                           last_used_at = MAX(COALESCE(memory_edges.last_used_at, 0), excluded.last_used_at),
                           use_count = COALESCE(memory_edges.use_count, 0) + 1""",
                    (cid, s_id, d_id, etype, ed_dir, EDGE_WEIGHTS.get(etype, 0.60), basis, now, now),
                )
                if (cur_in.rowcount or 0) > 0:
                    edges_added += 1
                    if etype == "elaborates":
                        elaborates_added += 1
            await self.conn.commit()
        if deduped_ids:
            self._bump_corpus_rev(cid)
            await self._delete_vec_items(deduped_ids)
        snap = await self.publish_world_snapshot(cid, force=bool(deduped_ids))
        emit_event(
            "memory_system2_consolidate",
            chat_id=cid,
            ok=True,
            echo_info=bool(stale_edges_deactivated or edges_added or deduped_ids),
            data={
                "stale_edges_deactivated": stale_edges_deactivated,
                "edges_added": edges_added,
                "elaborates_added": elaborates_added,
                "deduped_archived": len(deduped_ids),
                "deduped_ids": deduped_ids[:20],
                "snapshot_changed": bool(snap.get("changed")),
                "snapshot_ver": snap.get("snapshot_ver"),
            },
        )
        return {
            "ok": True,
            "chat_id": cid,
            "stale_edges_deactivated": stale_edges_deactivated,
            "edges_added": edges_added,
            "elaborates_added": elaborates_added,
            "deduped_archived": len(deduped_ids),
            "snapshot": snap,
        }

    # ==========================================================================
    # System 2: Eq. 3 Heat & Snapshot Publisher + Full forget_me Cascade
    # ==========================================================================

    async def publish_world_snapshot(self, chat_id: int, *, force: bool = False) -> dict[str, Any]:
        """Recompute Eq. 3 heat/stages for L2 Situations and publish byte-stable L3 Culture + L2 Index + Lessons snapshot.
        IMPORTANT: volatile heat numbers NEVER enter cached snapshot bytes; hash only changes when IDs/text change!
        Honors `snapshot_interval_hours`, `l3_culture_char_budget`, and `l2_index_char_budget` when `force=False`.
        """
        await self.ensure_schema()
        cid = int(chat_id)
        now = time.time()
        now_days = now / 86400.0
        pol = (await self.get_effective_policy(cid))["effective"]
        interval_h = max(0.0, float(pol.get("snapshot_interval_hours", 6)))
        cap_c = max(250, int(pol.get("l3_culture_char_budget", 1100)))
        cap_s = max(250, int(pol.get("l2_index_char_budget", 1200)))

        if not force and interval_h > 0:
            cur_chk = await self.conn.execute(
                "SELECT snapshot_ver, content_hash, published_at FROM memory_snapshots WHERE chat_id = ?",
                (cid,),
            )
            old_chk = await cur_chk.fetchone()
            if old_chk and (now - float(old_chk["published_at"] or 0.0)) < interval_h * 3600.0:
                return {
                    "ok": True,
                    "changed": False,
                    "throttled": True,
                    "snapshot_ver": int(old_chk["snapshot_ver"]),
                    "content_hash": str(old_chk["content_hash"] or ""),
                }

        archived_sit_ids: list[int] = []
        async with self.db._write_lock:
            # 1. Refresh Eq. 3 heat & hysteresis transitions on all situations in this chat
            cur_s = await self.conn.execute(
                """SELECT m.id, m.statement, m.verified_use_count, m.status, s.title, s.stage, s.last_obs_at, s.last_use_at
                   FROM memory_items m
                   JOIN situation_details s ON s.item_version_id = m.id
                   WHERE m.scope_chat_id = ? AND m.family = 'situation' AND m.superseded_by_id IS NULL
                     AND COALESCE(m.subject_user_id,0)=0 AND m.kind<>'operational_skill'
                     AND m.kind NOT IN ('open_loop','storyline') AND m.story_state <> 'open'
                     AND m.status NOT IN ('erased', 'quarantined', 'superseded', 'archived')""",
                (cid,),
            )
            active_sits: list[tuple[float, int, str, str]] = []
            for r in await cur_s.fetchall():
                h = compute_heat(
                    now_days=now_days,
                    last_obs_days=float(r["last_obs_at"]) / 86400.0,
                    last_use_days=float(r["last_use_at"]) / 86400.0,
                    verified_uses=int(r["verified_use_count"] or 0),
                    kind="situation",
                )
                new_st = next_situation_stage(str(r["stage"]), h)
                await self.conn.execute(
                    "UPDATE situation_details SET heat = ?, stage = ? WHERE item_version_id = ?",
                    (round(h, 4), new_st, int(r["id"])),
                )
                if new_st != str(r["status"]):
                    await self.conn.execute(
                        "UPDATE memory_items SET status = ? WHERE id = ?",
                        (new_st, int(r["id"])),
                    )
                    await self._sync_fts_row(int(r["id"]))
                    if new_st == "archived":
                        archived_sit_ids.append(int(r["id"]))
                if new_st in ("active", "cooling"):
                    active_sits.append((h, int(r["id"]), str(r["title"]), str(r["statement"])))

            # Preserve the shared Dream digest for chat-wide arcs without personal participants.
            public_arcs = await self.conn.execute("""SELECT m.*,s.title FROM memory_items m
                JOIN situation_details s ON s.item_version_id=m.id
                WHERE m.scope_chat_id=? AND m.subject_user_id=0 AND m.kind='storyline'
                AND m.story_state='open' AND m.status='active' AND m.superseded_by_id IS NULL
                AND NOT EXISTS (SELECT 1 FROM memory_item_people p WHERE p.item_version_id=m.id
                                AND p.role IN ('subject','participant'))""", (cid,))
            for arc in await public_arcs.fetchall():
                score = compute_story_continuity_score(
                    now_ts=now, last_activity_at=arc["last_activity_at"], salience=arc["salience"],
                    kind=arc["kind"], last_verified_use_at=arc["last_verified_use_at"],
                    verified_uses=arc["verified_use_count"])
                active_sits.append((score, arc["id"], arc["title"], arc["statement"]))

            # Select top 8 by heat, then sort DETERMINISTICALLY by id for prefix-cache stability!
            active_sits.sort(key=lambda x: (-x[0], x[1]))
            chosen_sits = sorted(active_sits[:8], key=lambda x: x[1])

            # 2. Memory 3.1 Eq. 3 natural cooling on unpinned situational `culture` memes (H0=5d, Hmax=45d)
            # Protect ADMIN_POLICY items (never auto-archived!), use slow `culture` (60/365) for non-meme items
            # (e.g. visual_memory, panel rules), and NEVER undo an explicit dream/agent `cool_down_item`!
            cur_c_all = await self.conn.execute(
                """SELECT id, kind, authority_tier, statement, pinned, salience, status, authored_at,
                          modified_at, last_confirmed_at, last_verified_use_at, verified_use_count
                   FROM memory_items
                   WHERE scope_chat_id = ? AND family = 'culture' AND superseded_by_id IS NULL
                     AND kind NOT IN ('open_loop','storyline') AND story_state<>'open'
                     AND COALESCE(subject_user_id,0)=0 AND kind<>'operational_skill'
                     AND status IN ('active', 'cooling')""",
                (cid,),
            )
            culture_scored: list[tuple[int, float, int, dict[str, Any]]] = []
            for cr in await cur_c_all.fetchall():
                d_cr = dict(cr)
                is_pin = int(d_cr.get("pinned") or 0)
                auth_tier = int(d_cr.get("authority_tier") or 0)
                c_kind = str(d_cr.get("kind") or "meme").strip().lower()
                cur_st_c = str(d_cr.get("status") or "active")
                if is_pin or auth_tier >= int(AuthorityTier.ADMIN_POLICY):
                    h_c = 1.0
                    new_st_c = cur_st_c
                else:
                    decay_profile = "culture_meme" if c_kind == "meme" else "culture"
                    last_obs_c = max(float(d_cr.get("authored_at") or now), float(d_cr.get("last_confirmed_at") or 0.0))
                    last_use_c = max(last_obs_c, float(d_cr.get("last_verified_use_at") or 0.0))
                    h_c = compute_heat(
                        now_days=now_days,
                        last_obs_days=last_obs_c / 86400.0,
                        last_use_days=last_use_c / 86400.0,
                        verified_uses=int(d_cr.get("verified_use_count") or 0),
                        kind=decay_profile,
                    )
                    new_st_c = next_situation_stage(cur_st_c, h_c)
                    # Do NOT undo an explicit `cool_down_item` (dream/agent) back into 'active' unless
                    # fresh use or confirmation actually occurred AFTER `modified_at`!
                    mod_ts_c = float(d_cr.get("modified_at") or 0.0)
                    fresh_after_cool = max(
                        float(d_cr.get("last_verified_use_at") or 0.0),
                        float(d_cr.get("last_confirmed_at") or 0.0),
                    ) > (mod_ts_c + 1.0)
                    if cur_st_c == "cooling" and new_st_c == "active" and not fresh_after_cool:
                        new_st_c = "cooling"
                    if new_st_c != cur_st_c:
                        await self.conn.execute(
                            "UPDATE memory_items SET status = ?, modified_at = ? WHERE id = ?",
                            (new_st_c, now, int(d_cr["id"])),
                        )
                        await self._sync_fts_row(int(d_cr["id"]))
                        if new_st_c == "archived":
                            archived_sit_ids.append(int(d_cr["id"]))
                if new_st_c == "active":
                    is_domain = 1 if c_kind == "domain" else 0
                    culture_scored.append((is_domain, is_pin, h_c, int(d_cr.get("salience") or 5), d_cr))
            culture_scored.sort(key=lambda x: (-x[0], -x[1], -x[2], -x[3], int(x[4]["id"])))
            culture_rows = sorted(
                [x[4] for x in culture_scored[:8]],
                key=lambda x: (0 if str(x.get("kind") or "") == "domain" else 1, int(x["id"])),
            )

            # 2b. Memory 3.1 Synaptic pruning: deactivate long-unused weak graph edges (w_eff < 0.08);
            # reversible via ON CONFLICT DO UPDATE whenever two memories reconnect later!
            cur_ep = await self.conn.execute(
                """SELECT id, edge_type, weight, created_at,
                          COALESCE(NULLIF(last_used_at, 0), created_at) AS last_used_at,
                          COALESCE(use_count, 0) AS use_count
                   FROM memory_edges
                   WHERE chat_id = ? AND active = 1 AND suppressed_by_admin = 0""",
                (cid,),
            )
            dead_edge_ids: list[int] = []
            for epr in await cur_ep.fetchall():
                et_p = str(epr["edge_type"] or "cooccurrence")
                bw_p = float(epr["weight"] or EDGE_WEIGHTS.get(et_p, 0.25))
                age_p = max(0.0, (now - float(epr["last_used_at"] or epr["created_at"] or now)) / 86400.0)
                if decayed_edge_weight(bw_p, et_p, age_p, int(epr["use_count"] or 0)) < EDGE_PRUNE_THRESHOLD:
                    dead_edge_ids.append(int(epr["id"]))
            if dead_edge_ids:
                for i_d in range(0, len(dead_edge_ids), 200):
                    chunk_d = dead_edge_ids[i_d : i_d + 200]
                    ph_d = ",".join("?" for _ in chunk_d)
                    await self.conn.execute(f"UPDATE memory_edges SET active = 0 WHERE id IN ({ph_d})", chunk_d)
                emit_event(
                    "memory_edge_prune",
                    chat_id=cid,
                    ok=True,
                    echo_info=False,
                    data={"pruned_count": len(dead_edge_ids), "sample_ids": dead_edge_ids[:10]},
                )

            # 3. Load active Hermes/experiential lessons (global scope=0 + chat-local, freshness-balanced: pinned + salience + modified_at DESC)
            lesson_scopes = [0, cid] if cid != 0 else [0]
            ph_l = ",".join("?" for _ in lesson_scopes)
            cur_l = await self.conn.execute(
                f"""SELECT id, scope_chat_id, kind, statement FROM memory_items
                    WHERE scope_chat_id IN ({ph_l}) AND family = 'experience'
                      AND COALESCE(subject_user_id,0)=0 AND kind<>'operational_skill'
                      AND status = 'active' AND superseded_by_id IS NULL
                    ORDER BY pinned DESC, salience DESC, modified_at DESC, id DESC LIMIT 8""",
                lesson_scopes,
            )
            lesson_rows = sorted([dict(r) for r in await cur_l.fetchall()], key=lambda x: (0 if int(x["scope_chat_id"]) == 0 else 1, -int(x["id"])))

            parts: list[str] = []
            included_ids: list[int] = []
            if culture_rows:
                c_lines = []
                used_c = 0
                for cr in culture_rows:
                    c_lim = 280 if str(cr.get("kind") or "") == "domain" else 180
                    ln = f"• [M-{cr['id']}] {cr['statement'][:c_lim]}"
                    if used_c + len(ln) > cap_c and c_lines:
                        break
                    c_lines.append(ln)
                    included_ids.append(int(cr["id"]))
                    used_c += len(ln)
                parts.append("Культура, тема и локальные мемы чата (L3):\n" + "\n".join(c_lines))

            if chosen_sits:
                s_lines = []
                used_s = 0
                for _h, sid, stitle, sstmt in chosen_sits:
                    ln = f"• S-{sid} · {stitle[:60]} · {sstmt[:95]}"
                    if used_s + len(ln) > cap_s and s_lines:
                        break
                    s_lines.append(ln)
                    included_ids.append(sid)
                    used_s += len(ln)
                parts.append("Активные ситуации (L2 Index — открой через memory_open):\n" + "\n".join(s_lines))

            if lesson_rows:
                l_lines = []
                used_l = 0
                for lr in lesson_rows:
                    sc_lbl = "глоб" if int(lr["scope_chat_id"]) == 0 else "чат"
                    ln = f"• [L-{lr['id']} {sc_lbl}/{lr['kind']}] {lr['statement'][:160]}"
                    if used_l + len(ln) > 900 and l_lines:
                        break
                    l_lines.append(ln)
                    included_ids.append(int(lr["id"]))
                    used_l += len(ln)
                parts.append("Твой опыт и извлечённые уроки (учитывай естественно):\n" + "\n".join(l_lines))

            world_text = "\n\n".join(parts)
            new_hash = hashlib.sha256(world_text.encode("utf-8")).hexdigest()[:16]

            cur_old = await self.conn.execute("SELECT snapshot_ver, content_hash FROM memory_snapshots WHERE chat_id = ?", (cid,))
            old = await cur_old.fetchone()
            # force only skips the interval: an unchanged world is not republished (08.12: a global lesson change
            # re-forced every chat, 590 of 748 publishes were byte-identical — a log and DB-write storm)
            if old and old["content_hash"] == new_hash:
                await self.conn.commit()
                snap_res = {"ok": True, "changed": False, "snapshot_ver": int(old["snapshot_ver"]), "content_hash": new_hash}
            else:
                ver = (int(old["snapshot_ver"]) + 1) if old else 1
                await self.conn.execute(
                    """INSERT INTO memory_snapshots(chat_id, snapshot_ver, content_hash, world_text, included_ids, published_at)
                       VALUES(?, ?, ?, ?, ?, ?)
                       ON CONFLICT(chat_id) DO UPDATE SET
                         snapshot_ver=excluded.snapshot_ver, content_hash=excluded.content_hash,
                         world_text=excluded.world_text, included_ids=excluded.included_ids, published_at=excluded.published_at""",
                    (cid, ver, new_hash, world_text, json.dumps(included_ids), now),
                )
                await self.conn.commit()
                self._snapshot_cache.pop(cid, None)
                self._edges_cache.pop(cid, None)
                snap_res = {"ok": True, "changed": True, "snapshot_ver": ver, "content_hash": new_hash, "included_count": len(included_ids)}
        if archived_sit_ids:
            await self._delete_vec_items(archived_sit_ids)
            self._bump_corpus_rev(cid)
        if snap_res.get("changed"):
            emit_event(
                "world_snapshot_publish",
                chat_id=cid,
                ok=True,
                echo_info=False,
                data={
                    "snapshot_ver": snap_res.get("snapshot_ver"),
                    "content_hash": snap_res.get("content_hash"),
                    "included_ids": included_ids[:30],
                    "included_count": len(included_ids),
                    "world_chars": len(world_text),
                    "archived_sit_ids": archived_sit_ids[:20],
                    "forced": bool(force),
                },
            )
        return snap_res

    async def forget_user(self, *, chat_id: int, user_id: int, all_chats: bool = False) -> dict[str, Any]:
        res = await _maint.forget_user(
            self, chat_id=chat_id, user_id=user_id, all_chats=all_chats,
            norm_alias_fn=_norm_alias, scope_token_fn=_scope_token,
        )
        return res

    async def purge_legacy_and_reset_chatter_memory(self, *, wipe_memory_items: bool = False) -> dict[str, Any]:
        return await _maint.purge_legacy_and_reset_chatter_memory(self, wipe_memory_items=wipe_memory_items)

    async def deduplicate_active_items(self, chat_id: Optional[int] = None) -> dict[str, Any]:
        return await _maint.deduplicate_active_items(self, chat_id, near_dup_fn=_same_statement)

    async def build_defrag_plan(self, chat_id: int) -> dict[str, Any]:
        return await _maint.build_defrag_plan(self, chat_id)

    async def create_and_run_job(self, *, chat_id: int, job_type: str) -> dict[str, Any]:
        return await _maint.create_and_run_job(self, chat_id=chat_id, job_type=job_type)

    async def export_chat_memory(self, chat_id: int, *, fmt: str = "json") -> dict[str, Any]:
        return await _maint.export_chat_memory(self, chat_id, fmt=fmt)

    def verified_online_backup(self, dest_dir: Path) -> dict[str, Any]:
        return _maint.verified_online_backup(self, dest_dir)

    async def add_relationship_event(self, **kw: Any) -> dict[str, Any]:
        return await _rel.add_relationship_event(self, **kw)

    async def get_relationship_events(
        self, chat_id: int, user_id: int, *, limit: int = 5, query: str = ""
    ) -> list[dict[str, Any]]:
        return await _rel.get_relationship_events(self, chat_id, user_id, limit=limit, query=query)

    async def add_alias(self, chat_id: int, user_id: int, alias: str, *, confidence: float = 0.85) -> bool:
        """Persist a normalized user alias into `entity_aliases` and invalidate alias lookup caches."""
        await self.ensure_schema()
        cid, uid = int(chat_id or 0), int(user_id or 0)
        an = _norm_alias(str(alias or ""))
        if uid <= 0 or len(an) < 2:
            return False
        async with self.db._write_lock:
            await self.conn.execute(
                "INSERT OR IGNORE INTO entity_aliases(chat_id, alias_norm, display, user_id, valid_from, confidence) VALUES(?, ?, ?, ?, ?, ?)",
                (cid, an, str(alias).strip()[:64], uid, time.time(), float(confidence)),
            )
            await self.conn.commit()
        self.invalidate_alias_cache(cid)
        return True

    async def list_unresolved_relationship_notes(
        self, chat_id: int, *, min_age_sec: float = 0.0, max_age_sec: float = 7 * 86400.0, limit: int = 5
    ) -> list[dict[str, Any]]:
        return await _rel.list_unresolved_relationship_notes(
            self, chat_id, min_age_sec=min_age_sec, max_age_sec=max_age_sec, limit=limit
        )

    async def get_relationship_event(self, chat_id: int, event_id: int) -> Optional[dict[str, Any]]:
        return await _rel.get_relationship_event(self, chat_id, event_id)

    async def resolve_relationship_unresolved_note(self, *, chat_id: int, event_id: int,
                                                   expected_note_revision: Optional[int] = None,
                                                   resolved_by_msg_id: int = 0) -> bool:
        return await _rel.resolve_relationship_unresolved_note(
            self, chat_id=chat_id, event_id=event_id, expected_note_revision=expected_note_revision,
            resolved_by_msg_id=resolved_by_msg_id)

    async def get_relationship_brief(
        self, chat_id: int, user_id: int, *, owner_id: int = 0, limit: int = 4, query: str = ""
    ) -> str:
        return await _rel.get_relationship_brief(
            self, chat_id, user_id, owner_id=owner_id, limit=limit, query=query
        )

    async def cool_down_item(self, *, chat_id: int, item_id: int, reason: str = "dream_cooldown") -> dict[str, Any]:
        return await _rel.cool_down_item(self, chat_id=chat_id, item_id=item_id, reason=reason)

    async def list_ripe_open_loops(self, chat_id: int, *, min_age_sec: float = 12 * 3600.0, max_age_sec: float = 7 * 86400.0, limit: int = 3) -> list[dict[str, Any]]:
        return await _rel.list_ripe_open_loops(self, chat_id, min_age_sec=min_age_sec, max_age_sec=max_age_sec, limit=limit)

    async def record_dream_log(self, **kw: Any) -> None:
        await _rel.record_dream_log(self, **kw)

    async def list_dream_logs(self, chat_id: Optional[int] = None, limit: int = 10) -> list[dict[str, Any]]:
        return await _rel.list_dream_logs(self, chat_id=chat_id, limit=limit)

    async def backfill_relationship_events(self, chat_id: Optional[int] = None, *, max_per_chat: int = 80) -> dict[str, int]:
        return await _rel.backfill_relationship_events(self, chat_id=chat_id, max_per_chat=max_per_chat)
