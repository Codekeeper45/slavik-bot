from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from slavik_bot.chat_learner import _default_tavily_search
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.free_web_search import (
    FreeWebError,
    _apply_domain_scope_to_query,
    _parse_exa_search_text,
    _parse_mcp_body,
    free_web_extract,
    free_web_search,
)
from slavik_bot.tools import ToolContext, ToolExecutor


def test_parse_mcp_sse_and_exa_blocks():
    sse = (
        "event: message\n"
        'data: {"jsonrpc":"2.0","id":1,"result":{"content":[{"type":"text","text":"'
        'Title: Exa Hit 1\\nURL: https://example.com/a\\nPublished: 2026-12-14\\nHighlights:\\nFirst snippet.\\n---\\n'
        'Title: Exa Hit 2\\nURL: https://example.org/b\\nHighlights:\\nSecond snippet."}]}}\n'
    )
    txt = _parse_mcp_body(sse)
    rows = _parse_exa_search_text(txt, limit=5)
    assert len(rows) == 2
    assert rows[0]["url"] == "https://example.com/a"
    assert rows[0]["published_date"] == "2026-12-14"
    assert "First snippet" in rows[0]["content"]
    assert rows[1]["url"] == "https://example.org/b"

    assert _apply_domain_scope_to_query("hello", ["x.com"]) == "site:x.com hello"
    assert _apply_domain_scope_to_query("hello", ["x.com", "twitter.com"]) == "(site:x.com OR site:twitter.com) hello"


@pytest.mark.asyncio
async def test_free_web_search_failover_and_ddgs_images():
    with (
        patch("slavik_bot.free_web_search._next_order", return_value=["exa", "parallel", "keenable"]),
        patch("slavik_bot.free_web_search._exa_search", side_effect=FreeWebError("HTTP 429: rate limit")),
        patch(
            "slavik_bot.free_web_search._parallel_search",
            new=AsyncMock(
                return_value=[
                    {"title": "Good Hit", "url": "https://docs.python.org/3/", "published_date": "", "score": 0.95, "content": "Python docs"},
                    {"title": "Blocked Domain", "url": "https://spam.invalid/x", "published_date": "", "score": 0.9, "content": "spam"},
                ]
            ),
        ),
        patch(
            "slavik_bot.free_web_search.free_image_search",
            new=AsyncMock(return_value=[{"url": "https://cdn.example.com/haru.jpg", "title": "Haru", "description": "Haru (800x600)"}]),
        ),
    ):
        res = await free_web_search(
            "python docs",
            max_results=5,
            include_images=True,
            exclude_domains=["spam.invalid"],
        )
    assert res["backend"] == "parallel"
    assert len(res["results"]) == 1
    assert res["results"][0]["url"] == "https://docs.python.org/3/"
    assert len(res["images"]) == 1
    assert res["images"][0]["url"] == "https://cdn.example.com/haru.jpg"


@pytest.mark.asyncio
async def test_free_web_search_falls_back_to_ddgs_when_ring_exhausted():
    with (
        patch("slavik_bot.free_web_search._next_order", return_value=["exa", "parallel", "keenable"]),
        patch("slavik_bot.free_web_search._exa_search", side_effect=FreeWebError("HTTP 429")),
        patch("slavik_bot.free_web_search._parallel_search", side_effect=FreeWebError("HTTP 503")),
        patch("slavik_bot.free_web_search._keenable_search", side_effect=FreeWebError("timeout")),
        patch(
            "slavik_bot.free_web_search.ddgs_text_search",
            new=AsyncMock(return_value=[{"title": "DDGS Hit", "url": "https://duck.example.com/1", "published_date": "", "score": 1.0, "content": "via ddgs"}]),
        ),
    ):
        res = await free_web_search("latest news", max_results=3)
    assert res["backend"] == "ddgs"
    assert res["results"][0]["title"] == "DDGS Hit"


@pytest.mark.asyncio
async def test_web_suite_works_without_tavily_key_and_batch_survives_single_error(tmp_path: Path):
    db = Database(tmp_path / "free_web.db")
    await db.connect()
    try:
        cid = -100123456
        await db.upsert_chat(cid, title="Test Chat", username="testchat", chat_type="supergroup")
        chat = await db.get_chat(cid)
        settings = Settings(db_path=tmp_path / "free_web.db", cache_dir=tmp_path / "cache", tavily_api_key="")
        from slavik_bot.quotas import QuotaManager

        ctx = ToolContext(
            client=SimpleNamespace(),
            db=db,
            llm=SimpleNamespace(),
            memory=SimpleNamespace(),
            quotas=QuotaManager(db, owner_id=999),
            sender=SimpleNamespace(),
            art=SimpleNamespace(),
            fish=SimpleNamespace(),
            sandbox=SimpleNamespace(),
            settings=settings,
            chat=chat,
            chat_id=cid,
            msg_id=10,
            sender_id=42,
            sender_name="Tester",
            sender_username="tester",
            is_dm=False,
        )
        ex = ToolExecutor(ctx)

        async def _fake_free_search(query, **kw):
            if "boom" in query:
                raise FreeWebError("vendor down")
            return {
                "query": query,
                "answer": "",
                "results": [{"title": "Free Result", "url": "https://example.org/info", "published_date": "2026-12-14", "score": 0.9, "content": "Free snippet"}],
                "images": [{"url": "https://example.org/pic.jpg", "title": "Pic", "description": "Pic desc"}] if kw.get("include_images") else [],
                "backend": "exa",
                "response_time": 0.4,
            }

        with patch("slavik_bot.tool_domains.web_suite.free_web_search", side_effect=_fake_free_search):
            out = await ex.execute("web_search", {"queries": ["good query", "boom query"]})
        assert "Free Result" in out
        assert "https://example.org/info" in out
        assert "⚠️ Поиск «boom query»" in out

        # web_extract falls back to _do_fetch_url when keyless extract fails a URL
        with (
            patch("slavik_bot.tool_domains.web_suite.assert_public_url", new=AsyncMock()),
            patch("slavik_bot.tool_domains.web_suite.free_web_extract", new=AsyncMock(return_value={"pages": [], "failed": [{"url": "https://example.org/a", "error": "429"}]})),
            patch.object(ex, "_do_fetch_url", new=AsyncMock(return_value="Direct HTTP body text")),
        ):
            ext_out = await ex._do_web_extract(["https://example.org/a"])
        assert len(ext_out["pages"]) == 1
        assert "Direct HTTP body text" in ext_out["pages"][0]["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_chat_learner_free_search_enforces_safety_filter():
    # Previously broken `from .safety import ...` silently bypassed filtering!
    with patch("slavik_bot.free_web_search.free_web_search", new=AsyncMock()) as mocked:
        blocked = await _default_tavily_search("hardcore porn xxx video", allow_nsfw=False)
        assert blocked == []
        mocked.assert_not_called()
