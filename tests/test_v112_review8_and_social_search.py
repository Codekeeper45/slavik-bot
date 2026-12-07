"""v11.2 tests: Antigravity Review #8 fixes + Raxel_bot social media search & extraction + persistent web search."""
from __future__ import annotations

import json
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.link_digest import fetch_link_content
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.memory_engine.local_dense import LocalStaticDenseIndex
from slavik_bot.netguard import SafeResponse
from slavik_bot.quotas import QuotaDecision, QuotaManager, format_quota_denial_reason
from slavik_bot.social_media import (
    SocialMediaItem,
    SocialPostResult,
    canonicalize_instagram_url,
    canonicalize_tiktok_url,
    canonicalize_x_url,
    detect_social_platform,
    extract_x_post,
    is_instagram_media_host,
    parse_fxtwitter_json,
    parse_instagram_embed_html,
    parse_x_syndication_json,
    resolve_platform_domains,
    social_download_headers,
)
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.primitives import exec_read_skill, run_chat_sql_sync
from slavik_bot.tools import ToolContext, ToolExecutor

CID = -10099112


# ==============================================================================
# 1. System 1 recall_ms optimizations (vectorized batch max, warmup, cold dense)
# ==============================================================================

def test_local_dense_batch_max_matches_sequential():
    idx = LocalStaticDenseIndex()
    rows = [
        (1, "DeepSeek V4 релиз и слухи про V5"),
        (2, "Нявка заказала портрет на пьедестале"),
        (3, "Китай представил робособаку с гранатомётом"),
    ]
    idx.build_chat_matrix(CID, 1, rows)
    queries = ["DeepSeek релиз", "пьедестал арт", "кембрийский трилобит сланец"]
    batch_scores = idx.score_chat_batch_max([CID], queries)
    assert len(batch_scores) == len(queries)
    for q, bs in zip(queries, batch_scores):
        seq = idx.score_chat(CID, q, top_k=1)
        expected = seq[0][1] if seq else 0.0
        assert abs(bs - expected) < 1e-4
    # Second call reuses cached probe matrix
    assert tuple(queries) in idx._probe_mat_cache
    assert idx.score_chat_batch_max([CID], queries) == batch_scores


@pytest.mark.asyncio
async def test_memory_engine_warmup_nonblocking_cold_and_fences(tmp_path: Path):
    db = Database(tmp_path / "mem_v112.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        # Seed 65 active memories to exercise >=60 live-corpus fast paths
        now = time.time()
        for i in range(65):
            await eng.upsert_memory_item(
                chat_id=CID,
                family="atomic",
                kind="fact",
                statement=f"Участник_{i} обожает факторку и играет в мафию раунд {i}",
                subject_user_id=1000 + (i % 5),
                salience=6,
                authored_at=now - (70 - i),
            )

        # 1. Cold live turn (dry_run=False, mode_override=None, _prefer_bg_cold_dense=True) must NOT block on dense build
        eng._prefer_bg_cold_dense = True
        eng.local_dense.invalidate_chat(CID)
        res_cold = await eng.recall_system1(
            chat_id=CID, query="кто играет в мафию?", sender_id=1001, dry_run=False
        )
        assert res_cold.timed_out is False
        assert res_cold.elapsed_ms < 250.0

        # Wait briefly for any scheduled bg task, then run explicit startup warmup
        warmed = await eng.warm_active_chats(limit=4)
        assert warmed >= 1
        assert eng.local_dense.get_cached(CID) is not None

        # 2. Warm run should be fast and never time out
        res_warm = await eng.recall_system1(
            chat_id=CID, query="кто играет в мафию?", sender_id=1001, dry_run=False
        )
        assert res_warm.timed_out is False
        assert res_warm.elapsed_ms < 120.0

        # 3. Erasure fence fast-path must STILL strictly enforce fences when one is recorded!
        await eng.forget_user(chat_id=CID, user_id=1001)
        em_after = await eng._load_eligible_items_map(CID)
        assert all(int(r["subject_user_id"]) != 1001 for r in em_after.values())
    finally:
        await db.close()


# ==============================================================================
# 2. context_ai_recon_retry fix (no 2x token burn / killing good autonomous jokes)
# ==============================================================================

def test_context_ai_protocol_passes_forwarded_and_banter_but_catches_fact_guesses():
    chk = SlavikUserbot._context_ai_check_missing
    # Backwards-compatible contract (trigger_text=""): bare factual guess still nudges
    assert "ПРОТОКОЛ" in chk("context_ai", "Это же Opus", set(), already_retried=False, last_step=False)
    # Forwarded channel news + witty quip passes immediately on round 1!
    fwd = "[переслано из канала «Провод», от 07.12 12:55] Лол, чел навайбкодил целую ОС на Rust"
    assert chk(
        "context_ai",
        "ОС навайбил, агента внутрь посадил. Теперь агент сам себе скажет: я навайбил, ты разгребаешь",
        set(),
        already_retried=False,
        last_step=False,
        trigger_text=fwd,
    ) == ""
    # Normal live chat banter passes on round 1!
    assert chk(
        "context_ai",
        "У нас уже прелюдия к боям, осталось найти судью",
        set(),
        already_retried=False,
        last_step=False,
        trigger_text="Бля если устроить бои 2 нейронок в этом чате, акки тут забанят?",
    ) == ""
    # Explicit ungrounded factual claim even with trigger_text still gets checked
    assert "ПРОТОКОЛ" in chk(
        "context_ai",
        "Это же Opus 5.5, официально вышла версия 5.5 вчера",
        set(),
        already_retried=False,
        last_step=False,
        trigger_text="что это за модель на скрине?",
    )


# ==============================================================================
# 3. Quota denial reason never blank when silent_on_limit=1 (#2578)
# ==============================================================================

@pytest.mark.asyncio
async def test_quota_art_denial_reason_never_blank_in_silent_chat(tmp_path: Path):
    db = Database(tmp_path / "q_v112.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Toster Silent Test", "supergroup")
        await db.update_chat(
            CID,
            enabled=1,
            daily_art_limit=10,
            user_daily_art_limit=1,
            art_cooldown_sec=30,
            silent_on_limit=1,
            strict_hard_limits=1,
        )
        qm = QuotaManager(db, owner_id=999999)
        q1 = await qm.check_and_consume(CID, 202195723, kind="art", is_dm=False)
        assert q1.allowed is True
        # Second art hits cooldown first (silent_on_limit=1 -> warning_text is empty, detail is populated!)
        q_cd = await qm.check_and_consume(CID, 202195723, kind="art", is_dm=False)
        assert q_cd.allowed is False
        assert q_cd.warning_text == ""
        cd_reason = format_quota_denial_reason(q_cd)
        assert "кулдаун" in cd_reason.lower()
        # Skip cooldown -> hits user_daily_art_limit (1/1)
        q_lim = await qm.check_and_consume(CID, 202195723, kind="art", is_dm=False, skip_cooldown=True)
        assert q_lim.allowed is False
        assert q_lim.warning_text == ""
        lim_reason = format_quota_denial_reason(q_lim)
        assert "лимит" in lim_reason.lower() and "1/1" in lim_reason
        # Fallback helper on bare QuotaDecision with empty warning_text and detail
        assert "лимит" in format_quota_denial_reason(QuotaDecision(allowed=False, reason="chat_daily_art_limit")).lower()
    finally:
        await db.close()


# ==============================================================================
# 4. read_skill(include_api_help=["send_file"]) priority & chat_sql REGEXP/hint
# ==============================================================================

def test_read_skill_exact_api_help_priority():
    out = exec_read_skill(include_api_help=["send_file"])
    lines = [ln.strip() for ln in out.splitlines() if ln.strip() and not ln.startswith("═")]
    assert lines, out
    assert lines[0].startswith("send_file("), f"Expected send_file first, got: {lines[0]}"


@pytest.mark.asyncio
async def test_chat_sql_cyrillic_regexp_and_column_error_hint(tmp_path: Path):
    db_path = tmp_path / "sql_v112.db"
    db = Database(db_path)
    await db.connect()
    try:
        now = time.time()
        await db.save_message(CID, 1, 10, "Алекс", "alex", None, "Звучит круто, реализация ПИЗДЕЦ", ts=now - 10)
        await db.save_message(CID, 2, 10, "Алекс", "alex", None, "Просто обычный текст", ts=now - 5)
        await db.save_message(CID, 3, 20, "Боб", "bob", None, "Хуйня какая-то", ts=now - 2)
    finally:
        await db.close()

    res = run_chat_sql_sync(
        db_path,
        CID,
        "SELECT sender_name, COUNT(*) AS n FROM chat_messages WHERE text REGEXP 'пизд|хуй' GROUP BY sender_name ORDER BY sender_name",
    )
    assert res["ok"] is True
    assert res["rows"] == [{"sender_name": "Алекс", "n": 1}, {"sender_name": "Боб", "n": 1}]

    # Helpful column & REGEXP hint on `no such column: lower`
    bad = run_chat_sql_sync(db_path, CID, "SELECT * FROM chat_messages WHERE lower LIKE '%тест%'")
    assert bad["ok"] is False
    assert "Доступные колонки chat_messages" in bad["error"]
    assert "REGEXP" in bad["error"]


# ==============================================================================
# 5. generate_art sender in participant_names ack fix (#2561)
# ==============================================================================

@pytest.mark.asyncio
async def test_generate_art_sender_in_participant_names_planned_refs(tmp_path: Path):
    db = Database(tmp_path / "art_ack.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Art Ack Test", "supergroup")
        await db.update_chat(CID, enabled=1, allow_art=1)
        chat = await db.get_chat(CID)

        class _FakeArt:
            def get_active_jobs(self, cid):
                return []

            async def resolve_participant_in_chat(self, client, cid, pn):
                if "нявк" in pn.lower():
                    return (555, "Нявка", "nyawka")
                return None

            def spawn_background_art(self, **kw):
                self.last_kw = kw
                return types.SimpleNamespace(job_id="abc12345")

        fake_art = _FakeArt()
        ctx = ToolContext(
            client=types.SimpleNamespace(),
            db=db,
            llm=types.SimpleNamespace(),
            memory=types.SimpleNamespace(),
            quotas=QuotaManager(db, owner_id=999),
            sender=types.SimpleNamespace(),
            art=fake_art,
            fish=types.SimpleNamespace(),
            sandbox=types.SimpleNamespace(),
            settings=Settings(),
            chat=chat,
            chat_id=CID,
            msg_id=100,
            sender_id=555,
            sender_name="Нявка",
            sender_username="nyawka",
            is_dm=False,
        )
        ex = ToolExecutor(ctx)
        out = await ex.execute(
            "generate_art",
            {
                "prompt": "Портрет Нявки на пьедестале",
                "participant_names": ["Нявка"],
                "include_sender_avatar": False,
            },
        )
        assert "аватар Нявка" in out
        assert "Рефов нет" not in out
    finally:
        await db.close()


# ==============================================================================
# 6. Raxel_bot Social Media Extractors (Instagram, X/Twitter, TikTok)
# ==============================================================================

def test_social_url_canonicalizers_and_headers():
    assert canonicalize_instagram_url("https://www.instagram.com/p/C8xAbCdEf12/?igsh=abc") == (
        "https://www.instagram.com/p/C8xAbCdEf12/", "p", "C8xAbCdEf12"
    )
    assert canonicalize_instagram_url("https://ddinstagram.com/user123/reels/C8xAbCdEf12/") == (
        "https://www.instagram.com/reel/C8xAbCdEf12/", "reel", "C8xAbCdEf12"
    )
    assert canonicalize_x_url("https://twitter.com/DeepSeek_AI/status/1899999999999999999?s=20") == (
        "https://x.com/DeepSeek_AI/status/1899999999999999999", "DeepSeek_AI", "1899999999999999999"
    )
    assert canonicalize_x_url("https://x.com/i/web/status/1899999999999999999") == (
        "https://x.com/i/status/1899999999999999999", "i", "1899999999999999999"
    )
    assert canonicalize_tiktok_url("https://www.tiktok.com/@creator/video/7400000000000000001?is_from_webapp=1") == (
        "https://www.tiktok.com/@creator/video/7400000000000000001"
    )
    assert detect_social_platform("https://x.com/foo/status/123456789") == "x"
    assert detect_social_platform("https://instagram.com/reel/AbCdE123/") == "instagram"
    assert detect_social_platform("https://example.com/blog") is None
    assert resolve_platform_domains("x") == ["x.com", "twitter.com"]
    assert resolve_platform_domains("instagram") == ["instagram.com"]
    assert is_instagram_media_host("https://scontent.cdninstagram.com/v/t51/pic.jpg") is True
    assert is_instagram_media_host("https://evil.example.com/pic.jpg") is False
    assert social_download_headers("https://scontent.cdninstagram.com/a.jpg")["Referer"] == "https://www.instagram.com/"
    assert social_download_headers("https://pbs.twimg.com/media/abc.jpg")["Referer"] == "https://x.com/"


def test_parse_instagram_embed_carousel_and_html_fallback():
    # 1. PolarisEmbedSimple contextJSON carousel + evil host rejection
    ctx_payload = {
        "context": {
            "media": {
                "owner": {"username": "art_creator", "full_name": "Art Creator"},
                "edge_media_to_caption": {"edges": [{"node": {"text": "Новый арт в карусели #anime"}}]},
                "edge_liked_by": {"count": 4200},
                "edge_sidecar_to_children": {
                    "edges": [
                        {"node": {"is_video": False, "display_url": "https://scontent-arn2-1.cdninstagram.com/slide1.jpg"}},
                        {"node": {"is_video": False, "display_url": "https://scontent-arn2-1.cdninstagram.com/slide2.jpg"}},
                        {"node": {"is_video": False, "display_url": "https://evil.attacker.invalid/ssrf.jpg"}},
                    ]
                },
            }
        }
    }
    encoded = json.dumps(json.dumps(ctx_payload))
    html = f'<html><script>var x = {{"contextJSON": {encoded}}};</script></html>'
    res = parse_instagram_embed_html(html, "https://www.instagram.com/p/AbCdE123/")
    assert res.ok is True
    assert res.author_handle == "art_creator"
    assert "Новый арт" in res.text
    assert res.stats["likes"] == 4200
    assert res.image_urls == [
        "https://scontent-arn2-1.cdninstagram.com/slide1.jpg",
        "https://scontent-arn2-1.cdninstagram.com/slide2.jpg",
    ]

    # 2. Server-rendered HTML EmbeddedMediaImage fallback
    html2 = (
        '<span class="UsernameText">photo_studio</span>'
        '<img class="EmbeddedMediaImage" src="https://scontent.fbcdn.net/photo_only.jpg?a=1&amp;b=2" />'
        '<div class="Caption"><a class="CaptionUsername">photo_studio</a>Привет из студии!<div class="CaptionComments">more</div></div>'
    )
    res2 = parse_instagram_embed_html(html2, "https://www.instagram.com/p/ZyXwV987/")
    assert res2.ok is True
    assert res2.author_handle == "photo_studio"
    assert "Привет из студии!" in res2.text
    assert res2.image_urls == ["https://scontent.fbcdn.net/photo_only.jpg?a=1&b=2"]


def test_parse_fxtwitter_and_x_syndication_json():
    fx = {
        "code": 200,
        "tweet": {
            "url": "https://x.com/deepseek_ai/status/1900000000000000001",
            "text": "Introducing DeepSeek V4.1 preview weights on HuggingFace!",
            "created_at": "Mon Dec 07 10:00:00 +0000 2026",
            "author": {"name": "DeepSeek", "screen_name": "deepseek_ai"},
            "likes": 12345,
            "retweets": 2345,
            "media": {
                "photos": [
                    {"url": "https://pbs.twimg.com/media/bench1.jpg", "width": 1200, "height": 800},
                    {"url": "https://pbs.twimg.com/media/bench2.png", "width": 1200, "height": 800},
                ]
            },
            "quote": {"text": "Earlier benchmark thread", "author": {"screen_name": "researcher"}},
        },
    }
    res = parse_fxtwitter_json(fx, "https://x.com/deepseek_ai/status/1900000000000000001")
    assert res.ok is True
    assert res.author_handle == "deepseek_ai"
    assert "V4.1" in res.text
    assert res.quoted_author == "researcher"
    assert res.image_urls == [
        "https://pbs.twimg.com/media/bench1.jpg",
        "https://pbs.twimg.com/media/bench2.png",
    ]

    syn = {
        "text": "Fallback syndication tweet text",
        "user": {"name": "Alice", "screen_name": "alice_dev"},
        "favorite_count": 77,
        "mediaDetails": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/syn1.jpg"}],
    }
    res_s = parse_x_syndication_json(syn, "https://x.com/alice_dev/status/1900000000000000002")
    assert res_s.ok is True
    assert res_s.author_handle == "alice_dev"
    assert res_s.image_urls == ["https://pbs.twimg.com/media/syn1.jpg"]


@pytest.mark.asyncio
async def test_extract_x_post_falls_back_to_syndication():
    calls = []

    async def _fake_safe_get(url, **kw):
        calls.append(url)
        if "api.fxtwitter.com" in url:
            return SafeResponse(url=url, status_code=503, headers={}, content=b"unavailable", truncated=False)
        body = json.dumps({
            "text": "Tweet from syndication fallback",
            "user": {"name": "Bob", "screen_name": "bob"},
            "mediaDetails": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/fb1.jpg"}],
        }).encode("utf-8")
        return SafeResponse(url=url, status_code=200, headers={"content-type": "application/json"}, content=body, truncated=False)

    with patch("slavik_bot.social_media.safe_get", side_effect=_fake_safe_get):
        res = await extract_x_post("https://x.com/bob/status/1900000000000000099")
    assert res.ok is True
    assert res.backend == "x_syndication"
    assert res.image_urls == ["https://pbs.twimg.com/media/fb1.jpg"]
    assert len(calls) == 2


# ==============================================================================
# 7. Wired web_search / web_image_search / fetch_url / link_digest + persistence
# ==============================================================================

@pytest.mark.asyncio
async def test_web_search_platform_enrichment_and_persistent_nudge(tmp_path: Path):
    db = Database(tmp_path / "web_v112.db")
    await db.connect()
    try:
        await db.upsert_chat(CID, "Web Test", "supergroup")
        chat = await db.get_chat(CID)
        settings = Settings(tavily_api_key="tvly-test-key")
        ctx = ToolContext(
            client=types.SimpleNamespace(),
            db=db,
            llm=types.SimpleNamespace(),
            memory=types.SimpleNamespace(),
            quotas=QuotaManager(db, owner_id=999),
            sender=types.SimpleNamespace(),
            art=types.SimpleNamespace(),
            fish=types.SimpleNamespace(),
            sandbox=types.SimpleNamespace(),
            settings=settings,
            chat=chat,
            chat_id=CID,
            msg_id=10,
            sender_id=123,
            sender_name="Tester",
            sender_username="tester",
            is_dm=False,
        )
        ex = ToolExecutor(ctx)

        captured_payloads: list[dict] = []

        async def _fake_tavily_post(ep, payload, *, timeout=45.0):
            captured_payloads.append(dict(payload))
            if "empty_topic" in payload.get("query", ""):
                return {"answer": "", "results": [], "images": []}
            return {
                "answer": "",
                "results": [
                    {
                        "title": "DeepSeek tweet",
                        "url": "https://x.com/deepseek_ai/status/1900000000000000001",
                        "content": "snippet",
                        "score": 0.9,
                    }
                ],
                "images": [],
            }

        fake_post = SocialPostResult(
            ok=True,
            platform="x",
            canonical_url="https://x.com/deepseek_ai/status/1900000000000000001",
            author="DeepSeek",
            author_handle="deepseek_ai",
            text="Full enriched tweet about DeepSeek V4.1 Pro release!",
            stats={"likes": 9001},
            media=[SocialMediaItem(url="https://pbs.twimg.com/media/v41.jpg", kind="photo")],
            backend="fxtwitter",
        )

        with patch.object(ex, "_tavily_post", side_effect=_fake_tavily_post), patch(
            "slavik_bot.tool_domains.web_suite.enrich_social_urls",
            new=AsyncMock(return_value=[fake_post]),
        ), patch(
            "slavik_bot.tool_domains.web_suite.extract_social_post",
            new=AsyncMock(return_value=fake_post),
        ):
            # 1. platform="x" sets include_domains=["x.com", "twitter.com"] & enriches tweets + images
            out_x = await ex.execute("web_search", {"query": "DeepSeek V4.1", "platform": "x"})
            assert captured_payloads[-1]["include_domains"] == ["x.com", "twitter.com"]
            assert "РАСКРЫТЫЕ ПОСТЫ ИЗ СОЦСЕТЕЙ" in out_x
            assert "Full enriched tweet about DeepSeek V4.1 Pro release!" in out_x
            assert "https://pbs.twimg.com/media/v41.jpg" in out_x

            # 2. Sparse/empty search gives encouraging persistent hint, NOT surrender!
            out_empty = await ex.execute("web_search", {"query": "empty_topic_xyz"})
            assert "НЕ сдавайся" in out_empty
            assert "platform='x'" in out_empty

            # 3. Search #3 does NOT hit premature anti-loop stop (budget raised to 10!)
            out_3 = await ex.execute("web_search", {"query": "DeepSeek V5 roadmap"})
            assert "Выполнено 3/6" not in out_3

            # 4. web_image_search(source="x") returns direct social image URLs
            out_img = await ex.execute("web_image_search", {"query": "DeepSeek chart", "source": "x"})
            assert "ИЗОБРАЖЕНИЯ ИЗ СОЦСЕТИ" in out_img
            assert "https://pbs.twimg.com/media/v41.jpg" in out_img
            assert "candidate_uninspected" in out_img

            # 5. fetch_url on X status link uses social extractor directly
            out_fu = await ex.execute("fetch_url", {"url": "https://x.com/deepseek_ai/status/1900000000000000001"})
            assert "Full enriched tweet about DeepSeek V4.1 Pro release!" in out_fu
            assert "https://pbs.twimg.com/media/v41.jpg" in out_fu

        # 6. link_digest.fetch_link_content natively reads Instagram/X posts
        with patch("slavik_bot.link_digest.extract_social_post", new=AsyncMock(return_value=fake_post)):
            info = await fetch_link_content("https://x.com/deepseek_ai/status/1900000000000000001")
        assert info["kind"] == "x"
        assert "https://pbs.twimg.com/media/v41.jpg" in info["image_urls"]
        assert "V4.1" in info["text"]
    finally:
        await db.close()
