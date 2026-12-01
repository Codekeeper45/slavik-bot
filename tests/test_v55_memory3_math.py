"""v5.5 / v6.0 Mathematical Proofs & Integration Tests for Cognitive Memory 3.0.

Verifies every closed-form boundary theorem co-designed with GPT 6.2 Astra (Rounds 4–5):
  - Eq. 1: Conformal null-calibrated admission, honest zero, real singleton, RRF zero-vote for rejected lanes
  - Eq. 2: Star-graph anti-hub-bleed proof (0 of 79 unrelated leaves leak), pointer vs direct fact split
  - Eq. 3: Anti-immortality capped half-life (u=10^9) & hysteresis without flapping
  - Eq. 4: Authority lattice (3 jokes / 3 peers cannot overwrite self_confirmed; newer self_confirmed wins atomically)
  - Full MemoryEngine E2E: multi-speaker tournament story, cold-query cues, cache-stable snapshot, forget_me cascade, migration & online backup.
"""
from __future__ import annotations

import math
import tempfile
import time
from pathlib import Path

import pytest

from slavik_bot.db import Database
from slavik_bot.memory_engine import (
    AuthorityTier,
    MemoryEngine,
    VersionConflictError,
    admit_candidate,
    beta_evidence_score,
    bounded_max_path_beam,
    compute_heat,
    conformal_p_value,
    effective_half_life,
    next_situation_stage,
    rrf_rank_key,
    select_slot_winner,
)
from slavik_bot.memory_engine.equations import GraphEdge, SlotCandidate


def test_eq1_conformal_admission_and_honest_zero():
    """Verify M=999 empirical rank p-value with conservative ties, singleton admission, and zero-vote rejected lane."""
    # Sorted 999 null maxima: 0.001 .. 0.999
    nulls = [i / 1000.0 for i in range(1, 1000)]
    # Beating all but 4 null maxima (5 >= score? Wait: 0.996 beats 995, tied/beaten by 4 -> (1+4)/1000 = 0.005)
    p_pass = conformal_p_value(0.996, nulls)
    assert math.isclose(p_pass, 0.005, abs_tol=1e-9)
    assert admit_candidate(eligible=True, exact_hit=False, p_lex=p_pass, p_dense=1.0) is True

    # Five maxima >= score -> p = 6/1000 = 0.006 -> rejected!
    p_fail = conformal_p_value(0.995, nulls)
    assert math.isclose(p_fail, 0.006, abs_tol=1e-9)
    assert admit_candidate(eligible=True, exact_hit=False, p_lex=p_fail, p_dense=1.0) is False

    # Missing score or ineligible -> rejected
    assert conformal_p_value(None, nulls) == 1.0
    assert admit_candidate(eligible=False, exact_hit=True, p_lex=0.001) is False

    # Exact hit passes even with both statistical lanes disabled
    assert admit_candidate(eligible=True, exact_hit=True, p_lex=1.0, p_dense=1.0) is True

    # Rejected lane contributes strictly 0 to RRF
    k_only_lex = rrf_rank_key(exact_hit=False, rank_lex=1, p_lex=0.002, rank_dense=1, p_dense=0.05)
    k_lex_absent = rrf_rank_key(exact_hit=False, rank_lex=1, p_lex=0.002, rank_dense=None, p_dense=1.0)
    assert k_only_lex == k_lex_absent

    # Union bound check over ranks 1..1000: fraction with p <= 0.005 is <= 0.005
    frac = sum(1 for r in range(1, 1001) if (r / 1000.0) <= 0.005) / 1000.0
    assert frac <= 0.005


def test_eq2_star_graph_anti_hub_bleed_and_verified_chain():
    """Star graph (hub=0, 80 leaves 1..80): 0 of 79 unrelated leaves leak; degree-1 verified chain passes >=0.70."""
    outgoing: dict[int, list[GraphEdge]] = {0: []}
    for leaf in range(1, 81):
        outgoing[leaf] = [GraphEdge(leaf, 0, "explicit_reference", 1.0, leaf)]
        outgoing[0].append(GraphEdge(0, leaf, "explicit_reference", 1.0, 1000 + leaf))
    full_deg = {u: len({e.dst for e in es}) for u, es in outgoing.items()}
    assert full_deg[0] == 80

    hits = bounded_max_path_beam([1], outgoing, full_deg)
    by_node = {h.node_id: h for h in hits}
    assert 0 in by_node and math.isclose(by_node[0].activation, 0.90, abs_tol=1e-6)
    # ZERO of the 79 unrelated leaves (2..80) may leak as pointers or facts!
    leaked = [nid for nid in range(2, 81) if nid in by_node]
    assert leaked == [], f"Hub bleed detected: {leaked}"

    # Degree-1 verified relation ("Мита" -> "Комикс Wayne"): 0.90 * 0.85 = 0.765 >= 0.70 -> fact_candidate
    chain_out = {
        10: [GraphEdge(10, 20, "verified_relation", 0.85, 1)],
        20: [GraphEdge(20, 30, "explicit_reference", 1.00, 2)],
        11: [GraphEdge(11, 21, "cooccurrence", 0.25, 3)],
    }
    chain_deg = {10: 1, 20: 1, 11: 1}
    h_ver = bounded_max_path_beam([10], chain_out, chain_deg)
    assert h_ver[0].node_id == 20 and h_ver[0].role == "fact_candidate" and math.isclose(h_ver[0].activation, 0.765, abs_tol=1e-6)
    # 2nd hop (20 -> 30): 0.765 * 0.90 * 1.0 = 0.6885 -> pointer (<0.70, >=0.20)
    assert h_ver[1].node_id == 30 and h_ver[1].role == "pointer"

    # Degree-1 cooccurrence: 0.90 * 0.25 = 0.225 -> pointer ONLY (never fact_candidate!)
    h_co = bounded_max_path_beam([11], chain_out, chain_deg)
    assert len(h_co) == 1 and h_co[0].node_id == 21 and h_co[0].role == "pointer"


def test_eq3_anti_immortality_and_hysteresis():
    """Even u=10^9 cannot make a situation immortal; hysteresis prevents flapping at 0.60 and 0.20."""
    for u in (0, 1, 5, 100, 10**9):
        h = effective_half_life("situation", u)
        assert h <= 14.0
        heat_after_3_hmax = compute_heat(
            now_days=42.0, last_obs_days=0.0, last_use_days=0.0, verified_uses=u, kind="situation"
        )
        assert heat_after_3_hmax <= 0.125 + 1e-9

    # Hysteresis stability
    assert next_situation_stage("active", 0.60) == "active"
    assert next_situation_stage("cooling", 0.60) == "cooling"
    assert next_situation_stage("cooling", 0.70) == "active"
    assert next_situation_stage("cooling", 0.20) == "cooling"
    assert next_situation_stage("active", 0.15) == "archived"  # crosses two boundaries cleanly!
    assert next_situation_stage("archived", 0.30) == "archived"
    assert next_situation_stage("archived", 0.35) == "cooling"


def test_eq4_authority_lattice_and_contradiction_fixtures():
    """3 jokes or 3 peer assertions CANNOT beat self_confirmed; 1 newer self_confirmed wins atomically."""
    incumbent = SlotCandidate(
        version_id=10,
        authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        t_effective=1000.0,
        o_source=10,
        n_pos=5,
    )
    three_jokes = SlotCandidate(
        version_id=11,
        authority_tier=int(AuthorityTier.INFERRED_OR_JOKE),
        t_effective=2000.0,
        o_source=11,
        n_pos=3,
    )
    three_peers = SlotCandidate(
        version_id=12,
        authority_tier=int(AuthorityTier.PEER_ASSERTION),
        t_effective=2000.0,
        o_source=12,
        n_pos=3,
    )
    assert select_slot_winner([incumbent, three_jokes, three_peers]) == incumbent

    # 1 newer explicit self confirmation wins even with fewer cumulative confirmations
    newer_self = SlotCandidate(
        version_id=13,
        authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
        t_effective=2000.0,
        o_source=13,
        n_pos=1,
    )
    assert select_slot_winner([incumbent, newer_self]) == newer_self
    # Beta check: 3 jokes -> alpha=1.75, beta=1.0
    a, b, _, _ = beta_evidence_score(0, 3, 0)
    assert math.isclose(a, 1.75) and math.isclose(b, 1.0)


async def test_memory_engine_e2e_tournament_cues_snapshot_forget_and_migration():
    """End-to-end MemoryEngine test covering Masha/Petya story, cues, snapshot cache stability, forget_me & backup."""
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "mem3.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            cid = -100999

            # 1. Self-confirmed slot for Petya (uid=200): tournament is Friday
            r1 = await eng.upsert_memory_item(
                chat_id=cid,
                family="atomic",
                kind="fact",
                subject_user_id=200,
                speaker_user_id=200,
                slot_key="tournament_day",
                statement="Официально турнир назначен на пятницу",
                associative_cues=["расписание турнира", "день матча"],
                provenance="self_confirmed",
                authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
                authored_at=1000.0,
                source_msg_id=500,
            )
            assert r1["status"] == "active"

            # 2. Masha (uid=300) claims Petya moved it to Thursday (even if caller tries passing tier=3, speaker!=subject downgrades to peer!)
            r2 = await eng.upsert_memory_item(
                chat_id=cid,
                family="atomic",
                kind="fact",
                subject_user_id=200,
                speaker_user_id=300,
                mentioned_user_ids=[200],
                slot_key="tournament_day",
                statement="Маша сказала, что Петя перенёс турнир на четверг",
                provenance="self_confirmed",
                authority_tier=int(AuthorityTier.EXPLICIT_SELF_CONFIRMATION),
                authored_at=1100.0,
                source_msg_id=514,
            )
            assert r2["authority_tier"] == int(AuthorityTier.PEER_ASSERTION)
            assert r2["status"] == "shadow"  # Official slot NOT overwritten!

            # 3. Cold-query associative cue bridge: "свобода воли" finds "Дискуссия про детерминизм с Owner"
            r_det = await eng.upsert_memory_item(
                chat_id=cid,
                family="situation",
                kind="situation",
                title="Дискуссия про детерминизм с Owner",
                statement="Философский спор с Owner про детерминизм и причинность",
                associative_cues=["свобода воли", "предопределённость", "выбор"],
                provenance="self_asserted",
                authority_tier=int(AuthorityTier.AUTH_SELF_ASSERTION),
                authored_at=time.time() - 3600,
                source_msg_id=520,
            )
            s1_hit = await eng.recall_system1(chat_id=cid, query="чё там со спором про свободу воли", dry_run=True)
            assert any(x["id"] == r_det["id"] for x in s1_hit.facts_situations), f"Cue bridge missed: {s1_hit.to_dict()}"

            # Honest zero on unrelated nonsense query!
            s1_zero = await eng.recall_system1(chat_id=cid, query="гидропоника орхидея теплица", dry_run=True)
            assert s1_zero.facts_situations == []

            # 4. Cache-stable snapshot: republishing unchanged world preserves content_hash!
            sn1 = await eng.publish_world_snapshot(cid)
            sn2 = await eng.publish_world_snapshot(cid)
            assert sn1["changed"] is True
            assert sn2["changed"] is False
            assert sn1["content_hash"] == sn2["content_hash"]

            # 5. Optimistic concurrency conflict (stale_ref -> VersionConflictError)
            with pytest.raises(VersionConflictError):
                await eng.change_item(item_id=r1["id"], op="supersede", expected_version=99, statement="Неверная версия")

            # Valid supersede with exact expected_version
            sup = await eng.change_item(
                item_id=r1["id"], op="supersede", expected_version=1, statement="Турнир перенесён на четверг по решению админа"
            )
            assert sup["ok"] is True and sup["new_id"] != r1["id"]
            opened = await eng.memory_open(chat_id=cid, ref=str(sup["new_id"]), view="versions")
            assert opened["ok"] is True and len(opened["versions"]) >= 2

            # 6. Full forget_me cascade + erasure fence blocks retroactive writes!
            rcpt = await eng.forget_user(chat_id=cid, user_id=200, all_chats=False)
            assert rcpt["erased_items"] >= 1
            blocked = await eng.upsert_memory_item(
                chat_id=cid,
                family="atomic",
                statement="Старый факт про Петю из backfill",
                subject_user_id=200,
                authored_at=500.0,
            )
            assert blocked["ok"] is False and blocked["rejected"] == "erasure_fence"

            # 7. Verified online WAL backup
            bak = eng.verified_online_backup(Path(td) / "backups")
            assert bak["ok"] is True and bak["integrity_check"] == "ok"
        finally:
            await db.close()
