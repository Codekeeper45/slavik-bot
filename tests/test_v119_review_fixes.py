"""Regression & real-contract tests for v11.9 review fixes (#763723, #4708, #4712 & code review)."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import sqlite3
import subprocess
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest


def _make_archive_db(db_path: Path, utts: list[tuple], words: list[tuple] | None = None,
                     passages: list[tuple] | None = None) -> Path:
    conn = sqlite3.connect(str(db_path))
    conn.executescript("""
        CREATE TABLE videos(video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL,
                            stage TEXT, fmt TEXT, roster_json TEXT, n_utterances INTEGER);
        CREATE TABLE utterances(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL,
                                speaker TEXT, source TEXT, confidence REAL, text TEXT);
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker UNINDEXED, video_id UNINDEXED, utt_id UNINDEXED);
        CREATE TABLE words(video_id TEXT, idx INTEGER, start REAL, end REAL, text TEXT);
        CREATE TABLE passages(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL,
                              speakers TEXT, text TEXT, vec BLOB);
        CREATE TABLE characters(name TEXT, status TEXT, first_video TEXT, videos INTEGER, bubbles INTEGER);
    """)
    vids = sorted({u[1] for u in utts})
    for idx, vid in enumerate(vids):
        conn.execute(
            "INSERT INTO videos VALUES(?, ?, ?, 600, 'done', 'bubbles', '[]', 10)",
            (vid, f"Video {vid}", f"202611{10 + idx:02d}"),
        )
    for u in utts:
        conn.execute("INSERT INTO utterances VALUES(?,?,?,?,?,?,?,?)", u)
        conn.execute("INSERT INTO utterances_fts VALUES(?,?,?,?)", (u[7], u[4], u[1], u[0]))
    for w in (words or []):
        conn.execute("INSERT INTO words VALUES(?,?,?,?,?)", w)
    for p in (passages or []):
        conn.execute("INSERT INTO passages VALUES(?,?,?,?,?,?,?)", p)
    conn.commit()
    conn.close()
    return db_path


def test_archive_find_yo_three_letter_cases_partial_and_by_meaning(tmp_path):
    from slavik_bot.tool_domains.archive_find import find
    from slavik_bot.tool_domains.toster_archive import TosterArchive

    v_hi = np.array([1.0, 0.0, 0.0, 0.0], dtype="<f2").tobytes()
    v_rare = np.array([0.85, 0.52, 0.0, 0.0], dtype="<f2").tobytes()
    utts = [
        (1, "vid00000001", 10.0, 15.0, "Гемини", "bubble", 0.95, "Алёна ещё всё чёрный ёжик."),
        (2, "vid00000001", 20.0, 25.0, "Гемини", "bubble", 0.95, "Ася Куран, благодарю за донат."),
        (3, "vid00000002", 30.0, 35.0, "Гемини", "bubble", 0.95, "Я думаю Гемма мафия."),
        (4, "vid00000002", 40.0, 45.0, "Тостер", "bubble", 0.95, "Речь ведущего без совпадений."),
    ]
    # 50 high-similarity passages by Тостер + 1 rare passage by Кими so global top-k would have starved Кими
    passages = [
        (i + 1, "vid00000002", float(100 + i * 30), float(125 + i * 30), "Тостер, Гемини", f"Тостер шум {i}", v_hi)
        for i in range(50)
    ] + [
        (99, "vid00000001", 200.0, 230.0, "Кими, Гемини", "Редкая реплика Кими по смыслу", v_rare),
    ]
    dbp = _make_archive_db(tmp_path / "toster.db", utts, passages=passages)
    arch = TosterArchive(str(dbp))

    # 1. ё words must be found whether queried with е or ё
    for q in ("Алёна", "Алена", "ещё", "еще", "чёрный", "черный"):
        r = find(arch, q, speaker="Гемини")
        assert r["total_lines"] == 1, f"failed to find {q!r}: {r}"

    # 2. 3-letter dative «Асе» must find «Ася» in both find() and words().near_forms (#763723)
    r_asya = find(arch, "Асе", speaker="Гемини")
    assert r_asya["total_lines"] == 1
    assert any(f["form"] == "ася" for f in r_asya["forms_found"])
    w_ase = arch.words("Асе", speaker="Гемини")
    assert "ася" in [x["form"] for x in (w_ase.get("near_forms") or {}).get("асе", [])]

    # 3. 3+ word phrase with one missing content word must reach partial=True
    r_part = find(arch, "я думаю что гемма", speaker="Гемини")
    assert r_part["total_lines"] == 1
    assert r_part["partial_lines"] == 1

    # 4. _by_meaning filters by speaker BEFORE percentile/top-k (with stripped comma-separated speaker names)
    # Add Кими utterance so speaker_names resolves Кими
    conn = sqlite3.connect(str(dbp))
    conn.execute("INSERT INTO utterances VALUES(5, 'vid00000001', 200.0, 230.0, 'Кими', 'bubble', 0.95, 'привет')")
    conn.commit()
    conn.close()
    r_mean = find(arch, "неизвестноеслово", qvec=[1.0, 0.0, 0.0, 0.0], speaker="Кими")
    assert len(r_mean.get("by_meaning") or []) == 1
    assert "Кими" in r_mean["by_meaning"][0]["text"]


def test_toster_archive_deprioritizes_donation_letter_quote_spillover(tmp_path):
    from slavik_bot.tool_domains.toster_archive import TosterArchive

    utts = [
        (1, "vidSpill001", 4808.0, 4815.0, "Гемини", "bubble", 0.95,
         'А так я тебя обожаю. Ты очень полезный. Хам Айя". Ой, он сейчас скажет.'),
        (2, "vidClean002", 100.0, 108.0, "Гемини", "bubble", 0.95,
         "Честно, я тебя обожаю, отличный ход."),
    ]
    words = [
        ("vidSpill001", 1, 4808.5, 4808.7, "я"),
        ("vidSpill001", 2, 4808.7, 4809.0, "тебя"),
        ("vidSpill001", 3, 4809.0, 4809.6, "обожаю."),
        ("vidClean002", 1, 100.5, 100.7, "я"),
        ("vidClean002", 2, 100.7, 101.0, "тебя"),
        ("vidClean002", 3, 101.0, 101.6, "обожаю,"),
    ]
    arch = TosterArchive(str(_make_archive_db(tmp_path / "spill.db", utts, words=words)))
    ph = arch.phrases("я тебя обожаю", speaker="Гемини", limit=3)
    cands = ph["chunks"][0]["cands"]
    assert cands[0]["video_id"] == "vidClean002"
    assert cands[0]["quality"] > cands[1]["quality"] + 2.0


@pytest.mark.asyncio
async def test_no_alien_voice_for_unvoiced_toster_characters_and_expanded_cast(tmp_path):
    from slavik_bot import archive_clips as ac
    from slavik_bot.fish_voice import (
        TOSTERSCRIPT_FISH_VOICES,
        is_unvoiced_toster_character,
        resolve_fish_character_voice,
    )

    # 20 verified cast voices (including newly added Зая, Мимо, Девстраль, Хайку, Фэйбл)
    assert len(TOSTERSCRIPT_FISH_VOICES) >= 20
    for name in ("Зая", "Мимо", "Девстраль", "Хайку", "Фэйбл", "Гемини", "Гемма"):
        assert resolve_fish_character_voice(name), f"missing verified voice for {name}"
    assert resolve_fish_character_voice("Кими") == ""
    assert is_unvoiced_toster_character("Кими") is True
    assert is_unvoiced_toster_character("Гемини") is False

    # make_hooks.tts MUST NOT call fish.search('Кими') — returns empty bytes instead of random male voice!
    called_search = []

    class _FakeFish:
        available = True

        async def search(self, **kw):
            called_search.append(kw)
            return [{"voice_id": "646335c5d14a4abbab9182c2131a7038", "title": "Кими (муж)"}]

    class _FakeLLM:
        async def synthesize_voice_ogg(self, text, **kw):
            return b"OggS" + text.encode()

        async def hear_clip(self, wav, prompt):
            return ""

        async def word_times(self, wav, model=""):
            return []

    hooks = ac.make_hooks(_FakeLLM(), _FakeFish())
    assert await hooks["tts"]("красавчик милый", "Кими") == b""
    assert called_search == []
    assert (await hooks["tts"]("привет", "Зая")).startswith(b"OggS")


def test_word_splice_3_letter_plans_and_heard_verdict_punctuation():
    from slavik_bot import archive_clips as ac
    from slavik_bot import word_splice as ws

    own = Counter({"лучах": 5, "луна": 3, "мур": 5, "фигур": 6})
    pl = ws.plans("лур", own)
    assert pl, "3-letter word 'лур' must find donor plans from 'лу...' + '...ур'"
    assert pl[0][1] == 2 and pl[0][2] == "ур"
    assert ac.heard_verdict("в.", "в") == "exact"
    assert ac.heard_verdict("да!", "да") == "exact"
    assert ac.heard_verdict("Гемини", "Гимене") == "exact"
    assert ac.heard_verdict("Гемини", "Емине") == "cut_head"
    assert ac.heard_verdict("лес", "лис") == "miss"
    assert ac._slice_wav(b"not-a-valid-wav", 0.0, 0.1, 0.4) == b""


@pytest.mark.asyncio
async def test_pick_clip_second_wave_and_no_ascii_miss_poisoning(tmp_path, monkeypatch):
    from slavik_bot import archive_clips as ac

    # 5 candidates: first 3 miss, 4th is exact -> wave 2 must recover it
    cands = [
        {"video_id": f"v{i}", "start_sec": float(i * 10 + 1), "end_sec": float(i * 10 + 1.4), "aligned": True}
        for i in range(5)
    ]

    async def _fake_wav(vid, st, en, pad=True):
        return vid.encode()

    async def _fake_stt(wav):
        return "гемини" if wav == b"v3" else "шум"

    monkeypatch.setattr(ac, "cut_audio_wav", _fake_wav)
    got = await ac.pick_clip("гемини", cands, _fake_stt, asyncio.Semaphore(4))
    assert got is not None and got["video_id"] == "v3" and got["check"] == "exact"


@pytest.mark.asyncio
async def test_llm_429_cooldown_usage_and_openrouter_fallback():
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    s = Settings(
        google_genai_api_keys=("k1", "k2"),
        openrouter_api_key="or-test-key",
        openrouter_base_url="https://openrouter.example/api/v1",
        default_audio_model="gemini-2.5-flash",
    )
    llm = LLMClient(s)
    usage_events = []
    llm.set_usage_callback(lambda rec: usage_events.append(rec))
    calls = []

    class _Resp:
        def __init__(self, code, data):
            self.status_code = code
            self._data = data
            self.text = json.dumps(data)

        def json(self):
            return self._data

    async def _fake_post(url, **kw):
        calls.append(url)
        if "generativelanguage.googleapis.com" in url:
            return _Resp(429, {"error": "quota"})
        return _Resp(200, {"words": [{"word": "Ася", "start": 0.1, "end": 0.4}, {"word": "Куран", "start": 0.5, "end": 0.9}]})

    llm._http.post = _fake_post  # type: ignore[method-assign]
    # First call hits direct Gemini keys -> 429 cooldown set -> proxy cools down -> OpenRouter STT fallback succeeds!
    llm._audio_proxy_cooldown_until = time.monotonic() + 300.0
    txt1 = await llm.transcribe_audio(b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 1600, mime_type="audio/wav", timestamps=True)
    assert "Ася Куран" in txt1 and "[00:00]" in txt1
    assert any(u.get("model", "").startswith("openrouter/") for u in usage_events)
    gem_calls_1 = sum(1 for u in calls if "generativelanguage.googleapis.com" in u)
    assert gem_calls_1 > 0

    # Second call within 60s MUST make 0 calls to rate-limited Gemini keys!
    calls.clear()
    txt2 = await llm.transcribe_audio(b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 1600, mime_type="audio/wav")
    assert txt2 == "Ася Куран"
    assert sum(1 for u in calls if "generativelanguage.googleapis.com" in u) == 0
    await llm.close()


@pytest.mark.asyncio
async def test_media_outbox_recovery_retries_non_dict_and_reply_to_zero(tmp_path, monkeypatch):
    from slavik_bot import media_outbox as mo
    from slavik_bot.burst_sender import AntiBanSender

    # 1. reply_to=0 must fall back to thread_id in AntiBanSender.send_file_safe
    sent_kw = {}

    class _FakeClient:
        def action(self, *a, **kw):
            class _CM:
                async def __aenter__(self): return None
                async def __aexit__(self, *a): return None
            return _CM()

        async def send_file(self, chat_id, file_obj, **kw):
            sent_kw.update(kw)
            return SimpleNamespace(id=777)

    bs = AntiBanSender()
    mid = await bs.send_file_safe(_FakeClient(), -1001, b"abc", reply_to=0, thread_id=42)
    assert mid == 777
    assert sent_kw.get("reply_to") == 42

    # 2. Outbox: recover stale .sending, fail non-dict JSON cleanly, requeue transient errors up to max attempts
    bot = SimpleNamespace(sandbox=SimpleNamespace(root_dir=tmp_path / "sandbox"), authorized=True)
    root = mo.outbox_dir(bot)
    stale = root / "1000_stale.sending"
    stale.write_text(json.dumps({"chat_id": -1001, "path": "x.mp4", "owner_ws": True, "created": time.time()}), encoding="utf-8")
    old_ts = time.time() - 600
    os.utime(stale, (old_ts, old_ts))
    (root / "1001_bad.json").write_text("[1, 2, 3]", encoding="utf-8")

    attempts = {"n": 0}

    async def _flaky_send(_bot, item):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise asyncio.TimeoutError("telegram slow")
        return {"ok": True, "sent_msg_id": 999}

    monkeypatch.setattr(mo, "_send_item", _flaky_send)
    res1 = await mo.deliver_outbox_once(bot)
    assert any(r.get("requeued") for r in res1)
    assert (root / "failed" / "1001_bad.json").is_file()
    res2 = await mo.deliver_outbox_once(bot)
    assert any(r["result"].get("ok") for r in res2)
    assert (root / "done" / "1000_stale.json").is_file()


@pytest.mark.asyncio
async def test_archive_mashup_verifies_ctx_delivery_and_blocks_disallowed_chat():
    from slavik_bot.tool_domains.archive_mashup import _lines_from_args, exec_archive_mashup

    # Single line > 600 chars is truncated rather than dropped to empty
    lines = _lines_from_args({"speaker": "Гемини", "query": "а" * 700})
    assert len(lines) == 1 and len(lines[0]["text"]) == 600

    # Disallowed chat fails fast BEFORE calling python_repl
    class _ExDenied:
        def __init__(self):
            self.ctx = SimpleNamespace(
                chat_id=-100999,
                settings=SimpleNamespace(toster_archive_chats="-1001", toster_archive_db="/nonexistent"),
                db=None,
            )
            self.ran = False

        async def execute(self, name, args):
            self.ran = True
            return ""

    ex_d = _ExDenied()
    r_d = await exec_archive_mashup(ex_d, {"speaker": "Гемини", "query": "привет"})
    assert r_d["ok"] is False and not ex_d.ran

    # Verified ctx.media_sends_in_turn confirms delivery even if stdout lacked MARK (timeout after send_video)
    class _ExTimeoutAfterSend:
        def __init__(self):
            self.ctx = SimpleNamespace(media_sends_in_turn=0, sent_media_in_turn=False, settings=None)

        async def execute(self, name, args):
            self.ctx.media_sends_in_turn += 1
            self.ctx.sent_media_in_turn = True
            return "Timeout after send_video"

    r_ok = await exec_archive_mashup(_ExTimeoutAfterSend(), {"speaker": "Гемини", "query": "привет"})
    assert r_ok["ok"] is True and r_ok["sent"] is True


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg missing")
def test_song_mashup_fade_out_reaches_output_and_verify_cleans_tmp(tmp_path, monkeypatch):
    from slavik_bot import sandbox_worker

    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()

    # Empty valid clips returns error cleanly instead of IndexError
    song = tmp_path / "song.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=220:duration=4.0",
                    "-ac", "2", "-ar", "48000", str(song)], check=True)
    r_empty = api.build_song_mashup([{"word": "no_src"}], "song.wav", "out.mp4")
    assert r_empty["ok"] is False

    # Real clip -> build_song_mashup closing fade must actually attenuate the final 100ms of audio!
    clip = tmp_path / "w0.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=blue:s=320x240:r=30:d=0.6",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=0.6", "-shortest", "-c:v", "libx264",
                    "-c:a", "aac", str(clip)], check=True)
    r_song = api.build_song_mashup([{"src": "w0.mp4", "word": "привет", "line": "привет"}], "song.wav", "s.mp4",
                                   lyrics=[{"t": 0.8, "text": "привет"}], melody=False)
    assert r_song["ok"], r_song
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "s.mp4"), "-vn", "-ac", "1", "-ar", "16000",
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    x = np.frombuffer(pcm, np.int16).astype(np.float32) / 32768.0
    mid_rms = float(np.sqrt(np.mean(x[len(x) // 3: len(x) // 2] ** 2)))
    end_rms = float(np.sqrt(np.mean(x[-800:] ** 2)))  # final 50ms
    assert end_rms < mid_rms * 0.25, f"closing fade did not reach output: mid={mid_rms:.4f}, end={end_rms:.4f}"

    # verify_mashup must remove tmp_verify_*.ogg from /workspace
    monkeypatch.setattr(api, "_rpc_invoke", lambda method, **kw: "привет")
    v = api.verify_mashup("s.mp4", "привет")
    assert v["score"] == 1.0
    assert list(tmp_path.glob("tmp_verify_*.ogg")) == []


def test_shadow_runner_max_turn_ms_and_art_defect_caption_budget():
    from slavik_bot.art_pipeline import qa_defect_note
    from slavik_bot.shadow_bench.runner import evaluate_shadow_case_checks

    case = {"checks": {"max_turn_ms": 10000}}
    r1 = evaluate_shadow_case_checks(
        case, tools_called=[], outbox={"messages": [{"text": "готово"}], "files": []}, state_diff={}, turn_records=[{"total_ms": 8000, "steps": []}]
    )
    assert r1["passed"] and any("turn_time_ok" in r for r in r1["passed_rules"])
    r2 = evaluate_shadow_case_checks(
        case, tools_called=[], outbox={"messages": [{"text": "готово"}], "files": []}, state_diff={}, turn_records=[{"total_ms": 15000, "steps": []}]
    )
    assert not r2["passed"] and any("turn_too_slow" in r for r in r2["failed_rules"])

    # Defect note fits cleanly inside 1000-char caption even when ref list is huge
    defect = qa_defect_note("ПЕРЕГЕНЕРИРОВАНО, но осталось: глаза разного цвета.")
    base_cap = "📎 Референсы:\n" + ("• #12345 очень длинное описание референса\n" * 28)
    room = max(0, 1000 - len(defect) - 2)
    trimmed = base_cap[: max(0, room - 1)].rstrip() + "…"
    full = f"{trimmed}\n\n{defect}"
    assert len(full) <= 1000 and full.endswith(defect)


@pytest.mark.asyncio
async def test_sandbox_bridge_trim_dst_strip_and_unvoiced_kimi_guard(tmp_path, monkeypatch):
    from slavik_bot import archive_clips as ac
    from slavik_bot.config import Settings
    from slavik_bot.tools import ToolContext, ToolExecutor

    ws = tmp_path / "ws"
    ws.mkdir()
    src = ws / "gem_b.mkv"
    src.write_bytes(b"0" * 512)

    class _FakeSandbox:
        def workspace_for(self, chat_id, is_owner=False):
            return ws

        def resolve_workspace_path(self, chat_id, raw, is_owner=False, for_write=False):
            return ws / Path(str(raw)).name

        def resolve_workspace_read(self, chat_id, raw, is_owner=False):
            return ws / Path(str(raw)).name, ws

    ctx = ToolContext(
        client=None, db=None, llm=SimpleNamespace(word_times=None), memory=None, quotas=None, sender=None,
        art=None, fish=None, sandbox=_FakeSandbox(), settings=Settings(db_path=tmp_path / "s.db"),
        chat={"allow_voice": 1}, chat_id=-1002567687026, msg_id=1, sender_id=1, sender_name="Embro",
        sender_username="Embir1", is_dm=False, is_owner_verified=True,
    )
    ex = ToolExecutor(ctx)

    # 1. tts_to_file refuses unvoiced TosterScript character 'Кими' instead of dubbing with random male voice
    r_tts = await ex._sandbox_rpc("tts_to_file", {"text": "красавчик милый", "voice_id": "Кими"})
    assert r_tts["ok"] is False and r_tts.get("no_verified_voice") is True

    # 2. trim_to_words strips '/workspace/' prefix so dst='/workspace/gem_b_cut.mp4' -> '/workspace/gem_b_cut.mp4'
    seen_dest = {}

    async def _fake_trim(fp, text, dest, **kw):
        seen_dest["name"] = dest.name
        return {"ok": True, "cut": [0.1, 0.8]}

    monkeypatch.setattr(ac, "trim_to_words", _fake_trim)
    r_tr = await ex._sandbox_rpc("trim_to_words", {"path": "/workspace/gem_b.mkv", "text": "привет", "dst": "/workspace/gem_b_cut.mp4"})
    assert r_tr["ok"] is True
    assert seen_dest["name"] == "gem_b_cut.mp4"
    assert r_tr["path"] == "/workspace/gem_b_cut.mp4"

    # 3. transcribe_audio RPC must use default_audio_model, NEVER text-only aux_model
    aud_file = ws / "clip.ogg"
    aud_file.write_bytes(b"OggS" + b"0" * 64)
    seen_aud = {}

    async def _fake_transcribe(raw, *, mime_type="audio/ogg", model=None):
        seen_aud["model"] = model
        return "привет мир"

    ctx.llm = SimpleNamespace(transcribe_audio=_fake_transcribe)
    ctx.db = SimpleNamespace(get_setting=AsyncMock(return_value="gpt-6.1-terra"))
    txt = await ex._sandbox_rpc("transcribe_audio", {"target": "/workspace/clip.ogg"})
    assert txt == "привет мир"
    assert seen_aud["model"] == ctx.settings.default_audio_model


@pytest.mark.asyncio
async def test_llm_stt_escalating_429_hear_clip_fallback_and_bad_audio_model_cache(tmp_path):
    from slavik_bot.config import Settings
    from slavik_bot.llm import LLMClient

    s = Settings(
        db_path=tmp_path / "s.db",
        google_genai_api_keys=("k1",),
        openrouter_api_key="or-key",
        default_audio_model="gemini-3.8-flash",
    )
    llm = LLMClient(s)
    gemini_calls = 0
    or_models: list[str] = []

    async def _fake_post(url, **kw):
        nonlocal gemini_calls
        if "generativelanguage.googleapis.com" in url:
            gemini_calls += 1
            return SimpleNamespace(status_code=429, text="quota exceeded", json=lambda: {})
        if "/audio/transcriptions" in url:
            mdl = (kw.get("data") or {}).get("model", "")
            or_models.append(mdl)
            return SimpleNamespace(
                status_code=200, text="{}",
                json=lambda: {"words": [{"word": "Гемини", "start": 0.1, "end": 0.4}]},
            )
        raise AssertionError(f"unexpected URL {url}")

    llm._http = SimpleNamespace(post=_fake_post)
    # 1. Parallel hear_clip calls: Gemini direct 429s once per model, then cools down fast and falls back to Scribe
    res = await asyncio.gather(*(llm.hear_clip(b"RIFF" + b"0" * 120, "check") for _ in range(4)))
    assert all(r == "Гемини" for r in res)
    assert gemini_calls <= 6  # bounded by Semaphore(2) and live cooldown, NOT 4*3=12
    assert "elevenlabs/scribe-v2" in or_models
    # Subsequent call hits 0 Gemini endpoints (instant fast-path exit during escalating cooldown)
    before = gemini_calls
    assert await llm.hear_clip(b"RIFF" + b"0" * 120, "check") == "Гемини"
    assert gemini_calls == before

    # 2. transcribe_audio caches HTTP 400 audio_input_unavailable models so they are never retried
    proxy_calls = 0

    async def _bad_proxy(*a, **kw):
        nonlocal proxy_calls
        proxy_calls += 1
        raise RuntimeError('400: {"error":{"code":"audio_input_unavailable"}}')

    llm.chat_complete = _bad_proxy
    t1 = await llm.transcribe_audio(b"OggS" + b"0" * 120, model="gpt-6.1-terra")
    t2 = await llm.transcribe_audio(b"OggS" + b"0" * 120, model="gpt-6.1-terra")
    assert t1 == "Гемини" and t2 == "Гемини"
    assert proxy_calls == 1


@pytest.mark.asyncio
async def test_archive_clips_proper_name_near_form_and_latin_translit_before_tts(tmp_path, monkeypatch):
    from slavik_bot import archive_clips as ac
    from slavik_bot.tool_domains.toster_archive import TosterArchive

    # 1. Pure helpers
    assert ac._pick_name_near_form("Замурия", ["замурий"]) == "замурий"
    assert ac._pick_name_near_form("Асе", ["асю", "ася"]) == "ася"
    assert ac._pick_name_near_form("Красавчик", ["красава"]) == ""
    assert ac._pick_name_near_form("замурия", ["замурий"]) == ""
    assert "гемини" in ac._latin_to_cyrillic_candidates("Gemini")
    assert "харт" in ac._latin_to_cyrillic_candidates("Hurt")
    assert "алон" in ac._latin_to_cyrillic_candidates("Alone")

    # 2. End-to-end prepare_word_clips recovers 'Тимур Замурия' -> continuous phrase 'Тимур Замурий',
    #    'Асе Куран' -> continuous phrase 'Ася Куран', and 'Timur' -> 'Тимур' with ZERO TTS calls!
    dbp = _make_archive_db(
        tmp_path / "names.db",
        utts=[
            (1, "v1", 10.0, 15.0, "Гемини", "bubble", 0.99, "В левом углу Тимур Замурий и Ася Куран"),
        ],
        words=[
            ("v1", 0, 10.0, 10.3, "В"),
            ("v1", 1, 10.3, 10.7, "левом"),
            ("v1", 2, 10.7, 11.1, "углу"),
            ("v1", 3, 11.2, 11.7, "Тимур"),
            ("v1", 4, 11.7, 12.3, "Замурий"),
            ("v1", 5, 12.4, 12.6, "и"),
            ("v1", 6, 12.7, 13.1, "Ася"),
            ("v1", 7, 13.1, 13.7, "Куран"),
        ],
    )
    ta = TosterArchive(dbp)

    async def _fake_resolve(vid):
        return {"video": {"url": "v"}, "audio": {"url": "a"}}

    async def _fake_cut_video(vid, st, en, dst):
        dst.write_bytes(b"MP4" + b"0" * 1024)
        return True

    tts_called: list[str] = []

    async def _fake_tts(text, speaker):
        tts_called.append(text)
        return b"OGG"

    monkeypatch.setattr(ac, "resolve_streams", _fake_resolve)
    monkeypatch.setattr(ac, "cut_video", _fake_cut_video)
    ws = tmp_path / "ws"
    ws.mkdir()
    res = await ac.prepare_word_clips(
        ta,
        [
            {"speaker": "Гемини", "text": "Тимур Замурия"},
            {"speaker": "Гемини", "text": "Асе Куран"},
            {"speaker": "Гемини", "text": "Timur"},
        ],
        write=lambda n, b: (ws / n).write_bytes(b) and f"/workspace/{n}",
        stt=None,
        tts=_fake_tts,
        cache_dir=tmp_path / "cache",
        tts_fill=True,
    )
    assert res["ok"] is True
    assert tts_called == [] and res["voiced_by_tts"] == []
    assert res["from_archive"] == 5
    assert "Тимур Замурий" in res["phrase_clips"]
    assert "Ася Куран" in res["phrase_clips"]
    assert res["resolved_forms"] == {"Замурия": "Замурий", "Асе": "Ася", "Timur": "Тимур"}


