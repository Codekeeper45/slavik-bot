"""v42.0 verification suite: Inline-First Audio Playlists, Step-0 High Effort, Hot System 1 +
Recent-Window Bridge, verify_deliverable, build_audio_pack, Archive Scale Facts,
Live Warm Escalation, and Failure-to-Mastery Loop.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
import types
import wave
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from PIL import Image, ImageDraw

from slavik_bot import capabilities, llm_base, persona, sandbox_worker
from slavik_bot.burst_sender import AntiBanSender
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.operational_skills import CAPABILITIES, specification
from slavik_bot.memory_engine.outcome_window import SPEC as OUTCOME_SPEC
from slavik_bot.skills_forge import SkillsForge
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


def _write_tone_wav(path: Path, freq_hz: float = 440.0, dur_sec: float = 0.6, sr: int = 16000, amp: float = 0.4) -> None:
    t = np.arange(int(sr * dur_sec), dtype=np.float64) / sr
    sig = (amp * np.sin(2.0 * math.pi * freq_hz * t) * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(sig.tobytes())


def _write_segmented_wav(path: Path, sr: int = 16000) -> None:
    """Two audible bursts separated by silence -> non_silent_segments == 2."""
    t1 = np.arange(int(sr * 0.25), dtype=np.float64) / sr
    tone = (0.45 * np.sin(2.0 * math.pi * 440.0 * t1) * 32767.0).astype("<i2")
    sil = np.zeros(int(sr * 0.20), dtype="<i2")
    full = np.concatenate([sil[: int(sr * 0.05)], tone, sil, tone, sil[: int(sr * 0.05)]])
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(full.tobytes())


# ---------------------------------------------------------------------------
# Pillar 1: Inline-First Audio Playlists & Budgets
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pillar1_inline_audio_playlist_send_album_and_mixed_rejection(tmp_path):
    # Create 3 WAV tones inside workspace
    w1, w2, w3 = tmp_path / "a.wav", tmp_path / "e.wav", tmp_path / "i.wav"
    _write_tone_wav(w1, 261.63, 0.35)
    _write_tone_wav(w2, 329.63, 0.35)
    _write_tone_wav(w3, 392.00, 0.35)
    img_p = tmp_path / "pic.png"
    Image.new("RGB", (64, 64), (40, 120, 200)).save(img_p)

    captured: dict = {}

    class _FakeSender:
        async def send_album_safe(self, client, chat_id, items, **kwargs):
            captured["chat_id"] = chat_id
            captured["items"] = items
            captured["kwargs"] = kwargs
            return [101 + i for i in range(len(items))]

    ctx = ToolContext(
        client=MagicMock(),
        db=MagicMock(),
        llm=None,
        memory=None,
        quotas=None,
        sender=_FakeSender(),
        art=None,
        fish=None,
        sandbox=None,
        settings=MagicMock(),
        chat={"chat_id": -1001, "title": "Test", "allow_nsfw": 1},
        chat_id=-1001,
        msg_id=10,
        sender_id=42,
        sender_name="Embro",
        sender_username="embro",
    )
    ex = ToolExecutor(ctx)
    ex._read_ws_file = lambda rp, max_bytes=48 * 1024 * 1024: (Path(rp), Path(rp).read_bytes())
    ex._record_bot_media = AsyncMock()

    # 1. Mixed visual + audio album must be cleanly rejected
    with pytest.raises(ValueError, match="смешив"):
        await ex._sandbox_rpc("send_album", {"paths": [str(img_p), str(w1)]})

    # 2. Homogeneous 3-WAV audio playlist -> auto-transcodes to MP3 + DocumentAttributeAudio!
    res_ok = await ex._sandbox_rpc(
        "send_album",
        {"paths": [str(w1), str(w2), str(w3)], "caption": "3 гласные", "titles": ["А", "Э", "И"], "performer": "Гемини"},
    )
    assert res_ok["ok"] is True
    assert res_ok["inline_kind"] == "audio_playlist"
    assert res_ok["count"] == 3
    assert len(res_ok["sent_msg_ids"]) == 3
    assert captured["kwargs"]["action"] == "audio"
    per_attrs = captured["kwargs"]["per_item_attrs"]
    assert len(per_attrs) == 3
    for idx, (mime, attrs) in enumerate(per_attrs):
        assert mime == "audio/mpeg"
        audio_attr = next(a for a in attrs if a.__class__.__name__ == "DocumentAttributeAudio")
        assert audio_attr.voice is False
        assert audio_attr.title == ["А", "Э", "И"][idx]
        assert audio_attr.performer == "Гемини"


@pytest.mark.asyncio
async def test_pillar1_burst_sender_uploads_audio_playlist_with_telethon_attrs():
    import io
    uploaded_calls = []
    sent_payload = {}

    class _FakeTGClient:
        async def upload_file(self, bio, file_name=None):
            uploaded_calls.append((file_name, len(bio.getvalue())))
            return types.SimpleNamespace(id=len(uploaded_calls), name=file_name)

        async def send_file(self, chat_id, media, **kwargs):
            sent_payload["chat_id"] = chat_id
            sent_payload["media"] = media
            sent_payload["kwargs"] = kwargs
            return [types.SimpleNamespace(id=501), types.SimpleNamespace(id=502)]

    sender = AntiBanSender()
    from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename, InputMediaUploadedDocument

    b1 = io.BytesIO(b"ID3fake1"); b1.name = "c4.mp3"
    b2 = io.BytesIO(b"ID3fake2"); b2.name = "e4.mp3"
    attrs1 = ("audio/mpeg", [DocumentAttributeAudio(duration=1, voice=False, title="C4", performer="Test"), DocumentAttributeFilename("c4.mp3")])
    attrs2 = ("audio/mpeg", [DocumentAttributeAudio(duration=1, voice=False, title="E4", performer="Test"), DocumentAttributeFilename("e4.mp3")])

    res = await sender.send_album_safe(
        _FakeTGClient(),
        -10099,
        [b1, b2],
        caption="Плейлист",
        action="audio",
        per_item_attrs=[attrs1, attrs2],
    )
    assert len(res) == 2
    assert len(uploaded_calls) == 2
    assert all(isinstance(m, InputMediaUploadedDocument) for m in sent_payload["media"])
    assert sent_payload["media"][0].mime_type == "audio/mpeg"


def test_pillar1_budgets_and_inline_rules():
    build = persona.build_static_system_prompt
    base = build(persona.DEFAULT_PERSONAS[0], {"allow_nsfw": 1, "allow_stickers": 1}, [])
    assert len(base) <= 15678, f"static_sys base grew to {len(base)}"
    st = [{"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "p", "description": "x" * 60} for i in range(12)]
    for p in persona.DEFAULT_PERSONAS:
        for nsfw in (0, 1):
            assert len(build(p, {"allow_nsfw": nsfw, "allow_stickers": 1}, st)) <= 18500
    assert len(TOOL_SCHEMAS) == 56 and len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) <= 30464
    assert "send_album" in persona.AUTONOMOUS_SKILLS_RULES
    assert "verify_deliverable" in persona.AUTONOMOUS_SKILLS_RULES
    assert "ZIP — крайняя мера" in persona.AUTONOMOUS_SKILLS_RULES


# ---------------------------------------------------------------------------
# Pillar 2: Step-0 High Effort via Pre-Turn AI Appraisal (zero regex!)
# ---------------------------------------------------------------------------

def test_pillar2_step0_high_effort_and_casual_stays_medium():
    # Casual chat (pre_turn_high=False, step=0, auto) -> medium
    assert llm_base.choose_step_effort("auto", step=0, has_tool_history=False, pre_turn_high=False) == "medium"
    # Pre-turn AI appraisal says tool_likely/advisor/media/long -> step=0 immediately high!
    assert llm_base.choose_step_effort("auto", step=0, has_tool_history=False, pre_turn_high=True) == "high"
    # Explicit work_plan effort still overrides pre_turn_high cleanly
    assert llm_base.choose_step_effort("auto", step=0, next_reasoning_effort="low", pre_turn_high=True) == "low"
    # Explicit configured setting overrides auto
    assert llm_base.choose_step_effort("minimal", step=0, pre_turn_high=True) == "minimal"
    # consume_step_effort forwards pre_turn_high
    ctx = types.SimpleNamespace(turn_effort="", work_state=None)
    assert llm_base.consume_step_effort(ctx, "auto", 0, pre_turn_high=True) == "high"
    assert llm_base.consume_step_effort(ctx, "auto", 0, pre_turn_high=False) == "medium"


# ---------------------------------------------------------------------------
# Pillar 3: Hot Semantic System 1 Recall + Recent-Window Bridge
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pillar3_recent_window_bridge_lifts_fresh_local_situation(tmp_path):
    db = Database(tmp_path / "mem.db")
    await db.connect()
    try:
        eng = MemoryEngine(db, vec_mem=None)
        await eng.ensure_schema()
        now = time.time()
        # Insert a fresh local situation (<45m, salience=7) whose tokens do NOT match query "кто тут кроспол"
        await eng.conn.execute(
            """INSERT INTO memory_items(
                series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope,
                family, kind, subject_user_id, slot_key, statement, provenance,
                authority_tier, salience, status, authored_at, valid_from, recorded_at,
                modified_at, last_confirmed_at, last_verified_use_at, version_num
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "ser_fresh_1", -100555, -100555, "chat", "local",
                "situation", "event", 0, "fresh_reveal_1",
                "Стрелок только что признался в чате что играет за женского персонажа сыщицу",
                "extracted", 2, 7, "active",
                now - 300.0, now - 300.0, now - 300.0, now - 300.0, now - 300.0, 0.0, 1,
            ),
        )
        # Insert an older item (>2h ago) that should NOT be bridged by the 45-min window
        await eng.conn.execute(
            """INSERT INTO memory_items(
                series_id, scope_chat_id, origin_chat_id, visibility_scope, share_scope,
                family, kind, subject_user_id, slot_key, statement, provenance,
                authority_tier, salience, status, authored_at, valid_from, recorded_at,
                modified_at, last_confirmed_at, last_verified_use_at, version_num
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "ser_old_1", -100555, -100555, "chat", "local",
                "situation", "event", 0, "old_reveal_1",
                "Какое-то совсем старое несвязанное событие три часа назад",
                "extracted", 2, 7, "active",
                now - 10800.0, now - 10800.0, now - 10800.0, now - 10800.0, now - 10800.0, 0.0, 1,
            ),
        )
        await eng.conn.commit()

        res = await eng.recall_system1(
            chat_id=-100555,
            query="а кто тут еще кроспол",
            sender_id=101,
            focused_user_ids=[101],
        )
        stmts = [x["statement"] for x in res.facts_situations]
        assert any("Стрелок" in s for s in stmts), f"Recent-Window Bridge missed fresh situation: {stmts}"
        assert not any("три часа назад" in s for s in stmts)
        assert res.trace.get("recent_bridge_lifted", 0) >= 1
        assert res.trace.get("graph_skipped_deadline") is not True
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Pillar 4: verify_deliverable, build_audio_pack & Archive Scale Facts
# ---------------------------------------------------------------------------

def test_pillar4_verify_deliverable_all_modalities(tmp_path, monkeypatch):
    api = sandbox_worker.SlavikSandboxAPI()
    monkeypatch.setattr(api, "_workspace_dir", lambda: tmp_path)
    looked: list[str] = []
    monkeypatch.setattr(api, "_rpc_invoke", lambda m, **kw: (looked.append(kw["path"]), {"observation_id": "img#1"})[1])

    # 1. Segmented WAV -> MP3 audio player + speech_segments >= 2 + YIN pitch ~ 440Hz
    seg_wav = tmp_path / "seg.wav"
    _write_segmented_wav(seg_wav)
    seg_mp3 = tmp_path / "seg.mp3"
    rr = api.ffmpeg_run(["-i", str(seg_wav), "-c:a", "libmp3lame", "-b:a", "192k", str(seg_mp3)], timeout=30)
    assert rr["ok"]

    # 2. Silent WAV
    sil_wav = tmp_path / "sil.wav"
    _write_tone_wav(sil_wav, 440.0, 0.3, amp=0.0)

    # 3. Good PNG with geometry + Blank white PNG
    good_png = tmp_path / "chart.png"
    im = Image.new("RGB", (200, 120), (20, 24, 34))
    dr = ImageDraw.Draw(im)
    dr.rectangle([20, 20, 180, 100], outline=(255, 210, 60), width=4)
    dr.line([20, 100, 180, 20], fill=(80, 220, 255), width=3)
    im.save(good_png)

    blank_png = tmp_path / "blank.png"
    Image.new("RGB", (120, 120), (255, 255, 255)).save(blank_png)

    # 4. Faststart H.264 MP4
    mp4_p = tmp_path / "clip.mp4"
    rr_v = api.ffmpeg_run(
        ["-f", "lavfi", "-i", "testsrc=duration=0.6:size=160x120:rate=25",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(mp4_p)],
        timeout=30,
    )
    assert rr_v["ok"]

    # 5. ZIP archive with 1 real, 1 empty, 1 tmp file
    zp = tmp_path / "pack.zip"
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("readme.txt", "hello")
        zf.writestr("empty.txt", "")
        zf.writestr("tmp_junk.wav", "junk")

    # 6. Valid vs broken .py
    ok_py = tmp_path / "ok.py"
    ok_py.write_text("x = 1 + 2\n", encoding="utf-8")
    bad_py = tmp_path / "bad.py"
    bad_py.write_text("def broken(:\n", encoding="utf-8")

    rep = api.verify_deliverable(
        [seg_mp3, sil_wav, good_png, blank_png, mp4_p, zp, ok_py, bad_py],
        pitch=True,
        observe=True,
    )
    assert rep["count"] == 8
    by_name = {Path(it["path"]).name: it for it in rep["items"]}

    assert by_name["seg.mp3"]["ok"] is True
    assert by_name["seg.mp3"]["telegram_inline"] == "audio_player"
    assert by_name["seg.mp3"]["speech_segments"] >= 2
    assert by_name["seg.mp3"]["pitch"]["median_hz"] == pytest.approx(440.0, abs=12.0)

    assert by_name["sil.wav"]["ok"] is False
    assert by_name["sil.wav"]["telegram_inline"] == "raw_audio_transcode_for_playlist"

    assert by_name["chart.png"]["ok"] is True
    assert by_name["chart.png"]["is_blank_or_flat"] is False
    assert by_name["chart.png"]["edge_content_ratio"] > 0.01
    assert by_name["chart.png"]["observation"] == {"observation_id": "img#1"}
    assert "/workspace/chart.png" in looked

    assert by_name["blank.png"]["ok"] is False
    assert by_name["blank.png"]["is_blank_or_flat"] is True

    assert by_name["clip.mp4"]["ok"] is True
    assert by_name["clip.mp4"]["faststart"] is True
    assert by_name["clip.mp4"]["telegram_inline"] == "streaming_video"

    assert by_name["pack.zip"]["valid_zip"] is True
    assert by_name["pack.zip"]["entries_count"] == 3
    assert by_name["pack.zip"]["empty_entries"] == 1
    assert by_name["pack.zip"]["tmp_entries"] == 1
    assert by_name["pack.zip"]["telegram_inline"] == "opaque_archive"

    assert by_name["ok.py"]["ok"] is True and by_name["ok.py"]["syntax_ok"] is True
    assert by_name["bad.py"]["ok"] is False and by_name["bad.py"]["syntax_ok"] is False


def test_pillar4_build_audio_pack_tts_and_pitch_notes(tmp_path, monkeypatch):
    api = sandbox_worker.SlavikSandboxAPI()
    monkeypatch.setattr(api, "_workspace_dir", lambda: tmp_path)

    # Mode A: TTS items (mock tts_to_files returning real WAVs)
    def _fake_tts_batch(items, concurrency=3, workspace_only=False):
        assert workspace_only is True
        res = []
        for idx, it in enumerate(items):
            p = tmp_path / it["filename"]
            _write_tone_wav(p, 260.0 + idx * 60.0, 0.35)
            res.append({"ok": True, "path": f"/workspace/{p.name}", "provider": "fish"})
        return {"ok": True, "succeeded": len(res), "failed": 0, "results": res}

    monkeypatch.setattr(api, "tts_to_files", _fake_tts_batch)

    pack_a = api.build_audio_pack(
        items=[
            {"text": "а", "voice_id": "Гемини", "title": "Гласная А"},
            {"text": "э", "voice_id": "Гемини", "title": "Гласная Э"},
            {"text": "и", "voice_id": "Гемини", "title": "Гласная И"},
        ],
        out_dir="/workspace/vowels",
        format="mp3",
        demo_path="/workspace/vowels_demo.mp3",
    )
    assert pack_a["ok"] is True
    assert pack_a["mode"] == "tts_items"
    assert pack_a["count"] == 3
    assert pack_a["ready_for_send_album"] is True
    assert pack_a["titles"] == ["Гласная А", "Гласная Э", "Гласная И"]
    assert pack_a["demo_path"] == "/workspace/vowels_demo.mp3"
    assert (tmp_path / "vowels_demo.mp3").is_file()
    assert len(pack_a["stats"]) == 3 and all(s["decoded"] for s in pack_a["stats"])

    # Mode B: base_audio + notes (real FFmpeg pitch shift from A4=440Hz -> A4, C5, E5)
    base_wav = tmp_path / "base_a4.wav"
    _write_tone_wav(base_wav, 440.0, 0.45)
    pack_b = api.build_audio_pack(
        base_audio="/workspace/base_a4.wav",
        notes=["A4", "C5", "E5"],
        out_dir="/workspace/notes",
        format="mp3",
    )
    assert pack_b["ok"] is True
    assert pack_b["mode"] == "pitch_notes"
    assert pack_b["count"] == 3
    assert pack_b["ready_for_send_album"] is True
    pitches = [s["pitch"]["median_hz"] for s in pack_b["stats"]]
    assert all(p is not None for p in pitches), f"Missing pitch stats: {pack_b['stats']}"
    assert pitches[0] < pitches[1] < pitches[2], f"Expected rising A4 < C5 < E5, got {pitches}"


@pytest.mark.asyncio
async def test_pillar4_toster_archive_serial_coverage_facts(monkeypatch):
    from slavik_bot.tool_domains import toster_archive

    async def _fake_exec_ta(ctx, args):
        return {"ok": True, "action": args.get("action", "search"), "found": 2, "results": []}

    monkeypatch.setattr(toster_archive, "exec_toster_archive", _fake_exec_ta)

    ctx = ToolContext(
        client=MagicMock(), db=MagicMock(), llm=None, memory=None, quotas=None, sender=MagicMock(),
        art=None, fish=None, sandbox=None, settings=MagicMock(),
        chat={"chat_id": -1001, "title": "Test"}, chat_id=-1001, msg_id=1, sender_id=1,
        sender_name="U", sender_username="u",
    )
    ex = ToolExecutor(ctx)
    out1 = await ex._execute_inner("toster_archive", {"action": "games", "speaker": "Гемини"})
    assert "serial_archive_calls_in_turn" not in out1
    out2 = await ex._execute_inner("toster_archive", {"action": "search", "query": "донат"})
    assert '"serial_archive_calls_in_turn": 2' in out2
    assert "подсказка" not in out2.lower()


# ---------------------------------------------------------------------------
# Pillar 5: Live Warm Escalation Facts
# ---------------------------------------------------------------------------

def test_pillar5_live_warm_escalation_turn_meta():
    meta, _, nudged = SlavikUserbot._build_step_turn_meta(
        step=3,
        step_tools=["python_repl"],
        elapsed_sec=460.0,
        remaining_sec=140.0,
        allow_progress_updates=False,
        progress_sent=True,
        sent_media=False,
        sent_texts=False,
        progress_nudged=True,
        budget_time_nudged=False,
        workspace_files_count=6,
        bg_tasks_enabled=True,
        started_bg_jobs=0,
    )
    assert nudged is True
    assert "elapsed_sec=460" in meta
    assert "workspace_files=6" in meta
    assert "warm_handoff=project_control(action='start', handoff=...)" in meta

    # Already escalated -> do not repeat warm_handoff
    meta2, _, _ = SlavikUserbot._build_step_turn_meta(
        step=4,
        step_tools=["chat_search"],
        elapsed_sec=480.0,
        remaining_sec=120.0,
        allow_progress_updates=False,
        progress_sent=True,
        sent_media=False,
        sent_texts=False,
        progress_nudged=True,
        budget_time_nudged=False,
        workspace_files_count=6,
        bg_tasks_enabled=True,
        started_bg_jobs=1,
    )
    assert "warm_handoff=" not in meta2


# ---------------------------------------------------------------------------
# Pillar 6: Failure-to-Mastery Loop (OperationalSkills + SkillsForge + SDK Catalog)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_pillar6_mastery_capabilities_and_skills_forge_method_reflection(tmp_path):
    for cap in ("chat_research", "archive_analysis", "audio_production", "deliverable_format"):
        assert cap in CAPABILITIES
        assert cap in OUTCOME_SPEC
        r_json, e_json = specification(cap, "audio_vowels", {"kind": "playlist"}, {"delivery": "send_album"})
        assert "playlist" in r_json and "send_album" in e_json

    # SDK catalog visibility for new studio/QA helpers
    vis = capabilities.render_python_sdk_catalog()
    hid = capabilities.render_python_sdk_catalog(availability=capabilities.sdk_availability(chat={"allow_voice": 0}))
    assert "verify_deliverable" in vis and "verify_deliverable" in hid
    assert "build_audio_pack" in vis and "build_audio_pack" not in hid

    # SkillsForge reflects rich non-Python multi-tool workflows as method drafts
    db = Database(tmp_path / "sf.db")
    await db.connect()
    try:
        class _FakeLLM:
            async def chat_complete(self, *a, **kw):
                return {
                    "content": json.dumps({
                        "worthy": True,
                        "slug": "deep_chat_crosspol_check",
                        "title": "Глубокая сверка ролей по чату",
                        "description": "Параллельный поиск по чату + векторная память + чтение контекста вокруг хитов.",
                        "when_to_use": ["кто ещё в чате играет за другой пол", "глубокий поиск фактов по чату"],
                        "method": True,
                        "code_recipe": "1. Запустить chat_search(deep=True) и hybrid_search параллельно.\n2. Открыть chat_read_context вокруг найденных msg_id.\n3. Проверить досье участников.",
                    }, ensure_ascii=False),
                    "model": "test-aux",
                }

        sf = SkillsForge(db, tmp_path / "skills", llm=_FakeLLM())
        # 2 simple non-python steps must NOT qualify
        assert not sf.should_reflect_turn(
            [{"tool": "chat_search", "ok": True}, {"tool": "chat_read_context", "ok": True}],
            [],
            ["chat_search", "chat_read_context"],
        )
        # 4 successful multi-tool steps with deep workflow tools DO qualify
        steps_multi = [
            {"tool": "chat_search", "ok": True},
            {"tool": "hybrid_search", "ok": True},
            {"tool": "chat_read_context", "ok": True},
            {"tool": "dossier", "ok": True},
        ]
        assert sf.should_reflect_turn(steps_multi, [], [s["tool"] for s in steps_multi])

        draft = await sf.maybe_reflect_turn(
            chat_id=-100777,
            user_id=1,
            msg_id=50,
            turn_id="t_v420",
            user_request="кто тут еще кроспол?",
            trace_steps=steps_multi,
            python_runs=[],
            tool_names=[s["tool"] for s in steps_multi],
            final_answer="Нашёл Стрелка.",
            force=True,
        )
        assert draft and draft["ok"] is True and draft["slug"] == "deep_chat_crosspol_check"
    finally:
        await db.close()
