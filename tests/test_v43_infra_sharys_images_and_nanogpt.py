"""Regression & verification suite for Slavik v43 (Waves 1–4 + NanoGPT Lyria 4)."""
from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Wave 1: ResourceGovernor (Kubik 2.56 GiB) & Detached Gather Branch
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_v43_resource_governor_kubik_256gib_admits_two_projects_and_times_out():
    from slavik_bot.resource_governor import ResourceGovernor

    # Kubik real MemAvailable: 2.56 GiB (~2621 MiB)
    mem_256 = int(2.56 * 1024 * 1024 * 1024)
    gov = ResourceGovernor(memory=lambda: mem_256)

    p1 = await gov.acquire("project_repl", timeout_sec=1.0)
    p2 = await gov.acquire("project_repl", timeout_sec=1.0)
    p3 = await gov.acquire("project_repl", timeout_sec=1.0)
    snap = gov.status_snapshot()
    assert snap["docker_slots_used"] == 3
    assert snap["docker_slots_max"] == 3

    # 4th heavy container with non-evictable holders must time out cleanly (returning None) instead of hanging forever
    p4 = await gov.acquire("project_repl", timeout_sec=0.06)
    assert p4 is None

    for lease in (p1, p2, p3):
        await gov.release(lease)
    assert gov.status_snapshot()["docker_slots_used"] == 0


@pytest.mark.asyncio
async def test_v43_turn_gather_detached_timeout_escapes_stalled_aexit():
    import time
    from slavik_bot.turn_gather import run_turn_gather

    # Verify turn_gather module uses detached asyncio.wait instead of blocking asyncio.wait_for on aiosqlite
    src = Path(__file__).resolve().parent.parent / "slavik_bot" / "turn_gather.py"
    code = src.read_text(encoding="utf-8")
    assert "asyncio.wait({task}, timeout=float(timeout_sec))" in code

    # Direct behavioral verification of the exact detached-wait pattern against a stuck __aexit__
    async def _stalled():
        try:
            await asyncio.sleep(5.0)
        finally:
            await asyncio.sleep(5.0)

    t0 = time.monotonic()
    task = asyncio.create_task(_stalled())
    _, pending = await asyncio.wait({task}, timeout=0.06)
    elapsed = time.monotonic() - t0
    assert task in pending
    task.cancel()
    assert elapsed < 0.5


# ---------------------------------------------------------------------------
# Wave 2: chat_visual_index, art_platforms, Multi-Album send_web_image, Safety, Tenor HTML
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_v43_chat_visual_index_sha_url_dhash_and_media_vault_dedup(tmp_path):
    from slavik_bot.db import Database

    db = Database(tmp_path / "test_vis.db")
    await db.connect()
    try:
        cid = -1002882360485
        await db.record_chat_visual(
            cid,
            msg_id=50123,
            thread_id=0,
            sender_id=101,
            is_bot=False,
            sha256="a" * 64,
            dhash="0f0f0f0f0f0f0f0f",
            canonical_url="https://cdn.example.com/mita_art_1.jpg",
            work_url="https://www.artstation.com/artwork/abc123",
            author="CoolArtist",
        )

        # Exact SHA-256 match
        hit_sha = await db.check_chat_visual_duplicate(cid, sha256="a" * 64)
        assert hit_sha is not None and hit_sha["match_kind"] == "sha256" and hit_sha["msg_id"] == 50123

        # Exact URL match
        hit_url = await db.check_chat_visual_duplicate(cid, work_url="https://www.artstation.com/artwork/abc123")
        assert hit_url is not None and hit_url["match_kind"] == "url" and hit_url["msg_id"] == 50123

        # Perceptual dHash near-duplicate (1-bit Hamming distance: 0f -> 0e)
        hit_dh = await db.check_chat_visual_duplicate(cid, dhash="0e0f0f0f0f0f0f0f", max_hamming=5)
        assert hit_dh is not None and hit_dh["match_kind"] == "dhash" and hit_dh["hamming"] == 1

        # Distant dHash is NOT a duplicate
        miss_dh = await db.check_chat_visual_duplicate(cid, dhash="ffffffffffffffff", max_hamming=5)
        assert miss_dh is None

        # Batch zero-download URL lookup
        seen_map = await db.check_chat_urls_seen(
            cid,
            ["https://cdn.example.com/mita_art_1.jpg", "https://cdn.example.com/brand_new.jpg"],
        )
        assert "https://cdn.example.com/mita_art_1.jpg" in seen_map
        assert "https://cdn.example.com/brand_new.jpg" not in seen_map
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v43_art_platforms_deviantart_artstation_pixiv_resolvers():
    from slavik_bot import art_platforms

    class _FakeResp:
        def __init__(self, status_code: int, data: dict):
            self.status_code = status_code
            self._data = data
            self.headers = {"content-type": "application/json"}

        def json(self):
            return self._data

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url: str, params=None, headers=None):
            if "backend.deviantart.com/oembed" in url:
                return _FakeResp(200, {
                    "url": "https://images-wixmp.example/mita.png",
                    "title": "Crazy Mita Fanart",
                    "author_name": "MitaPainter",
                    "author_url": "https://www.deviantart.com/mitapainter",
                })
            if "artstation.com/projects/XYZ99.json" in url:
                return _FakeResp(200, {
                    "title": "Mita 3D Render",
                    "permalink": "https://www.artstation.com/artwork/XYZ99",
                    "user": {"username": "sculptor", "full_name": "Sculptor 3D", "permalink": "https://www.artstation.com/sculptor"},
                    "assets": [{"has_image": True, "image_url": "https://cdna.artstation.com/render1.jpg"}],
                })
            if "pixiv.net/ajax/illust/123456" in url:
                return _FakeResp(200, {
                    "error": False,
                    "body": {
                        "illustTitle": "Mita Sketch",
                        "userId": "777",
                        "userName": "PixivDraw",
                        "urls": {"original": "https://i.pximg.net/img-original/img/123456_p0.png"},
                    },
                })
            return _FakeResp(404, {})

    with patch("httpx.AsyncClient", return_value=_FakeClient()):
        da = await art_platforms.resolve_art_platform_url("https://www.deviantart.com/mitapainter/art/Crazy-Mita-12345")
        assert da and da["ok"] and da["author"] == "MitaPainter" and da["images"][0].endswith("mita.png")

        artst = await art_platforms.resolve_art_platform_url("https://www.artstation.com/artwork/XYZ99")
        assert artst and artst["ok"] and artst["author"] == "Sculptor 3D" and "render1.jpg" in artst["images"][0]

        px = await art_platforms.resolve_art_platform_url("https://www.pixiv.net/en/artworks/123456")
        assert px and px["ok"] and px["author"] == "PixivDraw" and "123456_p0.png" in px["images"][0]


@pytest.mark.asyncio
async def test_v43_send_web_album_chunks_14_urls_and_stages_in_project(tmp_path):
    from PIL import Image
    from slavik_bot.project_artifacts import ArtifactRegistry, ProjectTarget
    from slavik_bot.tool_domains.web_suite import WebSuiteMixin

    def _make_png(color):
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), color).save(buf, format="PNG")
        return buf.getvalue()

    img_bytes = _make_png((120, 80, 200))

    class _DummyExec(WebSuiteMixin):
        def __init__(self, ctx):
            self.ctx = ctx
            self.media_consumed = 0
            self.recorded = []

        def _consume_media_send(self):
            self.media_consumed += 1

        async def _fetch_and_verify_web_image(self, url, *, context_hint=""):
            return img_bytes, "image/png", "png", {"safe": True, "model": "test", "score": 0.99}

        async def _record_bot_media(self, mid, mtype, desc, caption=""):
            self.recorded.append((mid, mtype, desc))

    sent_chunks = []

    async def _fake_send_album(client, chat_id, files, **kwargs):
        sent_chunks.append(len(files))
        base = 1000 + len(sent_chunks) * 100
        return [base + i for i in range(len(files))]

    db = MagicMock()
    db.record_chat_visual = AsyncMock()
    db.record_sent_media = AsyncMock()
    sender = MagicMock()
    sender.send_album_safe = AsyncMock(side_effect=_fake_send_album)

    ctx = SimpleNamespace(
        chat_id=-1002882360485,
        chat={"allow_nsfw": 0},
        client=object(),
        sender=sender,
        db=db,
        delivery_reply=55,
        delivery_topic=0,
        thread_id=0,
        msg_id=55,
        turn_album=None,
        output_target=None,
        sent_media_in_turn=False,
        sent_media_caption_in_turn=False,
        verified_msg_ids=set(),
        quotas=None,
    )
    ex = _DummyExec(ctx)
    urls = [f"https://cdn.example.com/art_{i}.png" for i in range(14)]

    out = await ex._do_send_web_album(urls, caption="Миты")
    assert out["ok"] is True
    assert sent_chunks == [10, 4]
    assert out["albums_sent"] == 2
    assert db.record_chat_visual.await_count == 14

    # ProjectTarget staging (zero crash when no Telegram delivery target in background project!)
    proj_dir = tmp_path / "proj"
    art_dir = proj_dir / "artifacts"
    ws_dir = proj_dir / "ws"
    art_dir.mkdir(parents=True)
    ws_dir.mkdir(parents=True)
    ptarget = ProjectTarget(project_id="job1", artifacts_dir=art_dir, workspace_dir=ws_dir)
    reg = ArtifactRegistry(ptarget)
    ctx_proj = SimpleNamespace(
        chat_id=-1002882360485,
        chat={"allow_nsfw": 0},
        client=None,
        sender=None,
        db=db,
        delivery_reply=55,
        delivery_topic=0,
        thread_id=0,
        msg_id=55,
        turn_album=None,
        output_target=ptarget,
        artifact_registry=reg,
        sent_media_in_turn=False,
        sent_media_caption_in_turn=False,
        verified_msg_ids=set(),
        quotas=None,
    )
    ex_proj = _DummyExec(ctx_proj)
    out_proj = await ex_proj._do_send_web_album(urls[:3], caption="Миты")
    assert out_proj["ok"] is True and out_proj["staged_in_project"] is True and len(out_proj["artifacts"]) == 3


@pytest.mark.asyncio
async def test_v43_assert_media_safe_passes_allow_nsfw_and_prohibited_content_fallback():
    from slavik_bot.llm_safety import LLMSafety
    from slavik_bot.tools import ToolExecutor

    captured = {}

    from slavik_bot.config import Settings

    class _FakeGate:
        async def assert_safe(self, raw, *, mime_hint="", vision_model="", fallback_models=(), chat_id=0, user_id=0, label="", allow_nsfw=False):
            captured["allow_nsfw"] = allow_nsfw
            return {"safe": True, "category": "safe"}

    fake_db = MagicMock()
    fake_db.get_setting = AsyncMock(return_value="")
    ex = object.__new__(ToolExecutor)
    ex.ctx = SimpleNamespace(
        chat_id=-1002882360485,
        sender_id=42,
        chat={"allow_nsfw": 1},
        media_gate=_FakeGate(),
        llm=None,
        db=fake_db,
        settings=Settings(opencode_go_api_key="oc", openrouter_api_key=""),
    )
    await ex._assert_media_safe(b"\x89PNG\r\n\x1a\n" + b"0" * 64, "image/png", label="test")
    assert captured["allow_nsfw"] is True

    # Test llm_safety PROHIBITED_CONTENT -> backup vision fallback instead of blind block
    from collections import OrderedDict
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (180, 90, 120)).save(buf, format="PNG")
    valid_png = buf.getvalue()

    class _FakeSafetyLLM(LLMSafety):
        def __init__(self):
            self._img_safety_cache = OrderedDict()
            self._opencode_429_until = 0.0
            self.settings = Settings(
                google_genai_api_keys=("k1",),
                opencode_go_api_key="oc",
                custom_llm_base_url="",
                custom_llm_api_key="",
                custom_llm_models="",
                openrouter_api_key="",
            )

        def has_google_decisions(self, model: str = "") -> bool:
            return True

        async def decision_evaluate(self, *a, **kw):
            raise RuntimeError("PROHIBITED_CONTENT")

        async def chat_complete(self, messages, **kwargs):
            return {"content": '{"safe": true, "category": "safe", "reason": "anime fanart"}'}

    s_llm = _FakeSafetyLLM()
    verdict = await s_llm.check_image_safety(valid_png, "image/png", allow_nsfw=True)
    assert verdict["safe"] is True and verdict["category"] == "safe"


@pytest.mark.asyncio
async def test_v43_video_studio_tenor_html_og_video_fallback(tmp_path):
    from slavik_bot import video_studio

    fake_mp4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096
    html_body = '<html><head><meta property="og:video" content="https://media.tenor.com/abc123AAAPo/test.mp4"/></head></html>'

    class _FakeSafeResp:
        def __init__(self, url, content, ctype):
            self.url = url
            self.content = content
            self.content_type = ctype
            self.is_success = True
            self.truncated = False

        def text(self):
            return self.content.decode("utf-8", errors="replace")

    async def _fake_safe_get(url, **kwargs):
        if "tenor.com/view/" in url:
            return _FakeSafeResp(url, html_body.encode(), "text/html")
        return _FakeSafeResp(url, fake_mp4, "video/mp4")

    class _FailYDL:
        def __init__(self, opts):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def extract_info(self, url, download=True):
            raise RuntimeError("Unsupported URL")

    with (
        patch.dict("sys.modules", {"yt_dlp": SimpleNamespace(YoutubeDL=_FailYDL)}),
        patch.object(video_studio, "safe_get", AsyncMock(side_effect=_fake_safe_get)),
        patch.object(video_studio, "probe_video_info", AsyncMock(return_value={"duration": 2.4, "width": 498, "height": 280})),
    ):
        res = await video_studio.download_external_media("https://tenor.com/view/mita-dance-12345", cache_dir=tmp_path)
    assert res["ok"] is True
    assert res["backend"] == "html_og_media"
    assert Path(res["path"]).is_file()


# ---------------------------------------------------------------------------
# Wave 3: Art Pipeline v2.3 Journal & Composite Receipt
# ---------------------------------------------------------------------------

def test_v43_art_journal_composite_delivery_spec_and_ref_gaps(tmp_path):
    from slavik_bot import art_journal
    from slavik_bot.art_base import ArtJob
    from slavik_bot.art_run_state import ArtRun

    job = ArtJob(job_id="j42", chat_id=-1, user_id=2, user_name="Embro", raw_request="поправь фон")
    run = ArtRun(
        job=job,
        client=MagicMock(),
        chat={},
        reply_to_msg_id=10,
        direct_prompt="",
        participant_names=[],
        include_sender_avatar=False,
        ref_msg_ids=[],
        ref_media_ids=[],
        extra_ref_paths=[],
        use_prompt_master=True,
    )
    run.gaps = "нет рефа крыши"
    run.review_calls.append({"stage": "draft", "action": "repair", "ms": 420})
    assert len(run.review_calls) == 1

    import hashlib

    comp_bytes = b"COMPOSED_PNG_BYTES_V43"
    comp_sha = hashlib.sha256(comp_bytes).hexdigest()
    run.img_bytes = comp_bytes
    run.sent_id = 777
    run.plan = {"cast": []}
    run.ref_notes_clean = ""
    run.diff_metrics = {}
    run.ref_entries = []
    run.ref_images = []
    run.scene_prompt = "тестовый промпт"
    run.gen_meta = {"actual_model": "gpt-image-2.6", "size": "1024x1536"}
    run.attempts = [
        {
            "attempt_id": "a1",
            "stage": "render",
            "requested_model": "gpt-image-2.6",
            "actual_model": "gpt-image-2.6",
            "started_at": 100.0,
            "finished_at": 112.5,
            "result": {"ok": True, "model": "gpt-image-2.6", "mapping": []},
            "input_manifest": {"slots": [1]},
            "artifact_id": "render_sha",
        },
        {
            "attempt_id": "a2",
            "stage": "composite",
            "requested_model": "local_composite",
            "artifact_id": comp_sha,
        },
    ]
    spec = art_journal.delivery_spec(run, parent=None)
    assert spec.receipt.requested_model == "gpt-image-2.6"
    assert spec.receipt.actual_model == "gpt-image-2.6"
    assert spec.receipt.elapsed_ms == 12500
    assert spec.plan["ref_gaps"] == "нет рефа крыши"


# ---------------------------------------------------------------------------
# Wave 4: StyleCoach 18+, Shazam Close, replace_lessons, NanoGPT Lyria 4, Pricing/Telemetry
# ---------------------------------------------------------------------------

def test_v43_style_coach_18_plus_preserves_fast_model_and_strips_urls():
    from slavik_bot import style_coach as sc

    llm = SimpleNamespace(
        custom_base_url="https://api.ikhdev.net/v1",
        custom_api_key="ck",
        custom_models={"glm-5.3-flash", "deepseek-v4.1-flash-1214"},
        _custom_models_set={"glm-5.3-flash", "deepseek-v4.1-flash-1214"},
    )
    # Fast permissive OpenCode model stays untouched in 18+ chats
    assert sc.pick_style_coach_model(
        "opencode-go/deepseek-v4.1-flash-fast", llm, allow_nsfw=True, helium_ratio=0.5, roll=0.0
    ) == "opencode-go/deepseek-v4.1-flash-fast"
    # Strict Helium model still remaps away in 18+ chats
    picked_strict = sc.pick_style_coach_model(
        "custom/gemini-4-helium", llm, allow_nsfw=True, helium_ratio=0.5, roll=0.0
    )
    assert "helium" not in picked_strict.lower()

    # URLs must not produce "https" overused motif
    motifs = sc.detect_overused_bot_motifs([
        "вот ссылка https://fish.audio/m/111111111111",
        "и ещё https://fish.audio/m/222222222222",
        "держи https://t.me/somechat/333333",
    ])
    assert all("https" not in w and "http" not in w for w, _ in motifs)


@pytest.mark.asyncio
async def test_v43_shazam_closes_http_client_session():
    from slavik_bot import media_identify

    closed = []

    class _FakeSession:
        async def close(self):
            closed.append("session")

    class _FakeHttpClient:
        def __init__(self):
            self._client = _FakeSession()

        async def close(self):
            closed.append("http_client")

    class _FakeShazam:
        def __init__(self):
            self.http_client = _FakeHttpClient()

        async def recognize(self, clip):
            return {"track": {"title": "Song", "subtitle": "Artist"}}

    with (
        patch.dict("sys.modules", {"shazamio": SimpleNamespace(Shazam=_FakeShazam)}),
        patch.object(media_identify, "_extract_audio_clip_sync", return_value=b"RIFF" + b"0" * 4096),
    ):
        res = await media_identify.identify_audio_track(b"fake_media")
    assert res["ok"] is True and res["title"] == "Song"
    assert "http_client" in closed and "session" in closed


@pytest.mark.asyncio
async def test_v43_replace_lessons_allows_self_parent_statement(tmp_path):
    from slavik_bot.db import Database
    from slavik_bot.memory_engine.engine import AuthorityTier, MemoryEngine

    db = Database(tmp_path / "test_lessons.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        r1 = await eng.upsert_memory_item(
            chat_id=0, family="experience", kind="insight",
            statement="Сначала сверяй факты по чату, потом отвечай",
            provenance="inferred", authority_tier=int(AuthorityTier.PEER_ASSERTION), salience=7,
        )
        r2 = await eng.upsert_memory_item(
            chat_id=0, family="experience", kind="insight",
            statement="Не выдумывай прошлые сообщения без проверки поиска",
            provenance="inferred", authority_tier=int(AuthorityTier.PEER_ASSERTION), salience=6,
        )
        rows = await eng.list_active_lessons(chat_id=0, include_global=False, limit=10)
        shown = {int(r["id"]): r for r in rows}

        # Consolidating [r1, r2] into r1's exact phrasing MUST succeed instead of self-dedup rollback!
        await eng.replace_lessons(
            0,
            shown,
            [{
                "parent_version_ids": [int(r1["id"]), int(r2["id"])],
                "statement": "Сначала сверяй факты по чату, потом отвечай",
                "kind": "insight",
                "salience": 8,
            }],
        )
        after = await eng.list_active_lessons(chat_id=0, include_global=False, limit=10)
        assert len(after) == 1
        assert after[0]["statement"] == "Сначала сверяй факты по чату, потом отвечай"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v43_nanogpt_lyria4_offered_generate_and_fallback(tmp_path):
    from slavik_bot import music_studio
    from slavik_bot.config import Settings

    # offered() works with ONLY nanogpt_api_key
    st_ng = Settings(
        db_path=tmp_path / "m.db",
        openrouter_api_key="",
        nanogpt_api_key="test-nanogpt-key",
    )
    assert music_studio.offered(st_ng, {"allow_music": 1}) is True
    assert music_studio.offered(st_ng, {"allow_music": 0}) is False

    fake_mp3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" * 300
    posted = {}

    class _FakeHttpResp:
        status_code = 200
        headers = {"content-type": "audio/mpeg"}
        content = fake_mp3
        text = ""

    class _FakeHttp:
        async def post(self, url, headers=None, json=None, timeout=None):
            posted["url"] = url
            posted["auth"] = (headers or {}).get("Authorization")
            posted["json"] = json
            return _FakeHttpResp()

    usage_calls = []
    fake_llm = SimpleNamespace(
        _http=_FakeHttp(),
        _dispatch_usage=lambda **kw: usage_calls.append(kw),
    )
    studio = music_studio.MusicStudio(st_ng, db=MagicMock(), llm=fake_llm)
    res = await studio.call_lyria_nanogpt(prompt="indie synthwave track about Kubik", model_spec="nanogpt/google/lyria-4")
    assert posted["url"] == "https://api.nano-gpt.com/api/v1/audio/speech"
    assert posted["auth"] == "Bearer test-nanogpt-key"
    assert posted["json"]["model"] == "google/lyria-4"
    assert res["model"] == "nanogpt/google/lyria-4"
    assert res["cost_usd"] == 0.11
    assert res["audio_bytes"] == fake_mp3
    assert usage_calls and usage_calls[-1]["ok"] is True


def test_v43_pricing_and_ttfr_telemetry_anomalies():
    from slavik_bot.pricing import estimate_usage_cost, evaluate_turn_anomalies

    usd_ng, _ = estimate_usage_cost(model="nanogpt/google/lyria-4")
    assert usd_ng == pytest.approx(0.11, abs=1e-5)
    usd_astra, _ = estimate_usage_cost(model="gpt-6.3-astra", input_tokens=1_000_000, output_tokens=0)
    assert usd_astra == pytest.approx(2.0, abs=1e-5)

    # Fast TTFR (3.5s) + slow epilogue (25s total) -> slow_epilogue, NOT slow_turn!
    flags, _, _ = evaluate_turn_anomalies(
        prompt_tokens=2000, cached_tokens=1500, completion_tokens=120,
        total_ms=25_000, ttfr_ms=3_500, llm_rounds=1, tool_calls_count=0,
    )
    assert "slow_turn" not in flags
    assert "slow_epilogue" in flags

    # Tiny backchannel ("пон") or post-queue dedup does not raise false direct_silent_opt_out
    flags_tiny, _, _ = evaluate_turn_anomalies(
        prompt_tokens=1000, cached_tokens=800, completion_tokens=5,
        trigger_kind="direct", suppressed_reason="silent_opt_out", trigger_text_len=3,
    )
    assert "direct_silent_opt_out" not in flags_tiny

    flags_q, _, _ = evaluate_turn_anomalies(
        prompt_tokens=1000, cached_tokens=800, completion_tokens=5,
        trigger_kind="direct", suppressed_reason="silent_opt_out", queue_wait_ms=9000, trigger_text_len=30,
    )
    assert "direct_silent_opt_out" not in flags_q


@pytest.mark.asyncio
async def test_v43_voice_provenance_recorded_and_recalled_in_artifact_history(tmp_path):
    from slavik_bot.db import Database
    from slavik_bot.memory_engine.engine import MemoryEngine
    from slavik_bot.tool_domains.memory_agency import handle_memory_tool

    db = Database(tmp_path / "test_vp.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        cid = -100123456
        voices = [
            {"provider": "fish", "voice_id": "abc123def456", "requested_voice": "Тостер", "model": "s3-pro-free", "url": "https://fish.audio/m/abc123def456"},
        ]
        await eng.record_artifact_version(
            chat_id=cid,
            artifact_key="dub_scene",
            file_path="/workspace/dub_scene.ogg",
            msg_id=88100,
            meta={"filename": "dub_scene.ogg", "media_type": "voice", "bytes": 12345, "owner_only": False, "voices_used": voices},
        )

        ctx = SimpleNamespace(
            chat_id=cid,
            db=db,
            memory_engine=eng,
            is_owner=True,
            reply_to_id=88100,
            settings=SimpleNamespace(bot_name="Славик"),
        )
        ex = SimpleNamespace(ctx=ctx)
        raw = await handle_memory_tool(
            ex,
            "recall",
            {"lane": "artifact_history", "msg_id": 88100},
            wrap_untrusted=lambda label, body: body,
        )
        assert "abc123def456" in raw
        assert "https://fish.audio/m/abc123def456" in raw
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# Wave 5: Multi-Model NanoGPT Music Studio (ACE-Step, Yue2, MiniMax Cover, Lyria 3.5) + 3-song limit
# ---------------------------------------------------------------------------

def test_v43_music_helpers_time_range_key_scale_aliases_and_pricing():
    from slavik_bot import dm_bridge, music_studio, pricing

    assert music_studio.normalize_music_model_spec("auto") == ""
    assert music_studio.normalize_music_model_spec("ace-step") == "nanogpt/ACE-Step-v1.5-XL-Turbo"
    assert music_studio.normalize_music_model_spec("yue2") == "nanogpt/yue2-3b/music-to-music"
    assert music_studio.normalize_music_model_spec("minimax-cover") == "nanogpt/minimax/music-cover"
    assert music_studio.normalize_music_model_spec("minimax-3") == "nanogpt/minimax/music-3"
    assert music_studio.normalize_music_model_spec("lyria-3.5") == "nanogpt/google/lyria-3.5"
    assert music_studio.normalize_music_model_spec("lyria-4") == "nanogpt/google/lyria-4"

    assert music_studio.parse_time_range_sec("1:15 - 1:45") == (75.0, 105.0)
    assert music_studio.parse_time_range_sec("30..55") == (30.0, 55.0)
    assert music_studio.parse_time_range_sec("-15 - 0.5") == (-15.0, 0.5)
    t0, t1 = music_studio.parse_time_range_sec("0:40", track_dur=120.0)
    assert t0 == 40.0 and t1 == 55.0

    assert music_studio._normalize_key_scale("d minor") == "D minor"
    assert music_studio._normalize_key_scale("F# мин") == "F# minor"
    assert music_studio._normalize_key_scale("Bb major") == "Bb major"
    assert music_studio._normalize_key_scale("invalid") == ""

    assert dm_bridge.DM_DEFAULT_BASE_MUSIC == 3
    for m_id, expected_usd in (
        ("nanogpt/ACE-Step-v1.5-XL-Turbo", 0.005),
        ("nanogpt/yue2-3b/music-to-music", 0.15),
        ("nanogpt/minimax/music-cover", 0.15),
        ("nanogpt/minimax/music-3", 0.15),
    ):
        usd, _ = pricing.estimate_usage_cost(model=m_id)
        assert usd == pytest.approx(expected_usd, abs=1e-6)
    assert "generate_music" in pricing._HEAVY_LATENCY_TOOLS


@pytest.mark.asyncio
async def test_v43_nanogpt_music_cover_edit_models_and_steps_guard(tmp_path, monkeypatch):
    import subprocess
    from slavik_bot import music_studio
    from slavik_bot.config import Settings

    ref_mp3 = tmp_path / "ref.mp3"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4.0",
            "-ar", "48000", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(ref_mp3),
        ],
        check=True,
    )
    fake_out_mp3 = ref_mp3.read_bytes()

    captured_posts: list[tuple[str, dict]] = []
    poll_state = {"calls": 0}

    class _FakeResp:
        def __init__(self, status_code: int, body=None, content: bytes = b"", ctype: str = "application/json"):
            self.status_code = status_code
            self._body = body
            self.content = content if content else (json.dumps(body).encode() if body is not None else b"")
            self.text = self.content.decode("utf-8", errors="replace") if ctype == "application/json" else ""
            self.headers = {"content-type": ctype}

        def json(self):
            return self._body

    class _FakeHttp:
        async def post(self, url, headers=None, json=None, timeout=None):
            captured_posts.append((url, json or {}))
            poll_state["calls"] = 0
            return _FakeResp(202, {
                "status": "pending",
                "runId": "run_test_123",
                "model": (json or {}).get("model", ""),
                "cost": 0.00495,
                "paymentSource": "USD",
                "isApiRequest": True,
            })

        async def get(self, url, headers=None, params=None, timeout=None):
            if "/tts/status" in url:
                poll_state["calls"] += 1
                if poll_state["calls"] == 1:
                    return _FakeResp(200, {"status": "processing", "runId": "run_test_123"})
                return _FakeResp(200, {
                    "status": "completed",
                    "runId": "run_test_123",
                    "cost": 0.00495,
                    "audioUrl": "https://cdn.example.com/done.mp3",
                })
            return _FakeResp(200, content=fake_out_mp3, ctype="audio/mpeg")

    st = Settings(db_path=tmp_path / "m2.db", nanogpt_api_key="ng-test-key", openrouter_api_key="")
    usage_calls: list[dict] = []
    llm = SimpleNamespace(_http=_FakeHttp(), _dispatch_usage=lambda **kw: usage_calls.append(kw))
    studio = music_studio.MusicStudio(st, db=MagicMock(), llm=llm)

    monkeypatch.setattr(studio, "_upload_ephemeral_file", AsyncMock(return_value="https://tmpfile.link/dl/ref.mp3"))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    # 1. ACE-Step cover enforces steps >= 10 even if caller passes steps=8!
    res_cov = await studio.call_nanogpt_music(
        model_spec="nanogpt/ACE-Step-v1.5-XL-Turbo",
        action="cover",
        prompt="heavy metal cover",
        raw_prompt="heavy metal cover",
        lyrics="[Chorus]\nСтальной рифф и огонь в ночи",
        language="ru",
        bpm=148,
        musical_key="E minor",
        time_signature=4,
        strength=0.72,
        steps=8,
        seed=42,
        ref_audio_path=ref_mp3,
        ref_audio_dur=40.0,
    )
    assert res_cov["audio_bytes"] == fake_out_mp3
    assert res_cov["cost_usd"] == pytest.approx(0.00495, abs=1e-6)
    url_cov, p_cov = captured_posts[-1]
    assert url_cov == "https://api.nano-gpt.com/api/tts"
    assert p_cov["model"] == "ACE-Step-v1.5-XL-Turbo"
    assert p_cov["music_mode"] == "cover"
    assert p_cov["audio_url"] == "https://tmpfile.link/dl/ref.mp3"
    assert p_cov["steps"] == 10  # clamped up from 8 to prevent TTS_INVALID_STEPS!
    assert p_cov["strength"] == 0.72
    assert p_cov["bpm"] == 148
    assert p_cov["key_scale"] == "E minor"
    assert p_cov["time_signature"] == 4
    assert p_cov["vocal_language"] == "ru"
    assert p_cov["seed"] == 42
    assert "Стальной рифф" in p_cov["lyrics"]

    # 2. ACE-Step repaint (inpaint) + extend + prepend
    await studio.call_nanogpt_music(
        model_spec="nanogpt/ACE-Step-v1.5-XL-Turbo",
        action="edit",
        edit_kind="inpaint",
        raw_prompt="guitar solo",
        time_range="0:30 - 0:55",
        ref_audio_path=ref_mp3,
        ref_audio_dur=120.0,
    )
    p_rep = captured_posts[-1][1]
    assert p_rep["music_mode"] == "repaint"
    assert p_rep["repainting_start"] == 30.0 and p_rep["repainting_end"] == 55.0

    await studio.call_nanogpt_music(
        model_spec="nanogpt/ACE-Step-v1.5-XL-Turbo",
        action="edit",
        edit_kind="extend",
        raw_prompt="epic outro",
        duration_sec=30,
        ref_audio_path=ref_mp3,
        ref_audio_dur=90.0,
    )
    p_ext = captured_posts[-1][1]
    assert p_ext["music_mode"] == "extend"
    assert p_ext["repainting_start"] == 90.0 and p_ext["repainting_end"] == 120.0

    await studio.call_nanogpt_music(
        model_spec="nanogpt/ACE-Step-v1.5-XL-Turbo",
        action="edit",
        edit_kind="prepend",
        raw_prompt="cinematic piano intro",
        duration_sec=20,
        ref_audio_path=ref_mp3,
        ref_audio_dur=90.0,
    )
    p_pre = captured_posts[-1][1]
    assert p_pre["music_mode"] == "extend"
    assert p_pre["repainting_start"] == -20.0 and p_pre["repainting_end"] == 0.5

    # 3. Yue2 requires lyrics; passes `audio` + `style` + `lyrics`
    with pytest.raises(ValueError, match="lyrics"):
        await studio.call_nanogpt_music(
            model_spec="nanogpt/yue2-3b/music-to-music",
            action="cover",
            raw_prompt="rock ballad",
            lyrics="",
            ref_audio_path=ref_mp3,
        )
    await studio.call_nanogpt_music(
        model_spec="nanogpt/yue2-3b/music-to-music",
        action="cover",
        raw_prompt="Russian rock vocal cover",
        lyrics="[verse]\nНовая строка поверх мелодии",
        ref_audio_path=ref_mp3,
    )
    p_y2 = captured_posts[-1][1]
    assert p_y2["model"] == "yue2-3b/music-to-music"
    assert p_y2["audio"] == "https://tmpfile.link/dl/ref.mp3"
    assert p_y2["style"] == "Russian rock vocal cover"
    assert "Новая строка" in p_y2["lyrics"]

    # 4. MiniMax cover uses `audio` (not `audio_url`)
    await studio.call_nanogpt_music(
        model_spec="nanogpt/minimax/music-cover",
        action="cover",
        raw_prompt="bossa nova acoustic cover",
        ref_audio_path=ref_mp3,
    )
    p_mm = captured_posts[-1][1]
    assert p_mm["model"] == "minimax/music-cover"
    assert p_mm["audio"] == "https://tmpfile.link/dl/ref.mp3"
    assert "audio_url" not in p_mm

    # 5. Google Lyria 3.5 image_to_music passes `image_url` to /api/tts
    await studio.call_nanogpt_music(
        model_spec="nanogpt/google/lyria-3.5",
        action="generate",
        raw_prompt="cyberpunk neon rain soundtrack",
        ref_image_url="https://cdn.example.com/neon.jpg",
    )
    p_35 = captured_posts[-1][1]
    assert p_35["model"] == "google/lyria-3.5"
    assert p_35["image_url"] == "https://cdn.example.com/neon.jpg"


@pytest.mark.asyncio
async def test_v43_music_studio_auto_routing_image_cover_and_edit_chain(tmp_path, monkeypatch):
    import subprocess
    from slavik_bot import music_studio, netguard
    from slavik_bot.config import Settings
    from slavik_bot.db import Database
    from slavik_bot.tools import ToolContext, ToolExecutor

    mp3_path = tmp_path / "song.mp3"
    subprocess.run(
        [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=4.0",
            "-ar", "48000", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(mp3_path),
        ],
        check=True,
    )
    mp3_bytes = mp3_path.read_bytes()

    db = Database(tmp_path / "auto_route.db")
    await db.connect()
    try:
        cid = -100555432
        await db.upsert_chat(cid, "Studio Auto Route", "supergroup")
        chat = await db.get_chat(cid)
        assert int(chat["user_daily_music_limit"]) == 3

        settings = Settings(db_path=tmp_path / "auto_route.db", nanogpt_api_key="ng-key", openrouter_api_key="")
        llm = SimpleNamespace(_http=None, _dispatch_usage=lambda **kw: None)
        studio = music_studio.MusicStudio(settings, db, llm)

        routed_calls: list[dict] = []

        async def _fake_ng_music(**kw):
            routed_calls.append(kw)
            return {
                "audio_bytes": mp3_bytes,
                "song_plan": f"# Track {len(routed_calls)}",
                "reasoning_details": [],
                "model": kw["model_spec"],
                "latency_ms": 1200,
                "cost_usd": 0.005,
                "usage": {"provider": "nanogpt"},
                "finish_reason": "stop",
            }

        monkeypatch.setattr(studio, "call_nanogpt_music", _fake_ng_music)
        monkeypatch.setattr(netguard, "assert_public_url", AsyncMock())

        class _FakeSender:
            async def send_file_safe(self, *a, **kw):
                return 7000 + len(routed_calls)

        class _FakeClient:
            async def get_me(self):
                return SimpleNamespace(id=6783932220, username="slavik_sweet")

        tc = ToolContext(
            client=_FakeClient(), db=db, llm=llm, memory=None, quotas=None, sender=_FakeSender(),
            art=None, fish=None, sandbox=None, settings=settings, music=studio,
            chat=chat, chat_id=cid, msg_id=10, sender_id=1529155574, sender_name="Embro",
        )
        ex = ToolExecutor(tc)

        # 1. Image ref with model='auto' -> auto-routes to nanogpt/google/lyria-3.5!
        r1 = json.loads(await ex.execute("generate_music", {
            "action": "generate",
            "prompt": "ambient neon night",
            "ref_image_url": "https://cdn.example.com/art.png",
        }))
        assert r1["ok"] is True
        assert r1["model"] == "nanogpt/google/lyria-3.5"
        assert r1["editable_next_turn"] is True
        assert routed_calls[-1]["ref_image_url"] == "https://cdn.example.com/art.png"

        # 2. Edit prior NanoGPT track (no thought_signature) -> auto-routes to ACE-Step!
        r2 = json.loads(await ex.execute("generate_music", {
            "action": "edit",
            "track_id": r1["track_id"],
            "edit_kind": "extend",
            "duration_sec": 25,
            "prompt": "epic synth outro",
        }))
        assert r2["ok"] is True
        assert r2["model"] == "nanogpt/ACE-Step-v1.5-XL-Turbo"
        assert r2["parent_track_id"] == r1["track_id"]
        assert routed_calls[-1]["ref_audio_path"].is_file()

        # 3. Cover via ref_url (mocked download_external_media) -> auto-routes to ACE-Step!
        from slavik_bot import video_studio
        monkeypatch.setattr(
            video_studio,
            "download_external_media",
            AsyncMock(return_value={"ok": True, "path": str(mp3_path), "title": "Original Hit"}),
        )
        r3 = json.loads(await ex.execute("generate_music", {
            "action": "cover",
            "ref_url": "https://youtu.be/dQw4w9WgXcQ",
            "prompt": "1980s synthwave cover",
            "strength": 0.65,
        }))
        assert r3["ok"] is True
        assert r3["model"] == "nanogpt/ACE-Step-v1.5-XL-Turbo"
        assert "Original Hit" in r3["ref_summary"]
    finally:
        await db.close()
