"""v41.2. Real SQLite, Shadow handoff, SDK and ffmpeg. No external delivery or paid providers."""
import asyncio
import hashlib
import json
import subprocess
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from slavik_bot import capabilities, persona, sandbox_worker
from slavik_bot.config import Settings
from slavik_bot.fish_voice import local_fish_voice
from slavik_bot.llm import LLMClient
from slavik_bot.llm_base import consume_step_effort
from slavik_bot.project_artifacts import registry_for
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.tool_domains.chat_history_dispatch import dispatch_chat_history_tool
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tool_domains.toster_archive import TosterArchive
from slavik_bot.tools import ToolExecutor
from slavik_bot.turn_loop import _is_duplicate, _record_python_run
from slavik_bot.work_projection import context_work_facts, load_work_state
from slavik_bot.work_state import ACTIVE_IDLE_TTL, WORK_TTL
from test_v104_toster_archive_tool import _make_db
from test_v382_personas_archive_research import _worst_stickers
from test_v390_wave4b_multi_studio_project_target import audio, ctx, project
from test_v410_w12_work_state_and_batch_manifest import db, executor, tool
from test_v410_w3_provenance_and_handoff import launch, prepare, shadow


@pytest.fixture(scope="module")
def opus():
    return subprocess.check_output(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
        "sine=frequency=400:duration=0.19", "-c:a", "libopus", "-f", "ogg", "pipe:1"])


def catalog(hits=()):
    return SimpleNamespace(available=True, search=AsyncMock(return_value=list(hits)))


async def test_project_clip_visibility_and_manifest(project, audio, tmp_path):
    ex = ToolExecutor(project)
    root = project.output_target.workspace_dir
    for name, flag in [("tmp_mv_01.ogg", False), ("dir/.clip.ogg", False), ("line.ogg", True)]:
        r = await ex._sandbox_rpc("tts_to_file", dict(text="Проверка", filename=name, workspace_only=flag))
        assert r["ok"] and r["path"].startswith("/workspace/") and "artifact_id" not in r
        assert r["bytes"] == len(audio[0]) and r["sha256"] == hashlib.sha256(audio[0]).hexdigest()
        assert r["model"] == r["provider"] == "edge" and r["voice_id"] == r["resolved_voice_id"]
        assert r["duration_sec"] > 0
    assert not registry_for(project).scan()
    staged = await ex._sandbox_rpc("tts_to_file", dict(text="Готово"))
    assert staged["path"].startswith("/artifacts/") and staged["artifact_id"]
    assert len(registry_for(project).scan()) == 1
    artifacts = project.output_target.artifacts_dir
    (artifacts / "link").symlink_to(root)
    (artifacts / "file").symlink_to(root / "tmp_mv_01.ogg")
    bad = ["/artifacts/link/tmp_mv_01.ogg", "/artifacts/file", "/artifacts/../workspace/tmp_mv_01.ogg"]
    batch = await ex._sandbox_rpc("batch_create", dict(items=[1]))
    record = dict(item_id=1, status="completed", output_refs=[r["path"], staged["path"], *bad])
    observed = await ex._sandbox_rpc("batch_record_many", dict(batch_id=batch["id"], records=[record]))
    assert set(observed["host_verified_files"]) == {r["path"], staged["path"]}
    assert observed["missing_files"] == bad


async def test_parallel_order_and_quota(project, opus):
    ex = ToolExecutor(project)
    project.fish = catalog()
    active = peak = 0

    async def render(text, voice, meta_out, **kw):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(.003 * (6 - int(text)))
        active -= 1
        meta_out.update(provider="fish", voice=voice, model="s2.1-pro-free")
        return opus

    project.llm.synthesize_voice_ogg = render
    items = [dict(text=str(i), voice_id="Жириновский", filename=f"p{i}.ogg") for i in range(6)]
    items.append(dict(text="6", voice_id="НетТакогоГолоса"))
    batch = await ex._sandbox_rpc("tts_to_files", dict(items=items, concurrency=20, workspace_only=True))
    assert peak == 4 and batch["succeeded"] == 6 and batch["failed"] == 1
    assert [r["index"] for r in batch["results"]] == list(range(7))
    for i, r in enumerate(batch["results"][:6]):
        assert r["path"].endswith(f"p{i}.ogg") and r["model"] == "s2.1-pro-free"
        assert r["voice_id"] == "bc8eb8dcdc184763b0a769ee03275724"
    assert batch["results"][6] == dict(ok=False, error="voice_not_found", requested_voice="НетТакогоГолоса",
                                      catalog_hits=0, index=6)
    assert project.rpc_counts["tts"] == 7
    project.rpc_counts["tts"] = 24
    with pytest.raises(RuntimeError, match="tts"):
        await ex._sandbox_rpc("tts_to_file", items[0])
    project.chat["allow_voice"] = 0
    denied = await ex._sandbox_rpc("tts_to_files", dict(items=[items[0]]))
    assert not denied["ok"] and denied["failed"] == 1


async def test_real_project_dub_and_truncation(project, monkeypatch, opus):
    project.llm.synthesize_voice_ogg = AsyncMock(return_value=opus)
    project.fish = catalog()
    ex = ToolExecutor(project)
    root = project.output_target.workspace_dir
    api = sandbox_worker.SlavikSandboxAPI()
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", root)
    monkeypatch.setattr(sandbox_worker, "_ACTIVE_EXEC_THREAD_ID", 1)
    loop = asyncio.get_running_loop()

    def invoke(method, **kw):
        assert method == "tts_to_files" and kw["workspace_only"] and kw["concurrency"] == 4
        result = asyncio.run_coroutine_threadsafe(ex._sandbox_rpc(method, kw), loop).result(30)
        for r in result["results"]:
            if r["ok"]:
                r["path"] = str(root / r["path"].removeprefix("/workspace/"))
        return result

    monkeypatch.setattr(api, "_rpc_invoke", invoke)
    lines = [dict(speaker="Клод" if i % 2 else "Гемма", text=str(i)) for i in range(25)]
    track = await asyncio.to_thread(api.build_multivoice_track, lines, "track.ogg")
    assert track["ok"] and (track["total_lines"], track["synthesized_lines"], track["truncated_lines"]) == (25, 24, 1)
    assert [r["text"] for r in track["timeline"]] == [str(i) for i in range(24)]
    assert all(r["model"] and r["voice_id"] == local_fish_voice(r["speaker"]) for r in track["timeline"])
    project.rpc_counts.clear()
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "color=s=160x120:d=1",
                    "-c:v", "mpeg4", str(root / "input.mp4")], check=True)
    dub = await asyncio.to_thread(api.dub_video, "input.mp4", lines[:2], "dub.mp4", burn_subs=False)
    assert dub["ok"] and dub["synthesized_lines"] == 2 and dub["info"]["has_audio"]
    failed = await asyncio.to_thread(api.build_multivoice_track, [lines[0], dict(speaker="Unknown", text="x")], "bad.ogg")
    assert not failed["ok"] and failed["results"][1]["error"] == "voice_not_found"
    assert not list(root.glob("tmp_*")) and not list(project.output_target.artifacts_dir.iterdir())


@pytest.mark.parametrize("text,status", [
    ("Голосовое отправлено (#1)", "delivered"), ("Голосовое доставлено в чат (#1)", "delivered"),
    ("Длинное/многоголосое голосовое запущено в фоне (op_id=t)", "queued"), ("Отказ", "failed"),
    ('{"ok":false,"path":"/artifacts/a","artifact_id":"A-1"}', "failed")])
async def test_voice_legacy_receipts(db, text, status):
    ex = executor(db)
    ex._do_send_voice = AsyncMock(return_value=text)
    r = await ex._sandbox_rpc("send_voice", {"text": "Скажи привет"})
    assert r["message"] == text and r["status"] == status and r["ok"] == (status != "failed")


async def test_voice_real_routes(project):
    ex = ToolExecutor(project)
    staged = await ex._sandbox_rpc("send_voice", dict(text="Привет"))
    assert staged["status"] == "staged" and staged["artifact_id"]
    project.output_target = None
    project.live_bg_tasks = set()
    delivered = await ex._sandbox_rpc("send_voice", dict(text="Привет"))
    assert delivered["status"] == "delivered" and delivered["sent_msg_id"] == 801
    queued = await ex._sandbox_rpc("send_voice", dict(text="Слово " * 100))
    assert queued["status"] == "queued" and queued["operation_id"]
    await asyncio.gather(*project.live_bg_tasks)
    assert project.ops.get(queued["operation_id"]).status == "done"


@pytest.mark.parametrize("ext,expected", [("ogg", "voice_note"), ("mp3", "audio"), ("txt", "document")])
async def test_file_voice_delivery_mode(ctx, audio, opus, ext, expected):
    path = ctx.sandbox.workspace_for(ctx.chat_id) / f"sample.{ext}"
    path.write_bytes({"ogg": opus, "mp3": audio[1], "txt": b"file"}[ext])
    result = await ToolExecutor(ctx)._sandbox_rpc("send_file", dict(path=path.name, voice_note=True))
    assert result["delivered_as"] == expected
    assert ("voice_note_fallback_reason" in result) == (ext != "ogg")
    assert ctx.sender.send_file_safe.await_args.kwargs["voice_note"] == (ext == "ogg")


async def test_fish_parallel_segments_and_no_collapse(opus):
    llm = LLMClient(Settings(fish_audio_api_key="offline"))
    active = peak = 0
    calls = []

    async def post(url, **kw):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        body = kw["json"]
        calls.append((body["text"], body["reference_id"]))
        await asyncio.sleep(.002 * (4 - int(body["text"]) % 4))
        active -= 1
        return httpx.Response(200, content=opus, request=httpx.Request("POST", url))

    llm._http.post = post
    speakers = [dict(name="А", voice="Клод"), dict(name="Б", voice="Жириновский")]
    meta = {}
    try:
        dialogue = "\n".join(f"{speakers[i % 2]['name']}: {i}" for i in range(17))
        ogg = await llm.synthesize_voice_ogg(dialogue, speakers=speakers, meta_out=meta)
        assert ogg.startswith(b"OggS") and peak == 4 and meta["voice"] == "multi(2)"
        assert len(calls) == 14 and all(v == local_fish_voice(speakers[int(t) % 2]["voice"]) for t, v in calls)
        assert (meta["total_lines"], meta["synthesized_lines"], meta["truncated_lines"]) == (17, 14, 3)
        with pytest.raises(ValueError):
            await llm.synthesize_voice_ogg(dialogue, speakers=[speakers[0], dict(name="Б", voice="Unknown")], meta_out=meta)
        assert meta["unresolved_speakers"] == ["Б"] and len(calls) == 14
    finally:
        await llm.close()


async def test_catalog_cast_gemini_pair_and_failed_mix(project):
    ex = ToolExecutor(project)
    vid = "a" * 32
    project.fish = catalog([dict(voice_id=vid, title="Каталог")])
    project.llm.gemini_tts.available = True
    pair = [dict(name="A", voice="Жириновский"), dict(name="B", voice_id="Каталог")]
    result = await ex._sandbox_rpc("send_voice", dict(text="A: Один\nB: Два", speakers=pair))
    assert result["status"] == "staged"
    kw = project.llm.synthesize_voice_ogg.await_args.kwargs
    assert kw["provider"] == "fish" and kw["speakers"][1]["voice"] == vid
    project.fish = catalog()
    gemini = [dict(name="A", voice="Kore"), dict(name="B", voice="Puck")]
    await ex._sandbox_rpc("send_voice", dict(text="A: Один\nB: Два", speakers=gemini))
    assert project.llm.synthesize_voice_ogg.await_args.kwargs["provider"] == "gemini"
    for cast in [pair, gemini + [dict(name="C", voice="Zephyr")], [pair[0], gemini[1]],
                 [dict(name=x, voice="Unknown") for x in "ABC"]]:
        fail = await ex._sandbox_rpc("send_voice", dict(text="A: Один\nB: Два", speakers=cast))
        assert not fail["ok"] and fail["max_gemini_speakers"] == 2
        assert len(fail["unresolved_speakers"]) + len(fail["resolved_speakers"]) == len(cast)
    assert project.llm.synthesize_voice_ogg.await_count == 2


def test_sdk_visibility_and_budgets():
    visible = capabilities.render_python_sdk_catalog()
    hidden = capabilities.render_python_sdk_catalog(availability=capabilities.sdk_availability(chat={"allow_voice": 0}))
    for name in ("build_multivoice_track", "dub_video", "tts_to_files", "tts_to_file"):
        assert name in visible and name not in hidden
    for name in ("ffmpeg_run", "mix_or_replace_audio", "trim_media", "convert_media", "concat_videos",
                 "detect_beats", "build_song_mashup", "kimo_call"):
        assert name in visible and name in hidden
    assert "background_task" not in persona.AUTONOMOUS_SKILLS_RULES
    assert "project_control" in persona.AUTONOMOUS_SKILLS_RULES
    build = persona.build_static_system_prompt
    assert len(build(persona.DEFAULT_PERSONAS[0], dict(allow_nsfw=1, allow_stickers=1), [])) <= 15678
    assert max(len(build(p, dict(allow_nsfw=m, allow_stickers=1), _worst_stickers()))
               for p in persona.DEFAULT_PERSONAS for m in (0, 1)) <= 18500
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) <= 30464


async def test_sticky_once_and_close(db):
    assert Settings().default_reasoning_effort == "auto"
    ex = executor(db)
    p = await tool(ex, "create", goal="Сравни версии", next_reasoning_effort="high")
    assert p["effort_mode"] == "auto" and p["effort_applied"] and p["plan_effort"] == "high"
    assert [consume_step_effort(ex.ctx, "auto", i) for i in range(1, 4)] == ["high"] * 3
    assert not ex.ctx.work_state.next_effort
    await tool(ex, "update", plan_id=p["plan_id"], expected_revision=1, effort="low", effort_scope="once")
    assert [consume_step_effort(ex.ctx, "auto", i) for i in (4, 5)] == ["low", "high"]
    await tool(ex, "update", plan_id=p["plan_id"], expected_revision=2, plan_effort="low")
    assert consume_step_effort(ex.ctx, "auto", 6) == "low"
    other = executor(db)
    other.ctx.work_state = await load_work_state(db, other.ctx)
    assert consume_step_effort(other.ctx, "auto", 0, allow_resume=True) == "medium"
    assert "revision_conflict" in (await tool(ex, "complete", expected_revision=1, ok=False))["error"]
    assert (await tool(ex, "complete"))["state"] == "completed"
    assert consume_step_effort(ex.ctx, "auto", 7) == "medium"
    await db.set_setting("reasoning_effort", "minimal")
    pinned = await tool(ex, "create", goal="Заказ", next_reasoning_effort="high")
    assert pinned["effort_mode"] == "fixed:minimal" and not pinned["effort_applied"]
    await tool(ex, "create", goal="Ещё")
    assert (await tool(ex, "cancel", ok=False))["error"] == "ambiguous_plan"
    assert (await tool(ex, "cancel", plan_id=pinned["plan_id"]))["state"] == "cancelled"


@pytest.mark.parametrize("state", ["active", "delegated", "suspended", "awaiting_confirmation"])
async def test_idle_and_multi_turn_ttl(db, state):
    ex = executor(db)
    p = await tool(ex, "create", state=state, goal="Тест")
    assert p["expires_at"] - p["updated_at"] == (ACTIVE_IDLE_TTL if state == "active" else WORK_TTL)
    facts = context_work_facts(ex.ctx)
    assert "age_sec=" in facts and "idle_sec=" in facts
    past = time.time() - 901
    await db.conn.execute("UPDATE work_plans SET updated_at=?, expires_at=?", (past, past + WORK_TTL))
    await db.conn.commit()
    ex.ctx.work_state.plans[p["plan_id"]]["updated_at"] = past
    assert bool(context_work_facts(ex.ctx)) == (state != "active")
    assert bool((await load_work_state(db, ex.ctx)).plans) == (state != "active")


@pytest.mark.parametrize("field", ["next_reasoning_effort", "resume_effort"])
async def test_shadow_handoff_receives_effort(shadow, field):
    args = await prepare(shadow)
    h = args["handoff"]
    p = await tool(shadow, "update", plan_id=h["plan_id"], expected_revision=1, **{field: "high"})
    h["expected_revision"] = p["revision"]
    result = await launch(shadow, args)
    assert result["ok"], result
    c = shadow.ctx
    await asyncio.wait_for(c.bg_tasks._jobs[result["project_id"]]._asyncio_task, 5)
    assert c.llm.chat_complete.await_args_list[0].kwargs["reasoning_effort"] == "high"


def test_duplicate_signal_and_batch_reflection():
    ts = SimpleNamespace(python_runs=[], sandbox_boot_ms_total=0)
    call = SimpleNamespace(duplicate=False, display="уже выполнен в этом ходе", ok=True,
                           args={"code": "api.batch_create([1, 2])"},
                           effects={"sub_rpc_ledger": [{"method": "batch_create"}, {"method": "batch_record_many"}]})
    assert not _is_duplicate(call)
    _record_python_run(ts, call)
    assert ts.python_runs[0]["code"] == call.args["code"]
    del call.duplicate
    assert _is_duplicate(call)
    call.duplicate, call.display = True, "duplicate"
    assert _is_duplicate(call)


async def test_cached_search_sql_and_replies(ctx):
    ex = ToolExecutor(ctx)
    await ctx.db.save_message(ctx.chat_id, 31, 9, "Автор", "", None, "текст", ts=1234, is_bot=True)
    ex._do_chat_search = AsyncMock(return_value=([], dict(unresolved_sender="Ник", hit_cap=False)))
    out = json.loads(await dispatch_chat_history_tool(ex, "chat_search", dict(query="тест", sender="Ник")))
    assert out["matched_count"] == 0 and out["cache_oldest_msg_id"] == out["cache_newest_msg_id"] == 31
    assert out["sender"] == "Ник" and out["cache_total_messages"] == 1 and out["next_before_id"] is None
    assert "повтори" not in str(out) and "hybrid_search" not in str(out)
    sql = await ex.execute("chat_sql", {"sql": "SELECT COUNT(*) FROM messages"})
    assert "coverage_hint" not in sql and "cached_messages" in sql and "oldest_cached_ts" in sql
    assert "newest_cached_ts" in sql and "cache_complete" in sql
    own = await ex._do_reply_to_message(message_id=31, text="Ответ")
    assert own["error"] == "self_reply_forbidden" and own["target_msg_id"] == 31
    ctx.reply_calls_in_turn = 3
    capped = await ex._do_reply_to_message(message_id=32, text="Ответ")
    assert capped["error"] == "reply_limit_reached" and capped["reply_count"] == capped["reply_limit"] == 3


async def test_search_and_consultation_facts(ctx, monkeypatch):
    ex = ToolExecutor(ctx)
    ctx.fish = catalog([dict(voice_id="c" * 32, title="Один"), dict(voice_id="d" * 32, title="Другой")])
    for q, exact in [("Один", 1), ("Нет", 0)]:
        out = json.loads(await ex.execute("voice_settings", dict(action="search", query=q)))
        assert out["query"] == q and out["catalog_hits"] == len(out["candidates"]) == 2
        assert out["exact_matches"] == exact and out["similar_matches"] == 2 - exact
    ctx.fish = catalog()
    assert json.loads(await ex.execute("fish_voice_search", dict(query="Нет")))["catalog_hits"] == 0
    await ctx.db.set_setting("style_coach_enabled", "1")
    monkeypatch.setattr("slavik_bot.style_coach.generate_style_coach_hint",
                        AsyncMock(return_value=dict(ok=True, hint="Реплика", model="m", intensity="soft", latency_ms=7)))
    out = await ex.execute("style_consult", dict(goal="Подача"))
    assert "Реплика" in out and "ПРОСТО ДЕЛАЙ" not in out
    monkeypatch.setattr("slavik_bot.tool_domains.batch_helpers.resolve_lyrics_for_voice_detailed",
                        AsyncMock(return_value=("", "")))
    outcome = await ex.execute_outcome("send_voice", dict(lyrics_query="нет"))
    assert not outcome.ok
    error = json.loads(outcome.raw_out)
    assert error["error"] == "lyrics_not_found" and error["field"] == "lyrics_query" and error["reason"]
    ctx.llm.synthesize_voice_ogg.assert_not_called()


def test_archive_empty_coverage(tmp_path):
    path = tmp_path / "archive.db"
    _make_db(path)
    for video in ("", "Несуществующий"):
        r = TosterArchive(str(path)).search("гидроэлектростанция", None, video=video)
        assert r["matched_count"] == 0 and r["applied_filters"]["video"] == video
        assert r["indexed_videos_count"] == 2 and "hint" not in r


@pytest.mark.parametrize("pct,pressure", [(35, "normal"), (80, "elevated"), (95, "high")])
def test_resource_telemetry(pct, pressure):
    line = SandboxManager.format_resource_line(dict(mem_used_mb=pct, mem_limit_mb=100))
    for part in (f"ram_used_mb={pct}", "ram_limit_mb=100", f"ram_pct={pct}", f"ram_pressure={pressure}"):
        assert part in line
    assert "gc.collect" not in line and "удали" not in line


async def test_failed_dialogue_never_retries_as_single(opus):
    llm = LLMClient(Settings(fish_audio_api_key="offline"))
    calls = []

    async def post(url, **kw):
        text = kw["json"]["text"]
        calls.append(text)
        if text == "два":
            raise RuntimeError("offline")
        return httpx.Response(200, content=opus, request=httpx.Request("POST", url))

    llm._http.post = post
    meta = {}
    try:
        with pytest.raises(RuntimeError, match="offline"):
            await llm.synthesize_voice_ogg("A: один\nB: два", speakers=[
                dict(name="A", voice="Клод"), dict(name="B", voice="Тостер")], meta_out=meta)
        assert set(calls) == {"один", "два"} and meta["synthesized_lines"] == 1
    finally:
        await llm.close()


async def test_batch_duplicate_filename_and_empty_audio(project, opus):
    ex = ToolExecutor(project)
    project.llm.synthesize_voice_ogg = AsyncMock(side_effect=[opus, b""])
    r = await ex._sandbox_rpc("tts_to_files", dict(items=[
        dict(text="раз", filename="x.ogg"), dict(text="два", filename="dir/x.ogg"),
        dict(text="три", filename="y.ogg")]))
    assert r["failed"] == 2 and r["succeeded"] == 1
    assert [item["error"] for item in r["results"][1:]] == ["duplicate_filename", "empty_audio"]
    assert project.rpc_counts["tts"] == 2


async def test_search_window_and_cursor(ctx):
    ex = ToolExecutor(ctx)
    for mid in (20, 30):
        await ctx.db.save_message(ctx.chat_id, mid, 9, "Автор", "", None, "текст")
    hit = dict(msg_id=30, sender="Автор", username="", media_type="", text="текст")
    ex._do_chat_search = AsyncMock(return_value=([hit], dict(hit_cap=True)))
    out = await dispatch_chat_history_tool(ex, "chat_search", dict(query="текст", limit=1))
    assert '"next_before_id": 30' in out and '"has_more_older": true' in out and '"hit_cap": true' in out
    assert "вызови" not in out and "докопаться" not in out


async def test_expired_pending_effort_and_manual_override(db):
    ex = executor(db)
    ex.ctx.chat["reasoning_effort"] = "low"
    plan = await tool(ex, "create", goal="Сравнение", effort="high")
    assert plan["effort_mode"] == "fixed:low" and not plan["effort_applied"]
    ex.ctx.work_state.plans[plan["plan_id"]]["updated_at"] -= ACTIVE_IDLE_TTL + 1
    assert consume_step_effort(ex.ctx, "auto", 1) == "medium"
    assert (await tool(ex, "invalid", ok=False))["error"] == "invalid_action"
