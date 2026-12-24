"""Regression checks at the real storage, tool, scheduler and model boundaries."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from telethon.tl.types import MessageEntityTextUrl

from slavik_bot import background_tasks as bg, art_pipeline as ap, burst_sender as bs
from slavik_bot.db import Database
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains import archive_scan as scan, web_dispatch, web_suite
from slavik_bot.tools import ToolExecutor
from test_v317_background_delegation import _make_ctx
from test_v320_accuracy_and_coherence import _make_img_bytes
from test_v82_live_progress_feedback import _init_db, _fake_client, _make_light_bot


def job(children=()):
    return bg.BackgroundTaskJob(
        job_id="job",
        chat_id=-10,
        sender_id=7,
        sender_name="Оля",
        sender_username="",
        delivery_reply=5,
        delivery_topic=3,
        msg_id=5,
        task="Обработай альбом",
        child_art_job_ids=list(children),
    )


async def test_finalizer_and_child_receipts(tmp_path):
    llm = NS(chat_complete=AsyncMock(return_value={"content": "SILENT"}))
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot.llm, bot.settings, bot.db = llm, NS(), None
    bot._is_write_blocked = lambda _: False
    manager = bg.BackgroundTaskManager(bot)
    ctx = _make_ctx(tmp_path, chat_id=-10, mgr=manager, llm=llm)
    task = job(["a", "b", "c"])
    ctx.art = NS(
        jobs=[ap.ArtJob(i, -10, 7, "Оля", "страница") for i in task.child_art_job_ids]
    )
    await manager._deliver_result(ctx, task, "Картинок нет")
    assert llm.chat_complete.await_count == 1
    assert "арт #c" in str(llm.chat_complete.await_args.args)
    assert not task.delivered and not task.summary
    task.finish_delivery()
    assert task.status == "waiting_art"
    for child in ctx.art.jobs:
        child.status, child.delivered = "done", True
        child.delivery_callback(child)
    assert task.status == "done" and task.delivered
    ctx.art.jobs[0].delivered = False
    ctx.art.jobs[0].status = "interrupted"
    task = job(["a"])
    await manager._deliver_result(ctx, task, "")
    task.finish_delivery()
    assert llm.chat_complete.await_count == 2
    assert "СБОИ ДОЧЕРНИХ" in str(llm.chat_complete.await_args.args)
    assert not task.delivered and task.status == "error"


async def test_targeted_note_and_last_round(tmp_path, monkeypatch):
    manager = bg.BackgroundTaskManager()
    task = job(["a", "b"])
    manager._jobs[task.job_id] = task
    pipe = ap.ArtPipeline(NS(), None, None, None)
    pipe.jobs = [
        ap.ArtJob(i, -10, 7, "Оля", "страница") for i in task.child_art_job_ids
    ]

    def note(target="", actor=7):
        return manager.add_note(
            -10, "job", "Я" * 1200, actor_id=actor, art=pipe, art_job_id=target
        )

    assert not note("wrong")["ok"]
    assert not note()["forwarded_to_child_art_jobs"]
    assert not note("b", 6)["forwarded_to_child_art_jobs"]
    assert note("a")["forwarded_to_child_art_jobs"][0]["job_id"] == "a"
    assert pipe.jobs[0].pending_clarifications == ["Я" * 1200]
    assert not pipe.jobs[1].pending_clarifications
    task.status = "delivering"
    assert not note("b")["ok"]
    task = job()
    manager._jobs["job"] = task
    monkeypatch.setattr(bg, "MAX_BG_STEPS", 0)
    calls = []

    async def chat(messages, **kwargs):
        calls.append(str(messages))
        if len(calls) == 1:
            manager.add_note(
                -10, "job", "Посади рядом со мной", actor_id=9, actor_name="Лёша"
            )
        return {"content": "SILENT"}

    ctx = _make_ctx(tmp_path, chat_id=-10, mgr=manager, llm=NS(chat_complete=chat))
    await manager._run_worker(ctx, task, [], "")
    assert len(calls) == 2 and "Лёша" in calls[1] and "Посади рядом со мной" in calls[1]


async def test_trace_storage_and_zero_offset(tmp_path):
    msg = NS(
        raw_text="🔥ссылка",
        entities=[MessageEntityTextUrl(0, 8, "https://example.org/a")],
    )
    assert bs.extract_text_with_entity_urls(msg) == "[🔥ссылка](https://example.org/a)"
    db = Database(tmp_path / "trace.db")
    await db.connect()
    try:
        for cid in (-10, 10):
            await db.save_turn_trace(
                chat_id=cid,
                user_id=7,
                trigger_msg_id=8,
                model="test",
                steps=[],
                prompt_tokens=0,
                cached_tokens=0,
                completion_tokens=0,
                total_ms=1,
                final_text="Ф" * 4100,
            )
        rows = await db.conn.execute_fetchall(
            "select chat_id,length(final_text) from turn_traces"
        )
        assert dict(rows) == {-10: 4000, 10: 0}
    finally:
        await db.close()


def test_coverage_retry_and_index(monkeypatch):
    monkeypatch.setattr(scan, "PAGE_CHARS", 100)
    vids = {str(i): dict(title="video", date="2026-02-03") for i in range(72)}
    data = dict(
        task="scan",
        videos=vids,
        games={},
        coverage=dict(videos_asked=72, videos_read_whole=72),
        hits=[
            dict(video_id=v, t=50, speaker="A", quote="да", fact="да", kind="прямо")
            for v in vids
        ],
    )
    p = scan.page(data)
    assert p["remaining_videos"] == 0 and len(p["found"]["game_keys"]) == 72
    assert p["next_offset"] == 1
    data["coverage"].update(not_read=[{"video_id": "1"}], videos_read_whole=71)
    p = scan.page(data, 1)
    assert (
        not p["pagination_stable"]
        and "next_offset" not in p
        and p["remaining_videos"] == 1
    )


async def test_qa_requires_evidence_and_cache_size(tmp_path):
    llm = NS(chat_complete=AsyncMock())
    pipe = ap.ArtPipeline(NS(data_dir=tmp_path), None, llm, None)
    im = _make_img_bytes(320, 720)
    base = _make_img_bytes(320, 720, color=(10, 30, 60))
    for fields, expected in [
        ({}, "qa_skipped"),
        ({"transcribed_text": ["А"]}, "qa_skipped"),
        ({"transcribed_text": [""], "neighbor_preserved": True}, "qa_skipped"),
        ({"transcribed_text": ["А"], "neighbor_preserved": True}, ""),
    ]:
        llm.chat_complete.return_value = {"content": json.dumps({"ok": True, **fields})}
        assert await pipe.visual_qa_check(
            im,
            "image/png",
            "Поправь",
            "gpt-6.1-terra",
            False,
            edit_mode=True,
            ref_images=[(base, "image/png")],
        ) == (True, expected)
    pipe._art_orig_cache_max_bytes = len(im)
    pipe._save_art_original_sync(-10, 1, im, "image/png")
    pipe._save_art_original_sync(-10, 2, im + b"x", "image/png")
    assert pipe.load_art_original_sync(-10, 1)[0] == im
    assert pipe.load_art_original_sync(-10, 2) is None


async def test_web_map_and_dispatch():
    page = '<picture><source srcset="big.png 1200w"><img src="preview.jpg"></picture><a href="sprite.png">полный</a>'
    images = web_suite.extract_html_page_images(page, "https://example.org")
    assert [x["url"].split("/")[-1] for x in images] == ["big.png", "sprite.png"]
    ex = NS(
        ctx=NS(),
        _do_web_extract=AsyncMock(
            return_value={"pages": [{"url": "x", "content": "body"}]}
        ),
    )
    await web_dispatch.dispatch_web_tool(
        ex, "web_extract", dict(urls=["x"], include_images=True)
    )
    assert ex._do_web_extract.await_args.kwargs["include_images"] is True


@pytest.mark.parametrize("late", [False, True])
async def test_coach_parallel_and_model_input(tmp_path, monkeypatch, late):
    db, settings, chat = await _init_db(tmp_path)
    started, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def quota(*a):
        await asyncio.wait_for(started.wait(), 2)
        return ""

    async def chat_complete(messages, **kw):
        base = dict(
            model=kw["model"],
            prompt_tokens=1,
            completion_tokens=1,
            latency_ms=1,
            tool_calls=[],
        )
        if "glm" in kw["model"]:
            started.set()
            if late:
                await release.wait()
            return dict(base, content="Уникальная подсказка 8631")
        requests.append(str(messages))
        if len(requests) == 1 and late:
            tc = [
                {
                    "id": "t",
                    "type": "function",
                    "function": {
                        "name": "python_repl",
                        "arguments": '{"code":"print(1)"}',
                    },
                }
            ]
            return dict(
                base,
                content="",
                tool_calls=tc,
                raw_message=dict(role="assistant", content="", tool_calls=tc),
            )
        return dict(base, content="Вижу пересылку. Как прошла выставка?")

    async def tool(self, name, args, call_id=""):
        release.set()
        await asyncio.sleep(0.03)
        from slavik_bot.harness import ToolOutcome

        return ToolOutcome(
            name, call_id, True, "1", "1", side_effects={"status": "queued"}
        )

    try:
        await db.set_setting("style_coach_enabled", "1")
        await db.set_setting("style_coach_mode", "full")
        monkeypatch.setattr(ToolExecutor, "execute_outcome", tool)
        bot = _make_light_bot(
            db,
            llm=NS(chat_complete=chat_complete),
            client=_fake_client([]),
            settings=settings,
            sender=NS(
                send_burst=AsyncMock(return_value=[dict(msg_id=901, text="ответ")])
            ),
        )
        from slavik_bot.memory_engine.engine import System1Result
        from slavik_bot.diagnostics import DiagnosticsMonitor

        bot.diag = DiagnosticsMonitor(db, settings.owner_id)
        bot.memory_engine.recall_system1.return_value = System1Result(
            -1009982, "запрос", "full", 1
        )
        bot.quotas.format_compact_quota_hint = quota
        await bot._generate_and_send_reply(
            chat=chat,
            chat_id=-1009982,
            msg_id=44,
            sender_id=11,
            sender_name="Пётр",
            sender_username="Petya",
            trigger_text="Славик, нарисуй открытку на выставку",
            is_dm=False,
            forwarded=True,
        )
        assert "переслал" in requests[0]
        assert ("Уникальная подсказка 8631" in requests[0]) != late
        assert "Уникальная подсказка 8631" in requests[-1]
        phases = json.loads(
            (
                await db.conn.execute_fetchall(
                    "select phases_json from turn_traces order by id desc limit 1"
                )
            )[0][0]
        )
        assert phases["style_coach_generated"] and phases["style_coach_ok"]
        assert phases["style_coach_delivery_stage"] == (
            "step2_late_join" if late else "step1"
        )
        assert len(phases["gather_branch_status"]) == 19
        assert {"lore_community", "rel_brief", "self_entries", "domain_brief"} <= set(phases["gather_branch_status"])
    finally:
        await db.close()
