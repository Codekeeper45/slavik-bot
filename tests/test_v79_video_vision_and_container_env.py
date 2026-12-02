"""v7.9 Multi-frame GIF/Video Vision Inspection & Live Container Resource Telemetry tests."""
from __future__ import annotations

import io
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from telethon.tl.types import Document, MessageMediaDocument

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.media_utils import (
    extract_video_keyframes_sheet,
    format_video_meta_header,
    is_animated_bytes,
)
from slavik_bot.persona import build_dynamic_context_block
from slavik_bot.sandbox_repl import (
    SANDBOX_CPUS,
    SANDBOX_MEMORY_MB,
    SANDBOX_PIDS_LIMIT,
    SANDBOX_TMPFS_MB,
    ReplSession,
    SandboxManager,
)
from slavik_bot.sandbox_worker import _collect_container_resources
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_3frame_gif_bytes() -> bytes:
    frames = [
        Image.new("RGB", (240, 160), (220, 40, 40)),
        Image.new("RGB", (240, 160), (40, 200, 80)),
        Image.new("RGB", (240, 160), (40, 100, 230)),
    ]
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:], duration=300, loop=0)
    return buf.getvalue()


@pytest.mark.asyncio
async def test_v79_animated_gif_3frame_contact_sheet():
    gif_bytes = _make_3frame_gif_bytes()
    assert is_animated_bytes(gif_bytes, filename="race.gif") is True

    sheet_b, mime, meta = await extract_video_keyframes_sheet(gif_bytes, filename="race.gif", max_frames=3)
    assert sheet_b and mime == "image/jpeg"
    assert meta["frames_extracted"] == 3
    assert meta["is_animated"] is True
    assert meta["codec"] == "gif"
    assert meta["width"] == 240 and meta["height"] == 160
    assert meta["duration_sec"] == pytest.approx(0.9, abs=0.2)

    with Image.open(io.BytesIO(sheet_b)) as sheet_im:
        # 3 side-by-side 240px panels + padding -> width > 720px
        assert sheet_im.width >= 720
        assert sheet_im.height >= 160

    hdr = format_video_meta_header(meta)
    assert "240x160" in hdr and "3 кадра" in hdr


@pytest.mark.asyncio
async def test_v79_silent_mp4_3frame_ffprobe_and_ffmpeg(tmp_path: Path):
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        pytest.skip("ffmpeg/ffprobe not installed")
    mp4_path = tmp_path / "race.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=duration=2.0:size=320x200:rate=10",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(mp4_path),
        ],
        check=True,
    )
    raw_mp4 = mp4_path.read_bytes()
    assert is_animated_bytes(raw_mp4, filename="race.mp4") is True

    sheet_b, mime, meta = await extract_video_keyframes_sheet(raw_mp4, filename="race.mp4", max_frames=3)
    assert sheet_b and mime == "image/jpeg"
    assert meta["frames_extracted"] == 3
    assert meta["width"] == 320 and meta["height"] == 200
    assert meta["codec"] == "h264"
    assert meta["has_audio"] is False
    assert meta["duration_sec"] >= 1.5

    hdr = format_video_meta_header(meta)
    assert "320x200" in hdr and "h264" in hdr and "без звука" in hdr and "3 кадра" in hdr


@pytest.mark.asyncio
async def test_v79_do_inspect_image_uses_3frame_sheet_for_workspace_and_tg_gif(tmp_path: Path):
    gif_bytes = _make_3frame_gif_bytes()
    vision_calls: list[tuple[bytes, str, str]] = []

    class _FakeLLM:
        async def vision_describe(self, raw: bytes, *, mime_type: str, prompt: str, model: str = "") -> str:
            vision_calls.append((raw, mime_type, prompt))
            return "Кадр 1 красный, кадр 2 зелёный, кадр 3 синий."

    sb = SandboxManager(tmp_path, Path(__file__))
    ws = sb.workspace_for(-10099, is_owner=True)
    (ws / "race.gif").write_bytes(gif_bytes)

    fake_doc = Document(
        id=1, access_hash=1, file_reference=b"", date=None,
        mime_type="image/gif", size=len(gif_bytes), dc_id=1, attributes=[],
    )
    fake_msg = SimpleNamespace(
        id=742436,
        media=MessageMediaDocument(document=fake_doc),
        document=fake_doc,
        gif=True,
        video=None,
        video_note=None,
        file=SimpleNamespace(mime_type="image/gif", size=len(gif_bytes)),
    )

    class _FakeClient:
        async def get_messages(self, cid, ids=None):
            return fake_msg

        async def download_media(self, msg, file=bytes):
            return gif_bytes

    st = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574, db_path=tmp_path / "v.db")
    ctx = ToolContext(
        client=_FakeClient(),
        db=SimpleNamespace(get_setting=AsyncMock(return_value="aux-m"), get_message_by_id=AsyncMock(return_value=None)),
        llm=_FakeLLM(),
        memory=SimpleNamespace(),
        quotas=SimpleNamespace(),
        sender=SimpleNamespace(),
        art=SimpleNamespace(),
        fish=SimpleNamespace(),
        sandbox=sb,
        settings=st,
        chat={"chat_id": -10099, "enabled": 1},
        chat_id=-10099,
        msg_id=10,
        sender_id=1529155574,
        sender_name="Embro",
        is_owner_verified=True,
    )
    ex = ToolExecutor(ctx)

    # 1. Inspect workspace animated GIF
    out_ws = await ex._do_inspect_image("/workspace/race.gif", "Что меняется?")
    assert "[Видео/GIF:" in out_ws and "3 кадра" in out_ws
    assert "Кадр 1 красный" in out_ws
    assert "контакт-лист из 3 ключевых кадров" in vision_calls[0][2]

    # 2. Inspect Telegram #msg_id GIF
    out_tg = await ex._do_inspect_image(742436, "Опиши динамику")
    assert "[Видео/GIF:" in out_tg and "3 кадра" in out_tg
    assert len(vision_calls) == 2
    assert "контакт-лист из 3 ключевых кадров" in vision_calls[1][2]


@pytest.mark.asyncio
async def test_v79_container_resources_telemetry_prompt_and_per_step_output(tmp_path: Path):
    # 1. Worker resource collector detects heavy user vars & RAM
    res_raw = _collect_container_resources({"big_msgs": list(range(500)), "x": 42, "_priv": [1] * 1000}, {"reserved"})
    assert res_raw["mem_limit_mb"] > 0
    assert res_raw["pids_limit"] > 0
    assert any("big_msgs(list:500)" in hv for hv in res_raw["heavy_vars"])
    assert not any("_priv" in hv for hv in res_raw["heavy_vars"])

    # 2. Formatter shows all metrics, warns on high RAM, and marks container reset
    line_ok = SandboxManager.format_resource_line(
        {
            "mem_used_mb": 820.0,
            "mem_limit_mb": 1024.0,
            "mem_pct": 80.1,
            "cpus": 2.0,
            "pids_cur": 5,
            "pids_limit": 96,
            "tmp_used_mb": 12.0,
            "tmp_limit_mb": 256.0,
            "ws_used_mb": 45.2,
            "ws_limit_mb": 250,
            "ws_files": 12,
            "ws_files_limit": 500,
            "rpc_used": 3,
            "rpc_limit": 80,
            "exec_sec": 8.4,
            "cpu_sec": 3.1,
            "cpu_limit_sec": 150,
            "rpc_wall_sec": 5.3,
            "rpc_budget_sec": 360,
            "heavy_vars": ["msgs(list:5000)"],
            "reset": False,
        },
        remaining_turn_sec=510.0,
        max_turn_sec=600.0,
    )
    assert "[СРЕДА КОНТЕЙНЕРА:" in line_ok
    assert "RAM 820/1024 МБ (80%)" in line_ok
    assert "PIDs 5/96" in line_ok
    assert "/workspace 45.2/250 МБ (12/500 файлов)" in line_ok
    assert "ход осталось ~510/600с" in line_ok
    assert "msgs(list:5000)" in line_ok
    assert "⚠️ RAM >75%" in line_ok

    line_reset = SandboxManager.format_resource_line({"reset": True, "mem_used_mb": 990.0, "mem_limit_mb": 1024.0})
    assert "КОНТЕЙНЕР ПЕРЕЗАПУЩЕН" in line_reset and "990.0/1024" in line_reset

    # 3. Cold vs active get_env_status_text
    sb = SandboxManager(tmp_path, Path(__file__))
    cold = sb.get_env_status_text(-10077, is_owner=True)
    assert "холодный" in cold and f"RAM {SANDBOX_MEMORY_MB} МБ" in cold and f"{SANDBOX_CPUS:.1f} vCPU" in cold
    assert f"PIDs {SANDBOX_PIDS_LIMIT}" in cold and f"/tmp {SANDBOX_TMPFS_MB} МБ" in cold

    ws = sb.workspace_for(-10077, is_owner=True)
    (ws / "sample.bin").write_bytes(b"x" * 2048)
    fake_proc = SimpleNamespace(returncode=None)
    sess = ReplSession(
        chat_id=-10077, container_name="c1", workspace_dir=ws, proc=fake_proc, is_owner=True,  # type: ignore
        exec_count=2, last_vars=["msgs", "df"],
        last_resources={"mem_used_mb": 210.0, "mem_limit_mb": 1024.0, "mem_pct": 20.5, "pids_cur": 2, "pids_limit": 96, "tmp_used_mb": 1.0, "tmp_limit_mb": 256.0},
    )
    sb._sessions[(-10077, True)] = sess
    active = sb.get_env_status_text(-10077, is_owner=True)
    assert "Контейнер активен (запусков: 2)" in active and "RAM 210/1024 МБ (20%)" in active and "msgs, df" in active

    # 4. build_dynamic_context_block renders sandbox_status cleanly
    dyn = build_dynamic_context_block(
        chat={"chat_id": -10077, "title": "T"},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=1529155574,
        sender_name="Embro",
        sender_username="Embir1",
        summary_row={},
        matched_lore=[],
        sandbox_status=active,
    )
    assert "### СРЕДА ПЕСОЧНИЦЫ" in dyn and "RAM 210/1024 МБ" in dyn

    # 5. python_repl tool appends live [СРЕДА КОНТЕЙНЕРА: ...] after every step
    fake_sb = SimpleNamespace(
        execute=AsyncMock(return_value={
            "ok": True,
            "stdout": "hello\n",
            "stderr": "",
            "repr": "",
            "files": ["sample.bin"],
            "vars": ["x"],
            "resources": {
                "mem_used_mb": 128.0, "mem_limit_mb": 1024.0, "mem_pct": 12.5,
                "cpus": 2.0, "pids_cur": 2, "pids_limit": 96, "tmp_used_mb": 0.5, "tmp_limit_mb": 256.0,
                "ws_used_mb": 1.0, "ws_limit_mb": 250, "ws_files": 1, "ws_files_limit": 500,
                "rpc_used": 1, "rpc_limit": 80, "exec_sec": 0.4, "cpu_sec": 0.2, "cpu_limit_sec": 150,
                "rpc_wall_sec": 0.2, "rpc_budget_sec": 360, "reset": False,
            },
        })
    )
    st = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574, db_path=tmp_path / "r.db")
    ctx = ToolContext(
        client=SimpleNamespace(),
        db=SimpleNamespace(log_audit=AsyncMock()),
        llm=SimpleNamespace(),
        memory=SimpleNamespace(),
        quotas=SimpleNamespace(),
        sender=SimpleNamespace(),
        art=SimpleNamespace(),
        fish=SimpleNamespace(),
        sandbox=fake_sb,  # type: ignore
        settings=st,
        chat={"chat_id": -10077, "enabled": 1, "allow_sandbox": 1},
        chat_id=-10077,
        msg_id=5,
        sender_id=1529155574,
        sender_name="Embro",
        is_owner_verified=True,
        turn_t0=time.monotonic() - 10.0,
        max_turn_wall_sec=600.0,
    )
    ex = ToolExecutor(ctx)
    out = await ex.execute("python_repl", {"code": "print('hello')"})
    assert "STDOUT:\nhello" in out
    assert "[СРЕДА КОНТЕЙНЕРА: RAM 128/1024 МБ (12%)" in out
    assert "ход осталось ~" in out


@pytest.mark.asyncio
async def test_v79_sandbox_owner_only_hides_python_repl_and_env_from_non_owner():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "own.db")
        await db.connect()
        try:
            cid = -100991122
            await db.upsert_chat(cid, "OwnerOnlyChat", "", "supergroup")
            await db.update_chat(cid, enabled=1, allow_sandbox=1, sandbox_owner_only=1)
            await db.save_message(cid, 1, 777, "User", "usr", None, "Славик посчитай сообщения")
            chat = await db.get_chat(cid)

            seen_tool_names: list[list[str]] = []
            seen_prompts: list[str] = []

            class _CapLLM:
                async def chat_complete(self, messages, tools=None, **kw):
                    seen_tool_names.append([t["function"]["name"] for t in (tools or [])])
                    seen_prompts.append("\n".join(str(m.get("content") or "") for m in messages))
                    return {"content": "Посчитал", "tool_calls": [], "usage": {}, "prompt_tokens": 10, "completion_tokens": 5, "latency_ms": 10}

            st = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574, db_path=Path(td) / "own.db", cache_dir=Path(td) / "c")
            bot = SlavikUserbot(st, db, _CapLLM())  # type: ignore
            bot.client = SimpleNamespace(get_entity=AsyncMock(return_value=SimpleNamespace(forum=False)))
            bot.me = SimpleNamespace(id=6783932220, username="slavik_sweet")
            bot.sender.send_burst = AsyncMock(return_value=[{"msg_id": 2, "text": "Посчитал", "clean_text": "Посчитал", "reply_to": 1, "chunk_idx": 0}])
            bot.memory.maybe_reflect_episode = AsyncMock()
            bot.living._cached_day = "2099-01-01"
            bot.living._cached_daily = {"date": "2099-01-01", "vibe": "ок", "blocks": [{"from_hour": 0, "to_hour": 24, "activity": "x", "mood": "y"}]}

            # Non-owner -> python_repl HIDDEN from tools & no СРЕДА ПЕСОЧНИЦЫ block
            await bot._generate_and_send_reply(
                chat=chat, chat_id=cid, msg_id=1, sender_id=777, sender_name="User", sender_username="usr",
                trigger_text="Славик как дела?", is_dm=False, trigger_kind="direct",
            )
            assert seen_tool_names and all("python_repl" not in tl for tl in seen_tool_names)
            assert all("СРЕДА ПЕСОЧНИЦЫ" not in p for p in seen_prompts)

            # Owner -> python_repl VISIBLE & СРЕДА ПЕСОЧНИЦЫ present!
            seen_tool_names.clear()
            seen_prompts.clear()
            await bot._generate_and_send_reply(
                chat=chat, chat_id=cid, msg_id=1, sender_id=1529155574, sender_name="Embro", sender_username="Embir1",
                trigger_text="Славик как дела?", is_dm=False, trigger_kind="direct",
            )
            assert seen_tool_names and "python_repl" in seen_tool_names[0]
            assert "СРЕДА ПЕСОЧНИЦЫ" in seen_prompts[0]
            for t in list(bot._bg_tasks):
                t.cancel()
        finally:
            await db.close()
