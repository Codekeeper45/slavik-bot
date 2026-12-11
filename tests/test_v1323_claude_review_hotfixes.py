"""v13.2.3 regression tests covering every verified P0/P1 Claude Code Opus review finding + GPT anti-hedging cure."""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.memory_engine.equations import score_relationship_event
from slavik_bot.memory_engine.relationships import _episode_query_relevance
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.style_coach import detect_overused_bot_motifs, format_style_coach_tail_block
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.video_director import DIRECTOR_WALL_BUDGET_SEC


@pytest.mark.asyncio
async def test_p0_culture_cooling_protects_admin_non_meme_and_dream_cooldown(tmp_path: Path):
    db = Database(tmp_path / "p0.db")
    await db.connect()
    try:
        me = MemoryEngine(db)
        await me.ensure_schema()
        cid = -10077001
        await db.upsert_chat(cid, "CultureChat", "", "supergroup")
        now = time.time()

        # 1. Admin-policy culture (unpinned!) -> NEVER archived even after 30 days
        r_admin = await me.upsert_memory_item(
            chat_id=cid, family="culture", kind="rule", subject_user_id=0,
            statement="Важное правило культуры из веб-панели",
            authority_tier=int(AuthorityTier.ADMIN_POLICY), provenance="admin_panel", pinned=False,
        )
        # 2. Non-meme culture (visual_memory, 20 days old) -> uses slow culture (60/365), stays active!
        r_vis = await me.upsert_memory_item(
            chat_id=cid, family="culture", kind="visual_memory", subject_user_id=0,
            statement="Красивый арт чата с прошлого месяца",
            authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="inferred", pinned=False,
        )
        # 3. Unpinned situational meme (20 days old) -> cools to archived via culture_meme (5/45)
        r_meme = await me.upsert_memory_item(
            chat_id=cid, family="culture", kind="meme", subject_user_id=0,
            statement="Старый разовый мем про паёк",
            authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="inferred", pinned=False,
        )
        # 4. Fresh meme explicitly cooled by dream (cool_down_item) -> snapshot MUST NOT flip it back to active!
        r_dream = await me.upsert_memory_item(
            chat_id=cid, family="culture", kind="meme", subject_user_id=0,
            statement="Свежий надоевший гэг охлаждённый сном",
            authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="inferred", pinned=False,
        )
        await me.cool_down_item(chat_id=cid, item_id=r_dream["id"], reason="dream_cooldown")

        old_ts = now - 20.0 * 86400.0
        async with db._write_lock:
            for iid in (r_admin["id"], r_vis["id"], r_meme["id"]):
                await me.conn.execute(
                    "UPDATE memory_items SET authored_at=?, last_confirmed_at=?, last_verified_use_at=? WHERE id=?",
                    (old_ts, old_ts, old_ts, iid),
                )
            await me.conn.commit()

        await me.publish_world_snapshot(cid, force=True)

        async def _st(iid: int) -> str:
            cur = await me.ro_conn.execute("SELECT status FROM memory_items WHERE id=?", (iid,))
            return str((await cur.fetchone())["status"])

        assert await _st(r_admin["id"]) == "active"
        assert await _st(r_vis["id"]) == "active"
        assert await _st(r_meme["id"]) == "archived"
        assert await _st(r_dream["id"]) == "cooling"  # NOT promoted back to active!
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p1_reversible_edge_pruning_respects_admin_suppression(tmp_path: Path):
    db = Database(tmp_path / "edges.db")
    await db.connect()
    try:
        me = MemoryEngine(db)
        await me.ensure_schema()
        cid = -10077002
        await db.upsert_chat(cid, "EdgeChat", "", "supergroup")
        a = await me.upsert_memory_item(
            chat_id=cid, family="atomic", kind="fact", subject_user_id=10,
            statement="Макс играет в Factorio", associative_cues=["factorio_unique_cue"],
            authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="inferred",
        )
        b = await me.upsert_memory_item(
            chat_id=cid, family="atomic", kind="fact", subject_user_id=20,
            statement="Лена строит заводы в Factorio", associative_cues=["factorio_unique_cue"],
            authority_tier=int(AuthorityTier.PEER_ASSERTION), provenance="inferred",
        )
        # Seed a pruned edge (active=0, suppressed_by_admin=0) and an admin-suppressed edge
        now = time.time()
        lo, hi = min(a["id"], b["id"]), max(a["id"], b["id"])
        async with db._write_lock:
            await me.conn.execute(
                """INSERT INTO memory_edges(chat_id, src_version, dst_version, edge_type, direction, weight, basis, active, suppressed_by_admin, created_at, last_used_at, use_count)
                   VALUES(?, ?, ?, 'shared_specific_entity', 'symmetric', 0.60, 'cue:factorio', 0, 0, ?, ?, 0)""",
                (cid, lo, hi, now - 100 * 86400, now - 100 * 86400),
            )
            await me.conn.commit()

        # Re-building edges revives the naturally pruned edge!
        await me.consolidate_chat_system2(cid)
        cur = await me.ro_conn.execute(
            "SELECT active, use_count FROM memory_edges WHERE chat_id=? AND src_version=? AND dst_version=? AND edge_type='shared_specific_entity'",
            (cid, lo, hi),
        )
        row = await cur.fetchone()
        assert int(row["active"]) == 1
        assert int(row["use_count"]) >= 1

        # Admin suppression stays permanently active=0 even after rebuild!
        async with db._write_lock:
            await me.conn.execute(
                "UPDATE memory_edges SET active=0, suppressed_by_admin=1 WHERE chat_id=? AND src_version=? AND dst_version=?",
                (cid, lo, hi),
            )
            await me.conn.commit()
        await me.consolidate_chat_system2(cid)
        cur2 = await me.ro_conn.execute(
            "SELECT active FROM memory_edges WHERE chat_id=? AND src_version=? AND dst_version=? AND edge_type='shared_specific_entity'",
            (cid, lo, hi),
        )
        assert int((await cur2.fetchone())["active"]) == 0
    finally:
        await db.close()


def test_p1_eos_sanitizer_preserves_kazakh_tatar_and_strips_real_bpe_glitches():
    # Real Kazakh/Tatar words & names MUST NOT be chopped!
    assert SlavikUserbot._clean_final_text("По-казахски будет сәлем", trigger_text="как привет по-казахски?") == "По-казахски будет сәлем"
    assert SlavikUserbot._clean_final_text("Передай привет Айгүл", trigger_text="передай привет подруге") == "Передай привет Айгүл"
    assert SlavikUserbot._clean_final_text("Спасибо за помощь, брат", trigger_text="ок") == "Спасибо за помощь, брат"

    # Real BPE glitches ARE cleanly stripped!
    assert SlavikUserbot._clean_final_text("Пасиба, я даже не сразу понял, что это комплиментықә", trigger_text="ты прикольный") == "Пасиба, я даже не сразу понял, что это комплименты"
    assert SlavikUserbot._clean_final_text("Удобно устроился рҭ", trigger_text="Оунер должен быть горд") == "Удобно устроился"
    assert SlavikUserbot._clean_final_text("У меня там бизнес-интересы slotxo", trigger_text="взломай Макса") == "У меня там бизнес-интересы"


def test_p1_habituation_stopwords_and_recall_count_decay():
    ev = {"summary": "Макс просто сказал что будет ответ про паёк", "slavik_action": "", "unresolved_note": ""}
    # Stopwords alone ('просто', 'сказал', 'будет') MUST NOT falsely lift habituation!
    assert _episode_query_relevance(ev, {"просто", "сказал", "будет"}) == 0.0
    # Real topic word ('пайка') DOES lift habituation!
    assert _episode_query_relevance(ev, {"пайка"}) > 0.0

    # Historical recall_count decays over 72h half-life (no permanent scar after a week!)
    s_fresh_tired = score_relationship_event(
        salience=8, kind="inside_joke", age_days=1.0, query_relevance=0.0,
        last_recalled_age_hours=24.0, recall_count=6,
    )
    s_rested = score_relationship_event(
        salience=8, kind="inside_joke", age_days=1.0, query_relevance=0.0,
        last_recalled_age_hours=240.0, recall_count=6,
    )
    assert s_rested > s_fresh_tired * 1.4


def test_static_budget_director_note_and_motif_threshold():
    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    max_stickers = [{"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "pk", "description": "x" * 90} for i in range(12)]
    assert len(build_static_system_prompt(p_slavik, {"allow_stickers": 1}, max_stickers)) <= 18500

    # A gag is a word repeated across his own replies; a 4-letter one needs three of them
    assert detect_overused_bot_motifs(["Проверил логи", "Скинь вывод ещё раз"]) == []
    assert detect_overused_bot_motifs(["За паёк", "Опять пайком"]) == []
    assert len(detect_overused_bot_motifs(["За паёк", "Опять пайком", "Без пайка никуда"])) == 1

    # The director's note is the 8 December one: hidden, about tone, never quoted aloud
    tail = format_style_coach_tail_block("Спокойно поддержи по делу", intensity="sharp")
    assert "Спокойно поддержи по делу" in tail
    assert format_style_coach_tail_block("", intensity="sharp") == ""

    # Video director wall budget raised so finished renders aren't cancelled mid-upload
    assert DIRECTOR_WALL_BUDGET_SEC >= 480.0


@pytest.mark.asyncio
async def test_p1_scaledown_400_fallback_strictly_safety_only():
    st = Settings(opencode_go_api_key="oc_test", openrouter_api_key="or_test")
    llm = LLMClient(st)
    calls: list[str] = []

    class _FakeResp:
        def __init__(self, status_code: int, body: dict):
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)
        def json(self):
            return self._body

    # Non-safety 400 (schema error) in SFW chat -> MUST NOT leak SFW logs to OpenRouter ScaleDown!
    async def _post_bad_req(url, headers=None, json=None, timeout=None):
        calls.append(url)
        return _FakeResp(400, {"error": "malformed json schema"})

    llm._http = MagicMock()
    llm._http.post = AsyncMock(side_effect=_post_bad_req)
    llm._http.aclose = AsyncMock()
    with pytest.raises(RuntimeError):
        await llm.decision_evaluate("SFW текст", {"q1": {"type": "noul", "instructions": "?"}}, allow_nsfw=False)
    assert len(calls) >= 1 and all("alpha/decisions" not in u for u in calls)

    # Explicit safety 400 in SFW chat -> DOES fallback cleanly to ScaleDown!
    calls.clear()
    async def _post_safety(url, headers=None, json=None, timeout=None):
        calls.append(url)
        if "alpha/decisions" in url:
            return _FakeResp(200, {"model": "scaledown/classify-1", "answers": {"q1": {"noul": 0.77}}, "usage": {"input_tokens": 100}})
        return _FakeResp(400, {"error": "PROHIBITED_CONTENT: safety filter blocked"})

    llm._http.post = AsyncMock(side_effect=_post_safety)
    res = await llm.decision_evaluate("Спорный текст", {"q1": {"type": "noul", "instructions": "?"}}, allow_nsfw=False)
    assert res["model"] == "openrouter/scaledown/classify-1"
    assert len(calls) == 2 and "alpha/decisions" in calls[1]
    await llm.close()
