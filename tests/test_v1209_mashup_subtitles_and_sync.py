"""v12.0.9: Mashup white-flash removal, windowed karaoke subtitles, zero-drift A/V sync,
optional use_tts flag, and video_director render timeout floor."""
from __future__ import annotations

import inspect
import json
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from slavik_bot import sandbox_worker
from slavik_bot.sandbox_audio_mashup import SandboxAudioMashupMixin
from slavik_bot.tool_domains import archive_mashup as am
from slavik_bot.tool_domains.toster_archive import TOOL_SCHEMA


def test_cut_flash_defaults_false_everywhere():
    sig = inspect.signature(SandboxAudioMashupMixin.build_sentence_mashup)
    assert sig.parameters["cut_flash"].default is False
    code = am.build_code([{"speaker": "Гемини", "text": "привет чат"}], dst="out.mp4")
    assert '"cut_flash": false' in code


def test_karaoke_windows_chunk_monologue_and_highlight_phrases_and_repeats():
    line = (
        "Мелони, ты самая лучшая девушка в моей жизни. "
        "Я счастлив, когда ты рядом. "
        "Я люблю тебя всей душой и сердцем, Мелони!"
    )
    words = [
        "Мелони", "ты", "самая", "лучшая", "девушка", "в моей", "жизни Я",
        "счастлив", "когда ты", "рядом", "Я люблю", "тебя", "всей", "душой", "и", "сердцем", "Мелони",
    ]
    clips = [{"word": w, "line": line, "speaker": "Гемини"} for w in words]

    plan = SandboxAudioMashupMixin._plan_karaoke_windows(clips)
    assert len(plan) == len(clips)

    # Every window stays concise (<= 8 words, never cramming all 21 words on one strip)
    for win_txt, (a0, a1) in plan:
        toks = win_txt.split()
        assert 1 <= len(toks) <= 8, f"window too long: {win_txt!r}"
        assert 0 <= a0 < a1 <= len(toks), f"invalid active span {(a0, a1)} for {win_txt!r}"

    # Multi-word phrase clips highlight ALL their words together
    w5, r5 = plan[5]  # "в моей"
    assert w5.split()[r5[0]:r5[1]] == ["в", "моей"]

    w6, r6 = plan[6]  # cross-sentence "жизни Я"
    assert w6.split()[r6[0]:r6[1]] == ["жизни.", "Я"]

    w8, r8 = plan[8]  # "когда ты"
    assert w8.split()[r8[0]:r8[1]] == ["когда", "ты"]

    w10, r10 = plan[10]  # "Я люблю"
    assert w10.split()[r10[0]:r10[1]] == ["Я", "люблю"]

    # Repeated word "Мелони": clip #0 lights up the opening, clip #16 lights up the final occurrence
    w0, r0 = plan[0]
    w_last, r_last = plan[-1]
    assert w0 != w_last
    assert r0 == (0, 1) and w0.split()[0] == "Мелони,"
    assert r_last == (7, 8) and w_last.split()[7] == "Мелони!"

    # Long punctuation-free line is also cleanly chunked into <= 8 word windows
    no_punct_line = " ".join(f"слово{i}" for i in range(18))
    np_clips = [{"word": f"слово{i}", "line": no_punct_line, "speaker": "Тостер"} for i in range(18)]
    np_plan = SandboxAudioMashupMixin._plan_karaoke_windows(np_clips)
    assert all(len(wt.split()) <= 8 for wt, _ in np_plan)
    assert all(wt.split()[a0:a1] == [f"слово{i}"] for i, (wt, (a0, a1)) in enumerate(np_plan))


def test_render_mashup_overlay_supports_16x9_and_9x16_with_gold_highlight():
    api = sandbox_worker.SlavikSandboxAPI()
    for w, h in ((1280, 720), (720, 1280)):
        img = api._render_mashup_overlay_rgba(
            w, h,
            word="в моей",
            line="Мелони, ты самая лучшая девушка в моей жизни.",
            source_label="НейроМафия #6 · 05:15",
            clip_num=6,
            total_clips=17,
            show_source_badge=True,
            show_lyric=True,
            active_range=(5, 7),
        )
        assert img.size == (w, h)
        arr = np.asarray(img)
        bottom = arr[int(h * 0.78):, :, :]
        # Active glowing gold pixels (high R, high G, low B, visible alpha) must be present in bottom strip
        gold_mask = (bottom[:, :, 0] > 230) & (bottom[:, :, 1] > 190) & (bottom[:, :, 2] < 110) & (bottom[:, :, 3] > 200)
        assert int(gold_mask.sum()) > 100


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
def test_sentence_mashup_zero_drift_15_clips_no_flash_and_keeps_final_word(tmp_path, monkeypatch):
    # Create 15 fractional-duration clips (0.33s each) where naive floor-rounded 30fps trim drifts ~0.35s
    clips = []
    for i in range(15):
        hz = 440 + (i % 5) * 80 if i < 14 else 980  # distinct loud final tone on clip #15
        p = tmp_path / f"c{i:02d}.mp4"
        subprocess.run(
            [
                "ffmpeg", "-v", "error", "-y",
                "-f", "lavfi", "-i", f"color=c=0x{20 + i * 10:02x}3050:s=320x180:r=30:d=0.33",
                "-f", "lavfi", "-i", f"sine=frequency={hz}:duration=0.33",
                "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", str(p),
            ],
            check=True,
        )
        clips.append({"src": p.name, "word": f"слово{i}", "line": " ".join(f"слово{k}" for k in range(15))})

    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()
    seen_cmds: list[list[str]] = []
    orig_ffmpeg = api.ffmpeg_run

    def _spy_ffmpeg(args, timeout=120):
        seen_cmds.append([str(a) for a in args])
        return orig_ffmpeg(args, timeout=timeout)

    monkeypatch.setattr(api, "ffmpeg_run", _spy_ffmpeg)
    res = api.build_sentence_mashup(
        clips=clips,
        dst="drift_test.mp4",
        width=320,
        height=180,
        fps=30,
        word_gap=0.10,
        crossfade_ms=40.0,
        fade_out=0.5,
        show_source_badge=False,
        show_lyric=True,
    )
    assert res["ok"] is True, res
    # Default cut_flash=False: zero white-flash eq=brightness filters anywhere
    assert not any("eq=brightness" in " ".join(cmd) for cmd in seen_cmds)

    # Decode final audio and verify the 15th word is fully present BEFORE the 0.5s fade tail!
    out_p = tmp_path / "drift_test.mp4"
    pcm = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(out_p), "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
        capture_output=True,
        check=True,
    ).stdout
    x = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    total_audio_sec = len(x) / 16000.0
    # Expected ~15 * 0.33 + 14 * 0.10 + 0.50 - 14 * 0.04 ≈ 6.29s
    assert 5.8 <= total_audio_sec <= 6.8, f"unexpected total duration {total_audio_sec:.3f}s"
    loud = np.flatnonzero(np.abs(x) > 0.05)
    last_loud_sec = loud[-1] / 16000.0
    # Final spoken tone must end inside the video with >= 0.35s clean tail after it (never chopped by -shortest!)
    assert total_audio_sec - last_loud_sec >= 0.35, (
        f"final word tail too short ({total_audio_sec - last_loud_sec:.3f}s)"
    )
    # Check that clip #15 (980 Hz) is genuinely present in the final spoken window before the tail
    win = x[int((last_loud_sec - 0.30) * 16000):int(last_loud_sec * 16000)]
    spec = np.abs(np.fft.rfft(win))
    freqs = np.fft.rfftfreq(len(win), 1.0 / 16000.0)
    peak_hz = float(freqs[int(np.argmax(spec))])
    assert 930.0 <= peak_hz <= 1030.0, f"expected 980Hz final word tone, got {peak_hz:.1f}Hz"


def test_archive_mashup_use_tts_option_default_true_and_false_mode(tmp_path):
    props = TOOL_SCHEMA["function"]["parameters"]["properties"]
    assert "use_tts" in props and props["use_tts"]["type"] == "boolean"

    # Default use_tts=True keeps backwards compatibility (no forced tts_fill=False, no agent bans)
    code_default = am.build_code([{"speaker": "Гемини", "text": "привет Мелони"}], dst=str(tmp_path / "d.mp4"))
    assert "tts_fill=False" not in code_default

    # Explicit use_tts=False passes tts_fill=False and holds delivery if words are missing
    code_no_tts = am.build_code(
        [{"speaker": "Гемини", "text": "привет Мелони"}],
        dst=str(tmp_path / "n.mp4"),
        use_tts=False,
    )
    assert "tts_fill=False" in code_no_tts
    seen_tts_fill: list[bool] = []

    def fetch_archive_words(lines, fresh=False, tts_fill=True):
        seen_tts_fill.append(bool(tts_fill))
        return {
            "clips": [{"src": "/workspace/a.mp4", "word": "привет"}],
            "words_total": 2,
            "from_archive": 1,
            "voiced_by_tts": [],
            "not_made": ["мелони"],
            "near_forms": {"мелони": ["мелоди"]},
            "elapsed_sec": 3.0,
        }

    printed: list[str] = []
    sent_calls: list[str] = []
    exec(
        code_no_tts,
        {
            "fetch_archive_words": fetch_archive_words,
            "build_sentence_mashup": lambda clips, dst, **kw: {"ok": True},
            "verify_mashup": lambda path, expected: {"score": 0.5, "missing": ["мелони"], "extra": []},
            "send_video": lambda path, caption="": sent_calls.append(path) or {"ok": True},
            "print": printed.append,
        },
    )
    assert seen_tts_fill == [False]
    assert sent_calls == []
    rep = am.parse_report(printed[-1])
    assert rep["sent"] is False
    assert "use_tts=False" in str(rep.get("send_error") or "")


def test_video_director_grants_render_step_timeout_floor():
    from slavik_bot import video_director as vd

    src = inspect.getsource(vd.run_video_director)
    assert "is_final_render" in src
    assert "150.0 if is_final_render else 20.0" in src


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
def test_verify_mashup_speakers_decodes_tv_range_yuv_checks_all_batches_and_dedups(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from PIL import Image

    # Create a TV-range yuv420p MP4 (exact format where old `-vcodec mjpeg` silently failed on Kubik!)
    mp4 = tmp_path / "tv_clip.mp4"
    subprocess.run(
        [
            "ffmpeg", "-v", "error", "-y",
            "-f", "lavfi", "-i", "color=c=0x224466:s=1280x720:r=30:d=0.4",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-color_range", "tv",
            str(mp4),
        ],
        check=True,
    )

    # 8 archive clips: indices 0..7, where #5 and #6 share the same 2s window (dedup test) and #7 is past the old 6-clip cap!
    clips = [
        {"kind": "tts", "src": "/workspace/tts.mp4", "speaker": "Гемини", "word": "Паштет"},
        {"kind": "archive", "src": "/workspace/tv_clip.mp4", "speaker": "Гемини", "word": "w1", "video_id": "v1", "cut": [10.0, 11.0]},
        {"kind": "archive", "src": "/workspace/tv_clip.mp4", "speaker": "Гемини", "word": "w2", "video_id": "v2", "cut": [20.0, 21.0]},
        {"kind": "archive", "src": "/workspace/tv_clip.mp4", "speaker": "Гемини", "word": "w3", "video_id": "v3", "cut": [30.0, 31.0]},
        {"kind": "archive", "src": "/workspace/tv_clip.mp4", "speaker": "Гемини", "word": "w4", "video_id": "v4", "cut": [40.0, 41.0]},
        {"kind": "archive", "src": "/workspace/tv_clip.mp4", "speaker": "Гемини", "word": "w5a", "video_id": "v5", "cut": [50.1, 50.8]},
        {"kind": "archive", "src": "/workspace/tv_clip.mp4", "speaker": "Гемини", "word": "w5b", "video_id": "v5", "cut": [50.9, 51.5]},
        {"kind": "archive", "src": "/workspace/tv_clip.mp4", "speaker": "Гемини", "word": "w6", "video_id": "v6", "cut": [60.0, 61.0]},
        {"kind": "archive", "src": "/workspace/tv_clip.mp4", "speaker": "Гемини", "word": "w7", "video_id": "v7", "cut": [70.0, 71.0]},
    ]

    vision_calls: list[tuple[tuple[int, int], str]] = []

    class _FakeLLM:
        async def vision_describe(self, data: bytes, *, prompt: str, model: str, mime_type: str):
            import io
            im = Image.open(io.BytesIO(data))
            vision_calls.append((im.size, prompt))
            # Batch 1: test deterministic cross-check via `seen` (Latin "Gemini" suppresses false bad on #4,
            # while "Клод Опус" on #5 catches BOTH deduplicated indices 5 & 6!)
            if "«w5a»" in prompt:
                return '{"seen": {"1": "Гемини", "2": "Гемини", "3": "Гемини", "4": "Gemini", "5": "Клод Опус", "6": "Гемини"}, "bad": [4, 5]}'
            if "«w7»" in prompt:
                return '{"seen": {"1": "Клод Опус"}, "bad": [1]}'
            return '{"seen": {}, "bad": []}'

    res = asyncio.run(
        am.verify_mashup_speakers_async(
            clips,
            read_ws_file=lambda p, max_bytes=0: (mp4, b""),
            llm=_FakeLLM(),
            db=None,
            chat={},
            settings=SimpleNamespace(default_aux_model="fake-vision"),
        )
    )
    assert res["ok"] is True and res["checked"] is True
    assert res["total_archive"] == 8
    assert res["checked_clips"] == 8 and res["skipped_clips"] == 0
    # Tile #5 in batch 1 maps to BOTH deduplicated indices 5 & 6; tile #1 in batch 2 maps to index 8 (past old cap of 6!)
    assert res["bad_indices"] == [5, 6, 8]
    assert len(vision_calls) == 2
    # Lower-65% magnified tiles are 640x240 -> batch 1 (6 tiles = 3x2) is 1920x480, batch 2 (1 tile) is 640x240
    sizes = sorted(sz for sz, _ in vision_calls)
    assert sizes == [(640, 240), (1920, 480)]


def test_mashup_manifest_records_spoken_script_and_builds_director_edit_context(tmp_path):
    # Simulate a video_director-rendered mashup with auto-saved sidecar *_clips.json
    vid = tmp_path / "gemini_owner.mp4"
    vid.write_bytes(b"\x00" * 100000)
    (tmp_path / "aw_01.mp4").write_bytes(b"\x00" * 50000)
    (tmp_path / "aw_02.mp4").write_bytes(b"\x00" * 50000)
    clips = [
        {"src": "/workspace/aw_01.mp4", "word": "Паштет", "speaker": "Гемини", "kind": "tts"},
        {"src": "/workspace/aw_02.mp4", "word": "мой дорогой друг", "speaker": "Гемини", "kind": "archive", "video_id": "Q1lu2JPEO-8", "cut": [6817.49, 6818.71]},
    ]
    (tmp_path / "gemini_owner_clips.json").write_text(json.dumps(clips, ensure_ascii=False), encoding="utf-8")

    desc = am.record_sent_mashup_manifest(
        vid,
        sent_id=4782,
        out_fname="gemini_owner.mp4",
        dur_i=7,
        w_i=1280,
        h_i=720,
        cap="Паштет",
        ws_root=tmp_path,
        safe_write_fn=lambda p, b: p.write_bytes(b),
    )
    assert desc.startswith("Мешап (gemini_owner.mp4, 7с, Гемини, 2 кл., TTS: Паштет):")
    assert "Паштет мой дорогой друг" in desc

    block, base_dur = am.build_workspace_mashup_context(tmp_path, target_msg_ids=[4782])
    assert base_dur == 7.0
    assert "msg #4782" in block
    assert "#00 [tts] Гемини: «Паштет»" in block
    assert "#01 [archive] Гемини: «мой дорогой друг»" in block
    assert "Q1lu2JPEO-8@6817.5" in block


def test_video_director_injects_recent_chat_and_workspace_mashup_context(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from slavik_bot import video_director as vd

    # Prepare workspace manifest + clips
    (tmp_path / "aw_01.mp4").write_bytes(b"\x00" * 1000)
    (tmp_path / "m1_clips.json").write_text(
        json.dumps([{"src": "/workspace/aw_01.mp4", "word": "мой дорогой друг", "speaker": "Гемини", "kind": "archive"}]),
        encoding="utf-8",
    )
    (tmp_path / "mashup_manifest.json").write_text(
        json.dumps([{"sent_msg_id": 4782, "video": "m1.mp4", "clips_json": "m1_clips.json", "duration": 7, "spoken_script": "мой дорогой друг"}]),
        encoding="utf-8",
    )

    seen_prompts: list[str] = []

    class _FakeLLM:
        async def chat_complete(self, messages, **kw):
            seen_prompts.append("\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "user"))
            return {"content": "Готово", "tool_calls": [], "raw_message": {"role": "assistant", "content": "Готово"}}

    class _FakeDB:
        async def get_setting(self, k, default=""):
            return default

        async def get_recent_messages(self, chat_id, limit=12):
            return [
                {"msg_id": 4782, "sender_name": "Славик", "reply_to_msg_id": 4781, "media_type": "video", "text": "", "media_desc": "Мешап (m1.mp4, 7с): «мой дорогой друг»"},
                {"msg_id": 4784, "sender_name": "Owner", "reply_to_msg_id": 4782, "media_type": "", "text": "а где же паштет? добавь", "media_desc": ""},
            ]

    ctx = SimpleNamespace(
        llm=_FakeLLM(),
        db=_FakeDB(),
        settings=SimpleNamespace(
            default_video_director_model="fake-sol",
            fish_audio_model="s3-pro-free",
            toster_archive_chats="",
            toster_archive_db="",
        ),
        chat_id=-1001000001573,
        chat={"title": "Test"},
        sender_name="Owner",
        msg_id=4785,
        media_sends_in_turn=0,
        sent_media_in_turn=False,
        sent_media=False,
        sent_files_log_in_turn=[],
    )
    executor = SimpleNamespace(_ws_root=lambda: tmp_path)
    asyncio.run(vd.run_video_director(executor, ctx, {"brief": "Добавь Паштет в начало", "mode": "remix", "source_msg_ids": [4782], "deliver": False}))
    assert seen_prompts
    up = seen_prompts[0]
    assert "ПОСЛЕДНИЕ СООБЩЕНИЯ ЧАТА" in up
    assert "а где же паштет? добавь" in up
    assert "ТЕКУЩИЙ МЕШАП В /workspace" in up
    assert "#00 [archive] Гемини: «мой дорогой друг»" in up


def test_director_fallback_refuses_short_single_phrase_stump_during_edit(tmp_path):
    from slavik_bot import video_director as vd

    stump = tmp_path / "owner_gemini.mp4"
    stump.write_bytes(b"\x00" * 138000)
    code = "_fb_min_dur = 3.5\n" + vd._FALLBACK_CODE.format(t0=0.0).replace("/workspace/*", str(tmp_path / "*"))
    sent: list[str] = []
    printed: list[str] = []
    exec(
        code,
        {
            "probe_media": lambda f: {"ok": True, "duration": 1.85, "vcodec": "h264", "width": 1280},
            "send_video": lambda p: sent.append(p) or {"ok": True},
            "print": lambda *a: printed.append(" ".join(str(x) for x in a)),
        },
    )
    assert sent == []
    assert any("FALLBACK_REFUSED_STUMP" in line for line in printed)


def test_close_matches_cyrillic_latin_brands():
    from slavik_bot import archive_clips as ac

    assert ac._close("чатгпт", "chatgpt") is True
    assert ac._close("chatgpt", "чатгпт") is True
    assert ac._close("гемини", "gemini") is True
    assert ac._close("дом", "том") is False


def test_hear_candidate_second_opinion_rescues_located_rare_word(monkeypatch):
    import asyncio
    import io
    import wave
    from slavik_bot import archive_clips as ac

    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x01" * 16000 * 3)
    fake_win = bio.getvalue()

    async def fake_cut_audio_wav(vid, st, en, pad=True):
        return fake_win

    monkeypatch.setattr(ac, "cut_audio_wav", fake_cut_audio_wav)

    locator_calls: list[int] = []

    async def rate_limited_fish(_wav_bytes: bytes):
        raise RuntimeError("HTTP 429 Too Many Requests")

    async def fake_scribe(wav_bytes: bytes):
        locator_calls.append(len(wav_bytes))
        return [{"word": "Паштет", "start": 1.0, "end": 1.46}]

    async def flaky_gemini(_wav_bytes: bytes) -> str:
        return "омлет"

    cd = {"video_id": "KVxLUhXhLIw", "start_sec": 12323.2, "end_sec": 12323.66, "aligned": False}
    res = asyncio.run(
        ac.pick_clip(
            "паштет",
            [cd],
            flaky_gemini,
            asyncio.Semaphore(2),
            [(rate_limited_fish, 0.04, 0.04), (fake_scribe, 0.02, 0.02)],
        )
    )
    assert res["check"] == "exact"
    assert res["heard"] == "Паштет"
    assert len(locator_calls) == 2  # 1 locate + 1 second-opinion rescue via fallback locator after 429


def test_prepare_word_clips_never_starves_rare_word_on_poisoned_miss_cache(tmp_path, monkeypatch):
    import asyncio
    import io
    import wave
    from slavik_bot import archive_clips as ac

    # Poison picks.json with legacy miss (no ts) — exact #4794 reproduction!
    (tmp_path / "picks.json").write_text(
        json.dumps({"паштет|KVxLUhXhLIw|12323.199": {"cut": [12323.219, 12323.639], "heard": "пожрет", "check": "miss"}}, ensure_ascii=False),
        encoding="utf-8",
    )

    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x01" * 16000)
    fake_wav = bio.getvalue()

    async def fake_resolve(_vid):
        return ("http://v", "http://a")

    async def fake_cut_audio_wav(_vid, _st, _en, pad=True):
        return fake_wav

    async def fake_cut_video(_vid, _st, _en, dst):
        Path(dst).write_bytes(b"\x00" * 4096)
        return True

    monkeypatch.setattr(ac, "resolve_streams", fake_resolve)
    monkeypatch.setattr(ac, "cut_audio_wav", fake_cut_audio_wav)
    monkeypatch.setattr(ac, "cut_video", fake_cut_video)

    class _FakeArch:
        def words(self, text, speaker="", limit=10):
            return {
                "words": {
                    "паштет": [{"video_id": "KVxLUhXhLIw", "video": "Test", "at": "3:25:23", "start_sec": 12323.199, "end_sec": 12323.66, "aligned": True, "quality": 1.0}]
                },
                "near_forms": {},
            }

        def phrases(self, text, speaker="", limit=10):
            return {"chunks": []}

    written: dict[str, bytes] = {}

    def fake_write(name: str, data: bytes) -> str:
        written[name] = data
        return f"/workspace/{name}"

    async def good_stt(_wav: bytes) -> str:
        return "паштет"

    res = asyncio.run(
        ac.prepare_word_clips(
            _FakeArch(),
            [{"speaker": "Гемини", "text": "Паштет"}],
            write=fake_write,
            cache_dir=tmp_path,
            stt=good_stt,
            tts=None,
            tts_fill=False,
        )
    )
    assert res["ok"] is True
    assert res["not_made"] == []
    assert len(res["clips"]) == 1
    assert res["clips"][0]["word"] == "Паштет"
    assert res["clips"][0]["check"] == "exact"


def test_word_splice_trim_plans_finds_inflected_superstrings():
    from collections import Counter
    from slavik_bot.word_splice import trim_plans

    own = Counter({"паштета": 5, "паштетом": 2, "паштет": 1, "паштетница": 4, "привет": 100})
    assert trim_plans("Паштет", own) == ["паштета", "паштетом"]
    assert trim_plans("кот", Counter({"кота": 5})) == []  # <4 chars ignored


def test_video_describe_timeout_skips_second_attempt_and_falls_back(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import httpx
    from slavik_bot.llm import LLMClient

    calls = 0

    class _TimeoutHTTP:
        async def post(self, *a, **kw):
            nonlocal calls
            calls += 1
            raise httpx.ReadTimeout("timed out")

    st = SimpleNamespace(
        default_video_model="openrouter/stealth/tinsel-alpha",
        default_aux_model="fake-aux",
        default_audio_model="fake-audio",
        openrouter_api_key="sk-test",
        openrouter_base_url="https://openrouter.ai/api/v1",
    )
    client = LLMClient.__new__(LLMClient)
    client.settings = st
    client._http = _TimeoutHTTP()
    client._openrouter_headers = lambda: {}
    client._dispatch_usage = lambda **kw: None

    async def fake_prep(video_bytes, **kw):
        return (b"0" * 1024, "video/mp4", {"duration": 7.0, "width": 1280, "height": 720, "vcodec": "h264", "has_audio": False})

    async def fake_sheet(video_bytes, **kw):
        return b"\xff\xd8\xff" + b"\x00" * 512

    async def fake_vision(*a, **kw):
        return "Раскадровка: Гемини у стола"

    client._prepare_video_for_tinsel = fake_prep
    client._build_timestamped_contact_sheet = fake_sheet
    client.vision_describe = fake_vision

    out = asyncio.run(client.video_describe(b"x" * 1024, include_audio=False, video_timeout_sec=42.0))
    assert calls == 1  # NEVER wastes a second full timeout!
    assert out["ok"] is True
    assert out["engine"] == "fallback_contact_sheet"
    assert "Гемини" in out["visual"]



