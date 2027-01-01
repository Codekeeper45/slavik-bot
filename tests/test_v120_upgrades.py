"""Comprehensive real-contract tests for Slavik v12.0 upgrades (items 1.2, 1.3, 1.4, 1.5, 2.1, 2.2, 2.3)."""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import numpy as np
import pytest

from slavik_bot import archive_clips as ac
from slavik_bot import providers_health as ph
from slavik_bot import word_splice as ws
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.ref_engine import RefEngine
from slavik_bot.sandbox_audio_mashup import SandboxAudioMashupMixin
from slavik_bot.tool_domains import archive_mashup as am
from slavik_bot.tools import TOOL_SCHEMAS
from slavik_bot.web_panel import create_app


def _make_synth_mp4(dst: Path, dur: float = 0.8, freq: float = 220.0, color: str = "navy") -> Path:
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"color=c={color}:s=320x240:r=30:d={dur:.2f}",
        "-f", "lavfi", "-i", f"sine=frequency={freq:.1f}:sample_rate=48000:duration={dur:.2f}",
        "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-ar", "48000", "-ac", "2", "-shortest",
        str(dst),
    ]
    r = subprocess.run(cmd, capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr.decode("utf-8", "ignore")
    return dst


def _make_synth_wav(dst: Path, dur: float = 2.0, freq: float = 110.0) -> Path:
    cmd = [
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-f", "lavfi", "-i", f"sine=frequency={freq:.1f}:sample_rate=48000:duration={dur:.2f}",
        "-ar", "48000", "-ac", "2",
        str(dst),
    ]
    r = subprocess.run(cmd, capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr.decode("utf-8", "ignore")
    return dst


# ==============================================================================
# Item 1.2: Live video background for TTS fallback (fallback to still_frame)
# ==============================================================================
@pytest.mark.asyncio
async def test_12_tts_fallback_prefers_live_video_clip_and_falls_back_to_still(tmp_path, monkeypatch):
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    cache_dir = tmp_path / "cache"
    calls: list[str] = []

    import sqlite3
    arch_db = tmp_path / "toster_mini.db"
    with sqlite3.connect(arch_db) as conn:
        conn.execute("CREATE TABLE utterances(video_id TEXT, speaker TEXT, start REAL, end REAL, source TEXT)")
        conn.execute("INSERT INTO utterances VALUES ('vidLIVE01', 'Кими', 42.0, 47.5, 'bubble')")
        conn.commit()

    class _FakeArch:
        path = arch_db

        def _speaker_names(self, conn, speaker):
            return [speaker]

        def words(self, text, speaker="", limit=12):
            return {"words": {}, "near_forms": {}}

        def phrases(self, text, speaker="", limit=12):
            return {"chunks": []}

    async def _fake_tts(text: str, speaker: str) -> bytes:
        wav_p = tmp_path / "tts.wav"
        _make_synth_wav(wav_p, dur=0.7, freq=260.0)
        return wav_p.read_bytes()

    async def _fake_live(video_id: str, at: float, dur: float, dst: Path) -> bool:
        calls.append(f"live:{video_id}")
        _make_synth_mp4(dst, dur=0.9, freq=0.0 or 180.0, color="darkgreen")
        return True

    async def _fake_still(video_id: str, at: float, dst: Path) -> bool:
        calls.append(f"still:{video_id}")
        from PIL import Image
        Image.new("RGB", (320, 240), (30, 40, 80)).save(dst, "JPEG")
        return True

    monkeypatch.setattr(ac, "live_video_clip", _fake_live)
    monkeypatch.setattr(ac, "still_frame", _fake_still)

    def _write(name: str, data: bytes) -> str:
        p = ws_dir / name
        p.write_bytes(data)
        return f"/workspace/{name}"

    res = await ac.prepare_word_clips(
        _FakeArch(),
        [{"speaker": "Кими", "text": "квантовый"}],
        write=_write,
        stt=None,
        tts=_fake_tts,
        cache_dir=cache_dir,
        tts_fill=True,
    )
    assert res["ok"] and res["voiced_by_tts"] == ["квантовый"]
    assert "live:vidLIVE01" in calls
    assert not any(c.startswith("still:") for c in calls)
    assert len(res["clips"]) == 1
    out_file = ws_dir / Path(res["clips"][0]["src"]).name
    assert out_file.is_file() and out_file.stat().st_size > 2000

    # Now verify fallback when live_video_clip fails -> uses still_frame cleanly
    calls.clear()

    async def _fail_live(video_id: str, at: float, dur: float, dst: Path) -> bool:
        calls.append(f"live_fail:{video_id}")
        return False

    monkeypatch.setattr(ac, "live_video_clip", _fail_live)
    res2 = await ac.prepare_word_clips(
        _FakeArch(),
        [{"speaker": "Кими", "text": "сингулярность"}],
        write=_write,
        stt=None,
        tts=_fake_tts,
        cache_dir=cache_dir,
        tts_fill=True,
    )
    assert res2["ok"] and res2["voiced_by_tts"] == ["сингулярность"]
    assert "live_fail:vidLIVE01" in calls and "still:vidLIVE01" in calls


# ==============================================================================
# Item 1.3: Fast ~15s targeted edits via mashup_manifest.json + load_mashup_clips
# ==============================================================================
class _MiniMashupWorker(SandboxAudioMashupMixin):
    def __init__(self, ws_dir: Path):
        self._ws = ws_dir

    def _ws_resolve(self, p):
        s = str(p or "")
        if s.startswith("/workspace/"):
            s = s[len("/workspace/"):]
        return (self._ws / s).resolve()

    def ffmpeg_run(self, args, timeout=60):
        r = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *args], capture_output=True, timeout=timeout)
        return {"ok": r.returncode == 0, "stderr_tail": r.stderr.decode("utf-8", "ignore")[-300:]}

    def preflight_verify_media(self, path, expect_audio=True):
        p = Path(path)
        return {"ok": p.is_file() and p.stat().st_size > 1000, "bytes": p.stat().st_size if p.is_file() else 0}

    def _render_mashup_overlay_rgba(self, w, h, **kw):
        from PIL import Image
        return Image.new("RGBA", (w, h), (0, 0, 0, 0))


def test_13_load_mashup_clips_reads_manifest_and_detects_missing_files(tmp_path):
    w = _MiniMashupWorker(tmp_path)
    (tmp_path / "w00.mp4").write_bytes(b"fake-video-bytes")
    clips_payload = [
        {"src": "/workspace/w00.mp4", "word": "привет", "speaker": "Кими"},
        {"src": "/workspace/w01_deleted.mp4", "word": "чат", "speaker": "Кими"},
    ]
    (tmp_path / "m_1_clips.json").write_text(json.dumps(clips_payload, ensure_ascii=False), encoding="utf-8")
    (tmp_path / "mashup_manifest.json").write_text(
        json.dumps([
            {"sent_msg_id": 4708, "video": "old.mp4", "clips_json": "old_clips.json", "ts": 100.0},
            {"sent_msg_id": 4712, "video": "m_1.mp4", "clips_json": "m_1_clips.json", "ts": 200.0},
        ], ensure_ascii=False),
        encoding="utf-8",
    )

    loaded = w.load_mashup_clips(msg_id=4712)
    assert loaded["ok"] is True
    assert loaded["sent_msg_id"] == 4712
    assert loaded["video"] == "/workspace/m_1.mp4"
    assert loaded["clips_json"] == "/workspace/m_1_clips.json"
    assert len(loaded["clips"]) == 2
    assert loaded["missing_files"] == [1]

    # Default msg_id=0 picks the most recent manifest entry
    latest = w.load_mashup_clips()
    assert latest["ok"] is True and latest["sent_msg_id"] == 4712


# ==============================================================================
# Item 1.4: Persistent bad_speakers.json cache + picks.json eviction + filtering
# ==============================================================================
def test_14_mark_bad_speaker_persists_evicts_picks_and_matches_tolerance(tmp_path):
    cache_dir = tmp_path / "cache"
    aw_dir = cache_dir / "archive_words"
    aw_dir.mkdir(parents=True)
    picks_p = aw_dir / "picks.json"
    picks_p.write_text(json.dumps({
        "привет|vidBAD1|120.50": {"s": 120.1, "e": 120.9},
        "привет|vidOK99|50.00": {"s": 49.8, "e": 50.4},
    }, ensure_ascii=False), encoding="utf-8")

    res = ac.mark_bad_speaker(cache_dir, "vidBAD1", 121.0, "Кими", reason="На экране Мимо")
    assert res["ok"] is True
    assert res["evicted_picks"] == 1
    assert res["total_bad"] == 1

    rows = ac.load_bad_speakers(cache_dir)
    assert len(rows) == 1
    assert ac._is_bad_speaker_hit(rows, "vidBAD1", 122.8, "кими") is True
    assert ac._is_bad_speaker_hit(rows, "vidBAD1", 130.0, "Кими") is False
    assert ac._is_bad_speaker_hit(rows, "vidBAD1", 121.0, "Мимо") is False

    rem_picks = json.loads(picks_p.read_text(encoding="utf-8"))
    assert "привет|vidBAD1|120.50" not in rem_picks
    assert "привет|vidOK99|50.00" in rem_picks


@pytest.mark.asyncio
async def test_14_prepare_word_clips_filters_out_bad_speakers(tmp_path, monkeypatch):
    cache_dir = tmp_path / "cache"
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    ac.mark_bad_speaker(cache_dir, "vidMIMO", 10.0, "Кими", reason="mislabeled")

    seen_vids: list[str] = []

    class _FakeArch:
        def words(self, text, speaker="", limit=12):
            return {
                "words": {
                    "привет": [
                        {"video_id": "vidMIMO", "start_sec": 10.5, "end_sec": 12.0, "text": "привет", "speaker": "Кими", "video_title": "S1"},
                        {"video_id": "vidKIMI", "start_sec": 30.0, "end_sec": 31.5, "text": "привет", "speaker": "Кими", "video_title": "S2"},
                    ]
                },
                "near_forms": {},
            }

        def phrases(self, text, speaker="", limit=12):
            return {"chunks": []}

    async def _fake_resolve(vid: str):
        seen_vids.append(vid)
        return {"video": {"url": "http://example/v"}, "audio": {"url": "http://example/a"}}

    async def _fake_cut_video(vid: str, s: float, e: float, dst: Path) -> bool:
        _make_synth_mp4(dst, dur=0.7, freq=220.0)
        return True

    async def _fake_cut_audio_wav(vid: str, s: float, e: float, pad: bool = True) -> bytes:
        wp = tmp_path / f"w_{vid}.wav"
        _make_synth_wav(wp, dur=0.7, freq=220.0)
        return wp.read_bytes()

    monkeypatch.setattr(ac, "resolve_streams", _fake_resolve)
    monkeypatch.setattr(ac, "cut_video", _fake_cut_video)
    monkeypatch.setattr(ac, "cut_audio_wav", _fake_cut_audio_wav)

    res = await ac.prepare_word_clips(
        _FakeArch(),
        [{"speaker": "Кими", "text": "привет"}],
        write=lambda name, data: (ws_dir / name).write_bytes(data) and f"/workspace/{name}",
        stt=None,
        tts=None,
        cache_dir=cache_dir,
        tts_fill=False,
    )
    assert res["ok"] is True
    assert "vidMIMO" not in seen_vids
    assert res["clips"][0]["video_id"] == "vidKIMI"


# ==============================================================================
# Item 1.5: Word-splice RMS + F0 pitch matching AND build_song_mashup beat_zoom
# ==============================================================================
def test_15_word_splice_gain_and_pitch_matching():
    sr = 16000
    t = np.arange(int(0.25 * sr), dtype=np.float32) / sr
    head = (np.sin(2.0 * np.pi * 200.0 * t) * 12000.0).astype(np.float32)
    tail_quiet_higher = (np.sin(2.0 * np.pi * 230.0 * t) * 6000.0).astype(np.float32)

    gain, pitch = ws._match_gain_pitch(head, tail_quiet_higher)
    assert 1.5 <= gain <= 1.8  # clamped upper gain lifts quiet tail toward head RMS
    assert 0.82 <= pitch <= 0.92  # ~200/230 = 0.87 pulls tail pitch down to head pitch

    joined = ws._join(head, tail_quiet_higher, n=64)
    assert len(joined) == len(head) + len(tail_quiet_higher) - 64
    rms_after_head = ws._rms_active(joined[: len(head) - 64])
    rms_after_tail = ws._rms_active(joined[len(head) :])
    assert abs(rms_after_head - rms_after_tail) / rms_after_head < 0.25


def test_15_build_song_mashup_with_beat_zoom_renders_valid_mp4(tmp_path):
    w = _MiniMashupWorker(tmp_path)
    c1 = _make_synth_mp4(tmp_path / "c1.mp4", dur=0.6, freq=260.0, color="navy")
    c2 = _make_synth_mp4(tmp_path / "c2.mp4", dur=0.6, freq=330.0, color="maroon")
    song = _make_synth_wav(tmp_path / "song.wav", dur=2.2, freq=110.0)
    dst = tmp_path / "out_song.mp4"

    res = w.build_song_mashup(
        clips=[
            {"src": f"/workspace/{c1.name}", "word": "привет", "speaker": "Кими"},
            {"src": f"/workspace/{c2.name}", "word": "мир", "speaker": "Кими"},
        ],
        song_path=f"/workspace/{song.name}",
        dst=f"/workspace/{dst.name}",
        width=320,
        height=240,
        beat_zoom=True,
        show_lyric=True,
    )
    assert res["ok"] is True, res
    assert dst.is_file() and dst.stat().st_size > 4000
    assert res["duration"] > 0.5


# ==============================================================================
# Item 2.1: Smart routing + auto speaker QA retry inside archive_mashup
# ==============================================================================
def test_21_archive_mashup_auto_qa_marks_bad_speaker_and_rebuilds_once(tmp_path):
    lines = [{"speaker": "Кими", "text": "привет чат"}]
    code = am.build_code(lines, dst=str(tmp_path / "m.mp4"), caption="", vertical=True)
    calls: list[str] = []
    marked: list[tuple] = []

    def fetch_archive_words(lines, fresh=False):
        calls.append("fetch")
        vid = "vidMIMO_BAD" if len([c for c in calls if c == "fetch"]) == 1 else "vidKIMI_GOOD"
        return {
            "clips": [{"src": "/workspace/a.mp4", "word": "привет чат", "video_id": vid, "speaker": "Кими", "cut": [12.3, 14.0]}],
            "words_total": 2, "from_archive": 2, "phrase_clips": ["привет чат"], "voiced_by_tts": [], "elapsed_sec": 8.0,
        }

    def verify_mashup_speakers(clips):
        calls.append("qa_speakers")
        return {"ok": True, "checked": True, "bad_indices": [0] if clips[0]["video_id"] == "vidMIMO_BAD" else []}

    def mark_bad_archive_clip(video_id, start_sec, speaker, reason=""):
        calls.append("mark_bad")
        marked.append((video_id, start_sec, speaker, reason))
        return {"ok": True}

    def build_sentence_mashup(clips, dst, **kw):
        calls.append(f"build:{clips[0]['video_id']}")
        return {"ok": True}

    def verify_mashup(path, expected):
        calls.append("verify")
        return {"score": 1.0, "missing": [], "extra": []}

    def send_video(path, caption=""):
        calls.append("send")
        return {"ok": True}

    printed: list[str] = []
    exec(code, {
        "fetch_archive_words": fetch_archive_words,
        "verify_mashup_speakers": verify_mashup_speakers,
        "mark_bad_archive_clip": mark_bad_archive_clip,
        "build_sentence_mashup": build_sentence_mashup,
        "verify_mashup": verify_mashup,
        "send_video": send_video,
        "print": printed.append,
    })
    assert calls == ["fetch", "qa_speakers", "mark_bad", "fetch", "build:vidKIMI_GOOD", "verify", "send"]
    assert marked == [("vidMIMO_BAD", 12.3, "Кими", "mashup_visual_qa")]
    rep = am.parse_report(printed[-1])
    assert rep["speaker_qa"] == {"checked": True, "replaced_bad": [0], "bad_indices": []}


def test_21_routing_and_constitution_budgets():
    static_sys = build_static_system_prompt(DEFAULT_PERSONAS[0], {}, [])
    assert 'toster_archive(action="mashup")' in static_sys
    assert "video_director" in static_sys
    assert len(static_sys) <= 18500, f"static_sys budget exceeded: {len(static_sys)}"
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31100
    root = Path(__file__).resolve().parent.parent
    bridge_lines = len((root / "slavik_bot/tool_domains/sandbox_bridge.py").read_text(encoding="utf-8").splitlines())
    assert bridge_lines < 2000, f"sandbox_bridge.py exceeded 2000 lines: {bridge_lines}"


# ==============================================================================
# Item 2.2: Providers Health API + CliProxy Quotas + Secret Masking + UI checks
# ==============================================================================
def test_22_mask_account_label_redacts_emails_and_bearers():
    assert ph.mask_account_label("embro.secret@gmail.com") == "em***@gmail.com"
    assert ph.mask_account_label("Bearer sk-supersecret123") == "Bearer [REDACTED]"
    assert ph.mask_account_label("") == "—"


@pytest.mark.asyncio
async def test_22_providers_health_endpoint_cliproxy_quotas_and_secret_masking(tmp_path, monkeypatch):
    ph.invalidate_providers_health_cache()
    settings = SimpleNamespace(
        db_path=tmp_path / "panel_v120.db",
        cache_dir=tmp_path / "cache",
        web_panel_token="panel-token-v120",
        owner_id=1529155574,
        owner_username="Embir1",
        live_context_char_budget=24000,
        cliproxy_base_url="http://127.0.0.1:8317/v1",
        cliproxy_api_key="cp-key-1",
        cliproxy_management_password="",
        opencode_go_api_key="ocg-key-1",
        openrouter_api_key="or-key-1",
        fish_audio_api_key="fish-key-1",
        fish_audio_model="s3-pro-free",
        google_genai_api_keys=("gkey-1", "gkey-2"),
        default_video_model="openrouter/stealth/tinsel-alpha",
        default_video_director_model="gpt-6.2-sol",
        toster_archive_db="",
    )
    db = Database(settings.db_path)
    await db.connect()

    now_m = time.monotonic()
    fake_llm = SimpleNamespace(
        _decision_cooldown_until=now_m + 45.0,
        _gemini_dead_km={("gemini-2.5-flash", 1)},
        _gemini_429_until={("gemini-2.5-flash-lite", 0): now_m + 120.0},
        _audio_proxy_cooldown_until=0.0,
        _audio_proxy_bad_models={"gpt-6.1-terra"},
        WORD_TIME_MODELS=("openrouter/google/gemini-2.5-flash",),
        gemini_tts=SimpleNamespace(available=True, keys=["k1", "k2"], models=["gemini-2.5-flash-preview-tts"]),
    )

    class _DummyBot:
        def __init__(self):
            self.started_at = time.time() - 600
            self.connected = True
            self.authorized = True
            self.me = SimpleNamespace(id=999, first_name="Славик", username="slavik_bot")
            self.memory_engine = MemoryEngine(db)
            self.ref_engine = RefEngine(db, llm=None, memory_engine=self.memory_engine)
            self.fish = SimpleNamespace(available=True)
            self.art = SimpleNamespace(list_jobs=lambda limit=20: [])
            self.sandbox = SimpleNamespace(list_sessions=lambda: [])
            self.living = SimpleNamespace(get_cached_daily_life=lambda: {})
            self.diag = SimpleNamespace(get_health_snapshot=lambda: {"status": "ok", "llm_errors_1h": 0})

    bot = _DummyBot()
    await bot.memory_engine.ensure_schema()

    # Intercept outgoing httpx calls to CliProxy (without breaking ASGI transport for FastAPI)
    class _FakeResp:
        def __init__(self, code: int, payload: dict):
            self.status_code = code
            self._payload = payload
            self.content = json.dumps(payload).encode("utf-8")

        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None, timeout=5.0):
            if url.endswith("/v1/models"):
                return _FakeResp(200, {"data": [{"id": "gpt-6.2-sol", "owned_by": "codex"}, {"id": "gemini-3-pro", "owned_by": "antigravity"}]})
            if url.endswith("/v0/management/auth-files"):
                if (headers or {}).get("Authorization") != "Bearer my-super-mgmt-secret":
                    return _FakeResp(401, {"error": "unauthorized"})
                return _FakeResp(200, {
                    "files": [
                        {"provider": "codex", "email": "alice.codex@example.com", "account_id": "acc1", "auth_index": "idx_codex", "status": "active"},
                        {"provider": "antigravity", "email": "bob.ag@example.com", "project_id": "proj1", "auth_index": "idx_ag", "status": "active"},
                        {"provider": "xai", "email": "carol.xai@example.com", "auth_index": "idx_xai", "quota_exceeded": True, "next_retry_after": "2026-12-08T16:00:00Z"},
                    ]
                })
            return _FakeResp(404, {})

        async def post(self, url, headers=None, json=None, timeout=14.0):
            if url.endswith("/v0/management/api-call"):
                ai = (json or {}).get("authIndex")
                if ai == "idx_codex":
                    return _FakeResp(200, {
                        "status_code": 200,
                        "body": __import__("json").dumps({
                            "plan_type": "plus",
                            "rate_limit": {"primary_window": {"used_percent": 35, "reset_at": "2026-12-08T17:00:00Z"}, "secondary_window": {"used_percent": 20}},
                        }),
                    })
                if ai == "idx_ag":
                    return _FakeResp(200, {
                        "status_code": 200,
                        "body": __import__("json").dumps({
                            "models": {
                                "claude-opus": {"displayName": "Claude Opus", "quotaInfo": {"remainingFraction": 0.42, "resetTime": "2026-12-08T18:00:00Z"}},
                                "gemini-3-pro": {"displayName": "Gemini 3 Pro", "quotaInfo": {"remainingFraction": 0.85, "resetTime": "2026-12-08T18:00:00Z"}},
                            }
                        }),
                    })
            return _FakeResp(404, {})

    monkeypatch.setattr(ph, "_http_client_factory", _FakeAsyncClient)

    app = create_app(settings=settings, db=db, llm=fake_llm, bot=bot)
    auth_hdr = {"Authorization": f"Bearer {settings.web_panel_token}"}
    transport = httpx.ASGITransport(app=app)

    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8790") as client:
            # Unauthenticated fails closed
            assert (await client.get("/api/v2/providers/health")).status_code == 401

            # Store CliProxy management password via dedicated endpoint
            r_pw = await client.post("/api/v2/providers/cliproxy-password", headers=auth_hdr, json={"password": "my-super-mgmt-secret"})
            assert r_pw.status_code == 200
            assert r_pw.json() == {"ok": True, "configured": True}
            assert "my-super-mgmt-secret" not in r_pw.text

            # Verify password NEVER leaks via /api/status or /api/settings!
            r_st = await client.get("/api/status", headers=auth_hdr)
            assert r_st.status_code == 200
            assert "cliproxy_management_password" not in (r_st.json().get("settings") or {})
            assert "my-super-mgmt-secret" not in r_st.text

            r_set = await client.post("/api/settings", headers=auth_hdr, json={"values": {"visual_qa_enabled": "1"}})
            assert r_set.status_code == 200
            assert "cliproxy_management_password" not in (r_set.json().get("settings") or {})
            assert "my-super-mgmt-secret" not in r_set.text

            # Query providers health WITH live CliProxy quota probing
            r_ph = await client.get("/api/v2/providers/health?probe_limits=1&force=1", headers=auth_hdr)
            assert r_ph.status_code == 200
            body = r_ph.json()
            assert body["ok"] is True
            assert "my-super-mgmt-secret" not in r_ph.text
            assert "alice.codex@example.com" not in r_ph.text  # masked!

            cp = body["providers"]["cliproxy"]
            assert cp["reachable"] is True and cp["models_count"] == 2
            assert cp["management_ok"] is True and cp["probed_limits"] is True
            assert cp["accounts_total"] == 3 and cp["accounts_active"] == 2 and cp["accounts_limited"] == 1
            by_acct = {a["provider"]: a for a in cp["accounts"]}
            assert by_acct["codex"]["account"] == "al***@example.com"
            assert by_acct["codex"]["remaining_pct"] == 65.0
            assert by_acct["codex"]["plan_type"] == "plus"
            assert by_acct["antigravity"]["remaining_pct"] == 42.0
            assert by_acct["xai"]["quota_exceeded"] is True

            gs = body["providers"]["google_stt"]
            assert gs["keys_total"] == 2
            assert gs["models"]["gemini-2.5-flash"]["dead"] == 1
            assert gs["models"]["gemini-2.5-flash-lite"]["cooling_429"] == 1
            assert gs["max_429_cooldown_sec"] > 0
            assert "gpt-6.1-terra" in gs["bad_audio_models"]

            og = body["providers"]["opencode_go"]
            assert og["status"] == "warn" and og["decision_cooldown_sec"] > 0

            # Verify Dashboard UI & CSS include semantic widget & separate vendor progress rules
            r_ui = await client.get("/")
            assert r_ui.status_code == 200
            assert 'id="providersHealthCard"' in r_ui.text
            assert 'role="status" aria-live="polite"' in r_ui.text
            assert "/api/v2/providers/health" in r_ui.text
            assert "Эмир" not in r_ui.text

            r_css = await client.get("/static/panel/base.css")
            assert r_css.status_code == 200
            assert "progress.ax-quota-bar::-webkit-progress-value" in r_css.text
            assert "progress.ax-quota-bar::-moz-progress-bar" in r_css.text
            # Never grouped together
            assert "::-webkit-progress-value,\nprogress.ax-quota-bar::-moz-progress-bar" not in r_css.text
    finally:
        await db.close()


# ==============================================================================
# Item 2.3: scripts/restart_guard.py drops stale turns across lifecycle restarts
# ==============================================================================
def test_23_restart_guard_clears_stale_entries_on_lifecycle_restart():
    import importlib.util

    rg_path = Path(__file__).resolve().parent.parent / "scripts" / "restart_guard.py"
    spec = importlib.util.spec_from_file_location("restart_guard_mod", rg_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    now = time.time()
    # Stale turn + director from previous process BEFORE restart -> cleared by lifecycle starting/ready
    stale_lines = [
        json.dumps({"ts": now - 300, "dt": "2026-12-08T10:00:00Z", "event": "turn_start", "turn_id": "t_old", "chat_id": -1001, "msg_id": 10}),
        json.dumps({"ts": now - 295, "dt": "2026-12-08T10:00:05Z", "event": "tool_call", "turn_id": "t_old", "chat_id": -1001, "msg_id": 10, "data": {"tool": "video_director"}}),
        json.dumps({"ts": now - 290, "dt": "2026-12-08T10:00:10Z", "event": "art_job_start", "chat_id": -1001, "msg_id": 11, "data": {"job_id": "art_old"}}),
        json.dumps({"ts": now - 200, "dt": "2026-12-08T10:01:40Z", "event": "lifecycle", "data": {"phase": "starting"}}),
        json.dumps({"ts": now - 195, "dt": "2026-12-08T10:01:45Z", "event": "lifecycle", "data": {"phase": "ready"}}),
    ]
    assert mod.scan(stale_lines, since=now - 600) == []

    # Active turn started AFTER lifecycle ready MUST still be caught as ЗАНЯТО
    active_lines = stale_lines + [
        json.dumps({"ts": now - 30, "dt": "2026-12-08T10:04:30Z", "event": "turn_start", "turn_id": "t_live", "chat_id": -1002, "msg_id": 99}),
    ]
    busy = mod.scan(active_lines, since=now - 600)
    assert len(busy) == 1 and "t_live" in busy[0]


# ==============================================================================
# v12.0.1: Direct art edit prompts, low-effort Vision/QA & front-loaded qa_repair
# ==============================================================================
def test_v1201_qa_repair_prompt_front_loads_fix_and_strips_noop_hedges():
    from slavik_bot.art_pipeline import _build_qa_repair_prompt

    base = (
        "Edit reference image #1 directly. Remove the girl's extra sleeve on the left, if present. "
        "Keep the hallway and bubbles. Change nothing else."
    )
    rep = _build_qa_repair_prompt(
        base,
        "Осталась третья рука слева || FIX: Erase the extra left sleeve completely and redraw the window",
        edit_mode=True,
    )
    assert rep.startswith("PRIORITY EDIT FIX")
    assert rep.index("Erase the extra left sleeve") < rep.index("Edit reference image #1")
    assert "if present" not in rep.lower()
    assert "change nothing else" not in rep.lower()
    assert "previous attempt" not in rep.lower()


@pytest.mark.asyncio
async def test_v1201_prompt_master_and_qa_use_low_effort_and_edit_diff_check(tmp_path):
    import io
    from PIL import Image
    from slavik_bot.art_pipeline import ArtPipeline

    db = Database(tmp_path / "art_v1201.db")
    await db.connect()
    seen_calls: list[dict] = []

    class _FakeLLM:
        async def chat_complete(self, messages, **kw):
            seen_calls.append({"messages": messages, **kw})
            if kw.get("session_key") == "prompt_master":
                return {"content": json.dumps({"idea": "fix", "prompt": "Remove extra sleeve cleanly", "checklist": ["Ровно 2 руки"]})}
            return {"content": json.dumps({"ok": True, "problems": [], "repair_hint": ""})}

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (80, 90, 120)).save(buf, "JPEG")
    img_b = buf.getvalue()
    settings = SimpleNamespace(default_aux_model="gpt-6.1-terra", default_image_model="gpt-image-2.6", db_path=tmp_path / "art_v1201.db")
    pipe = ArtPipeline(db=db, llm=_FakeLLM(), sender=None, quotas=None, settings=settings)

    try:
        plan = await pipe.run_prompt_master(
            "убери лишнюю руку", {"chat_id": -1}, "Макс", [],
            edit_mode=True, ref_images=[(img_b, "image/jpeg")], ref_image_labels=["Ref #1"],
        )
        assert plan["prompt"] == "Remove extra sleeve cleanly"
        # v31.9: edit_mode with image pixels uses medium reasoning effort to catch hand chirality & spatial defects
        assert seen_calls[0]["reasoning_effort"] == "medium"
        sys_txt = seen_calls[0]["messages"][0]["content"]
        assert "if present" in sys_txt and "Change nothing else" in sys_txt
        assert "ПОЛНОСТЬЮ СТЕРЕТЬ" in sys_txt
        assert "всё остальное сохраняется как на исходнике" not in sys_txt

        ok, _ = await pipe.visual_qa_check(
            img_b, "image/jpeg", "Remove extra sleeve", "gpt-6.1-terra", True,
            ref_images=[(img_b, "image/jpeg")], edit_mode=True,
        )
        assert ok is True
        assert seen_calls[1]["reasoning_effort"] == "medium"
        qa_txt = seen_calls[1]["messages"][0]["content"][0]["text"]
        assert "РЕЗУЛЬТАТ с РЕФЕРЕНС 1" in qa_txt
        assert "ПОЛНОСТЬЮ СТЕРЕТЬ" in qa_txt
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v1201_edit_mode_does_not_prepend_old_scene_metadata_to_generator(tmp_path):
    import io
    from PIL import Image
    from slavik_bot.art_pipeline import ArtJob, ArtPipeline

    db = Database(tmp_path / "art_edit_meta.db")
    await db.connect()
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (80, 90, 120)).save(buf, "JPEG")
    img_b = buf.getvalue()

    gen_prompts: list[str] = []

    class _FakeLLM:
        async def chat_complete(self, messages, **kw):
            if kw.get("session_key") == "prompt_master":
                return {"content": json.dumps({
                    "idea": "erase floating arm",
                    "prompt": "COMPLETELY ERASE the floating arm behind her head and restore the sunlit window.",
                    "checklist": ["У девушки ровно две руки"],
                })}
            return {"content": json.dumps({"ok": True, "problems": [], "repair_hint": ""})}

        async def generate_image(self, prompt, **kw):
            gen_prompts.append(str(prompt))
            return img_b, "image/png"

    class _FakeMsg:
        media = object()
        raw_text = ""

    class _FakeClient:
        async def get_messages(self, chat_id, ids=None):
            return _FakeMsg()

        async def get_me(self):
            return SimpleNamespace(id=1, username="slavik_bot")

    class _FakeSender:
        async def send_file(self, *a, **kw):
            return [SimpleNamespace(id=777)]

    try:
        await db.upsert_chat(-1001, "Test")
        await db.save_art_generation(
            chat_id=-1001, msg_id=29341, job_id="old1", kind="photo", model="gpt-image-2.6",
            edit_mode=False, raw_request="нарисуй девочку с линейкой",
            scene_prompt="OLD_BROKEN_POSE_FINGER_POINTING_ABOVE_HEAD",
            ref_notes="", refs=[], participants=[], qa_verdict="OK",
        )
        settings = SimpleNamespace(
            default_aux_model="gpt-6.1-terra",
            default_image_model="gpt-image-2.6",
            db_path=tmp_path / "art_edit_meta.db",
            bot_name="Славик",
            max_stored_msgs_per_chat=500,
        )
        pipe = ArtPipeline(db=db, llm=_FakeLLM(), sender=_FakeSender(), quotas=None, settings=settings)

        import slavik_bot.art_pipeline as ap_mod
        orig_dl = ap_mod.download_best_visual

        async def _fake_dl(_client, _msg, max_bytes=16_000_000):
            return img_b, "image/jpeg"

        ap_mod.download_best_visual = _fake_dl
        try:
            job = ArtJob(
                job_id="edit_test_1", chat_id=-1001, user_id=42, user_name="Embro",
                raw_request="убери лишнюю руку на #29341", reply_to_msg_id=29341,
            )
            await pipe._run_job(
                job=job,
                client=_FakeClient(),
                chat={"chat_id": -1001, "allow_nsfw": 1},
                reply_to_msg_id=29341,
                direct_prompt="",
                participant_names=[],
                include_sender_avatar=False,
                ref_msg_ids=[29341],
                ref_media_ids=[],
                extra_ref_paths=[],
                use_prompt_master=True,
                as_sticker=False,
                edit_mode=True,
            )
        finally:
            ap_mod.download_best_visual = orig_dl

        assert len(gen_prompts) == 1
        assert "OLD_BROKEN_POSE_FINGER_POINTING_ABOVE_HEAD" not in gen_prompts[0]
        assert "ORIGINAL GENERATION METADATA" not in gen_prompts[0]
        assert "COMPLETELY ERASE the floating arm" in gen_prompts[0]
    finally:
        await db.close()


def test_v1201_contact_sheet_uses_720px_cells_for_small_batches():
    import io
    from PIL import Image
    from slavik_bot.tool_domains.batch_helpers import build_labeled_contact_sheet

    b = io.BytesIO()
    Image.new("RGB", (1000, 1000), (50, 60, 70)).save(b, "JPEG")
    raw = b.getvalue()
    sheet2 = build_labeled_contact_sheet([("[#1]", raw), ("[#2]", raw)])
    assert sheet2
    with Image.open(io.BytesIO(sheet2)) as im2:
        assert im2.width >= 1400  # 2 * 720 + padding
    sheet4 = build_labeled_contact_sheet([("[#1]", raw), ("[#2]", raw), ("[#3]", raw), ("[#4]", raw)])
    assert sheet4
    with Image.open(io.BytesIO(sheet4)) as im4:
        assert im4.width < 1450  # 3 * 460 + padding


# ==============================================================================
# v12.0.4: Decision-1 active dialogue detection, forum topic root fix & per-thread cooldown
# ==============================================================================
@pytest.mark.asyncio
async def test_v1204_forum_topic_root_is_not_treated_as_reply_or_parallel_thread(tmp_path):
    from slavik_bot.context_threads import build_decision1_thread_state

    db = Database(tmp_path / "forum_d1.db")
    await db.connect()
    cid = -1002882360485
    now = time.time() - 60
    try:
        await db.upsert_chat(cid, "Forum")
        await db.save_message(cid, 26369, 10, "Макс", "max", reply_to_msg_id=None, text="Топик артов", is_bot=False, ts=now - 5000, thread_id=26369)
        await db.save_message(cid, 29370, 20, "MrUwU", "uwu", reply_to_msg_id=26369, text="Славик сделай фото", is_bot=False, ts=now, thread_id=26369)
        await db.save_message(cid, 29375, 999, "Славик", "slavik", reply_to_msg_id=29370, text="Ладно, принимаю оплату китами", is_bot=True, ts=now + 10, thread_id=26369)
        recent = await db.get_recent_messages(cid, limit=10, thread_id=26369)

        state_str, _ = await build_decision1_thread_state(
            db, chat_id=cid, chat_title="Forum", thread_id=26369, cur_mid=29376,
            sender_name="Макс", latest_body="Он работает за мои пайки",
            reply_to_id=26369, recent_msgs=recent,
        )
        assert "[ПАРАЛЛЕЛЬНАЯ ТЕМА" not in state_str
        assert "параллельные темы" not in state_str.lower()
        assert "-> #26369" not in state_str
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v1204_decision1_addressed_is_a_guess_and_respects_per_thread_cooldown(tmp_path):
    import asyncio
    from slavik_bot.tg_client import SlavikUserbot

    db = Database(tmp_path / "d1_addr.db")
    await db.connect()
    cid = -1002882360485
    now = time.time()
    try:
        await db.upsert_chat(cid, "Forum")
        await db.update_chat(cid, enabled=1, allow_mentions=1, allow_context_ai=1, context_reply_threshold=0.68, context_reply_cooldown_sec=45)
        await db.save_message(cid, 29386, 111, "Макс", "max", reply_to_msg_id=None, text="найди арт с танками", is_bot=False, ts=now - 50, thread_id=26369)
        await db.save_message(cid, 29390, 999, "Славик", "slavik", reply_to_msg_id=29386, text="Нашёл САУ, не уверен что то", is_bot=True, ts=now - 20, thread_id=26369)

        seen_q: list[dict] = []

        class _FakeLLM:
            def __init__(self, ans_map):
                self.ans_map = ans_map

            async def decision_evaluate(self, state, questions, **kw):
                seen_q.append({"state": state, "questions": questions})
                return {"answers": self.ans_map, "model": "gemini-decision-1", "usage": {"input_tokens": 120}}

        bot = SlavikUserbot.__new__(SlavikUserbot)
        bot.db = db
        bot.settings = SimpleNamespace(default_aliases=("славик",), owner_id=1529155574)
        bot.me = SimpleNamespace(id=999, username="slavik_sweet")
        bot.games = None
        bot._last_ctx_decision_ts = {(cid, 0): now - 5.0, (cid, 26369): now - 10.0}  # Topic 0 AND topic 26369 in 45s interjection cooldown!
        bot._ctx_decision_inflight = set()
        bot._trigger_meta = {}
        bot._write_blocked_until = {}
        bot.llm = _FakeLLM({"addressed_to_slavik": {"noul": 0.92}, "should_reply": {"noul": 0.42}})

        # Message in forum topic #26369 without real reply (Telethon sets reply_to_msg_id=26369, forum_topic=True, reply_to_top_id=None)
        rt_topic = SimpleNamespace(reply_to_msg_id=26369, forum_topic=True, reply_to_top_id=None)
        ev = SimpleNamespace(
            chat_id=cid, id=29391, sender_id=111, is_reply=False, reply_to=rt_topic,
            message=SimpleNamespace(media=None, reply_to=rt_topic, reply_to_msg_id=26369),
            get_sender=lambda: asyncio.sleep(0, result=SimpleNamespace(id=111, first_name="Макс", last_name="", username="max", bot=False)),
        )
        chat = await db.get_chat(cid)
        kind = await bot._classify_trigger(ev, "Спасибо, но были ещё варианты с лёгкими танками", chat, is_dm=False)
        # Only the judge thinks it was meant for Slavik: the turn is his own initiative (Embro pays, silence is fine)
        assert kind == "context_ai"
        assert bot._trigger_meta[(cid, 29391)]["reason"].startswith("context_ai:addressed(")
        assert seen_q and "addressed_to_slavik" in seen_q[0]["questions"]
        assert "should_reply" in seen_q[0]["questions"]
        assert "[ПАРАЛЛЕЛЬНАЯ ТЕМА" not in seen_q[0]["state"]

        # During interjection cooldown in active dialogue, low addressed_to_slavik + high should_reply MUST NOT interject!
        bot._last_ctx_decision_ts = {(cid, 26369): now - 10.0}
        bot.llm = _FakeLLM({"addressed_to_slavik": {"noul": 0.15}, "should_reply": {"noul": 0.90}})
        ev2 = SimpleNamespace(
            chat_id=cid, id=29392, sender_id=111, is_reply=False, reply_to=rt_topic,
            message=SimpleNamespace(media=None, reply_to=rt_topic, reply_to_msg_id=26369),
            get_sender=lambda: asyncio.sleep(0, result=SimpleNamespace(id=111, first_name="Макс", last_name="", username="max", bot=False)),
        )
        ok2 = await bot._decide_context_reply(ev2, "Хехе, ну ладно тогда", chat)
        assert ok2 is False

        # Cooldown in topic #0 MUST NOT block topic #7931!
        bot._last_ctx_decision_ts = {(cid, 0): now - 2.0}
        bot.llm = _FakeLLM({"addressed_to_slavik": {"noul": 0.10}, "should_reply": {"noul": 0.85}})
        rt_7931 = SimpleNamespace(reply_to_msg_id=7931, forum_topic=True, reply_to_top_id=None)
        ev3 = SimpleNamespace(
            chat_id=cid, id=29393, sender_id=222, is_reply=False, reply_to=rt_7931,
            message=SimpleNamespace(media=None, reply_to=rt_7931, reply_to_msg_id=7931),
            get_sender=lambda: asyncio.sleep(0, result=SimpleNamespace(id=222, first_name="Петя", last_name="", username="petya", bot=False)),
        )
        ok3 = await bot._decide_context_reply(ev3, "Ребята, а какой движок сейчас лучший?", chat)
        assert ok3 is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v1205_sllimit_appends_chat_budget_summary_in_groups(tmp_path):
    from slavik_bot.commands import CommandHandler
    from slavik_bot.quotas import QuotaManager, today_str

    db = Database(tmp_path / "sllimit_v1205.db")
    await db.connect()
    cid = -1002567687026
    try:
        await db.upsert_chat(cid, "Тостер Скрипт (Chat)")
        await db.update_chat(cid, daily_msg_limit=50, daily_art_limit=8, user_daily_msg_limit=3, user_daily_art_limit=1)
        day = today_str()
        await db.add_chat_budget_used(day, cid, delta_msg=52, delta_art=5)
        qm = QuotaManager(db, owner_id=1529155574)

        sent: list[str] = []
        ch = CommandHandler.__new__(CommandHandler)
        ch.db = db
        ch.quotas = qm
        ch.settings = SimpleNamespace(owner_id=1529155574)

        async def _fake_send(_client, _cid, msg, **kw):
            sent.append(msg)

        ch._send_cmd_reply = _fake_send
        ev = SimpleNamespace(chat_id=cid, id=100, is_reply=False)

        # Regular user in group: sees personal status + chat-wide exhausted block below
        await ch._apply_limit_command(None, ev, [], sender_id=777, sender_name="Вася", is_dm=False, show_chat_on_empty=False, is_owner=False)
        assert len(sent) == 1
        assert "Тариф (Вася): <b>FREE</b>" in sent[0]
        assert "<b>Лимит всего чата (день):</b>" in sent[0]
        assert "<b>52/50</b> (исчерпан до 00:00 ⚠️)" in sent[0]
        assert "<b>5/8</b> (осталось 3)" in sent[0]

        # Owner in group: sees chat-wide summary without leaking OWNER status publicly (AGENTS.md §5 / #10151)
        await ch._apply_limit_command(None, ev, [], sender_id=1529155574, sender_name="Embro", is_dm=False, show_chat_on_empty=False, is_owner=True)
        assert "<b>OWNER</b>" not in sent[1]
        assert "Без личных ограничений" in sent[1]
        assert "<b>Лимит всего чата (день):</b>" in sent[1]

        # DM: stays personal-only without group budget block
        await ch._apply_limit_command(None, ev, [], sender_id=777, sender_name="Вася", is_dm=True, show_chat_on_empty=False, is_owner=False)
        assert "Лимит всего чата" not in sent[2]
    finally:
        await db.close()


def test_v1206_mashup_phonetic_rescue_and_tts_honesty(monkeypatch):
    import asyncio
    import io
    import wave
    from slavik_bot import archive_clips as ac

    # 1. _phonetic_located_match catches 1-onset consonant confusion on context-located words («ношу» -> «прошу»)
    #    without falsely matching unrelated words.
    assert ac._phonetic_located_match("ношу", "прошу") == "cut_head"
    assert ac._phonetic_located_match("прошу", "ношу") == "cut_head"
    assert ac._phonetic_located_match("кот", "рот") == ""
    assert ac._phonetic_located_match("мама", "папа") == ""
    assert ac._phonetic_located_match("суп", "прошу") == ""

    # 2. _hear_candidate rescues a context-located word when isolated 0.3s STT mishears onset «н» as «пр»
    def _wav(sec: float) -> bytes:
        b = io.BytesIO()
        with wave.open(b, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\x01\x00" * int(16000 * sec))
        return b.getvalue()

    async def fake_wav(vid, st, en, pad=True):
        return _wav(max(0.2, en - st))

    async def fake_loc(wav):
        return [{"word": "не", "start": 0.7, "end": 0.9}, {"word": "ношу", "start": 1.0, "end": 1.32}]

    calls = {"n": 0}

    async def fake_stt(wav: bytes) -> str:
        calls["n"] += 1
        return "прошу" if calls["n"] == 1 else "ношу"

    monkeypatch.setattr(ac, "cut_audio_wav", fake_wav)
    cd = {"video_id": "E4woSF-cuM0", "start_sec": 5065.48, "end_sec": 5065.92, "aligned": False}
    got = asyncio.run(ac._hear_candidate("ношу", cd, fake_stt, asyncio.Semaphore(2), [(fake_loc, 0.04, 0.04)]))
    assert calls["n"] == 2
    assert got["check"] == "exact"
    assert got["heard"] == "ношу"


@pytest.mark.asyncio
async def test_v1206_archive_mashup_answer_rule_names_all_tts_words_without_ban():
    fake_out = am.MARK + json.dumps({
        "file": "m.mp4",
        "built": True,
        "sent": True,
        "words_total": 10,
        "from_archive": 7,
        "voiced_by_tts": ["ношу кандибобер", "женщина", "балерина"],
        "verify": {"score": 0.95, "missing": [], "extra": []},
    }, ensure_ascii=False)

    class _FakeExec:
        ctx = None

        async def execute(self, name, args):
            return fake_out

    res = await am.exec_archive_mashup(_FakeExec(), {"lines": [{"speaker": "Гигачат", "text": "тест"}]})
    assert res["ok"] is True
    assert "ношу кандибобер, женщина, балерина" in res["answer_rule"]
    assert "Без пометок «фан-монтаж»" in res["answer_rule"]


@pytest.mark.asyncio
async def test_v1206_dice_media_label_slot_decoder_and_zero_docker_tool():
    from telethon.tl.types import InputMediaDice, MessageMediaDice
    from slavik_bot.context_enrichment import format_dice_desc, resolve_dice_emoji
    from slavik_bot.tg_client import SlavikUserbot
    from slavik_bot.tool_domains.primitives import exec_send_dice

    # 1. Alias resolution & exact decoding for all 6 Telegram dice emojis
    assert resolve_dice_emoji("кубик") == "🎲"
    assert resolve_dice_emoji("дартс") == "🎯"
    assert resolve_dice_emoji("баскетбол") == "🏀"
    assert resolve_dice_emoji("футбол") == "⚽"
    assert resolve_dice_emoji("боулинг") == "🎳"
    assert resolve_dice_emoji("слоты") == "🎰"
    assert format_dice_desc("🎲", 5) == "🎲 выпало 5/6"
    assert format_dice_desc("🎯", 6) == "🎯 бросок 6/6 (в яблочко!)"
    assert format_dice_desc("🏀", 5) == "🏀 бросок 5/5 (чисто в кольцо!)"
    assert format_dice_desc("⚽", 4) == "⚽ удар 4/5 (гол!)"
    assert format_dice_desc("🎳", 6) == "🎳 бросок 6/6 (страйк!)"
    assert format_dice_desc("🎰", 64) == "🎰 7️⃣ 7️⃣ 7️⃣ (джекпот!) (64/64)"
    assert format_dice_desc("🎰", 1) == "🎰 BAR BAR BAR (три в ряд!) (1/64)"

    # 2. SlavikUserbot._media_label parses incoming MessageMediaDice with emoticon + value (never empty media_desc!)
    m_dice = SimpleNamespace(media=MessageMediaDice(value=6, emoticon="🎲"))
    lbl, desc = SlavikUserbot._media_label(m_dice)
    assert lbl == "кубик"
    assert desc == "🎲 выпало 6/6"

    # 3. Host-side exec_send_dice sends InputMediaDice with zero Docker and records DB media_desc
    sent_calls = []
    rec_calls = []

    class _FakeClient:
        async def send_file(self, chat_id, media, reply_to=None):
            sent_calls.append((chat_id, media, reply_to))
            return SimpleNamespace(id=7777, media=MessageMediaDice(value=4, emoticon=media.emoticon))

    class _FakeSender:
        async def run_action_safe(self, chat_id, fn):
            return await fn()

    async def _rec(mid, mtype, mdesc, caption=""):
        rec_calls.append((mid, mtype, mdesc))

    ctx = SimpleNamespace(
        client=_FakeClient(),
        sender=_FakeSender(),
        chat_id=-100123,
        msg_id=555,
        thread_id=0,
        sent_msg_ids_in_turn=[],
        sent_media_in_turn=False,
        media_sends_in_turn=0,
    )
    out = await exec_send_dice(ctx, emoji="кубик", record_fn=_rec)
    assert "🎲 выпало 4/6" in out
    assert len(sent_calls) == 1 and isinstance(sent_calls[0][1], InputMediaDice) and sent_calls[0][1].emoticon == "🎲"
    assert sent_calls[0][2] == 555
    assert rec_calls == [(7777, "кубик", "🎲 выпало 4/6")]
    assert ctx.sent_media_in_turn is True
    assert ctx.media_sends_in_turn == 1
    assert ctx.sent_msg_ids_in_turn == [7777]




