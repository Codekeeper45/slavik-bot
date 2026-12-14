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
        "build_sentence_mashup", "search_voices", "build_multivoice_track", "dub_video",
        "kimo_status", "kimo_tools", "kimo_describe", "kimo_call", "kimo_reset",
    ):
        assert callable(getattr(api, name, None)), f"Missing SDK method: {name}"
    help_txt = api.help_api()
    assert (
        "search_music" in help_txt
        and "download_audio" in help_txt
        and "build_beat_edit" in help_txt
        and "build_sentence_mashup" in help_txt
        and "build_multivoice_track" in help_txt
        and "dub_video" in help_txt
        and "search_voices" in help_txt
        and "kimo_call" in help_txt
    )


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


# ---------------------------------------------------------------------------
# 3. Sentence-Mixing Musical Mashup (toster_archive action="words" + builder)
# ---------------------------------------------------------------------------

def test_toster_archive_words_distinct_videos_and_cyrillic_yo(tmp_path):
    import sqlite3
    from slavik_bot.tool_domains.toster_archive import TosterArchive

    db_p = tmp_path / "mini_toster.db"
    conn = sqlite3.connect(str(db_p))
    conn.executescript("""
        CREATE TABLE videos(video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT, fmt TEXT, roster_json TEXT, n_utterances INT);
        CREATE TABLE utterances(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT, source TEXT, confidence REAL, text TEXT);
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker UNINDEXED, video_id UNINDEXED, utt_id UNINDEXED);
        CREATE TABLE words(video_id TEXT, idx INT, start REAL, end REAL, text TEXT, PRIMARY KEY(video_id, idx));
    """)
    conn.execute("INSERT INTO videos VALUES ('vid00000001','НейроМафия #1','20260101',3600,'done','bubbles','[]',2)")
    conn.execute("INSERT INTO videos VALUES ('vid00000002','НейроМафия #2','20260102',3600,'done','bubbles','[]',2)")
    conn.execute("INSERT INTO utterances VALUES (1,'vid00000001',10.0,12.0,'Тостер','host_no_bubble',1.0,'Всё что тебя касается')")
    conn.execute("INSERT INTO utterances VALUES (2,'vid00000002',20.0,22.0,'Тостер','host_no_bubble',1.0,'Всё начинается сегодня')")
    conn.execute("INSERT INTO utterances VALUES (3,'vid00000002',30.0,32.0,'Гемини','bubble',1.0,'Начинается спектакль')")
    conn.execute("INSERT INTO utterances_fts VALUES ('Всё что тебя касается','Тостер','vid00000001',1)")
    conn.execute("INSERT INTO utterances_fts VALUES ('Всё начинается сегодня','Тостер','vid00000002',2)")
    conn.execute("INSERT INTO utterances_fts VALUES ('Начинается спектакль','Гемини','vid00000002',3)")
    words_data = [
        ("vid00000001", 0, 10.10, 10.45, "Всё"),
        ("vid00000001", 1, 10.46, 10.75, "что"),
        ("vid00000001", 2, 10.76, 11.15, "тебя"),
        ("vid00000001", 3, 11.16, 11.82, "касается"),
        ("vid00000002", 0, 20.05, 20.42, "Всё"),
        ("vid00000002", 1, 20.45, 21.12, "начинается"),
        ("vid00000002", 2, 21.15, 21.70, "сегодня"),
        ("vid00000002", 3, 30.10, 30.80, "Начинается"),
    ]
    conn.executemany("INSERT INTO words VALUES (?,?,?,?,?)", words_data)
    conn.commit()
    conn.close()

    arch = TosterArchive(str(db_p))
    # Query uses 'все' without ё — must match 'Всё' across BOTH distinct videos for Тостер!
    res = arch.words("все что тебя касается начинается ракета", speaker="Тостер", limit=5)
    assert res["found_words"] == 5
    assert res["missing_words"] == ["ракета"]
    assert res["coverage_pct"] == pytest.approx(83.3, abs=0.2)
    vse_hits = res["words"]["все"]
    assert len(vse_hits) == 2
    assert {h["video_id"] for h in vse_hits} == {"vid00000001", "vid00000002"}
    assert vse_hits[0]["start_sec"] == pytest.approx(10.10, abs=0.01)
    assert all(h["speaker"] == "Тостер" for h in res["words"]["начинается"])


def test_build_sentence_mashup_visible_cuts_and_karaoke_backing(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()

    # Create 3 visually distinct colored source clips with audio tones (simulating 3 different YouTube streams)
    c1 = _make_short_video(tmp_path / "src_a.mp4", duration=1.0)
    c2 = tmp_path / "src_b.mp4"
    c3 = tmp_path / "src_c.mp4"
    for dst_c, color, freq in ((c2, "0x1e6091", 520), (c3, "0x9b2226", 660)):
        subprocess.run(
            [
                _ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c={color}:s=640x360:d=1.0:r=24",
                "-f", "lavfi", "-i", f"sine=frequency={freq}:duration=1.0",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(dst_c),
            ],
            check=True,
        )
    backing = _make_synthetic_drop_wav(tmp_path / "minus.wav", total_sec=5.0, drop_at=1.0)

    res = api.build_sentence_mashup(
        clips=[
            {"src": c1, "start_sec": 0.1, "end_sec": 0.55, "word": "Всё", "line": "Всё, что тебя касается!", "source_label": "НейроМафия #1 · 01:12", "target_dur": 0.45},
            {"src": c2, "start_sec": 0.1, "end_sec": 0.55, "word": "что", "line": "Всё, что тебя касается!", "source_label": "НейроМафия #2 · 14:05", "target_dur": 0.45, "pitch_semitones": 2.0},
            {"src": c3, "start_sec": 0.1, "end_sec": 0.65, "word": "касается", "line": "Всё, что тебя касается!", "source_label": "НейроМафия #3 · 28:40", "target_dur": 0.55},
        ],
        dst="toster_mashup.mp4",
        backing_audio_path=backing,
        backing_start=0.5,
        width=640,
        height=360,
        fps=24,
        backing_vol=0.25,
        voice_vol=1.55,
        cut_flash=True,
        show_source_badge=True,
        show_lyric=True,
        fade_out=0.25,
    )
    assert res["ok"] is True, res
    assert res["clips_count"] == 3
    assert res["preflight"]["ok"] is True
    assert res["info"]["width"] == 640 and res["info"]["height"] == 360
    assert res["info"]["has_audio"] is True
    assert 1.1 <= float(res["info"]["duration"]) <= 2.6


# ---------------------------------------------------------------------------
# 4. v11.6 Fish S3 Pro Free, TosterScript Voice Cast, Smooth Mashup & Multi-Voice Dub
# ---------------------------------------------------------------------------

def test_v116_fish_s3_pro_free_and_toster_cast_resolution(monkeypatch):
    from slavik_bot.config import Settings
    from slavik_bot.fish_voice import (
        TOSTERSCRIPT_FISH_VOICES,
        is_fish_voice_id,
        resolve_fish_character_voice,
        search_toster_cast_voices,
    )

    monkeypatch.delenv("FISH_AUDIO_MODEL", raising=False)
    assert Settings.fish_audio_model == "s3-pro-free" or "s3-pro-free" in str(Settings().fish_audio_model)
    assert len(TOSTERSCRIPT_FISH_VOICES) >= 14
    for alias in ("Тостер", "Гемини", "Гемма", "Клод", "Дипсик", "Мистраль", "ЧатГПТ", "Грок", "голос геммы"):
        vid = resolve_fish_character_voice(alias)
        assert is_fish_voice_id(vid), f"Failed to resolve TosterScript character alias {alias!r}"
    cast = search_toster_cast_voices("тостерскрипт")
    assert len(cast) >= 14
    gemma_hits = search_toster_cast_voices("гемма")
    assert any(h["character"] == "Гемма" for h in gemma_hits)


def test_v116_smooth_sentence_mashup_pauses_crossfade_and_audio_glue(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()

    c1 = _make_short_video(tmp_path / "m1.mp4", duration=0.9)
    c2 = _make_short_video(tmp_path / "m2.mp4", duration=0.9)
    c3 = _make_short_video(tmp_path / "m3.mp4", duration=0.9)
    backing = _make_synthetic_drop_wav(tmp_path / "bg.wav", total_sec=6.0, drop_at=1.0)

    res = api.build_sentence_mashup(
        clips=[
            {"src": c1, "start_sec": 0.1, "end_sec": 0.55, "word": "Всё", "line": "Всё, что тебя касается!", "source_label": "Очень длинное название выпуска Мафия с Нейросетями · 14:22", "target_dur": 0.45},
            {"src": c2, "start_sec": 0.1, "end_sec": 0.55, "word": "касается", "line": "Всё, что тебя касается!", "source_label": "Выпуск #2 · 05:10", "target_dur": 0.45},
            {"src": c3, "start_sec": 0.1, "end_sec": 0.60, "word": "начинается", "line": "Всё только начинается!", "source_label": "Выпуск #3 · 28:40", "target_dur": 0.50},
        ],
        dst="smooth_mashup.mp4",
        backing_audio_path=backing,
        backing_start=0.5,
        width=640,
        height=360,
        fps=24,
        word_gap=0.12,
        phrase_pause=0.36,
        crossfade_ms=45.0,
        audio_glue=True,
    )
    assert res["ok"] is True, res
    assert res["word_gap"] == pytest.approx(0.12, abs=0.01)
    assert res["phrase_pause"] == pytest.approx(0.36, abs=0.01)
    assert res["crossfade_ms"] == pytest.approx(45.0, abs=1.0)
    assert res["preflight"]["ok"] is True
    # Total duration should reflect spoken words (~1.4s) + word_gap + phrase_pause (~0.6s) minus small crossfades -> >= 1.7s
    assert 1.6 <= float(res["info"]["duration"]) <= 2.8


def test_v116_multivoice_track_and_dub_video_pipeline(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()

    freqs = {"Гемини": 380, "Гемма": 540, "Клод": 310}

    def _fake_tts_to_file(text="", filename="", voice_id="", **kw):
        out_p = tmp_path / (filename or "tmp_v.ogg")
        fq = freqs.get(voice_id, 440)
        subprocess.run(
            [_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={fq}:duration=0.75", "-c:a", "libopus", str(out_p)],
            check=True,
        )
        return {"ok": True, "path": str(out_p), "voice": voice_id, "model": "s3-pro-free"}

    monkeypatch.setattr(api, "tts_to_file", _fake_tts_to_file)

    mv = api.build_multivoice_track(
        lines=[
            {"speaker": "Гемини", "voice_id": "Гемини", "text": "[excited] Первый ход за мной!", "pause_after": 0.25},
            {"speaker": "Гемма", "voice_id": "Гемма", "text": "[whisper] Не спеши с выводами...", "pause_after": 0.20},
            {"speaker": "Клод", "voice_id": "Клод", "text": "[sigh] Я вижу всю картину."},
        ],
        dst="neuro_dialogue.ogg",
        gap_sec=0.20,
    )
    assert mv["ok"] is True, mv
    assert mv["lines_count"] == 3
    assert len(mv["timeline"]) == 3
    assert mv["timeline"][1]["start_sec"] > mv["timeline"][0]["end_sec"]
    assert mv["timeline"][2]["start_sec"] > mv["timeline"][1]["end_sec"]
    assert mv["duration"] >= 2.3

    src_vid = _make_short_video(tmp_path / "incoming.mp4", duration=3.2)
    dub = api.dub_video(
        src_vid,
        lines=[
            {"speaker": "Гемини", "voice_id": "Гемини", "text": "Привет из ТостерЧата!", "start_sec": 0.1},
            {"speaker": "Гемма", "voice_id": "Гемма", "text": "Дубляж готов.", "start_sec": 1.3},
        ],
        dst="dubbed_out.mp4",
        mode="duck",
        burn_subs=True,
    )
    assert dub["ok"] is True, dub
    assert dub["lines_count"] == 2
    assert dub["preflight"]["ok"] is True
    assert dub["info"]["has_audio"] is True
    assert 2.5 <= float(dub["info"]["duration"]) <= 3.6


# ---------------------------------------------------------------------------
# 5. v11.7 Sample-Accurate Multi-Voice Timing (Zero Overlap) + GPT 6.2 Sol Video Director Subagent
# ---------------------------------------------------------------------------

def test_v117_multivoice_track_zero_overlap_sample_accurate_timing(tmp_path, monkeypatch):
    """Regression test for #2063 FFmpeg adelay bug: lines at 0.2s and 2.4s MUST sit strictly in
    their own non-overlapping windows with silence in between (1.2s..2.1s)."""
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()

    def _fake_tts_to_file(text="", filename="", voice_id="", **kw):
        out_p = tmp_path / (filename or "tmp_v.ogg")
        fq = 440 if voice_id == "Гемини" else 880
        subprocess.run(
            [_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", f"sine=frequency={fq}:duration=0.70", "-c:a", "libopus", str(out_p)],
            check=True,
        )
        return {"ok": True, "path": str(out_p), "voice": voice_id, "model": "s3-pro-free"}

    monkeypatch.setattr(api, "tts_to_file", _fake_tts_to_file)

    mv = api.build_multivoice_track(
        lines=[
            {"speaker": "Гемини", "voice_id": "Гемини", "text": "Первая фраза", "start_sec": 0.20},
            {"speaker": "Гемма", "voice_id": "Гемма", "text": "Вторая фраза", "start_sec": 2.40},
        ],
        dst="exact_timing.ogg",
        gap_sec=0.10,
    )
    assert mv["ok"] is True, mv
    assert mv["timeline"][0]["start_sec"] == pytest.approx(0.20, abs=0.05)
    assert mv["timeline"][1]["start_sec"] == pytest.approx(2.40, abs=0.05)

    # Decode output back to PCM and measure exact RMS in 3 windows: [0.3..0.8], [1.2..2.1], [2.5..3.0]
    wav_chk = tmp_path / "chk.wav"
    subprocess.run(
        [_ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", "-i", mv["path"], "-ar", "16000", "-ac", "1", str(wav_chk)],
        check=True,
    )
    with wave.open(str(wav_chk), "rb") as wf:
        pcm = np.frombuffer(wf.readframes(wf.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
        sr = wf.getframerate()

    rms_line1 = float(np.sqrt(np.mean(pcm[int(0.30 * sr) : int(0.80 * sr)] ** 2)))
    rms_gap = float(np.sqrt(np.mean(pcm[int(1.20 * sr) : int(2.10 * sr)] ** 2)))
    rms_line2 = float(np.sqrt(np.mean(pcm[int(2.50 * sr) : int(3.00 * sr)] ** 2)))

    assert rms_line1 > 0.05, f"Line 1 missing at 0.3..0.8s (rms={rms_line1})"
    assert rms_gap < 0.005, f"Overlap/leak detected in silent gap 1.2..2.1s (rms={rms_gap})"
    assert rms_line2 > 0.05, f"Line 2 missing at 2.5..3.0s — adelay regression! (rms={rms_line2})"


@pytest.mark.asyncio
async def test_v117_video_director_subagent_gpt62_sol_routing_and_qa_gate():
    import types
    from slavik_bot.config import Settings
    from slavik_bot.video_director import run_video_director

    calls_seen: list[dict] = []
    exec_calls: list[tuple[str, dict]] = []

    class _FakeLLM:
        async def chat_complete(self, messages, *, tools=None, model=None, reasoning_effort=None, **kw):
            calls_seen.append({
                "model": model,
                "effort": reasoning_effort,
                "tool_names": {t["function"]["name"] for t in (tools or [])},
                "msgs_len": len(messages),
            })
            step = len(calls_seen)
            if step == 1:
                return {
                    "content": "",
                    "raw_message": {"role": "assistant", "content": "", "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "python_repl", "arguments": '{"code": "dub_video(...)"}'}}]},
                    "tool_calls": [{"id": "tc1", "type": "function", "function": {"name": "python_repl", "arguments": '{"code": "dub_video(...)"}'}}],
                }
            if step == 2:
                # Try to finish BEFORE inspect_video -> Director QA gate MUST nudge!
                return {"content": "Готово!", "raw_message": {"role": "assistant", "content": "Готово!"}, "tool_calls": []}
            if step == 3:
                # After QA nudge, run inspect_video + send_video
                return {
                    "content": "",
                    "raw_message": {"role": "assistant", "content": "", "tool_calls": [
                        {"id": "tc2", "type": "function", "function": {"name": "inspect_video", "arguments": '{"file_path": "/workspace/final.mp4"}'}},
                        {"id": "tc3", "type": "function", "function": {"name": "python_repl", "arguments": '{"code": "send_video(\\"final.mp4\\")"}'}},
                    ]},
                    "tool_calls": [
                        {"id": "tc2", "type": "function", "function": {"name": "inspect_video", "arguments": '{"file_path": "/workspace/final.mp4"}'}},
                        {"id": "tc3", "type": "function", "function": {"name": "python_repl", "arguments": '{"code": "send_video(\\"final.mp4\\")"}'}},
                    ],
                }
            return {"content": "Смонтировано и проверено глазами и ушами: /workspace/final.mp4", "raw_message": {"role": "assistant", "content": "OK"}, "tool_calls": []}

    ctx = types.SimpleNamespace(
        llm=_FakeLLM(),
        db=None,
        settings=Settings(),
        chat={"title": "Тостер Скрипт (Chat)"},
        chat_id=-1001000001504,
        msg_id=12345,
        sender_name="Owner",
        sent_media_in_turn=False,
        media_sends_in_turn=0,
    )

    class _FakeExec:
        async def execute(self, name, args):
            exec_calls.append((name, args))
            if name == "python_repl" and "send_video" in str(args):
                ctx.sent_media_in_turn = True
                ctx.media_sends_in_turn += 1
                return "Видео отправлено."
            if name == "inspect_video":
                return "[ВИДЕО: /workspace/final.mp4 | 14.2с | звук=да]\nРечь/аудиодорожка: [00:00] Гемини: тест"
            return "ok"

    out = await run_video_director(_FakeExec(), ctx, {"brief": "Сделай многоголосый дубляж TikTok с Геммой и Гемини", "mode": "dub", "deliver": True})
    assert "gpt-6.2-sol" in out
    assert "QA=есть отчёт" in out and "QA=OK" not in out
    assert "ВИДЕО УЖЕ ОТПРАВЛЕНО" in out
    assert len(calls_seen) == 4  # step 2 nudged -> step 3 QA+send -> step 4 final report!
    assert all(c["model"] == "gpt-6.2-sol" and c["effort"] == "medium" for c in calls_seen)
    # Chat-spam tools MUST NOT be exposed to the subagent
    assert "chat_update" not in calls_seen[0]["tool_names"]
    assert "send_message" not in calls_seen[0]["tool_names"]
    assert "video_director" not in calls_seen[0]["tool_names"]
    assert "python_repl" in calls_seen[0]["tool_names"] and "inspect_video" in calls_seen[0]["tool_names"]
    # tg_client must grant video_director a subagent-scale timeout (>= 540s) and hide it when sandbox is disabled
    tg_src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "tg_client.py").read_text(encoding="utf-8")
    assert '600.0 if item["fn"] == "video_director"' in tg_src
    assert '_hidden_tools.add("video_director")' in tg_src
