"""v11.5 Beat-Synced Music & Epic Edit Studio tests (search_music, download_audio, detect_beats, make_edit_clip, build_beat_edit)."""
from __future__ import annotations

import math
import shutil
import subprocess
import wave
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np
import pytest
from PIL import Image, ImageDraw

from slavik_bot import sandbox_worker
from slavik_bot.evolution_scoring import inspect_codebase_architecture
from slavik_bot.video_studio import (
    _detect_media_platform,
    download_audio_track,
    search_music_tracks,
)


def _ffmpeg_bin() -> str:
    return shutil.which("ffmpeg") or "/usr/bin/ffmpeg"


def _make_synthetic_drop_wav(path: Path, *, sr: int = 22050, total_sec: float = 7.0, drop_at: float = 3.0) -> Path:
    """Create a realistic synthetic track: quiet soft pad from 0..drop_at, then loud 120 BPM bass hits."""
    n = int(sr * total_sec)
    t = np.arange(n, dtype=np.float32) / float(sr)
    # Soft quiet buildup before drop
    sig = 0.04 * np.sin(2.0 * math.pi * 220.0 * t)
    # Heavy 120 BPM bass kicks starting exactly at drop_at (every 0.5s)
    beat_times = np.arange(drop_at, total_sec - 0.1, 0.5)
    for bt in beat_times:
        mask = (t >= bt) & (t < bt + 0.22)
        dt = t[mask] - bt
        kick = 0.85 * np.exp(-14.0 * dt) * np.sin(2.0 * math.pi * (110.0 - 55.0 * dt) * dt)
        sig[mask] += kick
    # Add sustained bass synth bed after drop
    after = t >= drop_at
    sig[after] += 0.22 * np.sin(2.0 * math.pi * 75.0 * t[after])
    sig = np.clip(sig, -0.98, 0.98)
    pcm = (sig * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_art_png(path: Path, bg: tuple[int, int, int], accent: tuple[int, int, int], label: str) -> Path:
    im = Image.new("RGB", (480, 854), bg)
    dr = ImageDraw.Draw(im)
    dr.ellipse((90, 180, 390, 480), fill=accent, outline=(255, 255, 255), width=6)
    dr.rectangle((60, 540, 420, 740), fill=(24, 16, 28), outline=accent, width=4)
    dr.text((130, 620), label, fill=(255, 240, 240))
    im.save(path, "PNG")
    return path


def _make_short_video(path: Path, duration: float = 1.4) -> Path:
    subprocess.run(
        [
            _ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"testsrc2=duration={duration}:size=360x640:rate=24",
            "-f", "lavfi", "-i", f"sine=frequency=520:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "96k", str(path),
        ],
        check=True,
    )
    return path


# ---------------------------------------------------------------------------
# 1. Host Music Search & Universal Audio Track Downloader
# ---------------------------------------------------------------------------

def test_platform_detect_soundcloud():
    assert _detect_media_platform("https://soundcloud.com/artist/paparazzi-remix") == "soundcloud"
    assert _detect_media_platform("https://music.youtube.com/watch?v=OmHSytj3Llk") == "youtube"


@pytest.mark.asyncio
async def test_search_music_tracks_filters_live_and_long_mixes():
    fake_entries = [
        {"id": "live1", "title": "24/7 lofi radio", "duration": 0, "is_live": True, "channel": "Live"},
        {"id": "long1", "title": "3 hour mix", "duration": 10800, "channel": "Mix"},
        {"id": "OmHSytj3Llk", "title": "Paparazzi (Alximo Dubstep Slowed) [Edit Audio]", "duration": 31, "channel": "HanEditx"},
        {"id": "m6IreoUm900", "title": "Paparazzi Slowed Reverb", "duration": 122, "channel": "CZYM1CHES"},
    ]

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, spec, download=False):
            assert spec.startswith("ytsearch")
            assert download is False
            return {"entries": fake_entries}

    from types import SimpleNamespace
    with patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=_FakeYDL)}):
        res = await search_music_tracks("Paparazzi Alximo slowed", limit=5, source="youtube")
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["results"][0]["id"] == "OmHSytj3Llk"
    assert res["results"][0]["url"] == "https://www.youtube.com/watch?v=OmHSytj3Llk"


@pytest.mark.asyncio
async def test_download_audio_track_query_and_url_modes(tmp_path):
    fake_file = tmp_path / "track.opus"
    fake_file.write_bytes(b"OggS" + b"\x00" * 1024)

    mock_dl = AsyncMock(return_value={
        "ok": True,
        "path": fake_file,
        "platform": "youtube",
        "title": "Paparazzi Edit Audio",
        "canonical_url": "https://www.youtube.com/watch?v=OmHSytj3Llk",
        "duration": 31.0,
        "size_bytes": 1028,
        "backend": "yt-dlp(default)",
    })
    mock_search = AsyncMock(return_value={
        "ok": True,
        "results": [
            {"title": "Full 10m version", "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa", "duration": 620.0},
            {"title": "Paparazzi Edit Audio", "url": "https://www.youtube.com/watch?v=OmHSytj3Llk", "duration": 31.0},
        ],
    })

    # 1. Plain search query should prioritize the 31s edit audio over 620s mix
    with patch("slavik_bot.video_studio.search_music_tracks", mock_search), \
         patch("slavik_bot.video_studio.download_external_media", mock_dl):
        r1 = await download_audio_track("Paparazzi Alximo slowed edit audio", cache_dir=tmp_path)
    assert r1["ok"] is True
    assert mock_dl.await_args.args[0] == "https://www.youtube.com/watch?v=OmHSytj3Llk"
    assert mock_dl.await_args.kwargs["audio_only"] is True

    # 2. Direct URL skips search_music_tracks
    mock_search.reset_mock()
    mock_dl.reset_mock()
    with patch("slavik_bot.video_studio.search_music_tracks", mock_search), \
         patch("slavik_bot.video_studio.download_external_media", mock_dl):
        r2 = await download_audio_track("https://soundcloud.com/a/b", cache_dir=tmp_path, start_sec=5.0, end_sec=20.0)
    assert r2["ok"] is True
    assert mock_search.await_count == 0
    assert mock_dl.await_args.kwargs["start_sec"] == 5.0
    assert mock_dl.await_args.kwargs["end_sec"] == 20.0


# ---------------------------------------------------------------------------
# 2. Beat Detection, Dynamic VFX Clips & Full Beat-Synced Edit Assembler
# ---------------------------------------------------------------------------

def test_detect_beats_finds_exact_bass_drop_and_tempo(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()

    track = _make_synthetic_drop_wav(tmp_path / "drop_track.wav", total_sec=7.0, drop_at=3.0)
    res = api.detect_beats(track)
    assert res["ok"] is True
    assert 2.4 <= res["drop_sec"] <= 3.6, f"Expected bass drop near 3.0s, got {res['drop_sec']}"
    assert len(res["beats"]) >= 5
    assert len(res["strong_beats"]) >= 4
    assert 95.0 <= res["bpm"] <= 145.0, f"Expected ~120 BPM, got {res['bpm']}"
    assert len(res["suggested_cuts"]) >= 3


def test_make_edit_clip_and_build_beat_edit_full_pipeline(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()

    img1 = _make_art_png(tmp_path / "scene1.png", (20, 12, 32), (180, 30, 50), "BUILDUP")
    img2 = _make_art_png(tmp_path / "scene2.png", (12, 8, 16), (235, 25, 60), "KABEDON")
    vid1 = _make_short_video(tmp_path / "clip.mp4", duration=1.4)
    track = _make_synthetic_drop_wav(tmp_path / "paparazzi_test.wav", total_sec=6.5, drop_at=2.0)

    # Create a short voiceover intro
    vo = tmp_path / "vo_intro.ogg"
    subprocess.run(
        [_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=1.2", "-c:a", "libopus", str(vo)],
        check=True,
    )

    # Test single dynamic clip directly (yandere_crimson + shake_hit + flash + rgb_split + kinetic text)
    one = api.make_edit_clip(
        img2, "single_punch.mp4",
        duration=0.8, width=360, height=640, fps=20,
        motion="shake_hit", color_grade="yandere_crimson",
        flash_in=True, flash_color="crimson", rgb_split=True,
        vignette=True, letterbox=True, text="PA-PA-PAPARAZZI", text_color="crimson",
    )
    assert one["ok"] is True
    assert one["info"]["width"] == 360 and one["info"]["height"] == 640

    # Test full one-call build_beat_edit with mixed images + real video + voiceover ducking + music drop!
    edit = api.build_beat_edit(
        scenes=[
            {"src": img1, "duration": 1.2, "motion": "dramatic_push", "color_grade": "bw_crimson", "flash_in": True, "flash_color": "black", "rgb_split": False, "text": "I'M YOUR BIGGEST FAN", "text_pos": "bottom"},
            {"src": img2, "duration": 1.0, "motion": "shake_hit", "color_grade": "yandere_crimson", "flash_in": True, "flash_color": "white", "rgb_split": True, "text": "PAPARAZZI", "text_pos": "center", "text_color": "crimson"},
            {"src": vid1, "duration": 1.0, "motion": "whip_pan_left", "color_grade": "dark_anime", "flash_in": True, "flash_color": "crimson", "rgb_split": True},
            {"src": img2, "duration": 1.0, "motion": "zoom_punch", "color_grade": "cyber_neon", "flash_in": True, "flash_color": "white", "rgb_split": True, "text": "MINE", "text_color": "gold"},
        ],
        audio_path=track,
        dst="epic_edit.mp4",
        width=360,
        height=640,
        fps=20,
        audio_start=0.8,
        voiceover_path=vo,
        voiceover_start=0.1,
        fade_out=0.4,
    )
    assert edit["ok"] is True
    assert edit["scenes_count"] == 4
    assert edit["preflight"]["ok"] is True
    assert edit["info"]["width"] == 360 and edit["info"]["height"] == 640
    assert edit["info"]["has_audio"] is True
    assert 3.5 <= float(edit["info"]["duration"]) <= 5.0


def test_v115_architecture_and_sdk_surface():
    arch = inspect_codebase_architecture()
    assert arch["score"] >= 11.3, f"Architecture regression: {arch}"
    api = sandbox_worker.SlavikSandboxAPI()
    for name in (
        "search_music", "download_audio", "detect_beats", "make_edit_clip", "build_beat_edit",
        "kimo_status", "kimo_tools", "kimo_describe", "kimo_call", "kimo_reset",
    ):
        assert callable(getattr(api, name, None)), f"Missing SDK method: {name}"
    help_txt = api.help_api()
    assert "search_music" in help_txt and "download_audio" in help_txt and "build_beat_edit" in help_txt and "kimo_call" in help_txt


def test_kimo_mcp_path_confinement_security(tmp_path):
    from slavik_bot.kimo_mcp import sanitize_kimo_args

    ws = tmp_path / "chat_ws"
    ws.mkdir()
    safe = sanitize_kimo_args(
        {"input_path": "/workspace/art.png", "output": "out.mp4", "font": "DejaVu Sans", "title": "PA-PA-PAPARAZZI"},
        ws,
    )
    assert safe["input_path"] == str((ws / "art.png").resolve())
    assert safe["output"] == str((ws / "out.mp4").resolve())
    assert safe["font"] == "DejaVu Sans"
    assert safe["title"] == "PA-PA-PAPARAZZI"

    # Must strictly reject path traversal and host secrets!
    with pytest.raises(ValueError):
        sanitize_kimo_args({"path": "/etc/passwd"}, ws)
    with pytest.raises(ValueError):
        sanitize_kimo_args({"input": "/workspace/../../.env"}, ws)
    with pytest.raises(ValueError):
        sanitize_kimo_args({"extra": "/home/slavik/.env"}, ws)


@pytest.mark.asyncio
async def test_kimo_mcp_stdio_bridge_roundtrip_and_inline_frame(tmp_path):
    import sys
    from slavik_bot.kimo_mcp import KimoMCPManager

    ws = tmp_path / "ws"
    ws.mkdir()
    fake_kimo = tmp_path / "fake_kimo_mcp.py"
    fake_kimo.write_text(
        f"#!{sys.executable}\n"
        "import base64, json, sys\n"
        "PNG_1PX = base64.b64encode(b'\\x89PNG\\r\\n\\x1a\\n' + b'0'*32).decode('ascii')\n"
        "for line in sys.stdin:\n"
        "    line = line.strip()\n"
        "    if not line: continue\n"
        "    req = json.loads(line)\n"
        "    rid = req.get('id')\n"
        "    m = req.get('method')\n"
        "    if rid is None: continue\n"
        "    if m == 'initialize':\n"
        "        res = {'serverInfo': {'name': 'kimo', 'version': '26.11.1-test'}}\n"
        "    elif m == 'tools/list':\n"
        "        res = {'tools': [{'name': 'timeline', 'description': 'Timeline ops'}, {'name': 'export', 'description': 'Render'}]}\n"
        "    elif m == 'tools/call':\n"
        "        args = req['params']['arguments']\n"
        "        res = {'isError': False, 'content': [{'type': 'text', 'text': json.dumps({'echo_path': args.get('path')})}, {'type': 'image', 'mimeType': 'image/png', 'data': PNG_1PX}]}\n"
        "    else:\n"
        "        res = {}\n"
        "    sys.stdout.write(json.dumps({'jsonrpc': '2.0', 'id': rid, 'result': res}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding="utf-8",
    )
    fake_kimo.chmod(0o755)

    mgr = KimoMCPManager(binary_path=str(fake_kimo))
    try:
        st = await mgr.status(-100123, True, ws)
        assert st["ok"] is True and st["entry_points_count"] == 2
        assert st["server_info"]["version"] == "26.11.1-test"

        call = await mgr.call_tool(-100123, True, ws, "render_frame", {"path": "/workspace/scene.png"})
        assert call["ok"] is True
        # Host path must be masked back to /workspace in response!
        assert call["data"]["echo_path"] == "/workspace/scene.png"
        # Inline base64 preview PNG must be saved to /workspace/tmp_kimo_frame_*.png!
        assert len(call["saved_frames"]) == 1
        saved_rel = call["saved_frames"][0].removeprefix("/workspace/")
        assert (ws / saved_rel).is_file()
    finally:
        await mgr.stop_all()
