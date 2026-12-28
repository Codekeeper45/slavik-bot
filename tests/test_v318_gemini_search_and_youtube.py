"""Tests for v3.18 native Gemini Google Search grounding, site: filtering, and Gemini YouTube watching."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from slavik_bot import free_web_search as fws
from slavik_bot import gemini_web as gw
from slavik_bot import link_digest as ld
from slavik_bot.config import Settings
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


def _settings(tmp_path: Path, *, cliproxy_key: str = "test-key", gkeys: tuple[str, ...] = ()) -> Settings:
    return Settings(
        db_path=tmp_path / "t.db",
        cache_dir=tmp_path / "cache",
        cliproxy_base_url="http://127.0.0.1:8317/v1",
        cliproxy_api_key=cliproxy_key,
        google_genai_api_keys=gkeys,
        tavily_api_key="",
    )


def test_tool_schemas_budget_and_site_constraint_extraction():
    assert len(TOOL_SCHEMAS) == 55
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31_100

    norm_q, doms, prefs = fws._extract_site_constraints('"FRA3A" site:youtube.com/@')
    assert norm_q == '"FRA3A" site:youtube.com'
    assert doms == ["youtube.com"]
    assert prefs == ["/@"]

    rows = [
        {"title": "Gene", "url": "https://ncbi.nlm.nih.gov/gene/2384", "content": "gene"},
        {"title": "Watch", "url": "https://www.youtube.com/watch?v=abc", "content": "vid"},
        {"title": "Handle", "url": "https://www.youtube.com/@FRA3A", "content": "chan"},
    ]
    strict = fws._filter_results_by_domains(rows, include_domains=doms, path_prefixes=prefs)
    assert [r["url"] for r in strict] == ["https://www.youtube.com/@FRA3A"]


@pytest.mark.asyncio
async def test_free_web_search_never_returns_gene_pages_on_site_youtube():
    """Exa ignoring `site:youtube.com/@` is filtered out and falls over to Parallel."""
    with (
        patch("slavik_bot.free_web_search._next_order", return_value=["exa", "parallel", "keenable"]),
        patch(
            "slavik_bot.free_web_search._exa_search",
            new=AsyncMock(return_value=[{"title": "FRA3A Gene", "url": "https://ncbi.nlm.nih.gov/gene/2384", "content": "gene"}]),
        ),
        patch(
            "slavik_bot.free_web_search._parallel_search",
            new=AsyncMock(return_value=[{"title": "FRA3A", "url": "https://www.youtube.com/@FRA3A", "content": "vtuber"}]),
        ),
    ):
        res = await fws.free_web_search('"FRA3A" site:youtube.com/@', max_results=5)
    assert res["backend"] == "parallel"
    assert [r["url"] for r in res["results"]] == ["https://www.youtube.com/@FRA3A"]


@pytest.mark.asyncio
async def test_gemini_web_search_resolves_grounding_redirects_and_filters_domains(tmp_path):
    gw._COOLDOWN_UNTIL.clear()
    redir1 = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AAA"
    redir2 = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/BBB"

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and ":generateContent" in str(request.url):
            body = json.loads(request.content.decode())
            assert body["tools"] == [{"google_search": {}}]
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "Канал FRA3A: [YouTube](https://www.youtube.com/@FRA3A), VODs: https://www.youtube.com/@FRA3A_vods"}
                                ]
                            },
                            "groundingMetadata": {
                                "webSearchQueries": ["FRA3A youtube"],
                                "groundingChunks": [
                                    {"web": {"title": "youtube.com", "uri": redir1}},
                                    {"web": {"title": "ncbi.nlm.nih.gov", "uri": redir2}},
                                ],
                                "groundingSupports": [
                                    {"segment": {"text": "Основной канал FRA3A на YouTube"}, "groundingChunkIndices": [0]},
                                ],
                            },
                        }
                    ]
                },
            )
        if request.method == "HEAD" and str(request.url) == redir1:
            return httpx.Response(302, headers={"location": "https://www.youtube.com/@FRA3A"})
        if request.method == "HEAD" and str(request.url) == redir2:
            return httpx.Response(302, headers={"location": "https://ncbi.nlm.nih.gov/gene/2384"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as cl:
        res = await gw.gemini_web_search(
            '"FRA3A" site:youtube.com/@',
            settings=_settings(tmp_path, gkeys=("g1", "g2")),
            max_results=5,
            http_client=cl,
        )
    assert res["backend"].startswith("gemini_google_search:")
    assert "FRA3A" in res["answer"]
    urls = [r["url"] for r in res["results"]]
    assert "https://www.youtube.com/@FRA3A" in urls
    assert "https://www.youtube.com/@FRA3A_vods" in urls
    assert "https://ncbi.nlm.nih.gov/gene/2384" not in urls


@pytest.mark.asyncio
async def test_gemini_watch_youtube_native_and_long_vod_slice_fallback(tmp_path):
    gw._COOLDOWN_UNTIL.clear()
    seen_payloads: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if "youtube.com/oembed" in str(request.url):
            return httpx.Response(200, json={"title": "Нейрона в чат-рулетке", "author_name": "furrydev2007"})
        if request.method == "POST" and ":generateContent" in str(request.url):
            body = json.loads(request.content.decode())
            seen_payloads.append(body)
            vid_part = body["contents"][0]["parts"][0]
            # Simulate token-limit failure when full VOD has no videoMetadata, succeed on 0..900s slice
            if "videoMetadata" not in vid_part:
                return httpx.Response(400, text="input token count exceeds maximum")
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "0:00 — Нейрона спорит в чат-рулетке."}]}}]},
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as cl:
        out = await gw.gemini_watch_youtube(
            "https://youtu.be/kFPwV4fw5fQ",
            settings=_settings(tmp_path, gkeys=("g1", "g2")),
            http_client=cl,
        )
    assert out["ok"] is True
    assert out["title"] == "Нейрона в чат-рулетке"
    assert out["author"] == "furrydev2007"
    assert "0:00" in out["text"]
    assert "15 мин" in out["window"]
    assert any(p["contents"][0]["parts"][0].get("videoMetadata") == {"startOffset": "0s", "endOffset": "900s"} for p in seen_payloads)


@pytest.mark.asyncio
async def test_inspect_video_and_digest_link_use_native_gemini_youtube(tmp_path):
    settings = _settings(tmp_path, gkeys=("g1", "g2"))
    fake_watch = AsyncMock(
        return_value={
            "ok": True,
            "video_id": "wJUDuLW5UZ4",
            "url": "https://www.youtube.com/watch?v=wJUDuLW5UZ4",
            "title": "Юна и розовые усы",
            "author": "Yuna AI",
            "engine": "gemini_youtube:gemini-3.5-flash-lite",
            "window": "",
            "text": "0:05 Мича вешает Юне розовые усы, она злится.",
            "latency_sec": 4.2,
        }
    )

    ctx = ToolContext(
        client=SimpleNamespace(), db=None, llm=SimpleNamespace(settings=settings),
        memory=None, quotas=None, sender=None, art=None, fish=None, sandbox=None,
        settings=settings, chat={"chat_id": -1001, "allow_nsfw": 0},
        chat_id=-1001, msg_id=10, sender_id=1, sender_name="Embro",
    )
    ex = ToolExecutor(ctx)

    with patch("slavik_bot.gemini_web.gemini_watch_youtube", fake_watch):
        res_iv = await ex._do_inspect_video(url="https://youtu.be/wJUDuLW5UZ4", question="что на лице?")
        res_dl = await ld.digest_link(SimpleNamespace(settings=settings), "https://youtu.be/wJUDuLW5UZ4", focus="суть")

    assert "ВИДЕО YouTube" in res_iv and "розовые усы" in res_iv and "gemini_youtube" in res_iv
    assert "[YOUTUBE] Юна и розовые усы" in res_dl and "Нативный просмотр" in res_dl
    assert fake_watch.await_count == 2
