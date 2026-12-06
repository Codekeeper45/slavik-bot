"""Slavik Cognitive Memory 3.0 — Single-Authority Engine (L0–L3 + Eq. 1–4 + Graph + Policy)."""
from .equations import (
    AuthorityTier,
    EDGE_WEIGHTS,
    HALF_LIFE_DEFAULTS,
    OverlapMetrics,
    admit_candidate,
    assign_tier,
    beta_evidence_score,
    bounded_max_path_beam,
    compute_chat_overlap,
    compute_heat,
    conformal_p_value,
    effective_half_life,
    next_situation_stage,
    rrf_rank_key,
    select_slot_winner,
)
from .associations import AssociationEngine, AssociationResult, extract_focus_terms
from .dream import run_chat_dream, verify_dream_output
from .engine import MemoryEngine, System1Result, VersionConflictError, compute_relationship_stage

__all__ = [
    "AssociationEngine",
    "AssociationResult",
    "AuthorityTier",
    "EDGE_WEIGHTS",
    "HALF_LIFE_DEFAULTS",
    "MemoryEngine",
    "OverlapMetrics",
    "System1Result",
    "VersionConflictError",
    "admit_candidate",
    "assign_tier",
    "beta_evidence_score",
    "bounded_max_path_beam",
    "compute_chat_overlap",
    "compute_heat",
    "compute_relationship_stage",
    "conformal_p_value",
    "effective_half_life",
    "extract_focus_terms",
    "next_situation_stage",
    "rrf_rank_key",
    "run_chat_dream",
    "select_slot_winner",
    "verify_dream_output",
]
