"""Closed-form mathematical core of Slavik Cognitive Memory 3.0 (Eq. 1–4).

Co-designed & mathematically proven with GPT 6.2 Astra (Rounds 4–5):
  - Eq. 1: Scale-free conformal empirical-null admission (M=999) + honest zero + post-admission RRF & tiering
  - Eq. 2: Anti-hub-bleed bounded 2-hop Max-Path Beam over eligible edges (pointer >= 0.20, direct fact >= 0.70)
  - Eq. 3: Anti-immortality bi-temporal heat & capped half-life with hysteresis (active <-> cooling <-> archived)
  - Eq. 4: Lexicographic authority lattice (0..4) + Beta evidence ledger for atomic slot supersession
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass
from enum import IntEnum
from typing import Any, Iterable, Mapping, Optional, Sequence


# ==============================================================================
# Eq. 1 — Scale-Free Conformal Admission & Honest-Zero Abstention
# ==============================================================================

def conformal_p_value(score: Optional[float], sorted_null_maxima: Sequence[float]) -> float:
    """Empirical rank p-value with ties counted conservatively against the candidate:
        p = (1 + #{i : B_i >= score}) / (M + 1)
    Returns 1.0 when score is missing or calibration array is empty.
    """
    if score is None or not math.isfinite(float(score)):
        return 1.0
    m = len(sorted_null_maxima)
    if m == 0:
        return 1.0
    # bisect_left finds first index where B_i >= score -> count of B_i >= score is (m - idx)
    idx = bisect.bisect_left(sorted_null_maxima, float(score))
    ge_count = m - idx
    return (1.0 + ge_count) / float(m + 1)


def admit_candidate(
    *,
    eligible: bool,
    exact_hit: bool,
    p_lex: float = 1.0,
    p_dense: float = 1.0,
    alpha: float = 0.005,
) -> bool:
    """Eq. 1 admission gate:
        admit(c, q) = [c in C] AND (E(c, q) OR p_L <= alpha OR p_D <= alpha)
    By union bound, P(any statistical false admission under exchangeable null) <= 2*alpha (0.010 at alpha=0.005)
    identically for N=10 and N=5,000.
    """
    if not eligible:
        return False
    return bool(exact_hit or (p_lex <= alpha) or (p_dense <= alpha))


def rrf_rank_key(
    *,
    exact_hit: bool,
    rank_lex: Optional[int] = None,
    p_lex: float = 1.0,
    rank_dense: Optional[int] = None,
    p_dense: float = 1.0,
    alpha: float = 0.005,
    k: float = 20.0,
) -> tuple[int, float]:
    """Post-admission RRF key. A rejected or absent lane contributes strictly ZERO votes."""
    rrf = 0.0
    if rank_lex is not None and rank_lex >= 1 and p_lex <= alpha:
        rrf += 1.0 / (k + float(rank_lex))
    if rank_dense is not None and rank_dense >= 1 and p_dense <= alpha:
        rrf += 1.0 / (k + float(rank_dense))
    return (1 if exact_hit else 0, rrf)


def assign_tier(
    *,
    rank_pos: int,
    pinned: bool = False,
    verified_uses: int = 0,
    salience: int = 5,
    hot_cap: int = 3,
    warm_cap: int = 6,
) -> str:
    """Assign HOT / WARM / COLD presentation tier AFTER relevance admission (ClawMem principle)."""
    if rank_pos <= hot_cap or (pinned and rank_pos <= warm_cap):
        return "HOT"
    if rank_pos <= warm_cap or (verified_uses >= 3 and salience >= 7 and rank_pos <= warm_cap + 2):
        return "WARM"
    return "COLD"


# ==============================================================================
# Eq. 2 — Bounded Max-Path Beam Spreading Activation (Anti-Hub-Bleed)
# ==============================================================================

EDGE_WEIGHTS: dict[str, float] = {
    "explicit_reference": 1.00,
    "verified_relation": 0.85,
    "elaborates": 0.85,
    "same_series": 0.85,
    "causes": 0.85,
    "supports": 0.80,
    "contrasts": 0.80,
    "shared_specific_entity": 0.60,
    "temporal_next": 0.60,
    "mentions": 0.50,
    "cooccurrence": 0.25,
    "co_occurs": 0.25,
}

EXPLICIT_OR_VERIFIED_EDGE_TYPES: frozenset[str] = frozenset({
    "explicit_reference",
    "verified_relation",
    "elaborates",
    "same_series",
    "causes",
})


@dataclass(frozen=True)
class GraphEdge:
    src: int
    dst: int
    edge_type: str
    weight: float
    edge_id: int = 0


@dataclass(frozen=True)
class GraphHit:
    node_id: int
    activation: float
    depth: int
    path: tuple[int, ...]
    edge_types: tuple[str, ...]
    all_explicit_or_verified: bool
    role: str  # "fact_candidate" (>=0.70 & verified) | "pointer" (>=0.20)


def bounded_max_path_beam(
    seeds: Sequence[int],
    outgoing_by_node: Mapping[int, Sequence[GraphEdge]],
    full_eligible_degree: Mapping[int, int],
    *,
    damping: float = 0.90,
    max_depth: int = 2,
    beam_width: int = 8,
    max_neighbors_per_node: int = 8,
    pointer_threshold: float = 0.20,
    fact_threshold: float = 0.70,
) -> list[GraphHit]:
    """Eq. 2 bounded max-path beam over ALREADY SQL-eligibility-filtered graph edges.

    - Degree d(u) MUST come from ALL distinct eligible outgoing neighbors BEFORE top-8 truncation!
    - h(u) = 1 / sqrt(max(1, d(u)))
    - A(P * v) = 0.90 * A(P) * h(u) * w(u, v)
    - Parallel edges deduplicated by maximum weight; simple paths only (no cycles).
    - Separate thresholds:
        * pointer: A >= 0.20 (follow-up handle only, text NOT injected into factual context)
        * fact_candidate: A >= 0.70 AND every traversed edge is explicit/verified (caller STILL verifies Eq.1/Eq.4!)

    Star-graph proof (hub d=80): hub gets 0.90; every unrelated leaf <= 0.90^2 / sqrt(80) = 0.09056 < 0.20 -> 0 leaks!
    """
    seed_ids = list(dict.fromkeys(int(s) for s in seeds))[:8]
    if not seed_ids:
        return []
    seed_set = set(seed_ids)

    # frontier entries: (node_id, activation, path_tuple, edge_types_tuple, all_verified)
    frontier: list[tuple[int, float, tuple[int, ...], tuple[str, ...], bool]] = [
        (sid, 1.0, (sid,), (), True) for sid in seed_ids
    ]
    best_by_node: dict[int, tuple[float, int, tuple[int, ...], tuple[str, ...], bool]] = {}

    for depth in range(1, max_depth + 1):
        candidates_at_depth: dict[int, tuple[float, tuple[int, ...], tuple[str, ...], bool]] = {}
        for u, act_u, path_u, etypes_u, ver_u in frontier:
            deg_u = max(1, int(full_eligible_degree.get(u, len(outgoing_by_node.get(u) or ()))))
            h_u = 1.0 / math.sqrt(float(deg_u))
            # Deduplicate parallel edges (u -> v) by max weight, then select top max_neighbors_per_node by (-w, dst)
            dedup: dict[int, GraphEdge] = {}
            for e in outgoing_by_node.get(u) or ():
                if e.dst in path_u:  # simple paths only
                    continue
                w_eff = float(e.weight) if e.weight > 0 else EDGE_WEIGHTS.get(e.edge_type, 0.25)
                prev = dedup.get(e.dst)
                if prev is None or w_eff > prev.weight or (w_eff == prev.weight and e.edge_id < prev.edge_id):
                    dedup[e.dst] = GraphEdge(u, e.dst, e.edge_type, w_eff, e.edge_id)
            neighbors = sorted(dedup.values(), key=lambda e: (-e.weight, e.dst))[:max_neighbors_per_node]
            for e in neighbors:
                act_v = damping * act_u * h_u * float(e.weight)
                if act_v < pointer_threshold:
                    continue
                is_ver = ver_u and (e.edge_type in EXPLICIT_OR_VERIFIED_EDGE_TYPES)
                new_path = path_u + (e.dst,)
                new_etypes = etypes_u + (e.edge_type,)
                cur = candidates_at_depth.get(e.dst)
                if cur is None or act_v > cur[0] or (act_v == cur[0] and new_path < cur[1]):
                    candidates_at_depth[e.dst] = (act_v, new_path, new_etypes, is_ver)

        if not candidates_at_depth:
            break
        # Retain top beam_width endpoints at this depth
        top_next = sorted(
            candidates_at_depth.items(),
            key=lambda kv: (-kv[1][0], kv[1][1]),
        )[:beam_width]

        frontier = []
        for v, (act_v, path_v, etypes_v, is_ver) in top_next:
            frontier.append((v, act_v, path_v, etypes_v, is_ver))
            if v in seed_set:
                continue
            prev_b = best_by_node.get(v)
            if prev_b is None or act_v > prev_b[0] or (act_v == prev_b[0] and path_v < prev_b[2]):
                best_by_node[v] = (act_v, depth, path_v, etypes_v, is_ver)

    hits: list[GraphHit] = []
    for nid, (act, depth, path, etypes, is_ver) in sorted(
        best_by_node.items(), key=lambda kv: (-kv[1][0], kv[0])
    ):
        role = "fact_candidate" if (act >= fact_threshold and is_ver) else "pointer"
        hits.append(
            GraphHit(
                node_id=nid,
                activation=round(act, 6),
                depth=depth,
                path=path,
                edge_types=etypes,
                all_explicit_or_verified=is_ver,
                role=role,
            )
        )
    return hits


# ==============================================================================
# Eq. 3 — Bi-Temporal Situation Heat & Anti-Immortality Hysteresis
# ==============================================================================

HALF_LIFE_DEFAULTS: dict[str, tuple[float, float]] = {
    "situation": (2.0, 14.0),
    "preference": (30.0, 180.0),
    "profile_fact": (90.0, 365.0),
    "culture": (60.0, 365.0),
    "culture_meme": (5.0, 45.0),
    "experience": (30.0, 180.0),
}

# Memory 3.1 Synaptic Plasticity: per-edge-type (base_half_life_days, max_half_life_days)
EDGE_HALF_LIFE_DAYS: dict[str, tuple[float, float]] = {
    "cooccurrence": (7.0, 45.0),
    "co_occurs": (7.0, 45.0),
    "mentions": (7.0, 45.0),
    "shared_specific_entity": (14.0, 90.0),
    "temporal_next": (14.0, 90.0),
    "supports": (30.0, 180.0),
    "contrasts": (30.0, 180.0),
    "explicit_reference": (90.0, 365.0),
    "verified_relation": (90.0, 365.0),
    "elaborates": (90.0, 365.0),
    "same_series": (90.0, 365.0),
    "causes": (90.0, 365.0),
}

EDGE_PRUNE_THRESHOLD: float = 0.08

# Memory 3.1 Relationship Episode half-life (days) by episode kind
REL_EVENT_HALF_LIFE_DAYS: dict[str, float] = {
    "inside_joke": 4.0,
    "moment": 4.0,
    "art": 12.0,
    "praise": 12.0,
    "debate": 12.0,
    "dream_note": 14.0,
    "help": 21.0,
    "conflict": 21.0,
    "reconciliation": 21.0,
    "shift": 25.0,
    "promise": 30.0,
}


def decayed_edge_weight(
    base_weight: float,
    edge_type: str,
    age_days: float,
    use_count: int = 0,
) -> float:
    """Memory 3.1 Eq. 2+ synaptic decay with capped Hebbian strengthening:
        H_eff = min(H_max, H_0 * (1 + log2(1 + use_count)))
        w_eff = base_weight * 2^(-max(0, age_days) / H_eff)
    Rare, one-off co-occurrences fade naturally; frequently corroborated links persist up to H_max.
    """
    w0 = max(0.0, float(base_weight or 0.0))
    if w0 <= 0.0:
        return 0.0
    h0, hmax = EDGE_HALF_LIFE_DAYS.get(str(edge_type or "").strip().lower(), (14.0, 90.0))
    u = max(0, int(use_count or 0))
    h_eff = min(hmax, h0 * (1.0 + math.log2(1.0 + float(u))))
    dt = max(0.0, float(age_days or 0.0))
    return round(w0 * (2.0 ** (-dt / h_eff)), 6)


def score_relationship_event(
    *,
    salience: int,
    kind: str,
    age_days: float,
    query_relevance: float = 0.0,
    last_recalled_age_hours: Optional[float] = None,
    used_age_hours: Optional[float] = None,
    recall_count: int = 0,
    has_unresolved: bool = False,
) -> float:
    """Memory 3.1 contextual + habituation scoring for relationship episodes:
        Score = eff_salience * 2^(-age_days / H_kind) * (1 + 1.8 * rel) * refractory_factor
    - Situational gags (`inside_joke`, `moment`) cool fast (H=4d) and take a refractory fatigue
      penalty (*0.20) when recently used in a delivered reply and NOT mentioned in the current query.
    - When the user explicitly brings up the topic (`query_relevance > 0`), habituation lifts
      immediately so Slavik never forgets on-topic lore!
    - Unresolved promises/open threads retain elevated priority until closed.
    """
    k = str(kind or "moment").strip().lower()
    h = REL_EVENT_HALF_LIFE_DAYS.get(k, 10.0)
    # A shared joke with confirmed uses retains value beyond the short repeat cooldown.
    if used_age_hours is not None and k in ("inside_joke", "moment"):
        h = min(21.0, h * (1.0 + math.log2(1 + max(0, recall_count))))
    if has_unresolved:
        h = max(h, 21.0)
    sal = max(1.0, min(10.0, float(salience or 5)))
    if has_unresolved:
        sal = max(sal, 7.5)
    dt = max(0.0, float(age_days or 0.0))
    rel = max(0.0, min(1.0, float(query_relevance or 0.0)))

    time_decay = 2.0 ** (-dt / h)
    ctx_boost = 1.0 + 1.8 * rel

    # Legacy callers may pass an explicit use age. Never infer use from prompt display.
    if used_age_hours is not None:
        last_recalled_age_hours = used_age_hours
    refractory = 1.0
    if rel <= 0.0 and not has_unresolved and k in ("inside_joke", "moment"):
        if last_recalled_age_hours is not None and last_recalled_age_hours >= 0.0:
            if last_recalled_age_hours < 24.0:
                # 0.20 right after surfacing, smoothly recovering toward 1.0 over 24h
                refractory = 0.20 + 0.80 * (last_recalled_age_hours / 24.0)
        rc = max(0, int(recall_count or 0))
        if rc >= 3 and last_recalled_age_hours is not None:
            # Decay historical recall fatigue over 72h half-life so old rested gags don't carry permanent scars
            age_h = max(0.0, float(last_recalled_age_hours or 0.0)) if last_recalled_age_hours is not None else 0.0
            eff_rc = float(rc) * (2.0 ** (-age_h / 72.0))
            if eff_rc >= 2.5:
                refractory *= max(0.25, 1.0 / (1.0 + 0.35 * (eff_rc - 2.0)))

    return round(sal * time_decay * ctx_boost * refractory, 6)


def effective_half_life(kind: str, verified_uses: int, salience: int = 5) -> float:
    """Eq. 3 capped half-life in UTC days:
        H = min(H_max, H_0 * [1 + log2(1 + u)])
    Guarantees anti-immortality even if verified_uses -> infinity.
    """
    h0, hmax = HALF_LIFE_DEFAULTS.get(str(kind or "situation"), (2.0, 14.0))
    if kind in ("open_loop", "storyline"):
        h0 = 7.0 if salience >= 9 else {7: 3.0, 8: 5.0}.get(salience, 1.5)
        if kind == "storyline":
            h0 = max(5.0, h0)
    u = max(0, int(verified_uses))
    return min(hmax, h0 * (1.0 + math.log2(1.0 + float(u))))


def compute_heat(
    *,
    now_days: float,
    last_obs_days: float,
    last_use_days: float,
    verified_uses: int,
    kind: str = "situation",
    salience: int = 5,
) -> float:
    """Eq. 3 bi-temporal heat:
        heat(t) = 0.75 * 2^(-(t - t_e)/H) + 0.25 * 2^(-(t - t_u)/H)
    Only real-world observations advance last_obs_days; only independently verified uses advance (u, last_use_days).
    """
    h = effective_half_life(kind, verified_uses, salience)
    dt_e = max(0.0, float(now_days) - float(last_obs_days))
    dt_u = max(0.0, float(now_days) - float(last_use_days))
    return 0.75 * (2.0 ** (-dt_e / h)) + 0.25 * (2.0 ** (-dt_u / h))


def importance_weight(salience: int) -> float:
    """Quadratic weight gives a half-warm 9 more weight than a fresh 5."""
    return (salience / 10.0) ** 2


def compute_story_continuity_score(*, now_ts: float, last_activity_at: float, salience: int,
                                   kind: str = "open_loop", last_verified_use_at: float = 0.0,
                                   verified_uses: int = 0) -> float:
    heat = compute_heat(now_days=now_ts / 86400, last_obs_days=last_activity_at / 86400,
                        last_use_days=(last_verified_use_at or last_activity_at) / 86400,
                        verified_uses=verified_uses, kind=kind, salience=salience)
    return heat * importance_weight(salience)


def next_situation_stage(current_stage: str, heat: float) -> str:
    """Apply adjacent hysteresis transitions until fixed point so long offline gaps cleanly cross two boundaries."""
    st = str(current_stage or "active").lower()
    if st not in ("active", "cooling", "archived"):
        st = "active"
    h = float(heat)
    for _ in range(4):
        prev = st
        if st == "active" and h < 0.55:
            st = "cooling"
        elif st == "cooling" and h >= 0.70:
            st = "active"
        elif st == "cooling" and h < 0.20:
            st = "archived"
        elif st == "archived" and h >= 0.35:
            st = "cooling"
        if st == prev:
            break
    return st


# ==============================================================================
# Eq. 4 — Authority Lattice & Beta Evidence Algebra for Slot Supersession
# ==============================================================================

class AuthorityTier(IntEnum):
    INFERRED_OR_JOKE = 0
    PEER_ASSERTION = 1
    AUTH_SELF_ASSERTION = 2
    EXPLICIT_SELF_CONFIRMATION = 3
    ADMIN_POLICY = 4


AUTHORITY_WEIGHTS: dict[int, float] = {
    0: 0.25,
    1: 1.0,
    2: 2.0,
    3: 4.0,
    4: 6.0,
}


@dataclass(frozen=True)
class SlotCandidate:
    version_id: int
    authority_tier: int
    t_effective: float
    o_source: int
    n_pos: int
    n_neg: int = 0


def beta_evidence_score(authority_tier: int, n_pos: int, n_neg: int = 0) -> tuple[float, float, float, float]:
    """Return (alpha, beta, log_odds, confidence) for deduplicated evidence at authority_tier."""
    a = max(0, min(4, int(authority_tier)))
    w = AUTHORITY_WEIGHTS[a]
    alpha = 1.0 + w * max(0, int(n_pos))
    beta = 1.0 + w * max(0, int(n_neg))
    log_odds = math.log(alpha / beta)
    confidence = alpha / (alpha + beta)
    return (alpha, beta, log_odds, confidence)


def select_slot_winner(candidates: Iterable[SlotCandidate]) -> Optional[SlotCandidate]:
    """Eq. 4 deterministic lexicographic winner:
        v* = argmax_lex (a_v, t_effective(v), o_source(v), l_v, id_v)
    Guarantees: 3 jokes (tier 0) or 3 peer assertions (tier 1) can NEVER beat self_confirmed (tier 3);
    1 newer self_confirmed atomically wins by t_effective even if incumbent has higher confidence.
    """
    best: Optional[SlotCandidate] = None
    best_key: Optional[tuple[int, float, int, float, int]] = None
    for c in candidates:
        _, _, l_v, _ = beta_evidence_score(c.authority_tier, c.n_pos, c.n_neg)
        key = (int(c.authority_tier), float(c.t_effective), int(c.o_source), l_v, int(c.version_id))
        if best_key is None or key > best_key:
            best_key = key
            best = c
    return best


# ==============================================================================
# Eq. 5 — Overlap-Gated Cross-Chat Federation (Bilateral & Anti-Manufacture)
# ==============================================================================

@dataclass(frozen=True)
class OverlapMetrics:
    shared_count: int
    size_a: int
    size_b: int
    overlap_ratio: float
    jaccard: float
    qualified: bool
    reason: str


def compute_chat_overlap(
    users_a: Iterable[int],
    users_b: Iterable[int],
    *,
    min_shared: int = 3,
    min_active_each: int = 3,
    min_overlap: float = 0.50,
    min_jaccard: float = 0.15,
) -> OverlapMetrics:
    """Closed-form Eq. 5 overlap gate for non-DM cross-chat federation.

    Fail-closed on empty/tiny chats; guards against both tiny 2-person pseudo-DMs
    and small spam cliques inside large chats while allowing genuine subchats
    (e.g., 4-person crew inside a 20-person main chat: overlap=1.0, jaccard=0.20).
    """
    sa = {int(u) for u in users_a if int(u) > 0}
    sb = {int(u) for u in users_b if int(u) > 0}
    na, nb = len(sa), len(sb)
    if na == 0 or nb == 0:
        return OverlapMetrics(0, na, nb, 0.0, 0.0, False, "empty_active_set")
    inter = sa & sb
    union = sa | sb
    n_sh = len(inter)
    ov = n_sh / float(min(na, nb))
    jac = n_sh / float(len(union)) if union else 0.0

    if min(na, nb) < max(1, int(min_active_each)):
        return OverlapMetrics(n_sh, na, nb, round(ov, 4), round(jac, 4), False, "below_min_active_each")
    if n_sh < max(1, int(min_shared)):
        return OverlapMetrics(n_sh, na, nb, round(ov, 4), round(jac, 4), False, "below_min_shared")
    if ov < float(min_overlap):
        return OverlapMetrics(n_sh, na, nb, round(ov, 4), round(jac, 4), False, "below_min_overlap")
    if jac < float(min_jaccard):
        # Allow genuine satellite subchats inside a much larger main chat (e.g. 8/10 shared in a 115-user main chat),
        # while still blocking small 3-person spam cliques (n_sh < 5 or jac < 0.05).
        sat_min_shared = max(5, int(min_shared) + 2)
        sat_min_ov = max(0.70, float(min_overlap))
        if n_sh >= sat_min_shared and ov >= sat_min_ov and jac >= 0.05:
            return OverlapMetrics(n_sh, na, nb, round(ov, 4), round(jac, 4), True, "qualified_satellite")
        return OverlapMetrics(n_sh, na, nb, round(ov, 4), round(jac, 4), False, "below_min_jaccard")
    return OverlapMetrics(n_sh, na, nb, round(ov, 4), round(jac, 4), True, "qualified")
