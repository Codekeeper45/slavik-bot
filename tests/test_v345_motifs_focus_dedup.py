"""Regression tests for v34.5 technical foundation:
1. Overused motif detection runs on FULL topic replies BEFORE `visible` deduplication and truncation.
2. Focus-aware S1 ranking prefers specific focus stems over generic media/chat words + quality-based vec_semantic gating.
3. Cross-channel deduplication skips association flashbacks whose `msg_id` is already inside the visible recent window.
"""
from __future__ import annotations

import time
import numpy as np
import pytest

from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.associations import AssociationEngine
from slavik_bot.style_coach import (
    _select_focused_recent,
    build_style_coach_context,
    detect_overused_bot_motifs,
    format_style_coach_tail_block,
)
from slavik_bot.vector_memory import EMBED_DIM


def test_overused_motifs_preserved_when_recent_bot_replies_empty_after_visible_dedup():
    full_recent_bot = [
        "Рисую себя парнем, но розовый костюм и розовый бант у меня не отнимешь",
        "Бери, будем вдвоём в розовых костюмах ходить и пугать Шпиона хорошим вкусом",
        "Главное, чтобы на розовый костюм соус не капнул, а то будешь отстирывать",
    ]
    motifs = detect_overused_bot_motifs(full_recent_bot)
    assert motifs, "Expected repeated motif detection on full recent Slavik replies"
    motif_words = " ".join(w for w, _ in motifs)
    assert "розов" in motif_words or "костюм" in motif_words

    # Even when `recent_bot_replies=[]` (all lines already visible in sliding window),
    # `build_style_coach_context` MUST still emit the motif repeats warning cleanly (without guillemets)!
    ctx = build_style_coach_context(recent_bot_replies=[], overused_motifs=motifs)
    assert "Повторяющиеся слова Славика" in ctx
    assert "«" not in ctx and "»" not in ctx


def test_build_style_coach_context_detects_motifs_before_130_char_truncation():
    prefix = "Вот длинное вступление с разными словами чтобы занять первые сто тридцать символов текста перед концовкой " * 2
    replies = [
        prefix + "плюшевый динозавр на полке",
        prefix + "плюшевый динозавр снова смотрит",
    ]
    ctx = build_style_coach_context(recent_bot_replies=replies)
    assert "плюшев" in ctx or "динозавр" in ctx


@pytest.mark.asyncio
async def test_focus_aware_s1_ranking_and_quality_based_vec_gating(tmp_path):
    db = Database(tmp_path / "focus_s1.db")
    await db.connect()
    try:
        cid = -100601
        await db.upsert_chat(cid, "FocusChat", "focuschat")
        q_vec = np.zeros(EMBED_DIM, dtype=np.float32)
        q_vec[0] = 1.0
        embed_calls: list[str] = []

        class _FakeVec:
            llm = None
            _query_embed_cache = {}
            async def _get_query_vector(self, q: str):
                embed_calls.append(q)
                return q_vec

        engine = MemoryEngine(db, vec_mem=_FakeVec())
        await engine.ensure_schema()

        # Insert 1 true focus memory ("Зимний солдат / Баки") and 1 generic "гифка" noise memory
        r_noise = await engine.upsert_memory_item(
            chat_id=cid,
            statement="Нявка сгенерировала гифку из 48 кадров и пережала её в JPEG",
            family="atomic",
            kind="fact",
        )
        r_good = await engine.upsert_memory_item(
            chat_id=cid,
            statement="Участник искал гифку про Зимнего солдата зимой из Marvel",
            family="atomic",
            kind="fact",
        )
        # Seed a vec_index row to verify quality-based gating directly
        v1 = np.zeros(EMBED_DIM, dtype=np.float16)
        v1[0] = np.float16(1.0)
        await db.conn.execute(
            "INSERT INTO vec_index (chat_id, thread_id, kind, ref_id, ts, author, text, dim, vec) VALUES (?,0,'memory_item',?,1,'u','t',?,?)",
            (cid, int(r_good["id"]), EMBED_DIM, v1.tobytes()),
        )
        await db.conn.commit()
        elig = await engine._load_eligible_items_map(cid)

        # 4 weak S1 hits (strong_s1_hits=0) MUST NOT suppress vec_semantic!
        hits_weak, st_weak = await engine._supplement_vec_semantic(
            cid, "гифка про солдата зимой", elig, set(), admitted_count=4, strong_s1_hits=0
        )
        assert len(hits_weak) == 1
        assert st_weak["skipped_reason"] == ""
        assert len(embed_calls) == 1

        # 2 strong S1 hits MUST skip remote embed in 0ms (when query is uncached)!
        hits_strong, st_strong = await engine._supplement_vec_semantic(
            cid, "совсем другой холодный запрос", elig, set(), admitted_count=3, strong_s1_hits=2
        )
        assert hits_strong == []
        assert st_strong["skipped_reason"] == "sufficient_s1"
        assert len(embed_calls) == 1

        # Full S1 recall ranks the focus-aligned memory ABOVE the generic "гифка" noise
        s1 = await engine.recall_system1(
            chat_id=cid,
            query="славик скинь это гифка про солдата зимой [#1] Вася: гифка из 48 кадров",
            semantic_query="славик скинь это гифка про солдата зимой",
            sender_id=10,
            dry_run=True,
        )
        ids_order = [int(x["id"]) for x in s1.facts_situations]
        if int(r_good["id"]) in ids_order and int(r_noise["id"]) in ids_order:
            assert ids_order.index(int(r_good["id"])) < ids_order.index(int(r_noise["id"]))
        assert "strong_s1_hits" in s1.trace
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_associations_skip_episodes_already_in_visible_window(tmp_path):
    db = Database(tmp_path / "assoc_dedup.db")
    await db.connect()
    try:
        cid = -100602
        await db.upsert_chat(cid, "AssocChat", "assocchat")
        engine = MemoryEngine(db)
        await engine.ensure_schema()

        # Insert 2 relationship episodes on the same topic: #500 (visible in recent window!) and #120 (older!)
        await engine.add_relationship_event(
            chat_id=cid,
            user_id=77,
            kind="joke",
            summary="Пошутили про розовый костюм и шаурму прямо сейчас",
            msg_id=500,
            salience=8,
            status="accepted",
        )
        await engine.add_relationship_event(
            chat_id=cid,
            user_id=77,
            kind="joke",
            summary="В прошлом месяце спорили про розовый костюм на вечеринке",
            msg_id=120,
            salience=8,
            status="accepted",
        )
        ae = AssociationEngine()
        res = await ae.surface_associations(
            db,
            engine,
            cid,
            trigger_text="Опять про розовый костюм вспомнили",
            sender_id=77,
            visible_msg_ids={500, 501, 502},
            include_self_lore=False,
        )
        assert "#500" not in res.block_text
        assert "#120" in res.block_text
    finally:
        await db.close()


def test_v345_compact_positive_director_tail():
    hint = "Зацепила деталь про свежее видео."
    tail = format_style_coach_tail_block(hint, intensity="sharp")
    assert hint in tail
    assert len(tail) - len(hint) <= 360
    assert "прямо из роли" in tail
    assert "покаяний" in tail
    assert "Поручение доведи до результата" in tail
    assert "это не просто X" not in tail
    assert "«" not in tail and "»" not in tail


def test_v345_focused_recent_preserves_reply_chain():
    msgs = [{"msg_id": i, "text": f"msg {i}", "reply_to_msg_id": None} for i in range(1, 26)]
    msgs[2]["reply_to_msg_id"] = None  # msg #3
    msgs[5]["reply_to_msg_id"] = 3     # msg #6 replies to #3
    focused = _select_focused_recent(msgs, reply_to_msg_id=6, max_items=16)
    ids = [m["msg_id"] for m in focused]
    assert ids[:2] == [3, 6]
    assert ids[-16:] == list(range(10, 26))


def test_v345_custom_muse_vision_preferred_with_opencode_fallback():
    from slavik_bot.config import Settings
    from slavik_bot.llm import preferred_muse_vision_fallbacks, preferred_muse_vision_model

    st = Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="ck",
        custom_llm_models="glm-5.3-flash,muse-ember-1.1",
        opencode_go_api_key="oc",
    )
    assert preferred_muse_vision_model(st) == "opencode-go/muse-ember-1.1"
    fbs = preferred_muse_vision_fallbacks(st)
    assert fbs[0] == "custom/muse-ember-1.1"
