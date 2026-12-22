"""v11.4 comprehensive tests:
- OpenRouter stealth/tinsel-alpha video vision + parallel STT + contact sheet fallback
- Video Studio FFmpeg SDK (probe, preflight QA, extract_frames, ken_burns, concat, stack, captions, subtitles, auto-ducking, WebM sticker, convert)
- Multi-format Telegram delivery (inline H.264/HEVC MP4+thumb, round video_note, GIF, verbatim MKV/WebM)
- 4-tier MediaLifecycleManager (active-chat lock protection, draft/hot/max TTL, global 1.2GB LRU, <2GB emergency)
- Toster archive updates (Heteroships chat, DB override, exact video_id/start_sec/end_sec) & YouTube social platform
- Review #9 fixes (anti-sycophancy, adaptive model disclosure, stray Armenian token sanitizer, ref_url retry + fail-loud guard, 15-min turn budget)
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import sandbox_worker
from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.llm import LLMClient
from slavik_bot.media_gate import sniff_media_kind
from slavik_bot.persona import SLAVIK_DEEP_PROMPT, build_static_system_prompt
from slavik_bot.sandbox_repl import RPC_EXTRA_BUDGET_SEC
from slavik_bot.social_media import SOCIAL_PLATFORM_DOMAINS, SocialMediaItem, SocialPostResult
from slavik_bot.tg_client import MAX_TURN_WALL_SEC
from slavik_bot.tool_domains import toster_archive as ta
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.typos import sanitize_stray_foreign_tokens
from slavik_bot.video_studio import (
    MediaLifecycleManager,
    preflight_verify_media,
    prepare_telegram_video,
)


def _make_test_mp4(path: Path, *, duration: float = 1.5, color: str = "red", with_audio: bool = True, size: str = "320x240") -> Path:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=24:duration={duration}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-b:a", "96k"]
    else:
        cmd += ["-an"]
    cmd.append(str(path))
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"ffmpeg testsrc failed: {r.stderr}"
    return path


def _make_black_mp4(path: Path, duration: float = 1.0) -> Path:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=black:s=320x240:r=24:d={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-an", str(path),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return path


def _make_test_png(path: Path, color=(40, 120, 220)) -> Path:
    from PIL import Image, ImageDraw
    im = Image.new("RGB", (512, 512), color)
    d = ImageDraw.Draw(im)
    for y in range(0, 512, 4):
        for x in range(0, 512, 4):
            d.point((x, y), fill=((x * 3 + y) % 256, (y * 5) % 256, (x + y) % 256))
    d.rectangle((60, 60, 452, 452), fill=(240, 200, 50), outline=(10, 10, 10), width=6)
    im.save(path, "PNG")
    return path


# ---------------------------------------------------------------------------
# 1. Budgets, persona behavioral rules, sanitizer & timing limits
# ---------------------------------------------------------------------------

def test_v114_constitution_budgets_and_review9_rules():
    raw_tools = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    names = [t["function"]["name"] for t in TOOL_SCHEMAS]
    assert len(names) == 54
    assert len(set(names)) == 54
    assert "inspect_video" in names
    assert len(raw_tools) < 31100, f"TOOL_SCHEMAS too large: {len(raw_tools)}"

    ws_schema = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "web_search")
    assert "youtube" in ws_schema["function"]["parameters"]["properties"]["platform"]["enum"]
    assert "youtube" in SOCIAL_PLATFORM_DOMAINS

    fake_stickers = [{"doc_id": 1000 + i, "emoji": "😎", "description": "х" * 90} for i in range(12)]
    p_sfw = build_static_system_prompt({"system_prompt": SLAVIK_DEEP_PROMPT}, {"allow_nsfw": 0}, fake_stickers)
    p_nsfw = build_static_system_prompt({"system_prompt": SLAVIK_DEEP_PROMPT}, {"allow_nsfw": 1}, fake_stickers)
    assert len(p_sfw) <= 18500
    assert len(p_nsfw) <= 18500
    # Review #9 behavioral invariants
    assert "Хребет без самооговора" in SLAVIK_DEEP_PROMPT
    assert "Адаптивность к опыту чата и раскрытию" in SLAVIK_DEEP_PROMPT
    assert "inspect_video" in SLAVIK_DEEP_PROMPT
    assert MAX_TURN_WALL_SEC == 900.0
    assert RPC_EXTRA_BUDGET_SEC == 540.0


def test_stray_foreign_token_sanitizer_trace_2724():
    # Real live trace #2724 bug: Armenian token leaked at end of Russian sentence
    cleaned = sanitize_stray_foreign_tokens("Ты уже второй раз меняешь вывеску, а касса всё та же դատ")
    assert cleaned == "Ты уже второй раз меняешь вывеску, а касса всё та же"
    # Preserves intentional translation or script present in context
    kept = sanitize_stray_foreign_tokens(
        "Слово դատ на армянском означает суд",
        context_text="Переведи слово դատ на русский",
    )
    assert "դատ" in kept
    # Preserves code blocks & emoji
    code_s = "Вот пример:\n```python\nx = 'դատ'\n```"
    assert sanitize_stray_foreign_tokens(code_s) == code_s
    em_s = "Нормально сработало 🔥"
    assert sanitize_stray_foreign_tokens(em_s) == em_s


# ---------------------------------------------------------------------------
# 2. OpenRouter stealth/tinsel-alpha video_describe + parallel STT + fallback
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_llm_video_describe_legacy_tinsel_routes_to_muse_and_parallel_stt(tmp_path):
    mp4 = _make_test_mp4(tmp_path / "sample.mp4", duration=1.5, with_audio=True)
    raw_mp4 = mp4.read_bytes()
    st = Settings(openrouter_api_key="or-test-key", default_video_model="openrouter/stealth/tinsel-alpha")
    llm = LLMClient(st)

    captured_payloads = []

    class _FakeResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {
                "choices": [{"message": {"content": "00:00-00:01: Тестовая цветная сетка в движении."}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1200, "completion_tokens": 25},
            }

    async def _fake_post(url, headers=None, json=None, timeout=None):
        captured_payloads.append((url, headers, json))
        return _FakeResp()

    llm._http.post = _fake_post  # type: ignore[method-assign]
    llm.transcribe_audio = AsyncMock(return_value="Привет, это тестовая дорожка!")  # type: ignore[method-assign]

    res = await llm.video_describe(raw_mp4, mime_type="video/mp4", prompt="Опиши видео")
    await llm.close()

    assert res["ok"] is True
    assert res["engine"] == "openrouter/meta/muse-ember-1.1"
    assert "Тестовая цветная сетка" in res["visual"]
    assert "Привет, это тестовая дорожка!" in res["audio_transcript"]
    assert "Речь/аудиодорожка:" in res["text"]
    assert len(captured_payloads) == 1
    url, hdrs, body = captured_payloads[0]
    assert url.endswith("/chat/completions")
    assert hdrs["Authorization"] == "Bearer or-test-key"
    assert body["model"] == "meta/muse-ember-1.1"
    assert body["max_tokens"] == 8192 and body["reasoning"] == {"effort": "low"}
    assert "reasoning_effort" not in body
    content_parts = body["messages"][0]["content"]
    assert any(p.get("type") == "video_url" and p["video_url"]["url"].startswith("data:video/mp4;base64,") for p in content_parts)


@pytest.mark.asyncio
async def test_llm_video_describe_fallback_to_contact_sheet_on_embedded_error(tmp_path):
    mp4 = _make_test_mp4(tmp_path / "fb.mp4", duration=1.5, with_audio=False)
    st = Settings(openrouter_api_key="or-test-key")
    llm = LLMClient(st)

    class _ErrResp:
        status_code = 200
        text = '{"error":{"code":429,"message":"rate limit"}}'

        def json(self):
            return {"error": {"code": 429, "message": "rate limit"}}

    llm._http.post = AsyncMock(return_value=_ErrResp())  # type: ignore[method-assign]
    llm.vision_describe = AsyncMock(return_value="Контакт-лист показал смену тестовых полос.")  # type: ignore[method-assign]

    res = await llm.video_describe(mp4.read_bytes(), mime_type="video/mp4")
    await llm.close()

    assert res["ok"] is True
    assert res["engine"] == "fallback_contact_sheet"
    assert "Контакт-лист" in res["visual"]
    assert llm.vision_describe.await_count == 1


# ---------------------------------------------------------------------------
# 3. FFmpeg Sandbox Studio SDK & Multi-Format Telegram Preparation
# ---------------------------------------------------------------------------

def test_sandbox_worker_ffmpeg_studio_helpers(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_worker, "WORKSPACE", tmp_path)
    api = sandbox_worker.SlavikSandboxAPI()

    v1 = _make_test_mp4(tmp_path / "v1.mp4", duration=1.2, with_audio=True, size="320x240")
    v2 = _make_test_mp4(tmp_path / "v2.mp4", duration=1.0, with_audio=False, size="240x320")
    img = _make_test_png(tmp_path / "art.png")

    # probe_media & preflight_verify_media
    pr = api.probe_media(v1)
    assert pr["ok"] and pr["width"] == 320 and pr["height"] == 240 and pr["has_audio"] is True
    qa_ok = api.preflight_verify_media(v1, expect_audio=True)
    assert qa_ok["ok"] is True and not qa_ok["warnings"]
    qa_no_aud = api.preflight_verify_media(v2, expect_audio=True)
    assert qa_no_aud["ok"] is False and any("Аудиодорожка" in w for w in qa_no_aud["warnings"])

    black_v = _make_black_mp4(tmp_path / "black.mp4")
    qa_black = api.preflight_verify_media(black_v)
    assert qa_black["ok"] is False and any("чёрный" in w for w in qa_black["warnings"])

    # extract_frames + contact sheet
    ef = api.extract_frames(v1, count=4, contact_sheet=True)
    assert ef["ok"] and len(ef["frames"]) == 4 and Path(ef["contact_sheet"]).is_file()

    # ken_burns_clip (9:16 motion from generated art)
    kb = api.ken_burns_clip(img, "kb.mkv", duration=1.0, width=360, height=640, fps=20)
    assert kb["ok"] and Path(kb["path"]).is_file()
    assert kb["info"]["width"] == 360 and kb["info"]["height"] == 640 and kb["info"]["has_audio"] is True

    # concat_videos (mixed aspect + silent clip auto-filled + xfade)
    cc = api.concat_videos([v1, v2, kb["path"]], "concat.mkv", width=360, height=640, fps=24, xfade_sec=0.15)
    assert cc["ok"] and Path(cc["path"]).is_file()
    assert cc["info"]["width"] == 360 and cc["info"]["height"] == 640 and cc["info"]["has_audio"] is True

    # stack_videos
    st_r = api.stack_videos(v1, v2, "stack.mkv", layout="vstack", width=360, height=640, fps=24)
    assert st_r["ok"] and Path(st_r["path"]).is_file()

    # overlay_caption & burn_subtitles (Cyrillic)
    cap_r = api.overlay_caption(kb["path"], "cap.mp4", top_text="ТОСТЕРЧАТ", bottom_text="Гемини врёт")
    assert cap_r["ok"] and Path(cap_r["path"]).is_file()
    sub_r = api.burn_subtitles(kb["path"], "sub.mp4", [(0.1, 0.5, "Первая фраза"), (0.5, 0.9, "Вторая фраза")])
    assert sub_r["ok"] and Path(sub_r["path"]).is_file()

    # mix_or_replace_audio (auto-ducking via sidechaincompress)
    vo_ogg = tmp_path / "vo.ogg"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=frequency=660:duration=0.8", "-c:a", "libopus", str(vo_ogg)],
        check=True,
    )
    dk = api.mix_or_replace_audio(v1, vo_ogg, "ducked.mp4", mode="duck")
    assert dk["ok"] and dk["info"]["has_audio"] is True

    # make_video_sticker (<= 256KB WebM VP9) & convert_media
    st_webm = api.make_video_sticker(v1, "st.webm", duration=1.0, text="Тест")
    assert st_webm["ok"] and Path(st_webm["path"]).suffix == ".webm" and st_webm["size_bytes"] <= 262_144
    conv_opus = api.convert_media(v1, "out.ogg", container="opus")
    assert conv_opus["ok"] and Path(conv_opus["path"]).is_file()


@pytest.mark.asyncio
async def test_prepare_telegram_video_multiformat_and_sniff(tmp_path):
    mp4 = _make_test_mp4(tmp_path / "in.mp4", duration=1.2, with_audio=True)
    # 1. Inline streaming MP4 (fast remux, no reencode needed, extracts JPEG thumb)
    p_inline = await prepare_telegram_video(mp4)
    assert p_inline["ok"] and p_inline["reencoded"] is False and p_inline["mime_type"] == "video/mp4"
    assert len(p_inline["thumb"]) > 200
    assert sniff_media_kind(p_inline["data"]) == ("video", "video/mp4")

    # 2. Round circle (square 1:1)
    p_circ = await prepare_telegram_video(mp4, as_circle=True)
    assert p_circ["ok"] and p_circ["width"] == p_circ["height"]

    # 3. Verbatim MKV document (no forced MP4 conversion!)
    mkv = tmp_path / "work.mkv"
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(mp4), "-c", "copy", str(mkv)], check=True)
    p_doc = await prepare_telegram_video(mkv, as_document=True)
    assert p_doc["ok"] and p_doc["reencoded"] is False and p_doc["filename"] == "work.mkv"
    assert p_doc["mime_type"] == "video/x-matroska"
    assert sniff_media_kind(p_doc["data"])[0] == "video"

    # 4. Preflight verify on host
    qa = await preflight_verify_media(mp4, expect_audio=True)
    assert qa["ok"] is True


# ---------------------------------------------------------------------------
# 4. 4-Tier MediaLifecycleManager (Kubik 8.8 GB protection)
# ---------------------------------------------------------------------------

def test_media_lifecycle_manager_tiers_locks_lru_and_emergency(tmp_path):
    sbx = tmp_path / "sandbox"
    cache = tmp_path / "cache"
    mcache = tmp_path / "media_cache"
    chat_active = sbx / "chat_-1001"
    chat_idle = sbx / "chat_-1002"
    chat_active.mkdir(parents=True)
    chat_idle.mkdir(parents=True)
    (cache / "media_staging" / "dedup").mkdir(parents=True)
    mcache.mkdir(parents=True)

    now = time.time()

    def _mk(p: Path, size: int, age_sec: float) -> Path:
        p.write_bytes(b"x" * size)
        os.utime(p, (now - age_sec, now - age_sec))
        return p

    # Active chat has an old draft video — MUST NEVER BE DELETED while locked!
    f_locked = _mk(chat_active / "raw_clip.mp4", 200_000, 4 * 3600)
    # Idle chat files
    f_draft_old = _mk(chat_idle / "raw_old.mp4", 200_000, 50 * 60)      # > 45m -> deleted
    f_final_fresh = _mk(chat_idle / "final_edit.mp4", 300_000, 60 * 60) # 1h < 2.5h -> kept
    f_final_old = _mk(chat_idle / "old_edit.mp4", 300_000, 3 * 3600)    # 3h > 2.5h -> deleted
    f_script = _mk(chat_idle / "script.py", 2048, 2 * 86400)            # 2d < 7d -> kept
    f_dedup_old = _mk(cache / "media_staging" / "dedup" / "abc.mkv", 100_000, 3 * 3600)

    mgr = MediaLifecycleManager(
        sandbox_root=sbx,
        cache_dir=cache,
        media_cache_dir=mcache,
        global_sandbox_max_bytes=5_000_000,
        disk_usage_fn=lambda _p: SimpleNamespace(free=8 * 1024**3),
    )
    st = mgr.sweep(active_chat_ids={-1001}, now=now)
    assert st["emergency"] is False
    assert f_locked.exists()
    assert not f_draft_old.exists()
    assert f_final_fresh.exists()
    assert not f_final_old.exists()
    assert f_script.exists()
    assert not f_dedup_old.exists()

    # Tier 3 Global LRU cap: evicts heavy media before light scripts
    f_heavy1 = _mk(chat_idle / "heavy1.mkv", 400_000, 1000)
    mgr_lru = MediaLifecycleManager(
        sandbox_root=sbx,
        cache_dir=cache,
        media_cache_dir=mcache,
        global_sandbox_max_bytes=550_000,  # forces eviction of unlocked heavy media
        disk_usage_fn=lambda _p: SimpleNamespace(free=8 * 1024**3),
    )
    mgr_lru.sweep(active_chat_ids={-1001}, now=now)
    assert f_locked.exists()
    assert f_script.exists()
    assert not f_final_fresh.exists() or not f_heavy1.exists()

    # Emergency disk < 2.0 GB: compresses unlocked media TTL to 15 min & sweeps media_cache
    f_em_sbx = _mk(chat_idle / "fresh20m.mp4", 100_000, 20 * 60)
    f_em_mc = _mk(mcache / "stream.mp4", 100_000, 20 * 60)
    mgr_em = MediaLifecycleManager(
        sandbox_root=sbx,
        cache_dir=cache,
        media_cache_dir=mcache,
        disk_usage_fn=lambda _p: SimpleNamespace(free=1 * 1024**3),
    )
    st_em = mgr_em.sweep(active_chat_ids={-1001}, now=now)
    assert st_em["emergency"] is True
    assert f_locked.exists()
    assert not f_em_sbx.exists()
    assert not f_em_mc.exists()


# ---------------------------------------------------------------------------
# 5. Toster Archive Heteroships + DB override + exact timecodes & Social Video URLs
# ---------------------------------------------------------------------------

def test_toster_archive_heteroships_override_and_exact_timecodes(tmp_path):
    st_default = Settings()
    assert ta.chat_allowed(st_default, -1002567687026)  # Toster Script
    assert ta.chat_allowed(st_default, -1001953788663)  # Svetomafia
    assert ta.chat_allowed(st_default, -1003931608844)  # Heteroships (Embro Toster fandom test chat, 22.12)
    assert not ta.chat_allowed(st_default, -1003090698883)  # Omni AI NOT hardcoded
    assert not ta.chat_allowed(st_default, -1003090698883, extra_chats="-1003090698883")

    # Verify exact video_id, start_sec, end_sec in search results
    db_p = tmp_path / "toster.db"
    c = sqlite3.connect(db_p)
    c.executescript(
        """
        CREATE TABLE videos (video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT,
            fmt TEXT, roster_json TEXT, n_utterances INTEGER);
        CREATE TABLE utterances (id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT,
            source TEXT, confidence REAL, text TEXT);
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker UNINDEXED, video_id UNINDEXED, utt_id UNINDEXED);
        CREATE TABLE passages (id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speakers TEXT, text TEXT,
            vec BLOB, vec_model TEXT);
        """
    )
    c.execute("INSERT INTO videos VALUES ('VID12345678','Мафия Гемини','20261201',600,'done','bubbles','[\"Гемини\"]',1)")
    c.execute("INSERT INTO utterances VALUES (1,'VID12345678',42.5,47.2,'Гемини','bubble',0.99,'Клянусь своими весами')")
    c.execute("INSERT INTO utterances_fts(text,speaker,video_id,utt_id) VALUES ('Клянусь своими весами','Гемини','VID12345678',1)")
    c.execute("INSERT INTO passages VALUES (1,'VID12345678',40.0,60.0,'Гемини','Гемини: Клянусь своими весами',NULL,'')")
    c.commit()
    c.close()

    arch = ta.TosterArchive(str(db_p))
    res = arch.search("весами", None, speaker="Гемини")
    top = res["results"][0]
    assert top["video_id"] == "VID12345678"
    assert top["start_sec"] == 42.5
    assert top["end_sec"] == 47.2

    # SocialPostResult video_urls formatting
    sp = SocialPostResult(
        ok=True, platform="x", canonical_url="https://x.com/u/status/1",
        author_handle="u", text="Clip!",
        media=[SocialMediaItem(url="https://video.twimg.com/clip.mp4", kind="video", thumbnail_url="https://pbs.twimg.com/th.jpg")],
    )
    assert sp.video_urls == ["https://video.twimg.com/clip.mp4"]
    assert "🎬 Видео в посте" in sp.format_text()


# ---------------------------------------------------------------------------
# 6. ArtPipeline ref_url retry & fail-loud guard (#2708)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_art_pipeline_ref_url_retry_and_fail_loud(monkeypatch, tmp_path):
    from slavik_bot import art_pipeline as ap_mod

    png_bytes = _make_test_png(tmp_path / "ref.png").read_bytes()
    attempts = {"n": 0}

    async def _flaky_safe_get(url, **kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return SimpleNamespace(is_success=False, status_code=503, truncated=False, content=b"", content_type="")
        return SimpleNamespace(is_success=True, status_code=200, truncated=False, content=png_bytes, content_type="image/png")

    monkeypatch.setattr(ap_mod, "safe_get", _flaky_safe_get)
    pipe = ArtPipeline.__new__(ArtPipeline)
    got = await pipe._download_safe_ref_url("https://example.com/haru.png")
    assert got is not None and got[1] == "image/png" and attempts["n"] == 2

    # Fail-loud when generate_sync gets ref_urls that ALL fail
    async def _dead_safe_get(url, **kw):
        return SimpleNamespace(is_success=False, status_code=404, truncated=False, content=b"", content_type="")

    monkeypatch.setattr(ap_mod, "safe_get", _dead_safe_get)
    pipe.db = SimpleNamespace(list_lore_for_chat=AsyncMock(return_value=[]))
    with pytest.raises(RuntimeError, match="Не удалось загрузить ни один из указанных референсов"):
        await pipe.generate_sync(
            client=None,
            chat={"chat_id": -1001, "allow_nsfw": 0},
            user_id=1,
            user_name="Embro",
            raw_request="Нарисуй Хару",
            ref_urls=["https://example.com/missing.png"],
        )
