"""Regression & unit test suite for v13.1:
- Memory 3.1 Synaptic Plasticity (edge decay + Hebbian strengthening + culture meme cooling + relationship habituation)
- GIL-free incremental LocalStaticDenseIndex (upsert_item / remove_item)
- EOS BPE garbage tail sanitization (slotxo, рҭ, CJK) without breaking real tech terms
- StyleCoach v13.1 (NSFW Option A addon, 4-char паёк/пайк motif detector over 20 replies, fast-skip, media_turns_ago, per-chat overrides)
- ScaleDown Classify-1 routing (primary in allow_nsfw=1 chats, HTTP 400 censorship & 429 fallback in SFW chats)
- VectorMemory micro-batching (FTS5 immediate + batched embed_texts)
- Art Visual QA critical vs minor severity split
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.memory_engine import (
    EDGE_PRUNE_THRESHOLD,
    MemoryEngine,
    decayed_edge_weight,
    score_relationship_event,
)
from slavik_bot.memory_engine.local_dense import LocalStaticDenseIndex
from slavik_bot.memory_engine.relationships import rank_relationship_episodes
from slavik_bot.persona import build_dynamic_context_block
from slavik_bot.pricing import estimate_usage_cost
from slavik_bot.style_coach import (
    NSFW_EDITOR_ADDON,
    build_style_coach_context,
    detect_overused_bot_motifs,
    generate_style_coach_hint,
    should_skip_style_coach_trivial,
)
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.vector_memory import EMBED_DIM, HybridVectorMemory


def test_memory31_synaptic_edge_decay_and_hebbian_cap():
    # Cooccurrence (H0=7d) decays below prune threshold after ~21 days unused
    w_fresh = decayed_edge_weight(0.25, "cooccurrence", age_days=0.0, use_count=0)
    w_week = decayed_edge_weight(0.25, "cooccurrence", age_days=7.0, use_count=0)
    w_old = decayed_edge_weight(0.25, "cooccurrence", age_days=21.0, use_count=0)
    assert w_fresh == pytest.approx(0.25, abs=1e-4)
    assert w_week == pytest.approx(0.125, abs=1e-4)
    assert w_old < EDGE_PRUNE_THRESHOLD

    # Explicit logical link (H0=90d) stays strong at 21 days
    w_exp = decayed_edge_weight(1.0, "explicit_reference", age_days=21.0, use_count=0)
    assert w_exp > 0.80

    # Hebbian strengthening slows decay, but anti-immortality cap still applies
    w_used = decayed_edge_weight(0.25, "cooccurrence", age_days=21.0, use_count=3)
    assert w_used > w_old
    w_immortal_check = decayed_edge_weight(0.25, "cooccurrence", age_days=365.0, use_count=100_000)
    assert w_immortal_check < 0.01


def test_memory31_relationship_habituation_and_on_topic_lift():
    now = time.time()
    gag = {
        "id": 101,
        "kind": "inside_joke",
        "author": "slavik_afterthought",
        "summary": "Макс назначил себя моим дядей с армейским пайком",
        "slavik_action": "Назвал Макса дядей с пайком",
        "unresolved_note": "",
        "salience": 7,
        "created_at": now - 3600.0,
        "last_recalled_at": now - 600.0,  # surfaced 10 min ago -> fatigued!
        "recall_count": 3,
    }
    help_ep = {
        "id": 102,
        "kind": "help",
        "author": "slavik_afterthought",
        "summary": "Помогал Максу чинить ошибку Windows DISM 0x800f0915",
        "slavik_action": "Предложил SFC и устранение неполадок",
        "unresolved_note": "",
        "salience": 7,
        "created_at": now - 86400.0,  # 1 day older, NOT fatigued
        "last_recalled_at": 0.0,
        "recall_count": 0,
    }

    # Off-topic query: fatigued gag rests behind the Windows help episode!
    off_topic = rank_relationship_episodes([gag, help_ep], query="Сделай новый арт с Симболи Рудольф", limit=2, now_ts=now)
    assert off_topic[0]["id"] == 102

    # On-topic query mentioning паёк: habituation lifts immediately and gag jumps back to #1!
    on_topic = rank_relationship_episodes([gag, help_ep], query="Макс опять выдал усиленный паёк", limit=2, now_ts=now)
    assert on_topic[0]["id"] == 101

    # Pure scoring sanity: inside_joke decays much faster than promise
    s_joke_10d = score_relationship_event(salience=7, kind="inside_joke", age_days=10.0)
    s_prom_10d = score_relationship_event(salience=7, kind="promise", age_days=10.0)
    assert s_prom_10d > s_joke_10d * 2.5


@pytest.mark.asyncio
async def test_memory31_culture_cooling_and_edge_pruning_in_snapshot(tmp_path: Path):
    db = Database(tmp_path / "m31.db")
    await db.connect()
    try:
        me = MemoryEngine(db)
        await me.ensure_schema()
        cid = -100999
        now = time.time()
        old_ts = now - 25.0 * 86400.0

        # Create 1 old unpinned situational culture meme + 1 old pinned classic meme + 1 fresh meme
        r_old = await me.upsert_memory_item(
            chat_id=cid, family="culture", kind="meme",
            statement="Старый одноразовый гэг про сухпаёк от 5 декабря",
            salience=6, authored_at=old_ts,
        )
        r_pin = await me.upsert_memory_item(
            chat_id=cid, family="culture", kind="meme",
            statement="Вечная классика чата закреплённая админом",
            salience=8, pinned=1, authored_at=old_ts,
        )
        r_new = await me.upsert_memory_item(
            chat_id=cid, family="culture", kind="meme",
            statement="Свежий мем про затопленный театр Фурины",
            salience=7, authored_at=now - 3600.0,
        )
        assert r_old["ok"] and r_pin["ok"] and r_new["ok"]

        # Backdate old item's confirmation/use timestamps and add a stale cooccurrence edge
        async with db._write_lock:
            await me.conn.execute(
                "UPDATE memory_items SET last_confirmed_at = ?, last_verified_use_at = ? WHERE id = ?",
                (old_ts, old_ts, int(r_old["id"])),
            )
            await me.conn.execute(
                """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, created_at, last_used_at, use_count)
                   VALUES(?, ?, ?, 'cooccurrence', 'symmetric', 0.25, 'test_stale', ?, ?, 0)""",
                (cid, int(r_old["id"]), int(r_new["id"]), old_ts, old_ts),
            )
            await me.conn.execute(
                """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, created_at, last_used_at, use_count)
                   VALUES(?, ?, ?, 'explicit_reference', 'directed', 1.0, 'test_strong', ?, ?, 0)""",
                (cid, int(r_new["id"]), int(r_pin["id"]), old_ts, old_ts),
            )
            await me.conn.commit()

        # Publish world snapshot -> cools old unpinned meme, keeps pinned & fresh, prunes dead cooccurrence edge!
        await me.publish_world_snapshot(cid, force=True)

        cur_old = await me.ro_conn.execute("SELECT status FROM memory_items WHERE id = ?", (int(r_old["id"]),))
        assert (await cur_old.fetchone())["status"] == "archived"

        cur_pin = await me.ro_conn.execute("SELECT status FROM memory_items WHERE id = ?", (int(r_pin["id"]),))
        assert (await cur_pin.fetchone())["status"] == "active"

        cur_ed = await me.ro_conn.execute("SELECT basis, active FROM memory_edges WHERE chat_id = ?", (cid,))
        edges = {r["basis"]: int(r["active"]) for r in await cur_ed.fetchall()}
        assert edges["test_stale"] == 0
        assert edges["test_strong"] == 1

        # Verify Hebbian strengthening on record_verified_use
        ok_vu = await me.record_verified_use(turn_id="t_hebb", item_version_id=int(r_new["id"]))
        assert ok_vu is True
        cur_u = await me.ro_conn.execute("SELECT use_count FROM memory_edges WHERE basis = 'test_strong'")
        assert int((await cur_u.fetchone())["use_count"]) == 1
    finally:
        await db.close()


def test_local_dense_incremental_upsert_and_remove():
    idx = LocalStaticDenseIndex()
    idx.build_chat_matrix(-1001, 1, [(1, "Макс чинит ошибку Windows DISM"), (2, "Алексей играет в Left 4 Dead")])
    assert idx.upsert_item(-1001, 2, 3, "Фурина затопленный театр кампания") is True
    hits = idx.score_chat(-1001, "затопленный театр Фурина", top_k=3)
    assert hits and hits[0][0] == 3

    assert idx.remove_item(-1001, 3, 3) is True
    hits_after = idx.score_chat(-1001, "затопленный театр Фурина", top_k=3)
    assert all(hid != 3 for hid, _ in hits_after)


def test_eos_garbage_sanitizer_strips_leaks_preserves_valid_terms():
    clean = SlavikUserbot._clean_final_text
    assert clean("Макса не взломаю, он мне за тушёнку редактора выдал. У меня там бизнес-интересы slotxo") == (
        "Макса не взломаю, он мне за тушёнку редактора выдал. У меня там бизнес-интересы"
    )
    assert clean("Ты прозвище придумал, я его ношу, а гордиться почему-то Embro должен. Удобно устроился рҭ") == (
        "Ты прозвище придумал, я его ношу, а гордиться почему-то Embro должен. Удобно устроился"
    )
    # Must preserve legitimate English tech/platform names at the end
    assert clean("Нужны изменения в самом сайте. Fullscreen API · Режимы PWA").endswith("Режимы PWA")
    assert clean("Веб-приложения работают иначе на iOS").endswith("на iOS")
    assert clean("Смотри подробнее в инструкции Microsoft").endswith("Microsoft")
    # Must preserve token if user actually typed it in trigger_text
    assert clean("Ты сам написал slotxo", trigger_text="что такое slotxo").endswith("slotxo")


def test_style_coach_motif_4char_paek_and_fast_skip_and_media_pacing():
    # 4-char fleeting-vowel Russian stem (паёк / пайка / пайком / пайках) MUST be caught now!
    replies = [
        "Паёк принят, ухожу на отдых",
        "Обычная реплика без мема",
        "А ты тогда дядя с армейским пайком",
        "Ладно, у меня есть год выбрать подарок получше армейского пайка",
    ]
    motifs = detect_overused_bot_motifs(replies)
    assert any(cnt >= 3 and ("паек" in w or "пайк" in w) for w, cnt in motifs), f"Missed паёк in {motifs}"

    # Fast-skip structural checks
    assert should_skip_style_coach_trivial("Да") is True
    assert should_skip_style_coach_trivial("ок.") is True
    assert should_skip_style_coach_trivial("👍") is True
    assert should_skip_style_coach_trivial("Да", has_media=True) is False
    assert should_skip_style_coach_trivial("Да?") is False
    assert should_skip_style_coach_trivial("Давай ещё два варианта") is False

    # media_turns_ago is actively reflected in both StyleCoach and persona dynamic context
    st_sample = [{"doc_id": 42, "alt_emoji": "😏", "description": "кот с прищуром", "pack_short": "cats"}]
    ctx_recent = build_style_coach_context(matched_stickers=st_sample, media_turns_ago=1)
    assert "уже был недавно" in ctx_recent
    ctx_stale = build_style_coach_context(matched_stickers=st_sample, media_turns_ago=9)
    assert "давно не было стикера" in ctx_stale

    dyn_stale = build_dynamic_context_block(
        chat={"chat_id": -1, "title": "T", "allow_stickers": 1},
        owner_id=1, owner_username="embro", sender_id=2, sender_name="Max", sender_username="max",
        summary_row={}, matched_lore=[], matched_stickers=st_sample, media_turns_ago=10,
    )
    assert "давно не кидал стикер/GIF" in dyn_stale


@pytest.mark.asyncio
async def test_style_coach_nsfw_addon_toggle():
    seen_sys: list[str] = []

    class _FakeLLM:
        async def chat_complete(self, messages, **kwargs):
            seen_sys.append(str(messages[0]["content"]))
            return {"content": "Острый 18+ угол без штампов", "model": kwargs.get("model", "glm")}

    r_nsfw = await generate_style_coach_hint(
        _FakeLLM(),
        chat_id=-1002882360485, chat_title="Sharys", sender_name="Макс", trigger_text="Он твой отец",
        recent_msgs=[], allow_nsfw=True, intensity="spicy", mode="editor",
    )
    assert r_nsfw["ok"] is True
    assert "РЕЖИМ 18+ ЧАТА" in seen_sys[-1]
    assert NSFW_EDITOR_ADDON.strip()[:30] in seen_sys[-1]

    r_sfw = await generate_style_coach_hint(
        _FakeLLM(),
        chat_id=-1002567687026, chat_title="Toster", sender_name="Nds", trigger_text="Привет",
        recent_msgs=[], allow_nsfw=False, intensity="sharp", mode="editor",
    )
    assert r_sfw["ok"] is True
    assert "РЕЖИМ 18+ ЧАТА" not in seen_sys[-1]


@pytest.mark.asyncio
async def test_db_chat_style_coach_overrides_persisted(tmp_path: Path):
    db = Database(tmp_path / "ov.db")
    await db.connect()
    try:
        await db.upsert_chat(-1002882360485, "Sharys", "supergroup")
        await db.update_chat(
            -1002882360485,
            style_coach_intensity_override="spicy",
            style_coach_model_override="openrouter/test-model",
        )
        c = await db.get_chat(-1002882360485)
        assert c["style_coach_intensity_override"] == "spicy"
        assert c["style_coach_model_override"] == "openrouter/test-model"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_scaledown_classify1_nsfw_primary_and_censorship_fallback():
    st = Settings(opencode_go_api_key="oc_test", openrouter_api_key="or_test")
    llm = LLMClient(st)
    calls: list[tuple[str, str]] = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict[str, Any]):
            self.status_code = status_code
            self._payload = payload
            self.text = json.dumps(payload, ensure_ascii=False)

        def json(self):
            return self._payload

    async def _fake_post(url: str, headers=None, json=None, timeout=None):
        mdl = str((json or {}).get("model") or "")
        calls.append((url, mdl))
        if "alpha/decisions" in url:
            return _FakeResp(200, {
                "model": "scaledown/classify-1",
                "answers": {"q1": {"type": "noul", "noul": 0.81}},
                "usage": {"input_tokens": 250, "output_tokens": 1},
            })
        # SystemOne simulates Google HTTP 400 censorship rejection!
        return _FakeResp(400, {"error": "SAFETY_BLOCKED"})

    llm._http = MagicMock()
    llm._http.post = AsyncMock(side_effect=_fake_post)
    llm._http.aclose = AsyncMock()

    # 1. allow_nsfw=True -> ScaleDown Classify-1 called FIRST (zero Google calls!)
    res_nsfw = await llm.decision_evaluate(
        "Откровенный 18+ текст в Sharys",
        {"q1": {"type": "noul", "instructions": "Релевантно?"}},
        allow_nsfw=True,
    )
    assert res_nsfw["model"] == "openrouter/scaledown/classify-1"
    assert res_nsfw["answers"]["q1"]["noul"] == pytest.approx(0.81)
    assert len(calls) == 1 and "alpha/decisions" in calls[0][0]

    # 2. allow_nsfw=False -> Google SystemOne tried first, returns 400 -> automatic ScaleDown fallback!
    calls.clear()
    res_sfw_fb = await llm.decision_evaluate(
        "Спорная фраза, которую порезал Google",
        {"q1": {"type": "noul", "instructions": "Релевантно?"}},
        allow_nsfw=False,
    )
    assert res_sfw_fb["model"] == "openrouter/scaledown/classify-1"
    assert len(calls) == 2
    assert "systemone" in calls[0][0]
    assert "alpha/decisions" in calls[1][0]

    # Pricing sanity: $0.04/M input, $0 output
    usd, _rub = estimate_usage_cost(model="openrouter/scaledown/classify-1", input_tokens=1_000_000, output_tokens=5000)
    assert usd == pytest.approx(0.04, abs=1e-6)
    await llm.close()


@pytest.mark.asyncio
async def test_vector_memory_micro_batch_coalesces_embeddings(tmp_path: Path):
    db = Database(tmp_path / "vm.db")
    await db.connect()
    try:
        embed_calls: list[list[str]] = []

        class _FakeLLM:
            settings = Settings(opencode_go_api_key="oc_test")

            async def embed_texts(self, texts: list[str], dimensions: int = EMBED_DIM):
                embed_calls.append(list(texts))
                return [[0.1] * dimensions for _ in texts]

        vm = HybridVectorMemory(db, _FakeLLM(), enable_micro_batch=True, batch_delay_sec=30.0)
        for i in range(1, 6):
            txt_i = f"Сообщение номер {i} про ремонт Windows"
            await db.save_message(
                chat_id=-1001, msg_id=i, sender_id=10, sender_name="Макс", sender_username="max",
                reply_to_msg_id=None, is_bot=False, text=txt_i, ts=time.time(),
            )
            await vm.index_single_message(
                chat_id=-1001, msg_id=i, author="Макс", text=txt_i
            )
        # FTS5 indexed immediately, 0 HTTP embed_texts calls fired yet!
        assert len(embed_calls) == 0
        cur_cnt = await db.ro_conn.execute("SELECT COUNT(*) AS c FROM vec_index WHERE chat_id = -1001")
        assert int((await cur_cnt.fetchone())["c"]) == 5

        # Flushing sends ALL 5 messages in ONE single batched embed_texts call!
        flushed = await vm.flush_pending_embeds()
        assert flushed == 5
        assert len(embed_calls) == 1
        assert len(embed_calls[0]) == 5
        if vm._batch_flush_task and not vm._batch_flush_task.done():
            vm._batch_flush_task.cancel()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_art_visual_qa_minor_vs_critical_split(tmp_path: Path):
    db = Database(tmp_path / "art.db")
    await db.connect()
    try:
        responses = [
            json.dumps({"ok": False, "severity": "minor", "problems": ["Сдвинуты предметы на фоне кухни"], "repair_hint": "keep kitchen"}),
            json.dumps({"ok": False, "severity": "critical", "problems": ["У персонажа три руки"], "repair_hint": "remove extra arm"}),
        ]

        class _FakeLLM:
            async def chat_complete(self, messages, **kwargs):
                return {"content": responses.pop(0)}

        ap = ArtPipeline(Settings(), db, _FakeLLM(), MagicMock())
        # Minor background nitpick on fresh gen -> accepted (ok=True) with note, NO 2x regen!
        ok1, note1 = await ap.visual_qa_check(b"fakeimg", "image/png", "test prompt", "vision", False, edit_mode=False)
        assert ok1 is True and "кухни" in note1

        # Critical anatomy bug -> rejected (ok=False) -> triggers regen!
        ok2, note2 = await ap.visual_qa_check(b"fakeimg", "image/png", "test prompt", "vision", False, edit_mode=False)
        assert ok2 is False and "три руки" in note2
    finally:
        await db.close()
