"""v40.0 Wave 4 tests: native vision in worker/finalizer/video_director, R- journal & DM scope,
project_store.attach_sources + checkpoint v2, interactive render_preview actions,
chat_info(action='self'), unified evaluate_quota(), check_my_quota(view='user'|'chat'|'roster'),
and /слподписки alignment.
"""
from __future__ import annotations

import base64
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot import flight
from slavik_bot.background_tasks import BackgroundTaskJob, BackgroundTaskManager, slavik_finalize_work_reply
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.maintenance import forget_user
from slavik_bot.multimodal_turn import MultimodalTurn, ObservationStore, observe
from slavik_bot.project_store import ProjectStore, checkpoint_json
from slavik_bot.quotas import QuotaManager, TIER_SPECS
from slavik_bot.sandbox_project import ProjectCheckMixin
from slavik_bot.sandbox_repl import SandboxManager, scope_for
from slavik_bot.sandbox_video_helpers import SandboxVideoHelpersMixin
from slavik_bot.search_notebook import RESEARCH_TOOLS, research_history, research_step
from slavik_bot.tool_domains.sandbox_bridge import validate_preview_actions
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from slavik_bot.video_director import run_video_director

CID = -1004040404
OTHER_CID = -1009998887


def make_png(color="green", size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


@pytest.fixture
async def db(tmp_path):
    database = Database(tmp_path / "wave4.db")
    await database.connect()
    try:
        await database.upsert_chat(CID, "Wave4 Group", "", "supergroup")
        await database.upsert_chat(OTHER_CID, "Other Group", "", "supergroup")
        yield database
    finally:
        await database.close()


def test_wave4_schema_budget_and_params():
    assert len(TOOL_SCHEMAS) == 56
    total_chars = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert total_chars < 30_850, f"TOOL_SCHEMAS exceeded budget: {total_chars}"
    by_name = {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in TOOL_SCHEMAS}
    assert "self" in by_name["chat_info"]["action"]["enum"]
    assert set(by_name["check_my_quota"]["view"]["enum"]) == {"user", "chat", "roster"}
    assert {"target_user", "view", "cursor", "limit"} <= by_name["check_my_quota"].keys()


def test_flight_private_payload_no_false_positives():
    # Legitimate technical strings must NEVER be falsely redacted
    for safe in (
        'status="ok", action="search", width=1280',
        "Build a Python base64 encoder/decoder utility",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=share",
        "sha256=" + "a" * 64,
    ):
        assert not flight.contains_private_payload(safe), f"false positive on: {safe}"
        assert flight.fact_text(safe) == safe

    # Real private/binary payloads MUST be detected
    png_b64 = base64.b64encode(make_png()).decode("ascii")
    for secret in (
        f"data:image/png;base64,{png_b64}",
        '{"encrypted_content":"abc"}',
        png_b64,
        "A" * 40 + "a" * 40 + "0123456789+/" * 5,
    ):
        assert flight.contains_private_payload(secret), f"missed payload: {secret[:40]}"
        assert flight.fact_text(secret) == "[redacted]"


async def test_project_store_attach_sources_and_checkpoint_v2(db):
    store = ProjectStore(db)
    await db.save_message(CID, 10, 101, "Alice", "alice", None, "start")
    await db.save_message(CID, 20, 202, "Bob", "bob", None, "discovered later")
    await db.conn.execute(
        "INSERT INTO memory_source_state(chat_id,msg_id,speaker_user_id,content_rev,availability,updated_at) VALUES(?,?,?,?,?,?)",
        (CID, 30, 303, 1, "erased", time.time()),
    )
    await db.conn.commit()

    pid = await store.create_run(CID, 101, trigger_msg_id=10)
    fence = await store.acquire_lease(pid, "worker-1", lease_sec=120.0)
    assert fence is not None

    # Dynamically attach a newly discovered participant & message
    assert await store.attach_sources(fence, subjects=[404], origins=[(CID, 20, 0)])
    row = await store.get(pid)
    scope = json.loads(row["privacy_scope_json"])
    assert {"101", "202", "404"} <= set(scope["subjects"].keys())
    assert [CID, 20, 1] in scope["origins"]

    # Erased origin must be rejected cleanly
    with pytest.raises(ValueError, match="Erased project source"):
        await store.attach_sources(fence, origins=[(CID, 30, 0)])

    # Checkpoint v2 accepts visual/research refs and rejects private payloads & authority keys
    cp = json.loads(checkpoint_json({
        "goal": 'Fix base64 helper with status="ok"',
        "research_ref": "R-10",
        "visual_refs": [{"ref": "img#1", "source": "ws:/workspace/preview.png"}],
        "selected_artifacts": ["/workspace/app.zip"],
        "visual_facts": [{"label": "hero", "overflow_x": False}],
    }))
    assert cp["version"] == 3
    assert cp["research_ref"] == "R-10"
    assert await store.commit_checkpoint(fence, {
        "goal": "ok",
        "research_ref": "R-10",
        "visual_refs": [{"ref": "img#1", "source": "ws:/workspace/a.png"}],
        "selected_artifacts": ["/workspace/a.png"],
    })

    for bad_facts in (
        {"goal": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="},
        {"goal": "encrypted_content leak"},
        {"visual_facts": [{"is_owner": True}]},
    ):
        with pytest.raises(ValueError):
            checkpoint_json(bad_facts)

    # Bump epoch of dynamically attached user 404 -> delivery_intent MUST refuse!
    await db.conn.execute(
        "INSERT OR REPLACE INTO memory_epochs(user_id,chat_id,epoch,updated_at) VALUES(404,?,1,?)",
        (CID, time.time()),
    )
    await db.conn.commit()
    assert not await store.delivery_intent(fence, "final-1", "prepared")


async def test_research_journal_visual_steps_dm_isolation_and_forget(db):
    assert {"chat_inspect_image", "web_inspect_image", "reverse_image_search", "find_chat_references", "browser", "python_repl"} <= RESEARCH_TOOLS

    dm1_ctx = SimpleNamespace(db=db, chat_id=501, thread_id=0, sender_id=501, is_dm=True, msg_id=10, research_id=0, trigger_text="Check crop")
    dm2_ctx = SimpleNamespace(db=db, chat_id=502, thread_id=0, sender_id=502, is_dm=True, msg_id=11, research_id=0, trigger_text="Other DM")
    grp_ctx = SimpleNamespace(db=db, chat_id=CID, thread_id=0, sender_id=501, is_dm=False, msg_id=12, research_id=0, trigger_text="Group riddle")

    info = await research_step(
        dm1_ctx,
        "chat_inspect_image",
        {"message_id": 77},
        '{"ref":"img#1","source":"msg:#77","status":"ok"}',
        "completed",
        kind="observation",
        visual_refs=["avatar:@alice/2"],
        artifacts=["/workspace/crop.png"],
    )
    assert info.startswith("R-10")

    hist_dm1 = await research_history(dm1_ctx, ref="R-10")
    assert len(hist_dm1["steps"]) == 1
    data = hist_dm1["steps"][0]["data"]
    assert data["kind"] == "observation"
    assert "img#1" in data["visual_refs"] and "avatar:@alice/2" in data["visual_refs"]
    assert data["artifacts"] == ["/workspace/crop.png"]

    # Other DM and Group MUST NOT see dm1's private R-10 steps
    assert (await research_history(dm2_ctx, ref="R-10"))["steps"] == []
    assert (await research_history(grp_ctx, ref="R-10"))["steps"] == []

    # forget_user clears research_steps for that actor
    engine = MemoryEngine(db)
    await engine.ensure_schema()
    await engine.forget_user(chat_id=501, user_id=501, all_chats=True)
    assert (await research_history(dm1_ctx, ref="R-10"))["steps"] == []


def test_interactive_render_preview_validation_and_observe(tmp_path):
    valid = validate_preview_actions([
        {"type": "click", "selector": "#start"},
        {"type": "fill", "selector": "input[name=q]", "value": "slavik"},
        {"type": "press", "key": "Enter"},
        {"type": "scroll", "y": 500},
        {"type": "wait_ms", "ms": 99999},
    ])
    assert len(valid) == 5
    assert valid[3] == {"type": "scroll", "x": 0, "y": 500}
    assert valid[4]["ms"] == 3000  # clamped

    for bad in (
        [{"type": "eval", "code": "alert(1)"}],
        [{"type": "click", "x": float("nan"), "y": 1}],
        [{"type": "fill", "selector": "#a", "value": "x" * 2001}],
        [{"type": "click", "selector": "#a"}] * 16,
    ):
        with pytest.raises(ValueError):
            validate_preview_actions(bad)

    (tmp_path / "app.html").write_text("<html><body><button id='go'>Go</button></body></html>", encoding="utf-8")
    rpc_calls = []

    class _FakeProj(ProjectCheckMixin):
        @staticmethod
        def _workspace_dir() -> Path:
            return tmp_path

        def _rpc_invoke(self, method: str, **kwargs):
            rpc_calls.append((method, kwargs))
            if method == "render_html_browser":
                out_p = tmp_path / kwargs["output"]
                out_p.write_bytes(make_png("blue", (320, 200)))
                return {
                    "ok": True, "width": 320, "height": 200, "bytes": out_p.stat().st_size,
                    "renderer": "camoufox", "js_executed": True,
                    "action_results": [{"index": 0, "type": "click", "ok": True, "error": ""}],
                }
            if method == "look":
                return {"ref": "img#1", "source": "ws:" + kwargs["path"], "size": [320, 200]}
            raise AssertionError(method)

    res = _FakeProj().render_preview(
        "/workspace/app.html",
        actions=[{"type": "click", "selector": "#go"}],
        observe=True,
    )
    assert res["ok"] and res["js_executed"]
    assert res["action_results"][0]["ok"] is True
    assert res["observation"]["ref"] == "img#1"
    assert rpc_calls[0][0] == "render_html_browser"
    assert rpc_calls[0][1]["actions"] == [{"type": "click", "selector": "#go"}]
    assert rpc_calls[1][0] == "look"


async def test_video_director_multimodal_isolation_and_observe_helpers(db, tmp_path):
    # 1. Verify extract_frames(..., observe=True) and kimo_call(..., observe=True) call look()
    looked = []

    class _FakeVideoSDK(SandboxVideoHelpersMixin):
        def _ws_resolve(self, p: str) -> Path:
            s = str(p)
            return Path(s) if s.startswith(str(tmp_path)) else (tmp_path / Path(s).name)

        def probe_media(self, p):
            return {"ok": True, "duration": 4.0, "width": 64, "height": 64}

        def ffmpeg_run(self, args, timeout=20):
            # >150 bytes JPEG/PNG so extract_frames size guard accepts it
            buf = io.BytesIO()
            Image.effect_noise((64, 64), 30).convert("RGB").save(buf, "JPEG", quality=92)
            Path(args[-1]).write_bytes(buf.getvalue())
            return {"ok": True}

        def _rpc_invoke(self, method: str, **kwargs):
            if method == "kimo_call":
                return {"ok": True, "saved_frames": ["/workspace/tmp_kimo_frame_1.png"]}
            if method == "look":
                looked.append(kwargs["path"])
                return {"ref": f"img#{len(looked)}", "source": f"ws:{kwargs['path']}"}
            raise AssertionError(method)

    (tmp_path / "clip.mp4").write_bytes(b"fake-mp4")
    sdk = _FakeVideoSDK()
    ef = sdk.extract_frames("/workspace/clip.mp4", timestamps=[0.5], out_dir=str(tmp_path / "fr"), contact_sheet=False, observe=True)
    assert ef["ok"] and ef["observation"]["ref"] == "img#1"
    kc = sdk.kimo_call("render_frame", observe=True)
    assert kc["observation"]["ref"] == "img#2"
    assert looked[-1] == "/workspace/tmp_kimo_frame_1.png"

    # 2. Verify run_video_director uses isolated MultimodalTurn and restores parent store
    parent_store = ObservationStore()
    seen_multimodal = []

    async def fake_chat_complete(messages, **kwargs):
        assert kwargs.get("use_responses") is True
        seen_multimodal.append(kwargs.get("multimodal_turn"))
        return {"content": "Смонтировал ролик.", "tool_calls": [], "raw_message": {"role": "assistant", "content": "Смонтировал ролик."}}

    ctx = ToolContext(
        db=db, settings=Settings(db_path=db.path, owner_id=1), client=None, memory=None, sandbox=None,
        fish=None, sender=None, llm=SimpleNamespace(chat_complete=fake_chat_complete), art=None, quotas=None,
        chat_id=CID, msg_id=50, sender_id=2, sender_name="User", chat=await db.get_chat(CID),
        observation_store=parent_store, native_vision_active=True,
    )
    out = await run_video_director(SimpleNamespace(), ctx, {"brief": "Сделай простой тест", "deliver": False})
    assert "Смонтировал ролик." in out
    assert isinstance(seen_multimodal[0], MultimodalTurn)
    assert seen_multimodal[0].store is not parent_store
    # Parent observation store restored and still usable!
    assert ctx.observation_store is parent_store
    assert not parent_store._closed
    parent_store.close()


async def test_background_worker_and_finalizer_native_vision(db, tmp_path):
    sandbox = SandboxManager(tmp_path / "data", tmp_path / "worker.py")
    settings = Settings(db_path=db.path, owner_id=1, cache_dir=tmp_path / "cache")
    chat = await db.get_chat(CID)

    # Finalizer test: native vision active + workspace PNG -> chat_inspect_image offered & img#1 attached to round 2!
    fin_ctx = ToolContext(
        db=db, settings=settings, client=None, memory=None, sandbox=sandbox, fish=None, sender=None,
        llm=None, art=None, quotas=None, chat_id=CID, msg_id=60, sender_id=2, sender_name="Alice", chat=chat,
    )
    ws = sandbox.workspace_for(scope_for(fin_ctx), is_owner=False)
    (ws / "draft.png").write_bytes(make_png("purple", (80, 80)))
    ex = ToolExecutor(fin_ctx)
    ex._sandbox_rpc = AsyncMock(return_value={"ok": True, "sent_msg_id": 901})

    fin_calls = []

    async def fake_fin_llm(messages, **kwargs):
        mt = kwargs.get("multimodal_turn")
        assert isinstance(mt, MultimodalTurn) and kwargs.get("use_responses") is True
        fin_calls.append((kwargs.get("tools"), list(mt.observations.keys())))
        if len(fin_calls) == 1:
            tool_names = [t["function"]["name"] for t in (kwargs.get("tools") or [])]
            assert "chat_inspect_image" in tool_names
            return {
                "content": "",
                "model": "gpt-6.1-terra",
                "tool_calls": [{
                    "id": "call_obs_1",
                    "type": "function",
                    "function": {"name": "chat_inspect_image", "arguments": json.dumps({"file_path": "/workspace/draft.png", "view": "pixels"})},
                }],
            }
        # On round 2, the MultimodalTurn MUST hold the captured img#1 observation from round 1!
        assert "call_obs_1" in mt.observations
        assert mt.observations["call_obs_1"][0].observation_id == "img#1"
        return {"content": "Проверил картинку глазами — всё чётко.", "tool_calls": [], "model": "gpt-6.1-terra"}

    bot = SimpleNamespace(db=db, settings=settings, llm=SimpleNamespace(chat_complete=fake_fin_llm))
    reply = await slavik_finalize_work_reply(
        bot,
        chat_id=CID,
        chat=chat,
        work_kind="background_task",
        sender_id=2,
        sender_name="Alice",
        task="Проверь и пришли черновик",
        work_result="Черновик готов в /workspace/draft.png",
        workspace_files=[{"path": "/workspace/draft.png", "bytes": 120, "kind": "image"}],
        executor=ex,
        allow_delivery_tools=True,
    )
    assert "Проверил картинку глазами" in reply
    assert len(fin_calls) == 2

    # Worker loop test: verifies worker uses MultimodalTurn and closes it cleanly
    worker_turns = []

    async def fake_worker_llm(messages, **kwargs):
        mt = kwargs.get("multimodal_turn")
        assert isinstance(mt, MultimodalTurn) and kwargs.get("use_responses") is True
        worker_turns.append(mt)
        return {"content": "Готово", "tool_calls": [], "model": "gpt-6.1-terra"}

    mgr = BackgroundTaskManager(bot=None)
    w_ctx = ToolContext(
        db=db, settings=settings, client=None, memory=None, sandbox=sandbox, fish=None, sender=None,
        llm=SimpleNamespace(chat_complete=fake_worker_llm), art=None, quotas=None,
        chat_id=CID, msg_id=61, sender_id=2, sender_name="Alice", chat=chat,
    )
    job = BackgroundTaskJob(job_id="bg1", chat_id=CID, delivery_topic=0, delivery_reply=61,
                            msg_id=61, sender_id=2, sender_name="Alice", sender_username="alice",
                            task="check", focus="sandbox")
    await mgr._run_worker_scoped(w_ctx, job, chat, [], "")
    assert len(worker_turns) == 1
    assert worker_turns[0].store._closed


async def test_chat_info_self_state_and_privacy(db, tmp_path):
    await db.update_chat(CID, custom_note="TOP_SECRET_NOTE_999", model_override="gpt-6.1-terra")
    await db.conn.execute(
        "INSERT INTO model_usage_log(ts,chat_id,user_id,turn_id,subsystem,model,ok) VALUES(?,?,?,?,?,?,?)",
        (time.time(), CID, 2, "t1", "main_llm", "custom/gpt-6.3-astra", 1),
    )
    await db.commit() if hasattr(db, "commit") else await db.conn.commit()

    qm = QuotaManager(db, owner_id=1)
    fake_llm = SimpleNamespace(
        custom_api_key="sk-NEVER-LEAK-KEY",
        custom_base_url="https://secret.gateway.internal/v1",
        _cooldown_remaining=lambda m: 42.0 if "astra" in m else 0.0,
        is_custom_model_degraded=lambda m: False,
    )
    bg_mgr = SimpleNamespace(jobs=[
        SimpleNamespace(job_id="j_here", chat_id=CID, status="running", focus="research", current_tool="web_search"),
        SimpleNamespace(job_id="j_other", chat_id=OTHER_CID, status="running", focus="research", current_tool="secret"),
    ])
    art_mgr = SimpleNamespace(jobs=[
        SimpleNamespace(job_id="a_here", chat_id=CID, status="rendering"),
        SimpleNamespace(job_id="a_other", chat_id=OTHER_CID, status="rendering"),
    ])
    settings = Settings(db_path=db.path, owner_id=1, cache_dir=tmp_path / "cache")
    ctx = ToolContext(
        db=db, settings=settings, client=None, memory=None, sandbox=None, fish=None, sender=None,
        llm=fake_llm, art=art_mgr, quotas=qm, bg_tasks=bg_mgr,
        chat_id=CID, msg_id=70, sender_id=1, sender_name="Embro", chat=await db.get_chat(CID),
        native_vision_active=True,
    )
    ex = ToolExecutor(ctx)
    raw = await ex.execute("chat_info", {"action": "self"})
    # Unwrap untrusted envelope if present and inspect full raw string for privacy invariants
    assert "TOP_SECRET_NOTE_999" not in raw
    assert "sk-NEVER-LEAK-KEY" not in raw
    assert "secret.gateway.internal" not in raw
    assert "j_other" not in raw and "a_other" not in raw
    assert "OWNER" not in raw and '"owner"' not in raw

    j_start, j_end = raw.index("{"), raw.rindex("}") + 1
    data = json.loads(raw[j_start:j_end])
    assert data["models"]["configured"] == "gpt-6.1-terra"
    assert data["models"]["last_actual"] == "custom/gpt-6.3-astra"
    assert data["models"]["vision_native"] is True
    assert data["models"]["available"]["custom/gpt-6.3-astra"]["status"] == "cooldown"
    assert data["models"]["available"]["custom/gpt-6.3-astra"]["cooldown_sec"] == 42
    assert data["active_ops"]["background_tasks_count"] == 1
    assert data["active_ops"]["background_tasks"][0]["job_id"] == "j_here"
    assert data["active_ops"]["art_jobs_count"] == 1
    assert data["active_ops"]["art_jobs"][0]["job_id"] == "a_here"


async def test_unified_evaluate_quota_parity_roster_and_slsubs(db, tmp_path):
    await db.update_chat(
        CID,
        user_daily_msg_limit=3,
        user_daily_art_limit=1,
        user_daily_music_limit=1,
        daily_msg_limit=50,
        art_cooldown_sec=45,
        custom_note="SECRET_CHAT_NOTE",
    )
    qm = QuotaManager(db, owner_id=1)

    # Regular users + owner + expired sub
    await db.set_subscription(CID, 20, "plus", expires_at=time.time() + 86400 * 10)
    await db.set_subscription(CID, 21, "pro", expires_at=time.time() - 3600)  # expired -> free
    await db.save_message(CID, 1, 1, "Embro", "embro", None, "hi")
    await db.save_message(CID, 2, 20, "Alina", "alina", None, "hi")
    await db.save_message(CID, 3, 21, "Boris", "boris", None, "hi")
    await db.save_message(CID, 4, 22, "Vika", "vika", None, "hi")

    # 1. Exact 1-to-1 parity between evaluate_quota() and check_and_consume()
    for step in range(3):
        snap_before = await qm.evaluate_quota(CID, 22)
        assert snap_before.blocked_reason("msg") == ""
        assert snap_before.msg_remaining == 3 - step
        dec = await qm.check_and_consume(CID, 22, kind="msg", is_dm=False)
        assert dec.allowed and dec.remaining_daily == 2 - step
    snap_exhausted = await qm.evaluate_quota(CID, 22)
    assert snap_exhausted.blocked_reason("msg") == "user_daily_msg_limit"
    dec_denied = await qm.check_and_consume(CID, 22, kind="msg", is_dm=False)
    assert not dec_denied.allowed and dec_denied.reason == "user_daily_msg_limit"

    # Art consume triggers cooldown in evaluate_quota() matching check_and_consume()
    dec_art = await qm.check_and_consume(CID, 20, kind="art", is_dm=False)
    assert dec_art.allowed
    snap_cd = await qm.evaluate_quota(CID, 22)
    assert snap_cd.art_cooldown_remaining_sec > 0
    assert snap_cd.blocked_reason("art") == "chat_art_cooldown"
    dec_cd = await qm.check_and_consume(CID, 22, kind="art", is_dm=False)
    assert not dec_cd.allowed and dec_cd.reason == "chat_art_cooldown"

    # 2. Non-owner regular group member can inspect view=user, view=chat, view=roster (paginated)
    settings = Settings(db_path=db.path, owner_id=1, cache_dir=tmp_path / "cache")
    ctx_member = ToolContext(
        db=db, settings=settings, client=None, memory=None, sandbox=None, fish=None, sender=None,
        llm=None, art=None, quotas=qm, chat_id=CID, msg_id=80, sender_id=22, sender_name="Vika",
        chat=await db.get_chat(CID), is_owner_verified=False,
    )
    ex_m = ToolExecutor(ctx_member)

    # Non-owner asking about owner in group must NOT see OWNER label
    u_owner_out = await ex_m.execute("check_my_quota", {"target_user": "@embro", "view": "user"})
    assert "OWNER" not in u_owner_out
    assert "без ограничений" in u_owner_out

    # view=chat reflects live TIER_SPECS
    chat_view = json.loads(await ex_m.execute("check_my_quota", {"view": "chat"}))
    assert chat_view["tiers"]["plus"]["msg_mult"] == TIER_SPECS["plus"]["msg_mult"]
    assert chat_view["base_free"]["msg"] == 3

    # view=roster is open to regular group members, paginated, excludes OWNER and SECRET_CHAT_NOTE
    page1_raw = await ex_m.execute("check_my_quota", {"view": "roster", "limit": 2})
    assert "OWNER" not in page1_raw and '"owner"' not in page1_raw and "SECRET_CHAT_NOTE" not in page1_raw
    page1 = json.loads(page1_raw)
    assert page1["total"] == 3  # users 20, 21, 22 (owner 1 excluded)
    assert len(page1["items"]) == 2
    assert page1["items"][0]["user_id"] == 20 and page1["items"][0]["tier"] == "plus"
    assert page1["next_cursor"] == "r:2"

    page2 = json.loads(await ex_m.execute("check_my_quota", {"view": "roster", "limit": 2, "cursor": page1["next_cursor"]}))
    assert len(page2["items"]) == 1 and page2["next_cursor"] == ""
    seen_uids = {it["user_id"] for it in page1["items"] + page2["items"]}
    assert seen_uids == {20, 21, 22}

    # DM refuses roster cleanly
    ctx_dm = ToolContext(
        db=db, settings=settings, client=None, memory=None, sandbox=None, fish=None, sender=None,
        llm=None, art=None, quotas=qm, chat_id=22, is_dm=True, msg_id=81, sender_id=22, sender_name="Vika",
        chat={"chat_id": 22, "chat_type": "dm"},
    )
    dm_roster = json.loads(await ToolExecutor(ctx_dm).execute("check_my_quota", {"view": "roster"}))
    assert dm_roster["error"] == "roster_group_only"

    # 3. /слподписки uses live TIER_SPECS, drops expired subs, and hides OWNER in group
    from slavik_bot.commands import CommandHandler
    await db.update_chat(CID, enabled=1)
    await db.set_subscription(CID, 1, "max")  # even if owner has a sub row, hide in group unless limit_owner=1
    saved_plus_mult = TIER_SPECS["plus"]["msg_mult"]
    try:
        TIER_SPECS["plus"]["msg_mult"] = 5
        replies = []
        fake_sender = SimpleNamespace(send_burst=AsyncMock(side_effect=lambda client, cid, txt, **kw: replies.append(txt) or []))
        cmd = CommandHandler(db=db, llm=None, memory=None, quotas=qm, sender=fake_sender, art=None, fish=None, settings=settings, started_at=time.time())
        event = SimpleNamespace(
            raw_text="/слподписки",
            chat_id=CID,
            sender_id=22,
            id=99,
            is_private=False,
            reply_to=None,
            is_reply=False,
            message=SimpleNamespace(reply_to=None),
        )
        handled = await cmd.try_handle(SimpleNamespace(), event, "/слподписки", 22, "Vika", is_dm=False)
        assert handled and replies
        out_subs = replies[-1]
        assert "x5 сообщ." in out_subs  # live TIER_SPECS reflected!
        assert "Alina" in out_subs and "PLUS" in out_subs
        assert "Boris" not in out_subs  # expired PRO omitted!
        assert "OWNER" not in out_subs and "Embro" not in out_subs
    finally:
        TIER_SPECS["plus"]["msg_mult"] = saved_plus_mult
