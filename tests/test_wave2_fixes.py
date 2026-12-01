"""Wave 2 reliability, AI-native routing & graceful shutdown regression tests:
1. sandbox_worker.send_file(..., filename=...) + glob('/**') warnings in schema & help_api
2. find_chat_references clearly labels vault IDs as NOT #msg_id / t.me links
3. _build_step_turn_meta soft step/time budget & single-fire live chat_update nudge
4. Semantic keyword regexes removed: model controls as_sticker, prefer_canon, voice_id; dynamic DB @ignored_user guard
5. ArtPipeline graceful drain_active_jobs() + auto-resume resume_interrupted_jobs() on service restart
"""
from __future__ import annotations

import asyncio
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import AUTONOMOUS_SKILLS_RULES, SLAVIK_DEEP_PROMPT
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.sandbox_worker import SlavikSandboxAPI
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


def _make_ctx(tmp_path: Path, *, sender_mock=None, art_mock=None, ref_engine=None, db_mock=None, llm_mock=None, trigger_text: str = "") -> ToolContext:
    settings = Settings(
        telegram_api_id=12345,
        telegram_api_hash="hash",
        owner_id=1000000001,
        db_path=tmp_path / "w2.db",
    )
    sb = SandboxManager(tmp_path, Path(__file__))
    return ToolContext(
        client=SimpleNamespace(),
        db=db_mock or SimpleNamespace(
            get_message_by_id=AsyncMock(return_value=None),
            get_setting=AsyncMock(return_value="Puck"),
        ),
        llm=llm_mock or SimpleNamespace(),
        memory=SimpleNamespace(),
        quotas=SimpleNamespace(
            record_extra_outgoing=AsyncMock(),
            check_and_consume=AsyncMock(return_value=SimpleNamespace(allowed=True, reason="")),
        ),
        sender=sender_mock or SimpleNamespace(),
        art=art_mock or SimpleNamespace(get_active_jobs=lambda cid: [], spawn_background_art=lambda **kw: SimpleNamespace(job_id="j1")),
        fish=SimpleNamespace(),
        sandbox=sb,
        settings=settings,
        chat={
            "chat_id": -1009992,
            "enabled": 1,
            "allow_art": 1,
            "allow_voice": 1,
            "allow_stickers": 1,
            "allow_nsfw": 1,
            "allow_progress_updates": 1,
            "allow_tg_links": 1,
            "voice_override": "Puck",
        },
        chat_id=-1009992,
        msg_id=202,
        sender_id=1000000001,
        sender_name="Owner",
        is_owner_verified=True,
        trigger_text=trigger_text,
        ref_engine=ref_engine,
    )


@pytest.mark.asyncio
async def test_1_sandbox_send_file_filename_and_glob_warning(tmp_path: Path):
    sig = inspect.signature(SlavikSandboxAPI.send_file)
    assert "filename" in sig.parameters

    sent_names = []

    async def _send_file_safe(client, chat_id, bio, **kw):
        sent_names.append(bio.name)
        return 888

    ctx = _make_ctx(tmp_path, sender_mock=SimpleNamespace(send_file_safe=_send_file_safe))
    ex = ToolExecutor(ctx)
    ex._record_bot_media = AsyncMock()
    ws = ctx.sandbox.workspace_for(ctx.chat_id, is_owner=True)
    (ws / "tmp_out.html").write_text("<html>ok</html>", encoding="utf-8")

    r = await ex._sandbox_rpc("send_file", {"path": "/workspace/tmp_out.html", "filename": "snake_v3.html"})
    assert r["ok"] is True and r["sent_msg_id"] == 888
    assert sent_names == ["snake_v3.html"]

    # Both python_repl tool schema and help_api warn against glob('/**')
    py_schema = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "python_repl")
    assert "glob('/**'" in py_schema["function"]["description"]
    api_help = SlavikSandboxAPI().help_api()
    assert "filename=" in api_help and "glob('/**'" in api_help


@pytest.mark.asyncio
async def test_2_vault_id_labeled_not_msg_id(tmp_path: Path):
    art_stub = SimpleNamespace(
        find_chat_visual_refs=AsyncMock(return_value=[
            {"source": "vault", "vault_id": 560, "msg_id": 0, "prob": 0.91, "label": "Гемма портрет"},
            {"source": "msg", "vault_id": 0, "msg_id": 739329, "prob": 0.85, "label": "Фото из чата"},
        ]),
    )
    ctx = _make_ctx(tmp_path, art_mock=art_stub)
    ex = ToolExecutor(ctx)
    out = await ex.execute("find_chat_references", {"query": "гемма"})
    assert "ref_media_ids=[560]" in out
    assert "НЕ #msg_id" in out
    assert "ref_msg_ids=[739329]" in out


def test_3_turn_meta_soft_budget_and_live_chat_update_nudge():
    # Step 0 heavy tool without chat_update -> fires live nudge ONCE
    meta0, pn, bn = SlavikUserbot._build_step_turn_meta(
        step=0, step_tools=["python_repl"], elapsed_sec=2.0, remaining_sec=298.0,
        allow_progress_updates=True, progress_sent=False, sent_media=False, sent_texts=False,
        progress_nudged=False, budget_time_nudged=False,
    )
    assert "chat_update" in meta0 and pn is True and bn is False

    # Already nudged -> does NOT nag again
    meta0_again, pn2, _ = SlavikUserbot._build_step_turn_meta(
        step=1, step_tools=["python_repl"], elapsed_sec=8.0, remaining_sec=292.0,
        allow_progress_updates=True, progress_sent=False, sent_media=False, sent_texts=False,
        progress_nudged=pn, budget_time_nudged=False,
    )
    assert "chat_update" not in meta0_again and pn2 is True

    # Fast step 0 chat_search -> NO nudge (quick 1-step answer shouldn't spam)
    meta_fast, pn_fast, _ = SlavikUserbot._build_step_turn_meta(
        step=0, step_tools=["chat_search"], elapsed_sec=0.4, remaining_sec=299.6,
        allow_progress_updates=True, progress_sent=False, sent_media=False, sent_texts=False,
        progress_nudged=False, budget_time_nudged=False,
    )
    assert meta_fast == "" and pn_fast is False

    # Step 1 multi-step search without chat_update -> fires nudge
    meta_multi, pn_multi, _ = SlavikUserbot._build_step_turn_meta(
        step=1, step_tools=["chat_search"], elapsed_sec=1.5, remaining_sec=298.5,
        allow_progress_updates=True, progress_sent=False, sent_media=False, sent_texts=False,
        progress_nudged=False, budget_time_nudged=False,
    )
    assert "chat_update" in meta_multi and pn_multi is True

    # allow_progress_updates=False (like Toster) or already sent media -> NO nudge
    meta_off, pn_off, _ = SlavikUserbot._build_step_turn_meta(
        step=0, step_tools=["python_repl"], elapsed_sec=10.0, remaining_sec=290.0,
        allow_progress_updates=False, progress_sent=False, sent_media=False, sent_texts=False,
        progress_nudged=False, budget_time_nudged=False,
    )
    assert "chat_update" not in meta_off and pn_off is False

    # Step 12 soft budget warning
    meta12, _, _ = SlavikUserbot._build_step_turn_meta(
        step=11, step_tools=["python_repl"], elapsed_sec=90.0, remaining_sec=210.0,
        allow_progress_updates=True, progress_sent=True, sent_media=False, sent_texts=False,
        progress_nudged=True, budget_time_nudged=False,
    )
    assert "уже шаг 12/" in meta12

    # Ensure SLAVIK_DEEP_PROMPT core sharp personality was NOT watered down and AUTONOMOUS_SKILLS_RULES mentions chat_update
    assert "Рентген людей и логики" in SLAVIK_DEEP_PROMPT
    assert "chat_update" in AUTONOMOUS_SKILLS_RULES


@pytest.mark.asyncio
async def test_4_no_semantic_keyword_regex_overrides(tmp_path: Path):
    # 4a. generate_art honors explicit as_sticker=False even when trigger_text mentions "стикер"
    captured_art = {}

    def _spawn(**kw):
        captured_art.update(kw)
        return SimpleNamespace(job_id="j_nostk")

    art_stub = SimpleNamespace(
        get_active_jobs=lambda cid: [],
        spawn_background_art=_spawn,
        extract_requested_participants=AsyncMock(return_value=[]),
        find_chat_visual_refs=AsyncMock(return_value=[]),
    )
    ctx = _make_ctx(tmp_path, art_mock=art_stub, trigger_text="Нарисуй арт в духе того стикера")
    ctx.used_research_in_turn = True
    ex = ToolExecutor(ctx)
    await ex.execute("generate_art", {"prompt": "Полный арт со сценой", "as_sticker": False})
    assert captured_art["as_sticker"] is False

    # 4b. find_chat_references forwards explicit prefer_canon boolean directly (not regex on query)
    seen_canon = []
    ref_stub = SimpleNamespace(
        resolve_visual_entity=AsyncMock(side_effect=lambda cid, q, prefer_canon=False: seen_canon.append(prefer_canon) or None),
        deep_visual_search=AsyncMock(return_value={"hits": [], "scanned": 0}),
    )
    ctx_ref = _make_ctx(tmp_path, art_mock=art_stub, ref_engine=ref_stub)
    ex_ref = ToolExecutor(ctx_ref)
    await ex_ref.execute("find_chat_references", {"query": "канон гемма", "prefer_canon": False})
    await ex_ref.execute("find_chat_references", {"query": "гемма", "prefer_canon": True})
    assert seen_canon == [False, True]

    # 4c. _do_send_voice does NOT force Kore via keyword regex on "пикми" when voice_id omitted
    voice_calls = []

    async def _tts(text, voice="Puck", **kw):
        voice_calls.append(voice)
        return b"OggS\x00\x02dummy"

    llm_stub = SimpleNamespace(
        gemini_tts=SimpleNamespace(available=True),
        synthesize_voice_ogg=AsyncMock(side_effect=_tts),
    )
    sender_stub = SimpleNamespace(send_file_safe=AsyncMock(return_value=901))
    ctx_v = _make_ctx(tmp_path, sender_mock=sender_stub, llm_mock=llm_stub, trigger_text="запиши войс как пикми девушка")
    ex_v = ToolExecutor(ctx_v)
    ex_v._record_bot_media = AsyncMock()
    await ex_v._do_send_voice("Привет всем", voice_id="")
    assert voice_calls == ["Puck"]

    # 4d. should_reply checks ignored_users dynamically for leading @mention (zero hardcoded murka regex)
    db = Database(tmp_path / "ign.db")
    await db.connect()
    try:
        await db.add_ignored_user(user_id=999001, username="other_bot", reason="test", added_by=1000000001)
        bot = SlavikUserbot(
            Settings(telegram_api_id=12345, telegram_api_hash="hash", db_path=tmp_path / "ign.db"),
            db,
            SimpleNamespace(),
        )
        bot.me = SimpleNamespace(id=7000000001, username="slavik_userbot")
        ev = SimpleNamespace(is_reply=False)
        chat = {"chat_id": -1001, "enabled": 1, "allow_mentions": 1, "allow_spontaneous": 0, "allow_context_ai": 0, "active_hours": ""}
        # Leading @other_bot is ignored dynamically from DB even though "славик" appears in the message
        assert await bot._is_triggered(ev, "@other_bot, как тебе Славик?", chat, is_dm=False) is False
        # Normal mention of Slavik still triggers
        assert await bot._is_triggered(ev, "Славик, оцени идею", chat, is_dm=False) is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_5_art_pipeline_graceful_drain_and_resume(tmp_path: Path):
    db = Database(tmp_path / "art.db")
    await db.connect()
    try:
        cid = -1005551
        await db.upsert_chat(cid, title="ArtDrainChat")
        await db.update_chat(cid, enabled=1)
        settings = Settings(telegram_api_id=12345, telegram_api_hash="hash", db_path=tmp_path / "art.db")
        pipe = ArtPipeline(settings, db, SimpleNamespace(), SimpleNamespace())

        # Case A: fast job drains cleanly within timeout (persisted == 0)
        fast_done = asyncio.Event()

        async def _fast_run_job(**kw):
            await asyncio.sleep(0.02)
            kw["job"].status = "done"
            fast_done.set()

        pipe._run_job = _fast_run_job
        pipe.spawn_background_art(
            client=SimpleNamespace(),
            chat={"chat_id": cid, "enabled": 1, "allow_art": 1},
            chat_id=cid,
            reply_to_msg_id=11,
            user_id=1000000001,
            user_name="Owner",
            raw_request="Быстрый кот",
        )
        res_fast = await pipe.drain_active_jobs(timeout=1.0)
        assert res_fast == {"drained": 1, "persisted": 0}
        assert fast_done.is_set()

        # Case B: slow job exceeds drain timeout -> persisted to SQLite & cleanly resumed on next start!
        async def _slow_run_job(**kw):
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                kw["job"].status = "interrupted"
                raise

        pipe._run_job = _slow_run_job
        slow_job = pipe.spawn_background_art(
            client=SimpleNamespace(),
            chat={"chat_id": cid, "enabled": 1, "allow_art": 1},
            chat_id=cid,
            reply_to_msg_id=22,
            user_id=1000000001,
            user_name="Owner",
            raw_request="Свидание Девстраль и ЯндексГПТ",
        )
        res_slow = await pipe.drain_active_jobs(timeout=0.05)
        assert res_slow == {"drained": 0, "persisted": 1}
        assert slow_job.status == "interrupted"
        saved_raw = await db.get_setting("pending_art_jobs", "")
        assert "Девстраль" in saved_raw

        # Simulate restart with a fresh ArtPipeline instance
        pipe2 = ArtPipeline(settings, db, SimpleNamespace(), SimpleNamespace())
        resumed_reqs = []

        async def _capture_resume(**kw):
            resumed_reqs.append(kw["job"].raw_request)
            kw["job"].status = "done"

        pipe2._run_job = _capture_resume
        cnt = await pipe2.resume_interrupted_jobs(SimpleNamespace())
        assert cnt == 1
        # Pending setting MUST be cleared immediately so a second boot never duplicates!
        assert await db.get_setting("pending_art_jobs", "") == ""
        await pipe2.drain_active_jobs(timeout=1.0)
        assert resumed_reqs == ["Свидание Девстраль и ЯндексГПТ"]
    finally:
        await db.close()
