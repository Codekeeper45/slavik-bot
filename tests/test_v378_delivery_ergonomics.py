"""v37.8: Delivery Ergonomics & Task Completeness tests (pure agency, real local FS/ZIP/Pillow)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot import background_tasks as bt
from slavik_bot.harness import begin_call_scratch, end_call_scratch
from slavik_bot.netguard import SafeResponse
from slavik_bot.persona import (
    DEFAULT_PERSONAS,
    SLAVIK_DEEP_PROMPT,
    SLAVIK_SELF_CORE,
    build_static_system_prompt,
)
from slavik_bot.sandbox_project import ProjectCheckMixin
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


class _WSAPI(ProjectCheckMixin):
    def __init__(self, ws: Path):
        self._ws = ws

    def _workspace_dir(self) -> Path:
        return self._ws


def _make_png(w: int = 32, h: int = 24, color=(20, 120, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def _make_animated_gif() -> bytes:
    buf = io.BytesIO()
    f1 = Image.new("RGB", (32, 32), (255, 0, 0))
    f2 = Image.new("RGB", (32, 32), (0, 255, 0))
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


def test_prompt_and_schema_budgets_and_core_shas():
    assert len(TOOL_SCHEMAS) == 56
    schema_len = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert schema_len < 30_850, f"TOOL_SCHEMAS too large: {schema_len}"
    assert "deliverables" in bt.TOOL_SCHEMA["function"]["parameters"]["properties"]
    assert bt._tool_timeout_sec("python_repl", {}) == 690.0
    assert hashlib.sha256(SLAVIK_DEEP_PROMPT.encode("utf-8")).hexdigest()[:16] == "d72b4699cf308500"
    assert hashlib.sha256(SLAVIK_SELF_CORE.encode("utf-8")).hexdigest()[:16] == "1003b45ba60a04cd"
    for nsfw in (0, 1):
        sys_p = build_static_system_prompt(DEFAULT_PERSONAS[0], {"chat_id": -1, "allow_nsfw": nsfw}, [])
        assert len(sys_p) < 15_700, f"Static prompt nsfw={nsfw} exceeded budget: {len(sys_p)}"
        assert "package_files" in sys_p


def test_package_files_verified_zip_and_security_guards(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("TOP_SECRET", encoding="utf-8")

    proj = ws / "rust_cli"
    (proj / "src").mkdir(parents=True)
    (proj / "__pycache__").mkdir()
    (proj / ".git").mkdir()
    (proj / "Cargo.toml").write_text('[package]\nname = "demo"\n', encoding="utf-8")
    (proj / "README.md").write_text("# Demo\n`cargo run`\n", encoding="utf-8")
    (proj / "src" / "main.rs").write_text('fn main() { println!("hi"); }\n', encoding="utf-8")
    (proj / "__pycache__" / "junk.pyc").write_bytes(b"junk")
    (proj / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    api = _WSAPI(ws)
    res = api.package_files(["rust_cli"], output="rust_cli.zip")
    assert res["ok"] is True
    assert res["archive_verified"] is True
    assert res["path"] == "/workspace/rust_cli.zip"
    assert (ws / "rust_cli.zip").is_file()
    assert res["bytes"] == (ws / "rust_cli.zip").stat().st_size
    assert res["sha256"] == hashlib.sha256((ws / "rust_cli.zip").read_bytes()).hexdigest()
    assert set(res["files"]) == {"rust_cli/Cargo.toml", "rust_cli/README.md", "rust_cli/src/main.rs"}
    assert any(".git" in s for s in res["skipped"]) and any("__pycache__" in s for s in res["skipped"])

    # Re-packaging "." into existing archive name never self-includes the destination ZIP.
    res2 = api.package_files(".", output="rust_cli.zip")
    assert "rust_cli.zip" not in res2["files"]
    assert res2["archive_verified"] is True

    # Traversal outside workspace blocked.
    with pytest.raises(ValueError, match="outside workspace"):
        api.package_files(["../secret.txt"])

    # Output path inside subdirectory blocked (must stay at /workspace root for delivery tracking).
    with pytest.raises(ValueError, match="top-level"):
        api.package_files(["rust_cli"], output="sub/out.zip")

    # External symlink inside workspace blocked.
    link = proj / "escape.txt"
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="Symlink escapes"):
        api.package_files(["rust_cli"], output="bad.zip")


def test_inspect_artifact_and_render_preview_facts(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    api = _WSAPI(ws)

    # 1. Directory & ZIP
    proj = ws / "app"
    proj.mkdir()
    (proj / "README.md").write_text("# App", encoding="utf-8")
    (proj / "main.py").write_text("import json\nprint(json.dumps(1))\n", encoding="utf-8")
    d_info = api.inspect_artifact("app")
    assert d_info["ok"] is True and d_info["kind"] == "dir" and d_info["has_readme"] is True
    assert d_info["syntax"] == [{"file": "main.py", "ok": True}]
    assert d_info["imports"] == ["json"]

    pkg = api.package_files("app", output="app.zip")
    z_info = api.inspect_artifact(pkg["path"])
    assert z_info["ok"] is True and z_info["kind"] == "zip"
    assert z_info["archive_verified"] is True and z_info["has_readme"] is True

    # Corrupt ZIP reported honestly
    bad_zip = ws / "broken.zip"
    bad_zip.write_bytes(b"PK\x03\x04not-a-valid-zip")
    bz = api.inspect_artifact("broken.zip")
    assert bz["ok"] is False and bz["archive_verified"] is False

    # 2. Image & animated GIF + preview
    (ws / "pic.png").write_bytes(_make_png(80, 40))
    p_info = api.inspect_artifact("pic.png")
    assert p_info["kind"] == "image" and p_info["width"] == 80 and p_info["height"] == 40 and p_info["animated"] is False

    (ws / "anim.gif").write_bytes(_make_animated_gif())
    g_info = api.inspect_artifact("anim.gif")
    assert g_info["kind"] == "image" and g_info["animated"] is True and g_info["frames"] == 2
    g_prev = api.render_preview("anim.gif")
    assert g_prev["ok"] is True and g_prev["renderer"] == "pillow_gif_sheet" and g_prev["js_executed"] is False
    assert (ws / "preview_anim.png").is_file()

    # 3. HTML & SVG inspection
    (ws / "game.html").write_text(
        '<!doctype html><html><head><title>Arcade</title><script src="https://cdn.example/a.js"></script></head>'
        '<body><canvas id="c"></canvas><script>console.log(1)</script></body></html>',
        encoding="utf-8",
    )
    h_info = api.inspect_artifact("game.html")
    assert h_info["kind"] == "html" and h_info["title"] == "Arcade"
    assert h_info["has_canvas"] is True and h_info["script_tag_count"] == 2
    assert h_info["external_urls"] == ["https://cdn.example/a.js"]

    (ws / "icon.svg").write_text('<svg viewBox="0 0 100 100" width="100" height="100"><circle cx="50" cy="50" r="40"/></svg>', encoding="utf-8")
    s_info = api.inspect_artifact("icon.svg")
    assert s_info["kind"] == "svg" and s_info["view_box"] == "0 0 100 100" and s_info["element_count"] == 1

    # 4. Missing file & traversal
    assert api.inspect_artifact("missing.txt")["exists"] is False
    with pytest.raises(ValueError):
        api.inspect_artifact("../escape")


@pytest.mark.asyncio
async def test_generate_arts_to_files_parallel_and_partial_refund(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()

    active = 0
    max_active = 0
    refunded_tickets: list[int] = []
    ticket_seq = 0

    async def _check_and_consume(chat_id, uid, kind="art", is_dm=False):
        nonlocal ticket_seq
        ticket_seq += 1
        if ticket_seq <= 3:
            return NS(allowed=True, ticket=ticket_seq)
        return NS(allowed=False, reason="daily_limit", warning_text="", detail="Лимит картинок исчерпан", retry_after=3600)

    async def _refund_art(chat_id, uid, q):
        refunded_tickets.append(q.ticket)

    async def _generate_sync(**kw):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.08)
            if "FAIL" in kw["raw_request"]:
                raise RuntimeError("moderation_blocked")
            return _make_png(48, 48), "image/png"
        finally:
            active -= 1

    sandbox = NS(
        workspace_for=lambda cid, is_owner=False: ws,
        resolve_workspace_path=lambda cid, fname, is_owner=False, for_write=False: ws / Path(fname).name,
    )
    ctx = ToolContext(
        client=NS(), db=None, llm=None, memory=None,
        quotas=NS(check_and_consume=_check_and_consume, refund_art=_refund_art),
        sender=None, art=NS(generate_sync=_generate_sync), fish=None, sandbox=sandbox,
        settings=NS(owner_id=1, cache_dir=cache, db_path=tmp_path / "t.db"),
        chat={"chat_id": -10, "allow_art": 1},
        chat_id=-10, msg_id=1, sender_id=7, sender_name="Embro", sender_username="embro",
        is_dm=False,
    )
    ex = ToolExecutor(ctx)

    t0 = time.monotonic()
    res = await ex._sandbox_rpc(
        "generate_arts_to_files",
        {
            "concurrency": 3,
            "items": [
                {"prompt": "page 1", "filename": "p1.png"},
                {"prompt": "page 2 FAIL", "filename": "p2.png"},
                {"prompt": "page 3", "filename": "p3.png"},
                {"prompt": "page 4 over quota", "filename": "p4.png"},
            ],
        },
    )
    dt = time.monotonic() - t0
    assert max_active >= 2, "items should run concurrently on host"
    assert dt < 0.22, f"parallel batch took too long: {dt:.2f}s"
    assert res["ok"] is True and res["succeeded"] == 2 and res["failed"] == 2
    assert res["results"][0]["ok"] is True and res["results"][0]["path"] == "/workspace/p1.png"
    assert res["results"][1]["ok"] is False and res["results"][1]["quota_refunded"] is True
    assert res["results"][2]["ok"] is True and res["results"][2]["path"] == "/workspace/p3.png"
    assert res["results"][3]["ok"] is False and res["results"][3]["quota_refunded"] is False
    assert refunded_tickets == [2]
    assert (ws / "p1.png").is_file() and (ws / "p3.png").is_file() and not (ws / "p2.png").exists()


@pytest.mark.asyncio
async def test_background_task_deliverables_and_no_silent_early_return(tmp_path):
    fin_calls: list[dict] = []

    async def _finalize(**kw):
        fin_calls.append(kw)
        return "Готовы 2 из 3 файлов; 3-й ещё в работе."

    sent_calls: list[dict] = []

    async def _send_burst(client, chat_id, text, **kw):
        sent_calls.append({"text": text})
        return [{"msg_id": 910, "text": text, "clean_text": text}]

    bot = NS(
        _is_write_blocked=lambda cid: False,
        _save_bot_message=AsyncMock(),
        finalize_completed_work=_finalize,
    )
    mgr = bt.BackgroundTaskManager(bot)

    worker_prompts: list[str] = []

    async def _llm_complete(messages, **kw):
        worker_prompts.append(str(messages))
        return {"content": "SILENT"}

    ctx = ToolContext(
        client=NS(), db=None, llm=NS(chat_complete=_llm_complete), memory=None, quotas=None,
        sender=NS(send_burst=_send_burst), art=None, fish=None, sandbox=None,
        settings=NS(owner_id=1, default_chat_model="gpt-6.1-terra", db_path=tmp_path / "bg.db"),
        chat={"chat_id": -10, "enabled": 1},
        chat_id=-10, msg_id=10, sender_id=7, sender_name="Embro", sender_username="embro",
        is_dm=False, trigger_text="Сделай 3 страницы и коллаж",
        bg_tasks_enabled=True, bg_tasks=mgr, bg_turn_tools=[],
    )
    start_res = json.loads(
        await bt.execute_tool(
            ctx,
            {
                "action": "start",
                "task": "Нарисуй 3 страницы комикса и собери коллаж",
                "deliverables": ["page_1.png", "page_2.png", "page_3.png", "collage.png"],
            },
        )
    )
    assert start_res["ok"] is True
    jid = start_res["job_id"]
    await asyncio.wait_for(mgr._jobs[jid]._asyncio_task, timeout=5.0)

    # Worker saw deliverables in prompt, and _deliver_result did NOT silently exit despite SILENT text!
    assert "collage.png" in worker_prompts[0]
    assert len(fin_calls) == 1
    assert fin_calls[0]["deliverables"] == ["page_1.png", "page_2.png", "page_3.png", "collage.png"]
    assert sent_calls and "2 из 3" in sent_calls[0]["text"]


@pytest.mark.asyncio
async def test_web_inspect_image_returns_direct_url_and_resolves_tenor_viewer(tmp_path, monkeypatch):
    gif_bytes = _make_animated_gif()
    tenor_page = "https://tenor.com/view/cat-dance-12345"
    direct_gif = "https://media1.tenor.com/m/abc123/cat-dance.gif"

    async def _fake_safe_get(u, **kw):
        if u == tenor_page:
            html = f'<html><head><meta property="og:image" content="{direct_gif}"></head></html>'
            return SafeResponse(url=u, status_code=200, headers={"content-type": "text/html; charset=utf-8"}, content=html.encode())
        if u == direct_gif:
            return SafeResponse(url=direct_gif, status_code=200, headers={"content-type": "image/gif"}, content=gif_bytes)
        raise AssertionError(f"Unexpected URL: {u}")

    monkeypatch.setattr("slavik_bot.tool_domains.web_suite._call_safe_get", _fake_safe_get)
    llm = NS(
        check_image_safety=AsyncMock(return_value={"safe": True, "model": "test", "score": 0.01}),
        vision_describe=AsyncMock(return_value="Кот танцует на гифке"),
    )
    ctx = ToolContext(
        client=NS(), db=NS(log_audit=AsyncMock(), get_setting=AsyncMock(return_value="gemini-3.5-flash-lite")),
        llm=llm, memory=None, quotas=None, sender=None, art=None, fish=None, sandbox=None,
        settings=NS(owner_id=1, google_genai_api_keys=("k1",), default_aux_model="gemini-3.5-flash-lite", default_chat_model="gpt-6.1-terra", db_path=tmp_path / "w.db"),
        chat={"chat_id": -10, "allow_nsfw": 0},
        chat_id=-10, msg_id=1, sender_id=7, sender_name="Embro", sender_username="embro", is_dm=False,
    )
    ex = ToolExecutor(ctx)
    scratch, tok = begin_call_scratch()
    try:
        out = await ex._do_web_inspect_image(tenor_page, question="Что на гифке?")
        assert direct_gif in out
        assert '"mime": "image/gif"' in out
        assert '"animated": true' in out
        assert scratch.side_effects["web_media"] == {
            "direct_url": direct_gif,
            "mime": "image/gif",
            "animated": True,
            "bytes": len(gif_bytes),
        }
    finally:
        end_call_scratch(tok)


@pytest.mark.asyncio
async def test_web_inspect_image_redos_safe_on_adversarial_meta_html(tmp_path, monkeypatch):
    bad_html = ("<meta " * 20_000).encode("utf-8")

    async def _fake_safe_get(u, **kw):
        return SafeResponse(url=u, status_code=200, headers={"content-type": "text/html"}, content=bad_html)

    monkeypatch.setattr("slavik_bot.tool_domains.web_suite._call_safe_get", _fake_safe_get)
    ctx = ToolContext(
        client=NS(), db=NS(log_audit=AsyncMock(), get_setting=AsyncMock(return_value="gemini-3.5-flash-lite")),
        llm=NS(), memory=None, quotas=None, sender=None, art=None, fish=None, sandbox=None,
        settings=NS(owner_id=1, google_genai_api_keys=("k1",), default_aux_model="gemini-3.5-flash-lite", default_chat_model="gpt-6.1-terra", db_path=tmp_path / "w2.db"),
        chat={"chat_id": -10, "allow_nsfw": 0},
        chat_id=-10, msg_id=1, sender_id=7, sender_name="Embro", sender_username="embro", is_dm=False,
    )
    ex = ToolExecutor(ctx)
    t0 = time.monotonic()
    with pytest.raises(ValueError, match="не поддерживаемая картинка"):
        await ex._do_web_inspect_image("https://example.com/adversarial")
    assert time.monotonic() - t0 < 1.0, "HTMLParser must stay linear on adversarial <meta input"


@pytest.mark.asyncio
async def test_generate_arts_to_files_dedups_filenames_and_refunds_on_cancel(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    cache = tmp_path / "cache"
    cache.mkdir()
    skip_flags: list[bool] = []
    refunded: list[int] = []
    seq = 0

    async def _consume(chat_id, uid, kind="art", is_dm=False, skip_cooldown=False):
        nonlocal seq
        seq += 1
        skip_flags.append(bool(skip_cooldown))
        return NS(allowed=True, ticket=seq)

    async def _refund(chat_id, uid, q):
        refunded.append(q.ticket)

    async def _gen_ok(**kw):
        return _make_png(24, 24), "image/png"

    sandbox = NS(
        workspace_for=lambda cid, is_owner=False: ws,
        resolve_workspace_path=lambda cid, fname, is_owner=False, for_write=False: ws / Path(fname).name,
    )
    ctx = ToolContext(
        client=NS(), db=None, llm=None, memory=None,
        quotas=NS(check_and_consume=_consume, refund_art=_refund),
        sender=None, art=NS(generate_sync=_gen_ok), fish=None, sandbox=sandbox,
        settings=NS(owner_id=1, cache_dir=cache, db_path=tmp_path / "t2.db"),
        chat={"chat_id": -10, "allow_art": 1},
        chat_id=-10, msg_id=1, sender_id=7, sender_name="Embro", sender_username="embro", is_dm=False,
    )
    ex = ToolExecutor(ctx)
    res = await ex._sandbox_rpc(
        "generate_arts_to_files",
        {"items": [{"prompt": "a", "filename": "dup.png"}, {"prompt": "b", "filename": "dup.png"}]},
    )
    assert skip_flags == [False, True]
    assert {r["path"] for r in res["results"]} == {"/workspace/dup.png", "/workspace/dup_2.png"}

    # Cancel mid-flight refunds all pre-charged unfinished items
    gate = asyncio.Event()
    async def _gen_hang(**kw):
        gate.set()
        await asyncio.sleep(10)
    ctx.art = NS(generate_sync=_gen_hang)
    task = asyncio.create_task(ex._sandbox_rpc(
        "generate_arts_to_files",
        {"items": [{"prompt": "c1"}, {"prompt": "c2"}]},
    ))
    await gate.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert set(refunded) == {3, 4}
