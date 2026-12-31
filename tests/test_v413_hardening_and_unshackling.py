"""Comprehensive verification suite for v41.3 Hardening, Unshackling & Constitution Finish."""
from __future__ import annotations

import asyncio
import inspect
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from slavik_bot import (
    avatar_catalog,
    blood_browser,
    dm_bridge,
    persona,
    work_sources,
)
from slavik_bot.agent_loop import AgentLoop, LoopConfig, LoopHooks
from slavik_bot.batch_manifest import BatchManifest
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.harness import TurnLedger
from slavik_bot.llm import LLMClient
from slavik_bot.llm_base import consume_step_effort
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.multimodal_turn import (
    VISUAL_MAX_ACTIVE_FRAMES,
    MultimodalTurn,
    ObservationStore,
)
from slavik_bot.quotas import QuotaSnapshot
from slavik_bot.sandbox_repl import (
    BATCH_PARALLEL_MAX,
    MAX_RPC_PER_EXEC,
    MAX_RPC_PER_EXEC_OWNER,
    _ExecRPC,
)
from slavik_bot.tool_domains import _shared, chat_info, media_social, toster_archive
from slavik_bot.tool_domains.sandbox_bridge import _tts_filename
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.work_projection import render_work_facts
from slavik_bot.work_state import (
    ACTIVE_IDLE_TTL,
    ACTIVE_ITEMS_IDLE_TTL,
    WORK_TTL,
    WorkScope,
    WorkState,
    plan_live,
)
from slavik_bot.work_store import WorkStore


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "v413.db")
    await d.connect()
    await MemoryEngine(d).ensure_schema()
    yield d
    await d.close()


# --- P0-1 & P1-9: Raw error body for cooldown classification + route-scoped flags ---


@pytest.mark.asyncio
async def test_p0_1_raw_error_triggers_cooldown_on_responses_and_multimodal():
    settings = Settings()
    llm = LLMClient(settings)
    llm.configure_custom_provider("https://custom.example/v1", "sk-test", "gemini-4-neon,gpt-6.3-astra")
    marked = []
    orig_mark = llm._mark_model_cooldown

    def spy_mark(mdl_spec, status_code, body_text=""):
        marked.append((mdl_spec, status_code, body_text))
        return orig_mark(mdl_spec, status_code, body_text)

    llm._mark_model_cooldown = spy_mark

    async def fake_post(url, *, headers=None, json=None, timeout=None):
        req = httpx.Request("POST", url)
        if "responses" in url:
            return httpx.Response(
                429,
                request=req,
                text='{"error":{"type":"usage_limit_reached","resets_in_seconds":420}}',
            )
        return httpx.Response(
            403,
            request=req,
            text='{"error":{"code":"group_denied","message":"model not available for this group"}}',
        )

    llm._provider_post = fake_post
    try:
        # 1) /v1/responses Terra 429 quota body must reach _mark_model_cooldown intact
        turn = MultimodalTurn(ObservationStore())
        with pytest.raises(Exception):
            await llm.chat_complete(
                [{"role": "user", "content": "hi"}],
                model="gpt-6.1-terra",
                allow_fallback=False,
                use_responses=True,
                multimodal_turn=turn,
            )
        assert any(
            spec == "gpt-6.1-terra" and code == 429 and "usage_limit_reached" in body
            for spec, code, body in marked
        )

        # 2) Multimodal custom/gemini-4-neon 403 group_denied must reach _mark_model_cooldown intact
        marked.clear()
        llm._ihkdev_aup_risk_reason = AsyncMock(return_value="")
        mm_msgs = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
                ],
            }
        ]
        with pytest.raises(Exception):
            await llm.chat_complete(
                mm_msgs,
                model="custom/gemini-4-neon",
                allow_fallback=False,
                multimodal_turn=MultimodalTurn(ObservationStore()),
            )
        assert any(
            spec == "custom/gemini-4-neon" and code == 403 and "group_denied" in body
            for spec, code, body in marked
        )
        assert llm._cooldown_remaining("custom/gemini-4-neon") >= 1500
    finally:
        await llm.close()


def test_p1_9_provider_scoped_responses_and_cache_key_flags():
    turn = MultimodalTurn(ObservationStore())
    r1 = ("https://proxy1.example/v1", "gpt-6.1-terra")
    r2 = ("https://proxy2.example/v1", "gpt-6.3-astra")
    turn.disable_responses(r1)
    assert turn.is_responses_disabled(r1) is True
    assert turn.is_responses_disabled(r2) is False
    assert turn.responses_disabled is True  # backward-compatible property

    turn.disable_cache_key(r1)
    assert turn.is_cache_key_disabled(r1) is True
    assert turn.is_cache_key_disabled(r2) is False


# --- P0-2: Symlink ancestor path support in work_sources ---


def test_p0_2_work_sources_regular_file_and_remove_through_symlink_ancestor(tmp_path):
    real_base = tmp_path / "var_home" / "sandbox"
    ws = real_base / "chat_123"
    ws.mkdir(parents=True)
    f = ws / "clip.ogg"
    f.write_bytes(b"hello-audio")

    link_base = tmp_path / "home_link"
    link_base.symlink_to(tmp_path / "var_home")
    via_link_ws = link_base / "sandbox" / "chat_123"

    digest, size = work_sources.fingerprint(via_link_ws, "/workspace/clip.ogg")
    assert size == len(b"hello-audio")

    # Symlink INSIDE workspace must still be rejected!
    evil = ws / "evil.ogg"
    evil.symlink_to(f)
    with pytest.raises((OSError, ValueError)):
        work_sources.fingerprint(via_link_ws, "/workspace/evil.ogg")

    errors = work_sources.remove_files(
        [(str(via_link_ws), "/workspace/clip.ogg", digest)],
        sandbox_root=link_base / "sandbox",
    )
    assert errors == 0
    assert not f.exists()


# --- P0-4: dm_bridge ignores non-downloadable Telegram media ---


def test_p0_4_dm_bridge_non_downloadable_media_types():
    class MessageMediaWebPage:
        pass

    class MessageMediaPoll:
        pass

    class MessageMediaPhoto:
        pass

    assert dm_bridge._has_downloadable_media(SimpleNamespace(media=MessageMediaWebPage())) is False
    assert dm_bridge._has_downloadable_media(SimpleNamespace(media=MessageMediaPoll())) is False
    assert dm_bridge._has_downloadable_media(SimpleNamespace(media=MessageMediaPhoto())) is True
    assert dm_bridge._has_downloadable_media(SimpleNamespace(photo=object())) is True


# --- P0-5: Independent visual frame eviction in MultimodalTurn ---


def test_p0_5_multimodal_turn_evicts_old_visual_frames_under_low_text():
    from PIL import Image
    import io

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (20, 120, 200)).save(buf, format="PNG")
    raw = buf.getvalue()

    store = ObservationStore()
    turn = MultimodalTurn(store)
    # Add more than VISUAL_MAX_ACTIVE_FRAMES across 4 rounds with tiny text
    pinned_id = ""
    for r in range(VISUAL_MAX_ACTIVE_FRAMES + 2):
        fr = store._register(
            (raw, "image/png", (64, 64)),
            f"msg:#{r + 1}",
            call_id=f"c{r}",
            round_index=r,
            pinned=(r == 0),
        )
        if r == 0:
            pinned_id = fr.observation_id
        turn.add_tool(f"c{r}", r, (fr,))

    # Pinned frame 0 must survive; old unpinned frame (r=1) must be evicted; last 2 rounds survive
    assert store.get(pinned_id).evicted is False
    assert turn.observations["c1"][0].evicted is True
    last_cid = f"c{VISUAL_MAX_ACTIVE_FRAMES + 1}"
    assert turn.observations[last_cid][0].evicted is False


# --- P0-6: Idempotent, collision-free _tts_filename ---


def test_p0_6_tts_filename_idempotent_and_collision_free():
    a = "a" * 76 + "x.ogg"
    b = "a" * 76 + "y.ogg"
    fa1 = _tts_filename(a, workspace_only=True, project=True)
    fb1 = _tts_filename(b, workspace_only=True, project=True)
    assert fa1 != fb1
    assert fa1.startswith("tmp_") and fa1.endswith(".ogg") and len(fa1) <= 80
    assert fb1.startswith("tmp_") and fb1.endswith(".ogg") and len(fb1) <= 80
    # Strict idempotency on second pass
    assert _tts_filename(fa1, workspace_only=True, project=True) == fa1
    assert _tts_filename(fb1, workspace_only=True, project=True) == fb1
    # Dotfile idempotency
    dot1 = _tts_filename(".hidden", workspace_only=True, project=True)
    assert dot1 == ".hidden.ogg"
    assert _tts_filename(dot1, workspace_only=True, project=True) == dot1


# --- P1-2: DM resume_effort uses per-chat message count ---


def test_p1_2_dm_resume_effort_per_chat_count_ignores_global_msg_id_gap():
    scope = WorkScope(555, 0, 555)
    ws = WorkState(scope)
    ws.plans["W-1"] = {
        "plan_id": "W-1",
        "revision": 1,
        "state": "awaiting_confirmation",
        "actor_id": 555,
        "proposal_msg_id": 100,
        "resume_effort": "high",
        "updated_at": time.time() - 30,
        "expires_at": time.time() + WORK_TTL,
    }
    # Global MTProto msg_id jumped by 50 (messages in other chats), but only 1 message in THIS DM
    ctx_near = SimpleNamespace(
        chat_id=555, thread_id=0, sender_id=555, is_dm=True, msg_id=150, reply_to_id=None,
        work_state=ws, dm_msgs_since_proposal={100: 1},
    )
    assert consume_step_effort(ctx_near, "auto", 0, allow_resume=True) == "high"

    # 6 messages in THIS DM -> beyond window
    ctx_far = SimpleNamespace(
        chat_id=555, thread_id=0, sender_id=555, is_dm=True, msg_id=156, reply_to_id=None,
        work_state=ws, dm_msgs_since_proposal={100: 6},
    )
    assert consume_step_effort(ctx_far, "auto", 0, allow_resume=True) == "medium"


# --- P1-3: Delegated plan protection, implicit worker close, differentiated TTL, 4000 projection ---


@pytest.mark.asyncio
async def test_p1_3_delegated_plan_guard_and_ttl_and_projection(db):
    scope = WorkScope(-100, 0, 77)
    fg_ctx = SimpleNamespace(
        db=db, chat_id=-100, thread_id=0, sender_id=77, turn_id="t1", msg_id=10,
        work_state=None, project_runtime=None, work_origins=set(),
    )
    store = WorkStore(db, scope)

    # 1) Active plan WITH items gets 3600s TTL; empty active plan gets 900s TTL
    p_empty = await store.save(fg_ctx, {"action": "create", "goal": "Пустой план"})
    p_items = await store.save(
        fg_ctx,
        {"action": "create", "goal": "План с пунктами", "items": [{"id": "1", "title": "Шаг 1"}]},
    )
    assert p_empty["expires_at"] - p_empty["updated_at"] == pytest.approx(ACTIVE_IDLE_TTL, abs=1.0)
    assert p_items["expires_at"] - p_items["updated_at"] == pytest.approx(ACTIVE_ITEMS_IDLE_TTL, abs=1.0)
    now = time.time()
    assert plan_live({**p_empty, "updated_at": now - 1500, "expires_at": now + 100}, now) is False
    assert plan_live({**p_items, "updated_at": now - 1500, "expires_at": now + 100}, now) is True

    # 2) Delegated plan cannot be overwritten by foreground turn even without project_id
    p_del = await store.save(fg_ctx, {"action": "create", "state": "delegated", "goal": "Фон"})
    with pytest.raises(ValueError, match="plan_delegated"):
        await store.save(fg_ctx, {"action": "update", "plan_id": p_del["plan_id"], "expected_revision": 1, "goal": "Перезапись"})

    # 3) Worker runtime with matching project_id can implicitly close its delegated plan and keep sticky effort
    await db.conn.execute("UPDATE work_plans SET project_id=? WHERE plan_id=?", ("proj-1", p_del["plan_id"]))
    await db.conn.commit()
    fake_store = SimpleNamespace(_cas=AsyncMock(return_value=True))
    runtime = SimpleNamespace(fence=SimpleNamespace(project_id="proj-1"), store=fake_store, facts={})
    wk_ctx = SimpleNamespace(
        db=db, chat_id=-100, thread_id=0, sender_id=77, turn_id="t2", msg_id=11,
        work_state=WorkState(scope), project_runtime=runtime, work_origins=set(),
    )
    closed = await store.save(wk_ctx, {"action": "close", "state": "completed"})
    assert closed["plan_id"] == p_del["plan_id"] and closed["state"] == "completed"
    assert runtime.facts["work_revision"] == closed["revision"]

    # 4) render_work_facts keeps BatchManifest summary visible even when compact text exceeds 4000 chars
    ws = WorkState(scope)
    ws.plans["W-big"] = {
        "plan_id": "W-big", "revision": 2, "state": "active", "goal": "Большой план",
        "proposal_msg_id": None, "created_at": now, "updated_at": now, "expires_at": now + 3600,
        "items": [{"id": str(i), "status": "pending", "title": f"Длинный пункт номер {i} " + "x" * 60} for i in range(60)],
    }
    ws.batches["B-tail"] = {
        "batch_id": "B-tail", "plan_id": "", "revision": 1, "updated_at": now,
        "completed": 10, "expected": 12, "failed": [], "missing_indices": [11, 12],
        "verified_files": 10, "missing_file_count": 0, "checked_at": now,
    }
    rendered = render_work_facts(ws, scope, detail="compact")
    assert "B-tail v1: completed=10/12" in rendered
    assert len(rendered) > 2200


# --- P1-4: BatchManifest.record_many partial update ---


def test_p1_4_batch_manifest_record_many_preserves_outputs_and_metrics():
    bm = BatchManifest.create("Ноты", ["n1"])
    bm.record_many([{"item_id": "n1", "status": "completed", "output_refs": ["/workspace/n1.wav"], "metrics": {"hz": 440.0}}])
    # Second update omits output_refs & metrics -> must NOT wipe them
    bm.record_many([{"item_id": "n1", "status": "failed", "error_code": "clip_warning"}])
    row = bm.items[0]
    assert row["output_refs"] == ["/workspace/n1.wav"]
    assert row["metrics"] == {"hz": 440.0}
    assert row["error_code"] == "clip_warning"


# --- P1-5: chat_info(self) reads bg_tasks._jobs and per-chat reasoning_effort ---


@pytest.mark.asyncio
async def test_p1_5_chat_info_self_reads_bg_jobs_and_chat_effort(db):
    await db.upsert_chat(-200, "Test")
    await db.set_setting("reasoning_effort", "medium")
    job = SimpleNamespace(job_id="j-live", chat_id=-200, status="running", focus="audio", current_tool="python_repl")
    bg_mgr = SimpleNamespace(_jobs={"j-live": job})
    ctx = SimpleNamespace(
        db=db, chat={"chat_id": -200, "title": "Test", "reasoning_effort": "high"},
        chat_id=-200, sender_id=10, is_dm=False, is_owner=True, settings=Settings(),
        llm=None, bg_tasks=bg_mgr, art=None, quotas=None, client=None,
    )
    ex = SimpleNamespace(ctx=ctx)
    raw = await chat_info.exec_chat_info(ex, action="self")
    data = json.loads(raw)
    assert data["active_ops"]["background_tasks_count"] == 1
    assert data["active_ops"]["background_tasks"][0]["job_id"] == "j-live"
    assert data["models"]["reasoning_effort"] == "high"


# --- P1-6 & P1-7: Isolated nested ledger & unguarded ledger + python_repl handle ---


def test_p1_6_and_p1_7_nested_ledger_isolation_and_python_repl_handle():
    parent_ledger = TurnLedger()
    ctx = SimpleNamespace(ledger=parent_ledger, tool_cache={})
    nested = MultimodalTurn(ObservationStore())
    nested.bind_context(ctx, {"allow_native_vision": 0}, "gpt-6.1-terra", isolate_ledger=True)
    assert ctx.ledger is not parent_ledger
    ctx.ledger.res_handles["res#1"] = "python_repl"
    nested.close()
    assert ctx.ledger is parent_ledger
    assert "res#1" not in parent_ledger.res_handles

    # AgentLoop._commit must not crash when ctx.ledger is None, and must append handle on truncated python_repl
    ctx_no_ledger = SimpleNamespace(ledger=None, tool_results={})
    loop = AgentLoop(
        None, None, None, [], ctx_no_ledger, {},
        LoopConfig(store_over=100),
    )
    fake_call = SimpleNamespace(
        id="tc1", name="python_repl", args={"code": "print('x')"}, raw_args="{}",
        signature="s1", duplicate=False, ok=True, status="completed",
        display="STDOUT:\nshort", raw="STDOUT:\n" + "z" * 400,
        observations=(), handle="", ms=10,
    )
    hooks = LoopHooks(prepare=lambda _c: None, timeout=lambda _c: 10.0, failure=lambda _c, _e: "err", suffix=lambda _c: "")
    loop._commit(1, {}, [fake_call], hooks)
    assert fake_call.handle == "res#1"
    assert "res#1" in fake_call.display


# --- P1-8: Mask fallback safety & primary 503 priority over Muse CapacityExceeded ---


@pytest.mark.asyncio
async def test_p1_8_mask_skips_unsupported_fallback_models(monkeypatch):
    import io
    from PIL import Image
    from slavik_bot import llm as llm_mod

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (10, 40, 80)).save(buf, format="PNG")
    base = buf.getvalue()
    m_im = Image.new("RGBA", (64, 64), (255, 255, 255, 255))
    for x in range(10, 40):
        for y in range(10, 40):
            m_im.putpixel((x, y), (0, 0, 0, 0))
    mbuf = io.BytesIO()
    m_im.save(mbuf, format="PNG")
    mask = mbuf.getvalue()

    settings = Settings(cliproxy_base_url="http://localhost:8317/v1")
    client = LLMClient(settings)
    muse_called = False

    async def fake_muse(*a, **kw):
        nonlocal muse_called
        muse_called = True
        return base, "muse/test"

    client._generate_image_muse = fake_muse
    monkeypatch.setattr(llm_mod, "FALLBACK_REF_IMAGE_MODELS", ("muse/image-1",))

    async def fail_503(req):
        return httpx.Response(503, text="service unavailable")

    await client._http.aclose()
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(fail_503))
    meta = {}
    try:
        with pytest.raises(RuntimeError):
            await client.generate_image(
                "change sky",
                ref_images=[(base, "image/png")],
                model="gpt-image-2.6",
                edit_mode=True,
                mask_bytes=mask,
                meta_out=meta,
            )
        assert muse_called is False
        assert "muse/image-1" in meta.get("mask_skipped_models", [])
    finally:
        await client.close()


# --- P1-10: forget_user cleans project_handoffs by actor_id & scopes dm_turns ---


@pytest.mark.asyncio
async def test_p1_10_forget_user_cleans_orphan_handoffs_and_scopes_dm_turns(db):
    eng = MemoryEngine(db)
    await db.conn.execute(
        """INSERT INTO project_handoffs(transfer_id, project_id, chat_id, topic_id, actor_id, plan_id, plan_revision, origin_turn_id, state, manifest_json, created_at, committed_at)
           VALUES('H-1', 'P-1', -300, 0, 888, 'W-expired', 1, 't1', 'committed', '{}', 1.0, 1.0)"""
    )
    await db.conn.execute(
        """INSERT INTO dm_turns(target_uid, root_key, state, started_at)
           VALUES(888, '-300:1', 'sent', 1.0)"""
    )
    await db.conn.commit()

    # Group-scoped forget_user must remove orphan handoff in -300 and dm_turns for target_uid
    await eng.forget_user(chat_id=-300, user_id=888, all_chats=False)
    h_rows = await db.conn.execute_fetchall("SELECT * FROM project_handoffs WHERE transfer_id='H-1'")
    d_rows = await db.conn.execute_fetchall("SELECT * FROM dm_turns WHERE target_uid=888")
    assert len(h_rows) == 0
    assert len(d_rows) == 0


# --- P1-11: Blood Browser fixes ---


@pytest.mark.asyncio
async def test_p1_11_blood_browser_cancel_stealth_and_relative_links(monkeypatch):
    # 1) CancelledError propagates out of render_markdown_batch
    async def cancel_render(*a, **kw):
        raise asyncio.CancelledError()

    monkeypatch.setattr(blood_browser, "render_markdown", cancel_render)
    with pytest.raises(asyncio.CancelledError):
        await blood_browser.render_markdown_batch(["https://example.com"])

    # 2) needs_stealth_fallback preserved on failed items
    async def blocked_render(url, **kw):
        return {"url": url, "requested_url": url, "ok": False, "error": "waf_challenge", "needs_stealth_fallback": True}

    monkeypatch.setattr(blood_browser, "render_markdown", blocked_render)
    batch = await blood_browser.render_markdown_batch(["https://example.com/a"])
    assert batch["failed"][0]["needs_stealth_fallback"] is True

    # 3) extract_links resolves relative href and allows example.com -> www.example.com redirect
    async def fake_job(kind, url, **kw):
        return {
            "url": "https://www.example.com/start",
            "links": [
                {"href": "/docs/page1", "text": "Docs"},
                {"href": "https://www.example.com/about#top"},
                {"href": "https://other.org/nope"},
                {"href": "javascript:void(0)"},
            ],
        }

    monkeypatch.setattr(blood_browser, "_job", fake_job)
    res = await blood_browser.extract_links("https://example.com/start", same_host_only=True)
    assert res["ok"] is True
    assert "https://www.example.com/docs/page1" in res["urls"]
    assert "https://www.example.com/about" in res["urls"]
    assert "https://other.org/nope" not in res["urls"]
    assert _shared.WEB_READ_TOP_MAX == 10 and _shared.WEB_EXTRACT_MAX_CHARS == 12000


# --- Over-restrictions, P2s & Constitution Purity ---


@pytest.mark.asyncio
async def test_unshackling_p2s_and_constitution_purity():
    # RPC owner limit & batch concurrency 10
    assert MAX_RPC_PER_EXEC == 80
    assert MAX_RPC_PER_EXEC_OWNER == 160
    assert BATCH_PARALLEL_MAX == 10
    rpc_owner = _ExecRPC(AsyncMock(return_value={"ok": True}), time.monotonic() + 30, rpc_limit=MAX_RPC_PER_EXEC_OWNER)
    for _ in range(85):
        r = await rpc_owner.invoke("chat_sql", {})
        assert r["ok"] is True

    # AvatarCatalog wraps ValueError/LookupError -> AvatarUnavailable
    async def bad_resolver(user, strict_identity=True):
        raise LookupError("not found")

    cat = avatar_catalog.AvatarCatalog(client=MagicMock(), scope_chat_id=-1, resolver=bad_resolver)
    with pytest.raises(avatar_catalog.AvatarUnavailable):
        await cat.identity("@ghost")

    # QuotaSnapshot hide_owner keeps full schema without structural tell
    snap = QuotaSnapshot.__new__(QuotaSnapshot)
    snap.__dict__.update(
        day="2026-12-31", tier="standard", effective_tier="standard", dynamic_active=False,
        is_owner_unlimited=True, is_dm=True, expires_at=0.0,
        msg_used=1, msg_cap=100, msg_remaining=99,
        w5h_used=1, w5h_cap=30, w5h_remaining=29,
        art_used=0, art_cap=5, art_remaining=5,
        music_used=0, music_cap=2, music_remaining=2, allow_music=True,
    )
    pub = snap.to_public_dict(hide_owner=True)
    assert "unlimited" not in pub["user"]
    for k in ("msg", "window_5h", "art", "music"):
        assert k in pub["user"]

    # tempfile imported in media_social
    assert hasattr(media_social, "tempfile")

    # Constitution purity: old chat-specific/imperative strings gone & budgets green
    assert "колобков чата" not in toster_archive.TOOL_SCHEMA["function"]["description"]
    assert "сначала точно опознай всех персонажей (каталог `media_vault looks`)" not in persona.AUTONOMOUS_SKILLS_RULES
    base_sys = persona.build_static_system_prompt(persona.DEFAULT_PERSONAS[0], {"allow_nsfw": 1}, [])
    assert len(base_sys) <= 15678
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) <= 30464


# --- v41.4: Diligence, Step>=1 Auto High Effort & Non-Empty chat_search Coverage Facts ---


def test_v414_auto_effort_elevates_after_tool_history_and_honors_explicit_plan():
    from slavik_bot.llm_base import choose_step_effort
    from slavik_bot.tool_domains.schemas import WORK_PLAN

    # Casual step=0 chat stays snappy "medium"
    assert choose_step_effort("auto", step=0, has_tool_history=False) == "medium"
    # Once AI invokes tools (step>=1 + has_tool_history=True), "auto" elevates to "high"
    assert choose_step_effort("auto", step=1, has_tool_history=True) == "high"
    # Explicit work_plan effort ("low") still wins over auto step>=1 elevation
    assert choose_step_effort("auto", step=1, next_reasoning_effort="low", has_tool_history=True) == "low"
    # Fixed override ("medium") is strictly respected
    assert choose_step_effort("medium", step=1, has_tool_history=True) == "medium"
    # Schemas expose full arsenal accurately
    ws = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "web_search")
    assert ws["function"]["parameters"]["properties"]["read_top"]["maximum"] == 10
    hs = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "hybrid_search")
    assert "смысл" in hs["function"]["description"].lower()
    assert "next_reasoning_effort='high'" in WORK_PLAN["function"]["description"]


@pytest.mark.asyncio
async def test_v414_non_empty_chat_search_exposes_cache_coverage_facts(db):
    cid = -1001953788663
    await db.upsert_chat(cid, "Мафия от Светы")
    await db.save_message(
        chat_id=cid, msg_id=315449, sender_id=1, sender_name="User1", sender_username="u1",
        reply_to_msg_id=None, text="первое в кэше", media_type="", media_desc="", is_bot=False, ts=1000.0,
    )
    await db.save_message(
        chat_id=cid, msg_id=333080, sender_id=2, sender_name="Drang", sender_username="drang",
        reply_to_msg_id=None, text="Очередной кросспол", media_type="", media_desc="", is_bot=False, ts=2000.0,
    )
    ctx = ToolContext(
        client=None, db=db, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None, sandbox=None,
        settings=Settings(owner_id=10), chat={"chat_id": cid, "title": "Мафия от Светы", "allow_tg_links": 0},
        chat_id=cid, msg_id=333164, sender_id=10, sender_name="Embro", sender_username="Embir1",
        is_dm=False,
    )
    ex = ToolExecutor(ctx)
    out = await ex.execute("chat_search", {"query": "кросспол"})
    assert "Охват: локальный кэш SQLite #315449..#333080" in out
    assert "#1..#315448 не в локальном кэше" in out
    assert "буквальный поиск" in out
