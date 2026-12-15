"""Regression fixtures from review 15. No model, Telegram or browser traffic."""
import ast
import io
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot import analysis_jobs, bot_buttons, scenes, style_coach, turn_context
from slavik_bot.art_evidence import caption_strip
from slavik_bot.db import Database
from slavik_bot.search_notebook import research_history, research_step
from slavik_bot.tool_domains import browser, browser_agent, dispatch, toster_archive, web_dispatch
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


@pytest.fixture
def ex(tmp_path):
    return ToolExecutor(ToolContext(
        client=None, db=None, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
        sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "qa.db"),
        chat={}, chat_id=-10055, msg_id=5, sender_id=2, sender_name="А", thread_id=7, browser_enabled=True,
    ))


async def test_dispatch_and_unknown(ex):
    result = await ex.execute_outcome("browser_agent", {"action": "status"})
    assert result.ok and '"jobs": []' in result.display_out
    unknown = await ex.execute_outcome("unknown", {})
    assert (unknown.ok, unknown.status) == (False, "unavailable")
    assert browser.BATCH_SCHEMA["items"]["required"] == ["action"]


async def test_schema_reaches_real_dispatch_branch(ex):
    """Stop on entry to a real handler so the contract probe cannot initiate a side effect."""
    schemas = [*TOOL_SCHEMAS, browser.TOOL_SCHEMA, browser_agent.TOOL_SCHEMA,
               toster_archive.TOOL_SCHEMA, bot_buttons.TOOL_SCHEMA, analysis_jobs.JOB, turn_context.DELIVERY]
    paths = {}
    for module in [dispatch, web_dispatch]:
        branches = set()
        for branch in ast.walk(ast.parse(Path(module.__file__).read_text())):
            if isinstance(branch, ast.If) and ast.unparse(branch.test).startswith(("name == ", "name in (")):
                branches.add(branch.body[0].lineno)
        paths[module.__file__] = branches

    class Routed(BaseException):
        pass

    def trace(frame, event, arg):
        if event == "line" and frame.f_lineno in paths.get(frame.f_code.co_filename, ()):
            raise Routed()
        return trace

    for schema in schemas:
        name = schema["function"]["name"]
        old = sys.gettrace()
        try:
            sys.settrace(trace)
            output = await ex.execute_outcome(name, {})
        except Routed:
            continue
        finally:
            sys.settrace(old)
        pytest.fail(f"{name} missing handler: {output.status}")


async def test_editor_is_not_an_action(monkeypatch):
    for text in ("KEEP", "[SILENT]", "[REACT]"):
        monkeypatch.setattr(style_coach, "generate_post_tool_style_pass", AsyncMock(return_value={"ok": True, "hint": text}))
        draft = "Вот найденный ответ со ссылкой на конкретное сообщение"
        assert await style_coach.edit_draft(None, gpt_draft=draft) == {"decision": "keep", "draft": draft}


async def test_scoped_continuation(ex, tmp_path):
    ctx = ex.ctx
    ctx.db = db = Database(tmp_path / "research.db")
    await db.connect()
    try:
        ctx.trigger_text = "Найди первую публикацию"
        raw = "#12 https://example.org/a"
        assert "2 из 2" in await research_step(ctx, "web_search", {"query": "урара"}, raw, "completed")
        ctx.msg_id = 6
        ctx.research_id = 0
        saved = await ex.execute_outcome("remember", {"research_ref": "R-5", "statement": "Это репост"})
        assert saved.ok, saved.display_out
        assert "0 из 2" in await research_step(ctx, "web_search", {}, raw, "completed")
        assert "R-5" in (await ex.execute_outcome("recall", {"lane": "research"})).display_out
        assert "репост" in (await ex.execute_outcome("memory_open", {"ref": "R-5"})).display_out
        ctx.sender_id = 4
        assert not await research_history(ctx)
        ctx.sender_id, ctx.thread_id = 2, 9
        assert not await research_history(ctx)
        ctx.thread_id, ctx.is_dm = 7, True
        with pytest.raises(ValueError):
            await research_history(ctx)
        ctx.is_dm = False
        await db.conn.execute("UPDATE research_steps SET ts=0")
        await db.conn.commit()
        assert not await research_history(ctx)
    finally:
        await db.close()


def test_event_windows_and_continuation(tmp_path):
    from test_v104_toster_archive_tool import _make_db

    path = tmp_path / "archive.db"
    _make_db(path)
    archive = toster_archive.TosterArchive(str(path))
    args = ["мирный", "город", "голосую"]
    page = archive.events(args, limit=1)
    assert page["candidates"] == 2 and page["next_offset"] == 1
    event = page["events"][0]
    assert event["hits"] == [1, 2] and len(event["speakers"]) == 2 and event["url"]
    assert archive.events(args, offset=1)["events"][0]["hits"] == [3]
    assert not archive.events(["крендель"])["events"]


def test_literal_caption_keeps_picture():
    base = Image.new("RGB", (512, 512), "blue")
    buf = io.BytesIO()
    base.save(buf, "PNG")
    out = Image.open(io.BytesIO(caption_strip(buf.getvalue(), "Точная подпись №1")))
    assert out.height > 512 and out.crop((0, 0, 512, 512)).tobytes() == base.tobytes()


def test_progress_is_separate_and_queued_is_not_lost():
    def span(kind, **data):
        return dict(kind=kind, data=data, ts=3, ok=1, ms=20, job_id="")
    spans = [span("tool.chat_update", sent_ids=[4]), span("tool.generate_art", status="queued"),
             span("answer.result", final="", suppressed="silent_opt_out")]
    receipt = dict(msg_id=4, ts=2, verified=1)
    info = scenes.task_summary(spans, [receipt], 1)
    assert info["queued_without_receipt"] and not info["signals"]
    assert info["first_non_progress_ms"] is None and info["first_receipt_ms"] == 1000


def test_caption_preserves_source_typography_without_guessing():
    from slavik_bot.art_evidence import literal_caption
    source = 'надпись:\nврач сел и сказал:"ложите сюда свою голову."'
    selected = 'врач сел и сказал: «ложите сюда свою голову.»'
    assert literal_caption(source, selected) == source.splitlines()[1]
    assert literal_caption(source, 'Положите голову') == 'Положите голову'
    assert literal_caption('А «Б»\nА "Б"', 'А“Б”') == 'А“Б”'


def test_restart_guard_waits_for_summary_and_browser():
    import json
    from scripts.restart_guard import scan

    def event(kind):
        return json.dumps(dict(ts=10, event=kind, chat_id=-5, data={"job_id": "abc"}))
    rows = [event("summary_started"), event("browser_job_started")]
    assert len(scan(rows, 1)) == 2
    rows.append(event("summary_finished"))
    assert len(scan(rows, 1)) == 1
    assert not scan(rows + [event("browser_job_finished")], 1)


def test_replay_completion_is_not_a_grade():
    from scripts.replay_history import mark_replay_evidence

    result = {"passed": True, "score": 100, "tool_errors_count": 2,
              "auto_checks": {"passed": True, "score": 100, "passed_rules": ["no_hard_error"]},
              "artifact_qa": {"checked": 0, "all_ok": True}}
    mark_replay_evidence(result)
    assert result["technical_checks"]["passed"] is True
    assert result["passed"] is result["score"] is result["artifact_verified"] is None
