"""4B. File-backed SQLite, real studio code, local provider and transport doubles."""
import asyncio
import hashlib
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image
from pypdf import PdfReader

from slavik_bot import background_tasks as bg, music_studio, video_director
from slavik_bot.album_batch import TurnAlbum
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.outcome_window import OutcomeWindow
from slavik_bot.operation_registry import OperationRegistry
from slavik_bot.project_artifacts import ArtifactRegistry, ProjectTarget, TelegramTarget, registry_for
from slavik_bot.quotas import QuotaDecision
from slavik_bot.resource_governor import GIB, ResourceGovernor
from slavik_bot.sandbox_repl import SandboxManager, SandboxScope
from slavik_bot.tool_domains import browser_agent, browser_files
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor

CID, UID, TOPIC = -4182, 7, 42
ART = dict(prompt="Мост на рассвете", no_refs=True, composition="solo")


def png(color):
    buf = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture(scope="module")
def audio():
    def silence(fmt):
        return subprocess.check_output(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                                        "anullsrc=r=24000:cl=mono", "-t", "0.25", "-f", fmt, "pipe:1"])
    return silence("ogg"), silence("mp3")


@pytest.fixture
async def ctx(tmp_path, audio):
    db = Database(tmp_path / "project.db")
    await db.connect()
    await db.upsert_chat(CID, title="Студия", chat_type="supergroup")
    await db.update_chat(CID, enabled=1, allow_sandbox=1, sandbox_owner_only=0, allow_art=1,
                         allow_voice=1, allow_music=1, allow_nsfw=1)
    await db.set_setting("visual_qa_enabled", "0")
    await db.set_setting("style_coach_enabled", "0")
    db.memory_engine = engine = MemoryEngine(db)
    await engine.skills.ensure_schema()
    window = OutcomeWindow(engine, None)
    await engine.skills.upsert(chat_id=CID, actor_uid=UID, mutation_key="art", capability="generate_art",
        task_family="комикс", routing={"формат": "панели"}, execution={"палитра": "ультрамарин"})
    settings = Settings(db_path=db.path, cache_dir=tmp_path / "cache", owner_id=101,
                        default_tts_provider="edge", default_tts_voice="ru-RU-DmitryNeural")
    llm = SimpleNamespace(generate_image=AsyncMock(side_effect=[(png("red"), "image/png"), (png("blue"), "image/png")]),
                          chat_complete=AsyncMock(return_value=dict(content="Собрал")),
                          gemini_tts=SimpleNamespace(available=False), synthesize_voice_ogg=AsyncMock(return_value=audio[0]))
    sender = SimpleNamespace(send_file_safe=AsyncMock(return_value=801), send_album_safe=AsyncMock(return_value=[802, 803]),
                             send_burst=AsyncMock(return_value=[{"msg_id": 804}]))
    sandbox = SandboxManager(tmp_path, tmp_path / "worker.py")
    sandbox.governor = ResourceGovernor(lambda: 12 * GIB)
    sandbox._docker = AsyncMock(return_value=(0, ""))
    lock = asyncio.Lock()
    bot = SimpleNamespace(db=db, sandbox=sandbox, sender=sender, llm=llm, settings=settings,
                          ops=OperationRegistry(), client=SimpleNamespace(get_me=AsyncMock(return_value=None)),
                          _chat_lock=lambda cid: lock)
    db.operation_registry = bot.ops
    bot.finalize_completed_work = lambda **kw: bg.slavik_finalize_work_reply(bot, **kw)
    art = ArtPipeline(settings, db, llm, sender, memory_engine=engine, ops=bot.ops)
    art.run_prompt_master = AsyncMock(return_value=dict(prompt="blue bridge", checklist=[]))
    music = music_studio.MusicStudio(settings, db, llm)
    music.call_lyria_openrouter = AsyncMock(return_value=dict(audio_bytes=audio[1], song_plan="plan",
        reasoning_details=[], model="offline", cost_usd=0, latency_ms=1))
    manager = bg.BackgroundTaskManager(bot)
    ctx = ToolContext(bot.client, db, llm, None, SimpleNamespace(check_and_consume=AsyncMock(
        return_value=QuotaDecision(True))), sender, art, None, sandbox, settings, await db.get_chat(CID),
        CID, 51, UID, "Автор", thread_id=TOPIC, turn_id="orig", bg_tasks=manager, bg_tasks_enabled=True,
        project_subjects=(11,), music=music, memory_engine=engine, ops=bot.ops,
        bg_turn_tools=[*TOOL_SCHEMAS, music_studio.TOOL_SCHEMA, browser_agent.TOOL_SCHEMA])
    try:
        yield ctx
    finally:
        await manager.shutdown()
        await asyncio.gather(*art._tasks, return_exceptions=True)
        await window.close()
        await db.close()


@pytest.fixture
def project(ctx):
    scope = SandboxScope(CID, UID, False, "project", "book")
    root = ctx.sandbox.project_root(scope)
    ctx.output_target = ProjectTarget("book", root / "workspace", root / "artifacts", "s1", "orig", scope)
    return ctx


def no_delivery(c):
    c.sender.send_file_safe.assert_not_called()
    c.sender.send_album_safe.assert_not_called()
    c.sender.send_burst.assert_not_called()
    assert not c.sent_media_in_turn and not c.sent_voice_in_turn


async def test_art_staged_with_director_and_projection(project, monkeypatch):
    c = project
    reserve = Mock(side_effect=AssertionError("project reserved Telegram slot"))
    monkeypatch.setattr(TurnAlbum, "reserve", reserve)
    out = await ToolExecutor(c).execute("generate_art", ART)
    assert c.turn_album is None
    reserve.assert_not_called()
    no_delivery(c)
    result = json.loads(out)
    assert result["ok"] and result["staged_in_project"], result
    assert "ультрамарин" in str(c.art.run_prompt_master.await_args.kwargs["lessons"])
    assert result["sha256"] == hashlib.sha256(png("red")).hexdigest()
    assert (result["width"], result["height"], result["mime"]) == (64, 48, "image/png")
    assert result["step_id"] == "s1" and result["producer"] == "art"
    assert (c.output_target.artifacts_dir / result["rel_path"]).read_bytes() == png("red")
    assert not c.art.jobs[-1].delivered


async def test_chat_keeps_album(ctx):
    ctx.output_target = TelegramTarget(CID, TOPIC, 51)
    await ToolExecutor(ctx).execute("generate_art", ART)
    assert ctx.turn_album.art_slots() == 1
    await ctx.turn_album.seal()
    await asyncio.wait_for(asyncio.gather(*ctx.art._tasks), 5)
    ctx.sender.send_file_safe.assert_awaited_once()
    assert ctx.art.jobs[-1].delivered


async def test_voice_music_and_edit(project, audio):
    c, ex = project, ToolExecutor(project)
    voice = json.loads(await ex.execute("send_voice", dict(text="Привет " * 100)))
    assert voice["provider"] == "edge" and voice["voice_id"] == "ru-RU-DmitryNeural"
    assert voice["sha256"] == hashlib.sha256(audio[0]).hexdigest()
    assert voice["path"].endswith(".ogg")
    tts = await ex._sandbox_rpc("tts_to_file", dict(text="Проверка"))
    assert tts["sha256"] == voice["sha256"]
    assert (tts["artifact_id"] == voice["artifact_id"]) == (tts["path"] == voice["path"])
    track = json.loads(await ex.execute("generate_music", dict(prompt="Лёгкая мелодия", title="Рассвет")))
    assert track["title"] == "Рассвет" and track["path"].endswith(".mp3")
    assert track["duration_sec"] > 0 and track["track_id"]
    fetched = json.loads(await ex.execute("generate_music", dict(action="get_track", track_id=track["track_id"],
                                                                send_to_chat=True)))
    assert fetched["staged_in_project"] and fetched["sha256"] == track["sha256"]
    edited = json.loads(await ex.execute("generate_music", dict(action="edit", track_id=track["track_id"],
                                                                prompt="Сделай тише")))
    assert edited["staged_in_project"] and edited["parent_track_id"] == track["track_id"]
    assert {r["producer"] for r in registry_for(c).scan()} == {"voice", "music"}
    no_delivery(c)


async def test_inventory_and_finalizer_nested_paths(project, tmp_path):
    c, ex = project, ToolExecutor(project)
    target = c.output_target
    reg = registry_for(c)
    for name in ("staging/file", "before/file", ".tmp", "p.part", "p.tmp", "tmp_x", ".x/secret", "p_clips.json"):
        fp = target.workspace_dir / name
        fp.parent.mkdir(exist_ok=True)
        fp.write_bytes(b"excluded")
    (target.artifacts_dir / "escape").symlink_to(tmp_path)
    (target.workspace_dir / "link").symlink_to(tmp_path / "project.db")
    for bad in ("/artifacts/escape/project.db", "/workspace/link", "/artifacts/../workspace/a",
                "/workspace/a/../b", "/chat_workspace/a", "/etc/passwd"):
        with pytest.raises(ValueError):
            c.sandbox.resolve_workspace_path(target.scope, bad, for_write=True)
        with pytest.raises(ValueError):
            reg.register_file(bad)
    p1 = reg.write_artifact("panels/p1.png", png("blue"), producer="art")
    reg.write_artifact("panels/copy.png", png("blue"), producer="art")
    p2 = reg.write_artifact("panels/p2.png", png("red"), producer="art")
    book = c.sandbox.resolve_workspace_path(target.scope, "/workspace/out/book.pdf", for_write=True)
    book.parent.mkdir()
    book.write_bytes(b"%PDF-1.7\n")
    assert len(reg.scan()) == 4
    copy = reg.register_file("/artifacts/panels/copy.png")
    assert copy["sha256"] == p1["sha256"] and copy["artifact_id"] != p1["artifact_id"]
    assert {r["kind"] for r in reg.refs} == {"pdf", "image"}
    paths = [p1["container_path"], p2["container_path"]]
    for method, args in [("send_album", dict(paths=paths)), ("send_file", dict(path="/workspace/out/book.pdf")),
                         ("send_photo", dict(path=paths[0])), ("send_sticker_file", dict(path=paths[0]))]:
        res = await ex._sandbox_rpc(method, args)
        assert res["ok"] and res["artifact_id"] and res["staged_in_project"]
    no_delivery(c)
    c.sandbox_scope = target.scope
    c.output_target = TelegramTarget(CID, TOPIC, 51)
    res = json.loads(await bg._exec_deliver_workspace_media(ex, dict(kind="album", paths=paths)))
    assert res["sent_msg_ids"] == [802, 803]
    res = json.loads(await bg._exec_deliver_workspace_media(ex, dict(path="/workspace/out/book.pdf")))
    assert res["sent_msg_id"] == 801
    assert c.sender.send_album_safe.await_args.kwargs["thread_id"] == TOPIC
    assert c.sender.send_file_safe.await_args.args[2].getvalue() == book.read_bytes()


async def test_browser_download_and_child_screenshot(project, monkeypatch):
    c, ex = project, ToolExecutor(project)
    manager = browser_agent.BrowserAgentManager(c.bg_tasks.bot)
    deliver = AsyncMock()
    monkeypatch.setattr(manager, "_deliver_completion", deliver)
    scope = "sl-" + "e" * 32
    result = await browser_files.deliver(ex, scope, {"action": "download", "send": True}, "book.pdf", b"%PDF-1.6")
    assert result["staged_in_project"] and not result["sent"]

    async def run(ctx, executor, **kwargs):
        shot = await browser_files.deliver(executor, scope, {"action": "screenshot"}, "shot.png", png("red"))
        return dict(ok=True, summary="Проверил", artifacts=[shot["artifact"]], screenshot=shot["artifact"])

    monkeypatch.setattr(browser_agent, "run_browser_subagent", run)
    info = manager.spawn_background(c, ex, task="Проверь страницу", want_screenshot=True)
    child = manager.jobs[info["job_id"]]
    await asyncio.wait_for(child._asyncio_task, 3)
    assert child.status == "done" and child.screenshot and not child.delivered
    deliver.assert_not_called()
    assert {(r["producer"], r["kind"]) for r in registry_for(c).scan()} == {("browser", "image"), ("browser", "pdf")}
    no_delivery(c)


def call(name, **args):
    return dict(content="", tool_calls=[dict(id="call-" + name, type="function",
        function=dict(name=name, arguments=json.dumps(args, ensure_ascii=False)))])


async def test_director_fallback_registers_without_delivery(project, monkeypatch):
    c, ex = project, ToolExecutor(project)
    c.llm.chat_complete.side_effect = [call("python_repl", code="print(1)"),
                                       dict(content="готово"), dict(content="готово")]
    paths = []

    async def execute(**kwargs):
        code = kwargs["code"]
        if "FALLBACK" not in code:
            return {"ok": True}
        root = c.output_target.workspace_dir
        (root / "cut.mp4").write_bytes(b"v" * 61000)
        # Run the repository fallback, simulate probe and route its real path through the host RPC.
        exec(code.replace("/workspace/*", str(root / "*")), {
            "probe_media": lambda _: dict(ok=True, duration=6, width=100),
            "send_video": lambda path: paths.append(Path(path).name) or dict(ok=True, staged_in_project=True)})
        return dict(ok=True, stdout=json.dumps(await kwargs["rpc_handler"]("send_video", dict(path=paths[0]))))

    monkeypatch.setattr(c.sandbox, "execute", execute)
    result = await video_director.run_video_director(ex, c, dict(brief="Собери видео"))
    assert paths == ["cut.mp4"] and "staged_in_project" in result, result
    assert registry_for(c).refs[0]["producer"] == "video"
    no_delivery(c)


# This fixed, test-owned program runs on real project files. The local adapter only
# substitutes mount points. No model-generated code runs on the host.
COMPOSE = """
from pathlib import Path
from PIL import Image
from pypdf import PdfWriter
import io
assets = Path('/artifacts')
pages = [Image.open(p) for p in sorted(assets.glob('*.png'))]
stream = io.BytesIO()
pages[0].save(stream, format='PDF', save_all=True, append_images=pages[1:])
book = PdfWriter(clone_from=stream)
for suffix in ['ogg', 'mp3']:
    book.add_attachment('track.' + suffix, next(assets.glob('*.' + suffix)).read_bytes())
out = Path('/workspace/out/book.pdf')
out.parent.mkdir()
book.write(out)
"""


async def start(c):
    out = await ToolExecutor(c).execute_outcome("project_control", dict(action="start", task="Собери озвученный комикс"))
    assert out.ok, out.display_out
    return c.bg_tasks._jobs[json.loads(out.display_out)["job_id"]]


def studio_calls():
    return [call("generate_art", **ART), call("generate_art", **dict(ART, prompt="Мост вечером")),
            call("send_voice", text="Всё начинается с моста"), call("generate_music", prompt="Рассвет")]


async def test_composite_to_one_confirmed_receipt(ctx, audio, monkeypatch):
    c, bot = ctx, ctx.bg_tasks.bot
    calls = iter([*studio_calls(), call("python_repl", code=COMPOSE.strip()), dict(content="Комикс готов"),
                  call("deliver_workspace_media", kind="file", path="/workspace/out/book.pdf",
                       caption="Слышишь, как просыпается мост?"), dict(content="SILENT")])
    final = []
    phases = []
    original = c.bg_tasks.store.delivery_intent

    async def intent(fence, iid, state, *args, **kwargs):
        phases.append(state)
        return await original(fence, iid, state, *args, **kwargs)

    async def model(messages, **kwargs):
        assert not bot._chat_lock(CID).locked()
        if kwargs["session_key"].startswith("finalize_"):
            final.append(str(messages))
        return next(calls)

    async def execute(**kwargs):
        no_delivery(c)
        assert kwargs["code"] == COMPOSE.strip()
        target = kwargs["rpc_handler"].__self__.ctx.output_target
        assert isinstance(target, ProjectTarget) and target.scope == kwargs["chat_id"]
        code = COMPOSE.replace("/workspace", str(target.workspace_dir)).replace("/artifacts", str(target.artifacts_dir))
        exec(code, {})
        result = await kwargs["rpc_handler"]("send_file", dict(path="/workspace/out/book.pdf"))
        assert result["staged_in_project"]
        return dict(ok=True, stdout=json.dumps(result))

    monkeypatch.setattr(c.bg_tasks.store, "delivery_intent", intent)
    monkeypatch.setattr(c.sandbox, "execute", execute)
    c.llm.chat_complete = model
    job = await start(c)
    await asyncio.wait_for(job._asyncio_task, 10)
    row = await c.bg_tasks.store.get(job.job_id)
    refs = json.loads(row["artifacts_json"])["refs"]
    assert sorted(r["producer"] for r in refs) == ["art", "art", "music", "python_repl", "voice"], row["checkpoint_json"]
    assert job.status == "done" and job.delivered and job.sent_msg_ids == [801]
    assert job.child_update.is_set()
    assert len(final) == 2 and all(r["container_path"] in final[0] for r in refs)
    assert phases == ["prepared", "sending", "confirmed"]
    c.sender.send_file_safe.assert_awaited_once()
    c.sender.send_burst.assert_not_called()
    c.sender.send_album_safe.assert_not_called()
    args, kw = c.sender.send_file_safe.await_args
    assert kw["thread_id"] == TOPIC and kw["reply_to"] == 51 and args[1] == CID
    assert kw["caption"] == "Слышишь, как просыпается мост?"
    pdf = PdfReader(io.BytesIO(args[2].getvalue()))
    assert len(pdf.pages) == 2 and pdf.attachments["track.ogg"] == [audio[0]]
    assert pdf.attachments["track.mp3"] == [audio[1]]
    delivered, = [r for r in refs if r["delivered"]]
    assert delivered["kind"] == "pdf" and delivered["delivered_msg_ids"] == [801]
    assert delivered["sha256"] == hashlib.sha256(args[2].getvalue()).hexdigest()
    assert refs == json.loads(row["checkpoint_json"])["artifact_refs"]
    intent = json.loads(row["delivery_json"])["delivery_intent"]
    assert intent["state"] == "confirmed" and delivered["delivered_intent_id"] == intent["id"]
    receipt = await (await c.db.conn.execute("SELECT operation_id,target_thread FROM delivery_receipts WHERE msg_id=801")).fetchone()
    assert tuple(receipt) == (job.job_id, TOPIC)
    assert c.memory_engine.outcome_window.by_delivery[CID, 801].operation_id == job.job_id


@pytest.mark.parametrize("who", ["subject", "origin", "note", "requester"])
async def test_forget_before_telegram(ctx, who):
    c = ctx
    entered = asyncio.Event()
    uid = dict(subject=11, origin=12, note=13, requester=UID)[who]
    if who == "origin":
        # The original message can be indexed after the project is opened.
        c.project_origins = ((CID, 70, 1),)
    c.llm.chat_complete.side_effect = [*studio_calls(), dict(content="Готово")]

    async def finish(**kw):
        assert isinstance(kw["executor"].ctx.output_target, TelegramTarget)
        assert len(kw["workspace_files"]) == 4
        entered.set()
        await asyncio.Event().wait()

    c.bg_tasks.bot.finalize_completed_work = finish
    job = await start(c)
    await asyncio.wait_for(entered.wait(), 8)
    if who == "origin":
        await c.db.save_message(CID, 70, uid, "Фото", "", None, "Источник", thread_id=TOPIC)
        row = await c.bg_tasks.store.get(job.job_id)
        assert str(uid) not in json.loads(row["privacy_scope_json"])["subjects"]
    if who == "note":
        await c.bg_tasks.store.append_note(job.job_id, "Поправка", author_id=uid, source_msg_id=71)
    root = c.sandbox.project_root(job.runtime.scope)
    assert all((root / sub).is_dir() for sub in ("workspace", "staging", "artifacts"))
    stats = await asyncio.wait_for(c.memory_engine.forget_user(chat_id=CID, user_id=uid), 5)
    assert stats["erased_projects"] == 1 and not root.exists()
    assert not await c.bg_tasks.store.delivery_intent(job.runtime.fence, "late", "prepared")
    assert not await c.db.list_recent_music_tracks(CID)
    assert job._asyncio_task.done()
    no_delivery(c)


@pytest.mark.parametrize("tool", ["generate_art", "python_repl"])
async def test_forget_during_render_or_assembly(ctx, monkeypatch, tool):
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def hold(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    c = ctx
    monkeypatch.setattr(c.sandbox, "execute", hold)
    c.llm.generate_image = hold
    c.llm.chat_complete.side_effect = [call(tool, **(ART if tool == "generate_art" else {"code": "print(1)"}))]
    job = await start(c)
    await asyncio.wait_for(entered.wait(), 5)
    root = c.sandbox.project_root(job.runtime.scope)
    if tool == "generate_art":
        assert not c.art._collect_resumable_specs() and not c.art.jobs[-1].delivered
    await asyncio.wait_for(c.memory_engine.forget_user(chat_id=CID, user_id=11), 5)
    assert stopped.is_set() and not root.exists()
    no_delivery(c)


async def test_mounts_only_for_project(project, monkeypatch):
    c = project
    spawn = AsyncMock()
    stdout = asyncio.StreamReader()
    stdout.feed_data(b'{"type":"ready"}\n')
    spawn.return_value = SimpleNamespace(stdout=stdout, stderr=None)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    target = c.output_target
    session = await c.sandbox._spawn_container_proc(cname="local", ws=target.workspace_dir, scope=target.scope)
    await session.stderr_task
    cmd = spawn.await_args.args
    assert f"{target.artifacts_dir}:/artifacts:rw" in cmd and f"{target.workspace_dir}:/workspace:rw" in cmd
    assert not any("/staging" in x or "/chat_workspace" in x for x in cmd)


async def test_prepared_then_forget_never_sends(ctx, monkeypatch):
    c = ctx
    entered = asyncio.Event()
    original = c.bg_tasks.store.delivery_intent

    async def prepare(fence, iid, state, *args, **kwargs):
        ok = await original(fence, iid, state, *args, **kwargs)
        if ok and state == "prepared":
            entered.set()
            await asyncio.Event().wait()
        return ok

    async def finalize(**kw):
        await bg._exec_deliver_workspace_media(kw["executor"], dict(kind="photo", path=kw["workspace_files"][0]["path"]))
        return "SILENT"

    monkeypatch.setattr(c.bg_tasks.store, "delivery_intent", prepare)
    c.bg_tasks.bot.finalize_completed_work = finalize
    c.llm.chat_complete.side_effect = [call("generate_art", **ART), dict(content="Готово")]
    job = await start(c)
    await asyncio.wait_for(entered.wait(), 5)
    root = c.sandbox.project_root(job.runtime.scope)
    await asyncio.wait_for(c.memory_engine.forget_user(chat_id=CID, user_id=11), 5)
    assert not root.exists() and not c.art.jobs
    no_delivery(c)


async def test_project_album_duplicate_recovery_and_forget(ctx):
    c = ctx

    async def finalize(**kw):
        ex = kw["executor"]
        paths = [r["path"] for r in kw["workspace_files"]]
        sent = json.loads(await bg._exec_deliver_workspace_media(ex, dict(kind="album", paths=paths)))
        duplicate = json.loads(await bg._exec_deliver_workspace_media(ex, dict(kind="photo", path=paths[0])))
        assert sent["sent_msg_ids"] == [802, 803] and duplicate["error"] == "duplicate"
        kw["delivery_state"].update(sent_media=True)
        return "SILENT"

    c.bg_tasks.bot.finalize_completed_work = finalize
    c.llm.chat_complete.side_effect = [*studio_calls()[:2], dict(content="Готово")]
    job = await start(c)
    await asyncio.wait_for(job._asyncio_task, 5)
    c.sender.send_album_safe.assert_awaited_once()
    c.sender.send_file_safe.assert_not_called()
    c.sender.send_burst.assert_not_called()
    row = await c.bg_tasks.store.get(job.job_id)
    restored = ArtifactRegistry(job.runtime.registry.target, json.loads(row["checkpoint_json"])["artifact_refs"])
    assert len(restored.scan()) == 2 and not restored.overview()
    assert job.delivered and all(r["delivered_intent_id"] for r in restored.refs)
    assert len(c.memory_engine.outcome_window.by_delivery) == 2
    await c.memory_engine.forget_user(chat_id=CID, user_id=11)
    assert not c.memory_engine.outcome_window.by_delivery


async def test_project_sheet_and_failed_art_stay_local(project, monkeypatch):
    c = project
    monkeypatch.setattr("slavik_bot.art_pipeline.slice_sticker_sheet",
                        lambda *a, **kw: [png(color) for color in ("red", "green", "yellow", "blue")])
    ex = ToolExecutor(c)
    result = json.loads(await ex.execute("generate_sticker_set", dict(prompt="Четыре настроения", count=4)))
    assert result["staged_in_project"] and len(result["artifacts"]) == 4
    c.llm.generate_image.side_effect = RuntimeError("offline")
    failed = await ex.execute_outcome("generate_art", ART)
    assert not failed.ok and not json.loads(failed.raw_out)["ok"]
    no_delivery(c)
