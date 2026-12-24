"""Regression tests for v34.4.1 audit fixes (P0 art amend auth, Dream storyline archive,
vec_semantic RAM cache & gating, StyleCoach timeout split, OpenRouter 402 provider cooldown,
Telethon send_plain mute check, mixed control quota refund, afterthought sign/delivered credit,
solution_kb parse_error, and perception exam vec_semantic isolation).
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest

from slavik_bot import background_tasks as bt
from slavik_bot import style_coach as sc
from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.afterthought import _credit_replies
from slavik_bot.solution_kb import harvest_chat_solutions
from slavik_bot.tg_client import _permissions_allow_send
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.vector_memory import EMBED_DIM


@pytest.mark.asyncio
async def test_p0_art_amend_denies_foreign_user_and_allows_author_or_owner(tmp_path):
    db = Database(tmp_path / "art_auth.db")
    await db.connect()
    try:
        cid = -100501
        await db.upsert_chat(cid, "ArtAuthChat", "artauth")
        pipe = ArtPipeline(settings=Settings(db_path=db.path), db=db, llm=SimpleNamespace(), sender=SimpleNamespace())
        job = ArtJob(
            job_id="art_abc1",
            chat_id=cid,
            user_id=101,
            user_name="Автор",
            raw_request="Нарисуй кота в шляпе",
            status="queued",
            reply_to_msg_id=50,
        )
        pipe.jobs.append(job)

        # Foreign non-owner attempting explicit target_job_id -> denied!
        res_foreign = pipe.attach_clarification_to_active_job(
            cid, "сделай синего", user_id=202, is_owner=False, target_job_id="art_abc1"
        )
        assert res_foreign is not None
        assert res_foreign.get("ok") is False and res_foreign.get("denied") is True
        assert job.pending_clarifications == []
        assert "синего" not in job.raw_request

        # Foreign non-owner without target_job_id -> None (never hijacks cands[-1])
        assert pipe.attach_clarification_to_active_job(cid, "угон заказа", user_id=202, is_owner=False) is None
        assert job.pending_clarifications == []

        # Unauthenticated caller (user_id=0, is_owner=False) -> denied!
        res_anon = pipe.attach_clarification_to_active_job(
            cid, "анонимная правка", user_id=0, is_owner=False, target_job_id="art_abc1"
        )
        assert res_anon is not None and res_anon.get("denied") is True

        # Dispatch path refuses foreign user cleanly
        tctx = ToolContext(
            db=db,
            llm=SimpleNamespace(),
            client=None,
            sender=SimpleNamespace(),
            memory=SimpleNamespace(),
            quotas=SimpleNamespace(),
            fish=SimpleNamespace(),
            sandbox=SimpleNamespace(),
            settings=Settings(db_path=db.path, owner_id=999),
            art=pipe,
            chat=await db.get_chat(cid),
            chat_id=cid,
            sender_id=202,
            sender_name="Чужой",
            msg_id=55,
            trigger_text="поправь заказ",
            is_owner_verified=False,
        )
        ex = ToolExecutor(tctx)
        out_foreign = await ex.execute("generate_art", {"prompt": "добавь очки", "amend_job_id": "art_abc1"})
        assert "чужой" in out_foreign.lower()
        assert job.pending_clarifications == []

        # Original author -> allowed!
        res_author = pipe.attach_clarification_to_active_job(
            cid, "добавь шарф", user_id=101, is_owner=False, target_job_id="art_abc1"
        )
        assert res_author is not None and res_author.get("ok") is True and res_author.get("folded") is True
        assert "добавь шарф" in job.raw_request

        # Owner -> allowed even on another user's job!
        res_owner = pipe.attach_clarification_to_active_job(
            cid, "и кружку кофе", user_id=999, is_owner=True, target_job_id="art_abc1"
        )
        assert res_owner is not None and res_owner.get("ok") is True and res_owner.get("folded") is True
        assert "кружку кофе" in job.raw_request
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p1_situation_cool_down_and_archive_persist_across_snapshot(tmp_path):
    db = Database(tmp_path / "sit_persist.db")
    await db.connect()
    try:
        cid = -100502
        await db.upsert_chat(cid, "SitChat", "sitchat")
        engine = MemoryEngine(db)
        await engine.ensure_schema()

        r = await engine.upsert_memory_item(
            chat_id=cid,
            family="situation",
            kind="storyline",
            title="Переезд сервера",
            slot_key="storyline:pereezd",
            statement="Переезд сервера: обсуждают перенос БД",
            salience=7,
        )
        iid = int(r["id"])

        # Cooling syncs situation_details.stage='cooling'
        rc = await engine.cool_down_item(chat_id=cid, item_id=iid, reason="test_cool")
        assert rc.get("ok") is True
        s_cool = await (await db.conn.execute(
            "SELECT m.status, s.stage FROM memory_items m JOIN situation_details s ON s.item_version_id=m.id WHERE m.id=?",
            (iid,),
        )).fetchone()
        assert s_cool[0] == "cooling" and s_cool[1] == "cooling"

        # Archiving persists across repeated publish_world_snapshot(force=True)
        ra = await engine.change_item(item_id=iid, op="archive", reason="resolved", expected_chat_id=cid)
        assert ra.get("ok") is True
        await engine.publish_world_snapshot(cid, force=True)
        await engine.publish_world_snapshot(cid, force=True)

        s_arch = await (await db.conn.execute(
            "SELECT m.status, s.stage, s.heat FROM memory_items m JOIN situation_details s ON s.item_version_id=m.id WHERE m.id=?",
            (iid,),
        )).fetchone()
        assert s_arch[0] == "archived" and s_arch[1] == "archived" and float(s_arch[2]) == 0.0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p1_afterthought_credit_replies_preserves_signs_and_delivered_text():
    recorded: list[tuple[str, int, str]] = []

    class _FakeEngine:
        async def record_verified_use(self, *, turn_id: str, item_version_id: int, use_kind: str):
            recorded.append((turn_id, item_version_id, use_kind))
            return 1

    # 1. Sign preservation: "-20" MUST NOT match "+20"
    evidence = {
        (500, 10): ("t1", "Сегодня на улице температура +20 градусов"),
        (501, 11): ("t2", "Там реально -20 градусов на улице"),
        # Delivered text ev[1] differs from fallback ev[2]: quote only in ev[2] must NOT credit!
        (502, 12): ("t3", "Ладно, закрыли тему", "Помню про секретный пароль альфа"),
    }
    parsed = {
        "used_in_reply": [
            {"reply_id": "#500", "memory_id": "M-10", "quote": "температура -20"},
            {"reply_id": "#501", "memory_id": "M-11", "quote": "реально −20 градусов"},
            {"reply_id": "#502", "memory_id": "M-12", "quote": "секретный пароль альфа"},
        ]
    }
    n = await _credit_replies(_FakeEngine(), parsed, evidence)
    assert n == 1
    assert recorded == [("t2", 11, "used_in_reply")]


@pytest.mark.asyncio
async def test_p1_vec_semantic_ram_cache_gating_and_invalidation(tmp_path):
    db = Database(tmp_path / "vec_perf.db")
    await db.connect()
    try:
        cid = -100503
        await db.upsert_chat(cid, "VecPerf", "vecperf")
        q_vec = np.zeros(EMBED_DIM, dtype=np.float32)
        q_vec[0] = 1.0
        embed_calls: list[str] = []

        class _CountingVecMem:
            llm = None
            def __init__(self):
                self._query_embed_cache: dict[str, tuple[float, np.ndarray]] = {}
            async def _get_query_vector(self, q: str):
                embed_calls.append(q)
                norm_q = " ".join(q.lower().split())
                self._query_embed_cache[norm_q] = (time.monotonic(), q_vec)
                return q_vec

        vmem = _CountingVecMem()
        engine = MemoryEngine(db, vec_mem=vmem)
        await engine.ensure_schema()

        r1 = await engine.upsert_memory_item(chat_id=cid, statement="Вася любит матча латте", family="atomic", kind="preference")
        id1 = int(r1["id"])
        v1 = np.zeros(EMBED_DIM, dtype=np.float16)
        v1[0] = np.float16(1.0)
        await db.conn.execute(
            "INSERT INTO vec_index (chat_id, thread_id, kind, ref_id, ts, author, text, dim, vec) VALUES (?,0,'memory_item',?,1,'u','t',?,?)",
            (cid, id1, EMBED_DIM, v1.tobytes()),
        )
        await db.conn.commit()
        eligible = await engine._load_eligible_items_map(cid)

        # 1. Cold query with sufficient S1 facts (>=4) -> skipped with 0 embed calls!
        hits_skip, st_skip = await engine._supplement_vec_semantic(
            cid, "свежий холодный запрос [#999] чужой хвост истории", eligible, set(), admitted_count=5
        )
        assert hits_skip == []
        assert st_skip["skipped_reason"] == "sufficient_s1"
        assert embed_calls == []

        # 2. Thin S1 (<4) runs embed on focused query (history tail stripped!) and builds RAM cache
        hits1, st1 = await engine._supplement_vec_semantic(
            cid, "что по напиткам [#999] чужой хвост истории", eligible, set(), admitted_count=1
        )
        assert len(hits1) == 1 and hits1[0][0] == id1
        assert embed_calls == ["что по напиткам"]
        assert st1["ram_hit"] is False

        # 3. Same query now cached -> runs EVEN when admitted_count >= 4 AND hits RAM matrix cache!
        hits2, st2 = await engine._supplement_vec_semantic(
            cid, "что по напиткам", eligible, set(), admitted_count=6
        )
        assert len(hits2) == 1 and hits2[0][0] == id1
        assert st2["cache_hit"] is True and st2["ram_hit"] is True

        # 4. Adding a new vector invalidates RAM cache automatically
        r2 = await engine.upsert_memory_item(chat_id=cid, statement="Петя пьёт улун", family="atomic", kind="preference")
        id2 = int(r2["id"])
        await db.conn.execute(
            "INSERT INTO vec_index (chat_id, thread_id, kind, ref_id, ts, author, text, dim, vec) VALUES (?,0,'memory_item',?,1,'u','t',?,?)",
            (cid, id2, EMBED_DIM, v1.tobytes()),
        )
        await db.conn.commit()
        eligible2 = await engine._load_eligible_items_map(cid)
        hits3, st3 = await engine._supplement_vec_semantic(
            cid, "что по напиткам", eligible2, set(), admitted_count=6
        )
        assert st3["ram_hit"] is False
        assert {h[0] for h in hits3} == {id1, id2}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p1_style_coach_custom_fast_timeout_split_and_fallback_metadata():
    calls: list[tuple[str, float]] = []

    class _FakeLLM:
        custom_base_url = "https://api.ikhdev.net/v1"
        custom_api_key = "k-custom"
        settings = SimpleNamespace(opencode_go_api_key="k-oc")

        def is_opencode_go_cooled(self) -> bool:
            return False

        async def chat_complete(self, **kw):
            calls.append((kw["model"], float(kw["timeout"])))
            if kw["model"] == "custom/glm-5.3-flash":
                raise asyncio.TimeoutError("slow primary")
            return {"content": "Подколи мягко и без штампов", "model": kw["model"]}

    res = await sc.generate_style_coach_hint(
        _FakeLLM(),
        chat_id=-100504,
        chat_title="TestChat",
        sender_name="Вася",
        trigger_text="славик че думаешь",
        recent_msgs=[],
        model="custom/glm-5.3-flash",
        timeout=15.0,
    )
    assert res["ok"] is True
    assert res["model"] == "opencode-go/glm-5.3-flash"
    assert res["fallback_used"] is True
    assert "TimeoutError" in res["primary_error"]
    assert len(calls) == 2
    assert calls[0][0] == "custom/glm-5.3-flash" and calls[0][1] <= 3.5
    assert calls[1][0] == "opencode-go/glm-5.3-flash" and calls[1][1] <= 4.3


@pytest.mark.asyncio
async def test_p1_openrouter_402_provider_wide_cooldown_blocks_single_candidate():
    llm = LLMClient(Settings(openrouter_api_key="or-live", opencode_go_api_key="oc-live"))
    post_calls: list[str] = []

    async def _fake_post(url, headers=None, json=None, timeout=None):
        post_calls.append(f"{url}|{json.get('model')}")
        req = httpx.Request("POST", url)
        if "openrouter" in url:
            return httpx.Response(402, json={"error": {"message": "Insufficient credits"}}, request=req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}},
            request=req,
        )

    llm._http.post = _fake_post  # type: ignore[assignment]
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await llm.chat_complete(
                messages=[{"role": "user", "content": "hi"}],
                model="openrouter/vendor/model-a",
                allow_fallback=False,
            )
        assert len(post_calls) == 1

        # Different OpenRouter model with allow_fallback=False must skip in 0ms with 0 network calls!
        with pytest.raises(RuntimeError, match="OpenRouter 402 cooldown"):
            await llm.chat_complete(
                messages=[{"role": "user", "content": "hi"}],
                model="openrouter/vendor/model-b",
                allow_fallback=False,
            )
        assert len(post_calls) == 1  # NO second network request!

        # Non-OpenRouter provider stays unaffected
        ok_res = await llm.chat_complete(
            messages=[{"role": "user", "content": "hi"}],
            model="opencode-go/deepseek-v4.1-flash",
            allow_fallback=False,
        )
        assert ok_res["content"] == "ok"
        assert len(post_calls) == 2
    finally:
        await llm.close()


def test_p1_permissions_allow_send_checks_telethon_send_plain():
    # Per-user banned_rights.send_plain=True (with send_messages=False) -> muted!
    p_plain = SimpleNamespace(
        is_creator=False,
        is_admin=False,
        has_left=False,
        is_banned=True,
        has_default_permissions=False,
        participant=SimpleNamespace(
            banned_rights=SimpleNamespace(send_messages=False, send_plain=True, view_messages=False, until_date=None)
        ),
    )
    assert _permissions_allow_send(p_plain) is False

    # Chat-wide default_banned_rights.send_plain=True -> muted!
    p_def = SimpleNamespace(
        is_creator=False,
        is_admin=False,
        has_left=False,
        is_banned=False,
        has_default_permissions=True,
        participant=None,
    )
    chat_plain_muted = SimpleNamespace(
        default_banned_rights=SimpleNamespace(send_messages=False, send_plain=True)
    )
    assert _permissions_allow_send(p_def, chat_plain_muted) is False

    # Unmuted chat -> allowed
    chat_open = SimpleNamespace(default_banned_rights=SimpleNamespace(send_messages=False, send_plain=False))
    assert _permissions_allow_send(p_def, chat_open) is True


@pytest.mark.asyncio
async def test_p1_mixed_control_work_blocks_quota_refund():
    mgr = SimpleNamespace(
        _jobs={"bg1": SimpleNamespace()},
        cancel_job=lambda cid, jid, **kw: {"ok": True, "status": "cancelled", "job_id": jid},
        spawn=lambda ctx, **kw: {"ok": True, "job_id": "bg2"},
    )
    ctx = ToolContext(
        db=SimpleNamespace(),
        llm=SimpleNamespace(),
        client=None,
        sender=SimpleNamespace(),
        memory=SimpleNamespace(),
        quotas=SimpleNamespace(),
        fish=SimpleNamespace(),
        sandbox=SimpleNamespace(),
        settings=Settings(owner_id=1),
        art=SimpleNamespace(),
        chat={"strict_hard_limits": 0},
        chat_id=-100505,
        sender_id=42,
        sender_name="Макс",
        msg_id=10,
        trigger_text="отмени старое и запусти новое",
        bg_tasks_enabled=True,
        bg_tasks=mgr,
    )
    await bt.execute_tool(ctx, {"action": "cancel", "job_id": "bg1"})
    assert ctx.managed_own_work is True
    assert ctx.non_control_work_in_turn is False

    await bt.execute_tool(ctx, {"action": "start", "task": "разбери чат"})
    assert ctx.non_control_work_in_turn is True


@pytest.mark.asyncio
async def test_p2_solution_kb_invalid_json_returns_parse_error(tmp_path):
    db = Database(tmp_path / "sol_parse.db")
    await db.connect()
    try:
        cid = -100506
        await db.upsert_chat(cid, "SolChat", "solchat")
        msgs = [
            {"msg_id": i, "sender_name": "Макс", "text": f"Длинное сообщение с деталями ошибки и фиксом номер {i} для проверки харвестера"}
            for i in range(1, 7)
        ]
        bad_llm = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "not valid json at all"}))
        res = await harvest_chat_solutions(db, bad_llm, chat_id=cid, recent_msgs=msgs)
        assert res.get("parse_error") is True
        assert res["added"] == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p2_perception_install_isolates_native_vec_semantic(tmp_path):
    from slavik_bot.shadow_bench.perception import install

    db = Database(tmp_path / "perc_iso.db")
    await db.connect()
    try:
        engine = MemoryEngine(db)
        bot = SimpleNamespace(_historical_shadow=True, memory_engine=engine, db=db)

        stats_full: dict = {}
        await install(bot, "full", stats_full)
        assert getattr(engine, "_disable_vec_semantic", False) is True
        assert getattr(engine, "_force_vec_semantic", False) is False

        stats_sem: dict = {}
        await install(bot, "with_vec_semantic", stats_sem)
        assert getattr(engine, "_disable_vec_semantic", True) is False
        assert getattr(engine, "_force_vec_semantic", False) is True
    finally:
        await db.close()
