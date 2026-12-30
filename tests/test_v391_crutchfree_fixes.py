"""v39.1 regression & architecture tests (including all Opus 5.6 P0/P1/P2/P3 hardening):
1. Isolated headless browser HTML preview (`--network=none`, `--name` cleanup on timeout/cancel,
   subdirectory asset copying, `missing_local_assets`, `safe_read_workspace` anti-symlink,
   non-blocking `governor.reserve(..., wait=False)`, honest WeasyPrint fallback, `full_page`).
2. `origin_reply` fact propagation (`msg_ids`-only in `spec_json`, live non-deleted text resolution,
   survives `restore()`, reaches finalizer without `: ):` glitch).
3. Immediate honest `send_file` / `send_photo` (no hidden outbox dropping loop charts!) + explicit
   `replace_msg_id` (edits own message only, rejects foreign message IDs).
4. Fair ref-slot allocation (`layout_ref_slots_multi`) + structured art lineage & cast
   (`parent_art_msg_id` even without `refs`, branching children, target guarantee in >12 chains,
   untargeted `recent_ags[-5:]` without mixing unrelated cast).
5. Clean `vision_describe` NSFW framing without irrelevant character/clothing boilerplate.
"""
from __future__ import annotations

import asyncio
import io
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot.background_tasks import BackgroundTaskManager, _finalize_scoped
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.project_store import ProjectStore
from slavik_bot.sandbox_project import ProjectCheckMixin
from slavik_bot.sandbox_repl import SandboxManager, scope_for
from slavik_bot.tool_domains.batch_helpers import layout_ref_slots, layout_ref_slots_multi
from slavik_bot.tool_domains.memory_agency import handle_memory_tool
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_ctx(
    *,
    settings: Settings,
    chat: dict,
    chat_id: int,
    msg_id: int = 100,
    sender_id: int = 7,
    sender_name: str = "Embro",
    db=None,
    llm=None,
    quotas=None,
    sender=None,
    client=None,
    sandbox=None,
    is_owner_verified: bool = True,
) -> ToolContext:
    return ToolContext(
        client=client,
        db=db if db is not None else SimpleNamespace(),
        llm=llm if llm is not None else SimpleNamespace(),
        memory=SimpleNamespace(),
        quotas=quotas if quotas is not None else SimpleNamespace(),
        sender=sender if sender is not None else SimpleNamespace(),
        art=SimpleNamespace(),
        fish=SimpleNamespace(),
        sandbox=sandbox if sandbox is not None else SimpleNamespace(),
        settings=settings,
        chat=chat,
        chat_id=chat_id,
        msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        is_owner_verified=is_owner_verified,
    )


def _png_bytes(w: int = 320, h: int = 200, color=(40, 80, 120)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. Real headless browser HTML preview (--network=none) + cleanup + security
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_render_html_browser_isolated_subdirs_and_js_metrics(tmp_path: Path, monkeypatch):
    reserved_calls: list[tuple[str, dict]] = []

    class _FakeGovernor:
        @asynccontextmanager
        async def reserve(self, kind: str, **kwargs):
            reserved_calls.append((kind, kwargs))
            yield object()

    sandbox = SandboxManager(tmp_path / "data", tmp_path / "worker.py")
    sandbox.governor = _FakeGovernor()
    settings = Settings(db_path=tmp_path / "s.db")
    ctx = _make_ctx(
        settings=settings,
        chat={"chat_id": 42, "title": "Светлый Уголок", "allow_nsfw": 0},
        chat_id=42,
        msg_id=100,
        sandbox=sandbox,
    )
    chat_ws = sandbox.workspace_for(scope_for(ctx), is_owner=True)
    site_dir = chat_ws / "site"
    (site_dir / "css").mkdir(parents=True)
    (site_dir / "css" / "app.css").write_text("body { color: #eee; }", encoding="utf-8")
    (site_dir / "tiho_1mb.html").write_text(
        "<!doctype html><html><head><title>Тихо</title><link rel='stylesheet' href='css/app.css'></head>"
        "<body><main id='app'></main><script>document.getElementById('app').textContent='OK';</script></body></html>",
        encoding="utf-8",
    )
    te = ToolExecutor(ctx)

    captured_cmds: list[list[str]] = []
    staged_had_subdir_css = False

    async def _fake_exec(*cmd, **kwargs):
        nonlocal staged_had_subdir_css
        cmd_list = [str(x) for x in cmd]
        captured_cmds.append(cmd_list)
        in_host = None
        out_host = None
        for i, tok in enumerate(cmd_list):
            if tok == "-v" and i + 1 < len(cmd_list):
                if ":/in:" in cmd_list[i + 1]:
                    in_host = Path(cmd_list[i + 1].split(":/in:", 1)[0])
                elif ":/out:" in cmd_list[i + 1]:
                    out_host = Path(cmd_list[i + 1].split(":/out:", 1)[0])
        assert in_host is not None and out_host is not None
        staged_had_subdir_css = (in_host / "css" / "app.css").is_file()
        (out_host / "shot.png").write_bytes(_png_bytes(1280, 1600))
        (out_host / "meta.json").write_text(
            json.dumps({
                "title": "Тихо",
                "scroll_width": 1280,
                "client_width": 1280,
                "scroll_height": 1600,
                "overflow_x": False,
                "dom_text_chars": 412,
                "interactive_elements": 7,
                "console_errors": ["warn_as_err"],
                "page_errors": [],
                "blocked_external_urls": ["https://cdn.example.com/font.css"],
                "missing_local_assets": ["img/missing.png"],
            }),
            encoding="utf-8",
        )

        class _Proc:
            returncode = 0

            async def communicate(self):
                return b"", b""

        return _Proc()

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(ToolExecutor, "_resolve_html_browser_image", AsyncMock(return_value="slavik-browser:1.13.0-7"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    res = await te._do_render_html_browser(
        path="/workspace/site/tiho_1mb.html",
        output="preview_tiho.png",
        width=1280,
        height=800,
        wait_ms=600,
        full_page=True,
    )
    assert res["ok"] is True
    assert staged_had_subdir_css is True
    assert res["renderer"] == "container_camoufox"
    assert res["js_executed"] is True
    assert res["full_page"] is True
    assert res["overflow_x"] is False
    assert res["dom_text_chars"] == 412
    assert res["interactive_elements"] == 7
    assert res["console_errors"] == ["warn_as_err"]
    assert res["blocked_external_urls"] == ["https://cdn.example.com/font.css"]
    assert res["missing_local_assets"] == ["img/missing.png"]
    assert (chat_ws / "preview_tiho.png").is_file()
    assert reserved_calls == [("browser_session", {"wait": False})]

    cmd0 = captured_cmds[0]
    assert "--network=none" in cmd0
    assert "--read-only" in cmd0
    assert "--cap-drop=ALL" in cmd0
    assert "--pull=never" in cmd0
    assert "--name" in cmd0
    assert cmd0[cmd0.index("--name") + 1].startswith(sandbox.container_prefix)
    assert "--pids-limit=256" in cmd0
    assert "MOZ_HEADLESS=1" in cmd0
    dd_idx = cmd0.index("--")
    assert cmd0[dd_idx + 1 : dd_idx + 6] == ["tiho_1mb.html", "1280", "800", "600", "1"]
    script_arg = cmd0[cmd0.index("slavik-browser:1.13.0-7") + 2]
    assert "process.argv.slice(1)" in script_arg
    assert "browser_hard_timeout" in script_arg


@pytest.mark.asyncio
async def test_render_html_browser_cleans_up_container_on_timeout_and_falls_back_when_slot_busy(
    tmp_path: Path, monkeypatch
):
    removed_containers: list[str] = []

    class _BusyGovernor:
        @asynccontextmanager
        async def reserve(self, kind: str, **kwargs):
            yield None

    sandbox = SandboxManager(tmp_path / "data", tmp_path / "worker.py")
    sandbox.governor = _BusyGovernor()
    sandbox._force_rm_container = AsyncMock(side_effect=lambda name: removed_containers.append(name))  # type: ignore[method-assign]
    settings = Settings(db_path=tmp_path / "s.db")
    ctx = _make_ctx(
        settings=settings,
        chat={"chat_id": 43, "allow_nsfw": 0},
        chat_id=43,
        msg_id=101,
        sandbox=sandbox,
    )
    chat_ws = sandbox.workspace_for(scope_for(ctx), is_owner=True)
    (chat_ws / "card.html").write_text("<html><body><h1>Static</h1></body></html>", encoding="utf-8")
    te = ToolExecutor(ctx)

    async def _fake_weasy(*cmd, **kwargs):
        cmd_list = [str(x) for x in cmd]
        out_host = next(Path(cmd_list[i + 1].split(":/out:", 1)[0]) for i, t in enumerate(cmd_list) if t == "-v" and ":/out:" in cmd_list[i + 1])
        (out_host / "shot.png").write_bytes(_png_bytes(800, 600))

        class _Proc:
            returncode = 0

            async def communicate(self):
                return b"", b""

        return _Proc()

    monkeypatch.setattr("shutil.which", lambda name: "/usr/bin/docker" if name == "docker" else None)
    monkeypatch.setattr(ToolExecutor, "_resolve_html_browser_image", AsyncMock(return_value="slavik-browser:1.13.0-7"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_weasy)

    # 1. Busy governor -> instant honest WeasyPrint fallback (no 420s hang!)
    res = await te._do_render_html_browser(path="/workspace/card.html", output="card.png", full_page=True)
    assert res["ok"] is True
    assert res["renderer"] == "container_weasyprint"
    assert res["js_executed"] is False
    assert res["browser_fallback_reason"] == "browser_slot_busy_or_low_ram"

    # 2. Timeout during Camoufox -> kills client AND force-removes named container!
    class _FreeGovernor:
        @asynccontextmanager
        async def reserve(self, kind: str, **kwargs):
            yield object()

    sandbox.governor = _FreeGovernor()
    seen_names: list[str] = []

    async def _fake_timeout_then_weasy(*cmd, **kwargs):
        cmd_list = [str(x) for x in cmd]
        cname = cmd_list[cmd_list.index("--name") + 1]
        seen_names.append(cname)
        if "htmlb-" in cname:
            class _StuckProc:
                returncode = None

                async def communicate(self):
                    raise asyncio.TimeoutError()

                def kill(self):
                    pass

                async def wait(self):
                    return -9

            return _StuckProc()
        return await _fake_weasy(*cmd, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_timeout_then_weasy)
    res2 = await te._do_render_html_browser(path="/workspace/card.html", output="card2.png")
    assert res2["ok"] is True
    assert res2["renderer"] == "container_weasyprint"
    assert res2["browser_fallback_reason"] == "browser_render_timeout"
    assert any("htmlb-" in nm for nm in removed_containers)


def test_sandbox_project_render_preview_forwards_browser_metrics(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    html_p = ws / "app.html"
    html_p.write_text("<html><body><script>1+1</script></body></html>", encoding="utf-8")

    class _Helper(ProjectCheckMixin):
        @staticmethod
        def _workspace_dir() -> Path:
            return ws

        def _rpc_invoke(self, method: str, **kwargs):
            assert method == "render_html_browser"
            assert kwargs.get("full_page") is True
            out_p = ws / kwargs["output"]
            out_p.write_bytes(_png_bytes(1280, 1400))
            return {
                "ok": True,
                "path": f"/workspace/{out_p.name}",
                "width": 1280,
                "height": 1400,
                "bytes": out_p.stat().st_size,
                "renderer": "container_camoufox",
                "js_executed": True,
                "full_page": True,
                "console_errors": [],
                "page_errors": [],
                "overflow_x": False,
                "dom_text_chars": 900,
                "interactive_elements": 12,
                "blocked_external_urls": [],
                "missing_local_assets": ["js/missing.js"],
            }

    out = _Helper().render_preview("/workspace/app.html", output="/workspace/app_full.png", full_page=True)
    assert out["ok"] is True
    assert out["renderer"] == "container_camoufox"
    assert out["js_executed"] is True
    assert out["full_page"] is True
    assert out["overflow_x"] is False
    assert out["interactive_elements"] == 12
    assert out["missing_local_assets"] == ["js/missing.js"]


# ---------------------------------------------------------------------------
# 2A. origin_reply fact propagation (msg_ids-only in spec_json, live DB read)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_origin_reply_persists_ids_only_resolves_live_text_and_reaches_finalizer(tmp_path: Path):
    db = Database(tmp_path / "bg.db")
    await db.connect()
    try:
        cid = -1003434444441
        await db.upsert_chat(cid, "Светлый Уголок")
        await db.save_message(
            chat_id=cid,
            msg_id=4326,
            sender_id=1,
            sender_name="Славик",
            sender_username="slavik_sweet",
            reply_to_msg_id=4325,
            text="Я на gemini-3.5-pro, игру уже погнал собирать в фоне.",
            is_bot=True,
        )
        store = ProjectStore(db)
        seen_llm_messages: list[list[dict]] = []

        class _FakeLLM:
            async def chat_complete(self, messages, **kwargs):
                seen_llm_messages.append(messages)
                return {"content": "Готово, приложил HTML-файл.", "tool_calls": []}

        class _FakeSender:
            async def send_burst(self, *args, **kwargs):
                return [{"msg_id": 777, "text": "Готово", "reply_to": 10}]

        settings = Settings(db_path=tmp_path / "bg.db")
        sandbox = SandboxManager(tmp_path / "data", tmp_path / "worker.py")
        bot = SimpleNamespace(
            db=db, llm=_FakeLLM(), art=SimpleNamespace(), quotas=SimpleNamespace(),
            sender=_FakeSender(), settings=settings, sandbox=sandbox,
            client=SimpleNamespace(), memory=SimpleNamespace(), fish=SimpleNamespace(),
            media_gate=None, vec_mem=None, memory_engine=None, ref_engine=None,
            games=None, skills_forge=None, sticker_pack=None, stream_moments=None,
            music=None, browser_agent=None, ops=None,
        )
        mgr = BackgroundTaskManager(bot)

        await store.create_run(
            cid,
            7,
            project_id="bg_origin1",
            thread_id=0,
            trigger_msg_id=4325,
            spec={
                "task": "Сделать оффлайн игру tiho_1mb.html",
                "focus": "sandbox",
                "deliverables": ["tiho_1mb.html"],
                "is_dm": False,
                "source_topic": 0,
                "reply_to_id": 4325,
                "reply": 4325,
            },
        )
        await mgr.record_origin_reply(
            "bg_origin1",
            [4326],
            "Я на gemini-3.5-pro, игру уже погнал собирать в фоне.",
        )

        # Persisted spec_json stores ONLY msg_ids (never copies erasable text into spec_json!)
        row = await store.get("bg_origin1")
        assert row is not None
        spec_loaded = json.loads(row["spec_json"])
        assert spec_loaded["origin_reply"] == {"msg_ids": [4326]}

        # restore(row) passes origin_reply straight into spawn() (zero race)
        mgr2 = BackgroundTaskManager(bot)
        captured_restore_spawn: list[dict] = []

        def _fake_spawn(ctx, **kwargs):
            captured_restore_spawn.append(kwargs)
            return {"ok": False, "error": "stopped_in_test"}

        mgr2.spawn = _fake_spawn  # type: ignore[method-assign]
        await mgr2.restore(row)
        assert len(captured_restore_spawn) == 1
        assert captured_restore_spawn[0]["origin_reply"] == {"msg_ids": [4326]}

        # _finalize_scoped resolves live message text from DB by msg_ids and formats cleanly (no `: ):`)
        await db.set_setting("chat_model", "gemini-3.5-pro")
        text_out = await _finalize_scoped(
            bot,
            chat_id=cid,
            chat={"chat_id": cid, "title": "Светлый Уголок", "allow_stickers": 0},
            work_kind="background_task",
            sender_id=7,
            sender_name="Embro",
            trigger_text="На какой ты модели и сделай игру",
            task="Сделать оффлайн игру tiho_1mb.html",
            work_result="Собрал /workspace/tiho_1mb.html",
            origin_reply=spec_loaded["origin_reply"],
        )
        assert text_out == "Готово, приложил HTML-файл."
        assert len(seen_llm_messages) == 1
        joined_prompt = "\n".join(str(m.get("content") or "") for m in seen_llm_messages[0])
        assert "gemini-3.5-pro" in joined_prompt
        assert "(уже отправлен в чат, #4326): Я на gemini-3.5-pro" in joined_prompt
        assert ": ):" not in joined_prompt
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 2B. Immediate honest delivery + explicit replace_msg_id (zero hidden outbox)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_send_file_immediate_loop_and_explicit_replace_msg_id(tmp_path: Path):
    sent_payloads: list[tuple[str, bytes, str | None]] = []
    edited_payloads: list[tuple[int, str, bytes, str | None]] = []

    class _FakeClient:
        async def get_me(self):
            return SimpleNamespace(id=1, username="slavik")

        async def get_messages(self, chat_id, ids):
            if ids == 901:
                return SimpleNamespace(id=901, sender_id=1)
            return SimpleNamespace(id=ids, sender_id=999)

        async def edit_message(self, chat_id, msg_id, **kwargs):
            bio = kwargs["file"]
            edited_payloads.append((msg_id, bio.name, bio.getvalue(), kwargs.get("text")))
            return SimpleNamespace(id=msg_id)

    class _FakeSender:
        async def send_file_safe(self, client, chat_id, bio, **kwargs):
            sent_payloads.append((bio.name, bio.getvalue(), kwargs.get("caption")))
            return 900 + len(sent_payloads)

        async def run_action_safe(self, chat_id, fn):
            return await fn()

    db = Database(tmp_path / "send.db")
    await db.connect()
    try:
        cid = 55
        await db.upsert_chat(cid, "Test")
        sandbox = SandboxManager(tmp_path / "data", tmp_path / "worker.py")
        settings = Settings(db_path=tmp_path / "send.db")
        ctx = _make_ctx(
            client=_FakeClient(),
            db=db,
            sender=_FakeSender(),
            settings=settings,
            chat={"chat_id": cid, "allow_nsfw": 1, "allow_tg_links": 1},
            chat_id=cid,
            msg_id=10,
            sandbox=sandbox,
        )
        chat_ws = sandbox.workspace_for(scope_for(ctx), is_owner=True)
        chart_p = chat_ws / "chart.png"
        te = ToolExecutor(ctx)

        # 1. Loop saving different images to the SAME filename sends ALL of them immediately (never silently dropped!)
        chart_p.write_bytes(_png_bytes(100, 100, (255, 0, 0)))
        r1 = await te._sandbox_rpc("send_photo", {"path": "/workspace/chart.png", "caption": "Алматы"})
        assert r1["ok"] is True and r1["sent_msg_id"] == 901

        chart_p.write_bytes(_png_bytes(100, 100, (0, 255, 0)))
        r2 = await te._sandbox_rpc("send_photo", {"path": "/workspace/chart.png", "caption": "Астана"})
        assert r2["ok"] is True and r2["sent_msg_id"] == 902
        assert len(sent_payloads) == 2

        # 2. Explicit replace_msg_id replaces own message in-place
        html_p = chat_ws / "tiho_1mb.html"
        html_p.write_bytes(b"<html>v2_fixed</html>")
        r_rep = await te._sandbox_rpc(
            "send_file",
            {"path": "/workspace/tiho_1mb.html", "caption": "фикс v2", "replace_msg_id": 901},
        )
        assert r_rep["ok"] is True
        assert r_rep["sent_msg_id"] == 901
        assert r_rep["replaced_msg_id"] == 901
        assert len(edited_payloads) == 1
        assert edited_payloads[0] == (901, "tiho_1mb.html", b"<html>v2_fixed</html>", "фикс v2")

        # 3. Attempting to replace someone else's message is cleanly rejected
        html_p.write_bytes(b"<html>v3_other</html>")
        r_bad = await te._sandbox_rpc(
            "send_file",
            {"path": "/workspace/tiho_1mb.html", "replace_msg_id": 777},
        )
        assert r_bad["ok"] is False
        assert "чужое сообщение" in r_bad["error"]
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 3. Fair ref-slot allocation + structured art lineage & cast
# ---------------------------------------------------------------------------
def test_fair_ref_slot_allocation_never_starves_avatars():
    explicit_6 = [f"фото #{i}" for i in range(1, 7)]
    avatars_8 = [f"User{i}" for i in range(1, 9)]

    ex, singles, sheets, dropped = layout_ref_slots_multi(explicit_6, avatars_8)
    assert ex == explicit_6[:5]
    assert singles == []
    assert sheets == [avatars_8]
    assert dropped == ["фото #6"]
    assert len(ex) + len(singles) + len(sheets) == 6

    avatars_15 = [f"P{i}" for i in range(1, 16)]
    ex2, sin2, sh2, drop2 = layout_ref_slots_multi(explicit_6, avatars_15)
    assert ex2 == explicit_6[:4]
    assert sin2 == []
    assert len(sh2) == 2 and sum(len(s) for s in sh2) == 15
    assert drop2 == ["фото #5", "фото #6"]
    assert len(ex2) + len(sin2) + len(sh2) == 6

    ex3, sin3, sh3, drop3 = layout_ref_slots_multi(explicit_6, [])
    assert ex3 == explicit_6 and sin3 == [] and sh3 == [] and drop3 == []

    # Legacy single-sheet helper stays backwards-compatible
    ex_l, sin_l, sh_l, drop_l = layout_ref_slots([f"фото #{i}" for i in range(7)], ["A"])
    assert len(ex_l) == 6 and drop_l == ["фото #6", "A"]


@pytest.mark.asyncio
async def test_art_lineage_uses_parent_column_even_without_refs_and_keeps_untargeted_clean(tmp_path: Path):
    db = Database(tmp_path / "lineage.db")
    await db.connect()
    try:
        cid = -1001953788663
        await db.save_art_generation(
            chat_id=cid,
            msg_id=100,
            job_id="j100",
            raw_request="Нарисуй чат за столом",
            scene_prompt="Group scene v1",
            refs=[
                {"kind": "avatar", "name": "Сюсь", "cast_sheet": True, "slot": 1},
                {"kind": "avatar", "name": "Эмбро", "cast_sheet": True, "slot": 1},
            ],
            participants=["Сюсь", "Эмбро", "Ксюша"],
        )
        # Branch A: linked PURELY via parent_art_msg_id column (empty chat_msg refs!)
        await db.save_art_generation(
            chat_id=cid,
            msg_id=101,
            job_id="j101",
            edit_mode=True,
            parent_art_msg_id=100,
            raw_request="Добавь Ксюшу",
            scene_prompt="Group scene v2A",
            refs=[{"kind": "avatar", "name": "Ксюша", "slot": 2}],
            participants=["Ксюша"],
        )
        # Branch B: branches off #100
        await db.save_art_generation(
            chat_id=cid,
            msg_id=102,
            job_id="j102",
            edit_mode=True,
            parent_art_msg_id=100,
            raw_request="Альтернативный фон с Ваней",
            scene_prompt="Group scene v2B",
            refs=[{"kind": "avatar", "name": "Ваня", "slot": 2}],
            participants=["Ваня"],
        )
        # Child of #101: #103 (also linked purely via parent_art_msg_id)
        await db.save_art_generation(
            chat_id=cid,
            msg_id=103,
            job_id="j103",
            edit_mode=True,
            parent_art_msg_id=101,
            raw_request="Поправь очки Сюсь",
            scene_prompt="Group scene v3A",
            refs=[{"kind": "avatar", "name": "Сюсь", "slot": 2}],
            participants=["Сюсь"],
        )
        # Unrelated art #999 (must NOT leak into #103 lineage!)
        await db.save_art_generation(
            chat_id=cid,
            msg_id=999,
            job_id="j999",
            raw_request="Кот в космосе",
            scene_prompt="Space cat",
            refs=[{"kind": "avatar", "name": "Посторонний", "slot": 1}],
            participants=["Посторонний"],
        )

        g103 = await db.get_art_generation(cid, 103)
        assert g103 is not None and int(g103["parent_art_msg_id"]) == 101

        settings = Settings(db_path=tmp_path / "lineage.db")
        ctx = _make_ctx(
            db=db,
            settings=settings,
            chat={"chat_id": cid, "title": "Чат Мафия"},
            chat_id=cid,
            msg_id=104,
        )
        ctx.memory_engine = SimpleNamespace()
        te = ToolExecutor(ctx)

        raw_out = await handle_memory_tool(
            te,
            "recall",
            {"lane": "artifact_history", "msg_id": 103},
            wrap_untrusted=lambda _title, body: body,
        )
        payload = json.loads(raw_out[raw_out.index("{") : raw_out.rindex("}") + 1])
        assert payload["ok"] is True
        by_mid = {v["msg_id"]: v for v in payload["versions"]}
        assert set(by_mid.keys()) == {100, 101, 102, 103}
        assert 999 not in by_mid
        assert by_mid[100]["child_art_msg_ids"] == [101, 102]
        assert by_mid[101]["parent_art_msg_id"] == 100
        assert by_mid[101]["child_art_msg_ids"] == [103]
        assert by_mid[103]["parent_art_msg_id"] == 101
        assert "parent_inferred" not in by_mid[103]
        assert set(payload["lineage_cast_union"]) == {"Сюсь", "Эмбро", "Ксюша", "Ваня"}

        # Untargeted index returns newest arts and does NOT mix unrelated casts into lineage_cast_union
        raw_idx = await handle_memory_tool(
            te,
            "recall",
            {"lane": "artifact_history"},
            wrap_untrusted=lambda _title, body: body,
        )
        idx_payload = json.loads(raw_idx[raw_idx.index("{") : raw_idx.rindex("}") + 1])
        assert "lineage_cast_union" not in idx_payload
        assert idx_payload["versions"][-1]["msg_id"] == 999
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# 4. Clean vision_describe NSFW framing
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_vision_describe_nsfw_context_is_neutral_and_does_not_force_character_boilerplate(monkeypatch):
    settings = Settings(google_genai_api_keys=("fake-key",))
    llm = LLMClient(settings)
    captured_messages: list[list[dict]] = []

    async def _fake_complete(messages, **kwargs):
        captured_messages.append(messages)
        return {"content": "42"}

    monkeypatch.setattr(llm, "chat_complete", _fake_complete)
    out = await llm.vision_describe(
        _png_bytes(64, 64),
        mime_type="image/png",
        prompt="Прочитай число в терминале.",
        allow_nsfw=True,
    )
    assert out == "42"
    sent_text = captured_messages[0][0]["content"][0]["text"]
    assert "Прочитай число в терминале." in sent_text
    assert "18+, NSFW разрешён" in sent_text
    assert "одежда или её отсутствие" not in sent_text
    assert "персонажи, их внешность" not in sent_text
