"""Offline contracts for discovery, retrieval, domain scope and image pagination."""
from __future__ import annotations

import asyncio
import html
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from slavik_bot import free_web_search as free, gemini_web as gemini, web_documents as docs
from slavik_bot import web_evidence as ev
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.netguard import SSRFError, SafeResponse
from slavik_bot.tool_domains import web_suite as suite
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


@pytest.fixture
async def executor(tmp_path, monkeypatch):
    monkeypatch.delenv("SLAVIK_WEB_BACKEND", raising=False)
    settings = Settings(db_path=tmp_path / "test.db", cache_dir=tmp_path / "cache",
                        google_genai_api_keys=("test",), tavily_api_key="")
    db = Database(settings.db_path)
    await db.connect()
    try:
        await db.upsert_chat(-3727, title="Search", chat_type="supergroup")
        ctx = ToolContext(client=None, db=db, llm=SimpleNamespace(), memory=None, quotas=None,
                          sender=None, art=None, fish=None, sandbox=None, settings=settings,
                          chat=await db.get_chat(-3727), chat_id=-3727, msg_id=1, sender_id=42, sender_name="Embro")
        yield ToolExecutor(ctx)
    finally:
        await db.close()


def response(url, body, mime="text/html"):
    return SafeResponse(url=url, status_code=200, headers={"content-type": mime}, content=body.encode())


def test_schema_contract():
    raw = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(TOOL_SCHEMAS) == 56 and len(raw) < 32_500 and "anyOf" not in raw
    tools = {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in TOOL_SCHEMAS}
    assert tools["web_search"]["read_top"] == {"type": "integer", "minimum": 1, "maximum": 10}
    assert "telegram" in tools["web_search"]["platform"]["enum"]
    assert "telegram" in tools["web_image_search"]["source"]["enum"]
    assert set(tools["web_image_search"]["image_providers"]["items"]["enum"]) == {
        "pages", "bing_images", "ddgs_images", "commons", "danbooru", "safebooru",
    }


def test_scope_pairs_hosts_with_paths_and_intersects_filters():
    scope = ev.DomainScope.build("x site:a.example/docs OR site:b.example/other",
                                 ["a.example", "b.example"], ["private.a.example"])
    assert scope.allows("https://img.example/a", "https://sub.a.example/docs/a")
    for url in ("https://a.example/other", "https://b.example/docs", "https://a.example/docs2/",
                "https://private.a.example/docs/a", "https://a.example/docs/%2e%2e/o",
                "https://a.example.attacker.example/docs", "https://a.example@evil.example/docs"):
        assert not scope.allows(url)
    assert not scope.allows("https://private.a.example/x", "https://a.example/docs")
    assert not ev.DomainScope.build("site:b.example", ["a.example"]).allows("https://a.example/")


def test_signed_identity_and_no_synthetic_votes():
    url = "https://cdn.example/i?exp=4&sig=A%2Fb+X&id=2&id=1"
    assert ev.canonicalize_url(url + "&utm_source=ref#abc") == url
    assert ev.canonicalize_url(url.replace("A%2F", "A/")) != url
    rows = ev.rrf_fuse_batches([
        ("gemini", [{"url": url, "discovery": "generated_text", "content": "generated" * 80},
                    {"url": "https://other.example", "discovery": "generated_text"}]),
        ("exa", [{"url": url, "provider_rank": 3, "content": "index"}, {"url": url, "provider_rank": 4}]),
        ("parallel", [{"url": url + "&utm_source=x", "provider_rank": 2}]),
    ])
    assert rows[0]["score"] == pytest.approx(1 / 63 + 1 / 62)
    assert rows[0]["provider_ranks"] == {"exa": 3, "parallel": 2}
    assert rows[0]["content"] == "index" and len(rows[0]["observations"]) == 4
    assert rows[1]["score"] == 0 and rows[1]["provider_ranks"] == {}


async def test_gemini_chunk_indices_redirect_and_standalone_images(monkeypatch):
    url = "https://example.org/docs/report"
    payload = {"candidates": [{
        "content": {"parts": [{"text": "https://example.org/docs/guess https://bad.example/wrong"}]},
        "groundingMetadata": {
            "groundingChunks": [{"maps": {}}, {"web": {"uri": "https://bad.example/"}},
                                {"web": {"uri": "https://vertexaisearch.cloud.google.com/lost"}},
                                {"web": {"uri": url}}],
            "groundingSupports": [{"segment": {"text": str(i)}, "groundingChunkIndices": [i]} for i in range(4)],
        },
    }]}
    monkeypatch.setattr(gemini, "_call_gemini_v1beta", AsyncMock(return_value=(payload, "model")))
    images = AsyncMock(return_value=[{"url": "https://example.org/docs/one.jpg"}])
    monkeypatch.setattr(free, "free_image_search", images)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(404))) as client:
        data = await gemini.gemini_web_search("site:example.org/docs x", settings=None,
                                              http_client=client, include_images=True)
    assert data["grounding_count"] == data["generated_url_count"] == 1
    grounded, generated = data["results"]
    assert grounded["url"] == url and grounded["chunk_index"] == 3
    assert grounded["content"].endswith(" 3") and grounded["provider_rank"] == 4
    assert generated["discovery"] == "generated_text" and generated["score"] == 0
    images.assert_awaited_once()


@pytest.mark.parametrize("answer,rows", [
    ("summary", []), ("", []), ("summary", [{"url": "https://guess.example/", "discovery": "generated_text"}]),
])
async def test_fast_fallback_and_strict_selection(executor, monkeypatch, answer, rows):
    g = AsyncMock(return_value={"results": rows, "answer": answer, "grounding_count": 0, "backend": "gemini"})
    f = AsyncMock(return_value={"results": [{"url": "https://index.example/"}], "backend": "exa"})
    monkeypatch.setattr(suite, "gemini_web_search", g)
    monkeypatch.setattr(suite, "free_web_search", f)
    strict = await executor._do_web_search("report", providers=["gemini"])
    assert strict["answer"] == answer and not f.called
    bad = await executor._do_web_search("report", providers=["gemini", "unknown"])
    assert "unsupported_provider" in bad["error"] and not f.called and g.await_count == 1
    fallback = await executor._do_web_search("report", providers=["gemini", "exa"])
    assert fallback["answer"] == answer and fallback["results"][0]["url"] == "https://index.example/"
    assert f.await_args.kwargs["providers"] == ["exa"] and g.await_count == 2


@pytest.mark.parametrize("topic,tr", [("news", ""), ("general", "day"), ("general", "week")])
async def test_freshness_runs_native_index_even_if_grounded(executor, monkeypatch, topic, tr):
    g = AsyncMock(return_value={"answer": "summary", "backend": "gemini", "time_filter": "prompt_only",
                                "results": [{"url": "https://g.example", "discovery": "grounding_chunk"}]})
    ddgs = AsyncMock(return_value=[{"url": "https://ddgs.example", "published_date": "2026-12-29"}])
    monkeypatch.setattr(suite, "gemini_web_search", g)
    monkeypatch.setattr(free, "ddgs_text_search", ddgs)
    data = await executor._do_web_search("report", providers=["gemini", "exa", "ddgs"], topic=topic, time_range=tr)
    assert data["results"][0]["provider"] == "ddgs" and data["answer"] == "summary"
    assert ddgs.await_args.kwargs["time_range"] == tr and ddgs.await_args.kwargs["topic"] == topic
    assert data["results"][1]["published_at"] is None
    if tr:
        assert data["time_filter"] == "partial_native"


async def test_exactly_one_fusion_all_raw_indices_and_partial_failure(executor, monkeypatch):
    url = "https://site.example/a"
    g = AsyncMock(return_value={"backend": "gemini", "results": [
        {"url": url, "discovery": "grounding_chunk", "provider_rank": 5},
    ]})
    monkeypatch.setattr(suite, "gemini_web_search", g)

    async def index(name, *args, **kw):
        if name == "keenable":
            raise free.FreeWebError("HTTP 429")
        return [{"url": "https://excluded.example/"}] * {"parallel": 1, "exa": 2, "ddgs": 3}[name] + [{"url": url}]

    providers = AsyncMock(side_effect=index)
    monkeypatch.setattr(free, "_run_one_search_provider", providers)
    with patch.object(ev, "rrf_fuse_batches", wraps=ev.rrf_fuse_batches) as fuse:
        data = await executor._do_web_search("site:site.example report", mode="multi")
    assert providers.await_count == 4 and g.await_count == 1 and fuse.call_count == 1
    assert data["results"][0]["provider_ranks"] == {"parallel": 2, "exa": 3, "ddgs": 4, "gemini": 5}
    assert data["provider_status"]["keenable"] == "rate_limited"
    assert data["results"][0]["score"] == pytest.approx(sum(1 / (60 + i) for i in (2, 3, 4, 5)))


ARTICLE = """
<title>Report</title><meta name="author" content="Lab">
<meta property="article:published_time" content="2026-10-09">
<meta property="og:image" content="//i.imgflip.com/a.jpg"><meta property="og:image:width" content="640">
<meta property="twitter:image:src" content="/card.png">
<script type="application/ld+json">{"@graph":[{"datePublished":"2026-10-01","dateModified":"2026-10-11"},
{"@type":"ImageObject","contentUrl":"https://i.kym-cdn.com/b.jpg"}]}</script>
<time datetime="2026-10-12"></time><p>Comparison</p>
<picture><source srcset="a.jpg 1x, b.jpg 2x"><img src="fallback.png"></picture>
<img data-src="lazy.jpg"><img srcset="/x.png 400w, /y.png 800w">
<table><tr><th>Model</th><th>ms</th></tr><tr><td>Q</td><td><b>24</b></td></tr></table>
"""


def test_structured_html_media_dates_and_tables():
    doc = docs.parse_html_document(ARTICLE, "https://example.org/a/b")
    assert doc["published_at"] == "2026-10-01" and doc["date_source"] == "json_ld"
    assert doc["date_observations"]["meta"]["published_at"] == "2026-10-09"
    assert doc["date_observations"]["time_tag"]["published_at"] == "2026-10-12"
    assert doc["author"] == "Lab" and doc["modified_at"] == "2026-10-11"
    assert doc["tables"] == [{"headers": ["Model", "ms"], "rows": [["Q", "24"]]}]
    images = {im["url"]: im for im in docs.extract_media_candidates(doc)}
    assert images["https://i.imgflip.com/a.jpg"]["width"] == 640
    assert "https://i.kym-cdn.com/b.jpg" in images and "https://example.org/card.png" in images
    assert "https://example.org/a/lazy.jpg" in images
    assert images["https://example.org/a/b.jpg"]["variants"][0]["descriptor"] == "1x"
    assert images["https://example.org/y.png"]["variants"][0]["url"] == "https://example.org/x.png"
    extra = docs.parse_html_document(
        '<time>2026-10-13</time><img srcset="/resize/w_500,h_400/x.jpg?sig=a%2Fb 2x, /small.jpg 1x">',
        "https://example.org",
    )
    assert extra["published_at"] == "2026-10-13"
    assert extra["images"][0]["url"] == "https://example.org/resize/w_500,h_400/x.jpg?sig=a%2Fb"


async def test_json_cache_concurrent_and_ssrf():
    ctx = SimpleNamespace()
    url = "https://xkcd.com/927/info.0.json"
    payload = {"img": "https://imgs.xkcd.com/comics/standards.png", "image": {"url": "/a"},
               "images": ["/b", "/c"], "thumbnail": "/d", "poster": "/e", "url": "/not-an-image"}
    get = AsyncMock(return_value=response(url, json.dumps(payload), "application/json"))
    a, b = await asyncio.gather(*(docs.fetch_document(url, ctx=ctx, getter=get) for _ in range(2)))
    assert a is b and len(a["images"]) == 6 and a["images"][0]["url"] == payload["img"]
    for bad in ("file:///etc/hosts", "http://127.1/", "http://169.254.169.254/", "http://localhost/"):
        with pytest.raises(SSRFError):
            await docs.fetch_document(bad, ctx=ctx, getter=get)
    get.assert_awaited_once()


async def test_read_top_package_dedup_and_cross_tool_reuse(executor, monkeypatch):
    url = "https://example.org/report"
    async def index(q, **kw):
        return {"results": [{"url": url + ("?utm_source=x" if q == "second" else "")},
                            {"url": "https://example.org/" + q}]}
    monkeypatch.setattr(suite, "free_web_search", index)
    get = AsyncMock(side_effect=lambda u, **kw: response(u, ARTICLE))
    monkeypatch.setattr(suite, "_call_safe_get", get)
    out = await executor.execute("web_search", dict(queries=["first", "second"], providers=["exa"], read_top=2))
    assert get.await_count == 2 and "Comparison" in out and '"tables"' in out and "Lab" in out
    assert "2026-10-01" in out
    assert "Comparison" in await executor._do_fetch_url(url, offset=1)
    page = (await executor._do_web_extract([url], include_images=True))["pages"][0]
    assert page["author"] == "Lab" and "https://i.imgflip.com/a.jpg" in page["images"]
    monkeypatch.setattr(executor, "_do_web_search", AsyncMock(return_value={"results": [{"url": url}]}))
    imgs = await executor._do_web_image_search("report", image_providers=["pages"])
    assert imgs["images"][0]["source_url"] == url
    assert get.await_count == 2


@pytest.mark.parametrize("error,status", [
    ("ddgs images exited 1", "provider_error"), ("timed out", "timeout"), ("429", "rate_limited"),
])
async def test_ddgs_errors_and_site_operator(monkeypatch, error, status):
    worker = AsyncMock(side_effect=free.FreeWebError(error))
    monkeypatch.setattr(free, "_run_ddgs_subprocess", worker)
    assert (await free.free_image_search_ex("site:example.org/news report"))["status"] == status
    assert worker.await_args.args[1] == "report"


async def test_ddgs_site_paths_and_negative_filters(monkeypatch):
    worker = AsyncMock(side_effect=[[], [{"image": "https://else.example/x.jpg"}], [
        {"image": "https://cdn.example/a.jpg", "url": "https://site.example/news/x"},
        {"image": "https://bad.example/b.jpg", "url": "https://site.example/news/x"},
        {"image": "https://cdn.example/c.jpg", "url": "https://site.example/other"},
    ]])
    monkeypatch.setattr(free, "_run_ddgs_subprocess", worker)
    query = "report site:site.example/news"
    assert (await free.free_image_search_ex(query))["status"] == "empty"
    assert (await free.free_image_search_ex(query))["status"] == "filtered"
    result = await free.free_image_search_ex(query, include_domains=["site.example"], exclude_domains=["bad.example"])
    assert result["status"] == "ok" and [i["url"] for i in result["images"]] == ["https://cdn.example/a.jpg"]


async def test_bing_and_commons_http_contract(monkeypatch):
    calls = []
    async def get(self, url, **kw):
        calls.append((url, kw))
        request = httpx.Request("GET", url)
        if "bing.com" in url:
            data = {"murl": "https://i.imgflip.com/t.jpg", "purl": "https://imgflip.com/memetemplate/42",
                    "turl": "https://thumb.example/a", "w": "300", "h": 400, "t": "template"}
            return httpx.Response(200, request=request, text=f'<a m="{html.escape(json.dumps(data))}"></a>')
        return httpx.Response(200, request=request, json={"query": {"pages": [{"title": "File:Photo",
            "imageinfo": [{"url": "https://upload.wikimedia.org/a", "mime": "image/png",
                           "width": 300, "height": 200, "timestamp": "2025-01-02"}]}]}})
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    for nsfw, mode in [(False, "moderate"), (True, "off")]:
        result = await free.bing_image_search("template", 4, allow_nsfw=nsfw)
        assert result["images"][0]["width"] == 300 and result["images"][0]["source_url"].endswith("/42")
        assert calls[-1] == ("https://www.bing.com/images/async",
                             {"params": {"q": "template", "first": 1, "count": 4, "adlt": mode}})
    result = await free.commons_image_search("photo")
    url, kwargs = calls[-1]
    assert url == "https://commons.wikimedia.org/w/api.php"
    assert kwargs["headers"]["User-Agent"] == "SlavikBot/1.0 (+https://github.com/slavik-bot; contact@slavik-bot.local)"
    assert kwargs["params"]["gsrnamespace"] == 6 and kwargs["params"]["iiprop"] == "url|size|mime|timestamp"
    assert result["images"][0]["timestamp"] == "2025-01-02"


async def test_snapshot_parallel_pages_and_partial_failure(executor, monkeypatch):
    search = AsyncMock(return_value={"results": [{"url": f"https://xkcd.com/{n}/info.0.json"} for n in range(927, 932)]})
    monkeypatch.setattr(executor, "_do_web_search", search)
    started = []
    ready = asyncio.Event()
    async def get(url, **kw):
        started.append((url, kw["timeout"]))
        if len(started) == 3:
            ready.set()
        await asyncio.wait_for(ready.wait(), 1)
        return response(url, json.dumps({"img": f"https://imgs.xkcd.com/{url.split('/')[3]}.png"}), "application/json")
    monkeypatch.setattr(suite, "_call_safe_get", get)
    bing = AsyncMock(return_value={"images": [{"url": "https://i.imgflip.com/one.jpg"}]})
    ddgs = AsyncMock(return_value={"images": [], "status": "provider_error", "error": "exit 1"})
    commons = AsyncMock(return_value={"images": [{"url": "https://upload.wikimedia.org/two.jpg"}]})
    monkeypatch.setattr(suite, "bing_image_search", bing)
    monkeypatch.setattr(suite, "free_image_search_ex", ddgs)
    monkeypatch.setattr(suite, "commons_image_search", commons)
    first = await executor._do_web_image_search("standards", max_results=2)
    second = await executor._do_web_image_search("standards", cursor=first["next_cursor"], max_results=3)
    assert first["provider_statuses"]["ddgs_images"] == "provider_error"
    assert len(started) == 3 and all(t == 5 for _, t in started)
    assert len({r["url"] for r in first["images"] + second["images"]}) == 4
    assert search.await_count == bing.await_count == ddgs.await_count == 1 and not commons.called
    assert not search.await_args.kwargs["include_images"]
    out = await executor.execute("web_image_search", {"query": "standards", "image_providers": ["commons"]})
    assert "https://upload.wikimedia.org/two.jpg" in out and "commons=ok" in out
    assert commons.await_count == search.await_count == 1


async def test_mediawiki_rsd_and_cdn_with_source_scope(executor, monkeypatch):
    page = "https://community.example/wiki/Example"
    monkeypatch.setattr(executor, "_do_web_search", AsyncMock(return_value={"results": [{"url": page}]}))
    async def get(url, **kw):
        if url == page:
            return response(url, '<link rel="EditURI" type="application/rsd+xml" href="/custom/api.php?action=rsd">')
        if url.startswith("https://community.example/custom/api.php?"):
            return response(url, json.dumps({"query": {"pages": {"1": {
                "title": "Example", "original": {"source": "https://cdn.example/image.jpg"},
            }}}}), "application/json")
        raise AssertionError(url)
    monkeypatch.setattr(suite, "_call_safe_get", get)
    result = await executor._do_web_image_search("site:community.example/wiki example", image_providers=["pages"])
    assert result["images"][0]["url"] == "https://cdn.example/image.jpg"
    assert result["images"][0]["detected_via"] == "mediawiki"
    assert result["images"][0]["source_url"] == page


async def test_telegram_domains_and_read_top_failure_isolation(executor, monkeypatch):
    rows = [{"url": "https://else.example/post"}] + [{"url": f"https://t.me/archive/{i}"} for i in range(7)]
    index = AsyncMock(return_value={"results": rows})
    monkeypatch.setattr(suite, "free_web_search", index)
    async def get(url, **kw):
        if url.endswith("/1"):
            raise TimeoutError()
        return response(url, ARTICLE)
    monkeypatch.setattr(suite, "_call_safe_get", get)
    result = await executor._do_web_search("release", providers=["exa"], platform="telegram",
                                          read_top=5, max_results=10)
    assert "t.me" in index.await_args.kwargs["include_domains"]
    assert len(result["documents"]) == 5
    assert result["documents"][1]["error"] == "TimeoutError"
    assert result["documents"][2]["text"].startswith("Report")
    assert all(row["url"].startswith("https://t.me/") for row in result["results"])
    assert "read_top" in await executor.execute("web_search", {"query": "q", "read_top": suite.WEB_READ_TOP_MAX + 1})
    assert index.await_count == 1


async def test_explicit_missing_or_failed_provider_never_expands(executor, monkeypatch):
    monkeypatch.setattr(suite, "gemini_web_search", AsyncMock(side_effect=TimeoutError("timeout")))
    other = AsyncMock()
    monkeypatch.setattr(suite, "free_web_search", other)
    monkeypatch.setattr(suite, "fetch_free_search_batches", other)
    monkeypatch.setattr(suite, "free_image_search_ex", other)
    monkeypatch.setattr(executor, "_tavily_post", other)
    for mode in ("fast", "multi"):
        result = await executor._do_web_search("failed", mode=mode, providers=["gemini"], include_images=True)
        assert result["provider_status"]["gemini"] == "timeout"
    result = await executor._do_web_search("bad", providers=["ddgs", "unsupported"], include_images=True)
    assert "unsupported_provider" in result["error"]
    assert "unsupported_provider" in (await executor._do_web_image_search("x", image_providers=["bad"]))["error"]
    other.assert_not_called()


async def test_one_image_lookup_on_generated_only_fallback(executor, monkeypatch):
    g = AsyncMock(return_value={"results": [{"url": "https://guess.example", "discovery": "generated_text"}],
                                "answer": "summary", "grounding_count": 0})
    f = AsyncMock(return_value={"results": [{"url": "https://index.example/"}], "backend": "ddgs"})
    images = AsyncMock(return_value={"images": [{"url": "https://cdn.example/a.jpg"}], "status": "ok"})
    monkeypatch.setattr(suite, "gemini_web_search", g)
    monkeypatch.setattr(suite, "free_web_search", f)
    monkeypatch.setattr(suite, "free_image_search_ex", images)
    result = await executor._do_web_search("image", include_images=True)
    assert images.await_count == f.await_count == g.await_count == 1
    assert not g.await_args.kwargs["include_images"] and not f.await_args.kwargs["include_images"]
    assert result["generated_url_count"] == 1 and result["grounding_count"] == 0
    assert result["results"][0]["url"] == "https://index.example/" and len(result["images"]) == 1


async def test_five_long_documents_remain_visible_with_full_raw_evidence(executor, monkeypatch):
    urls = [f"https://example.org/article/{i}" for i in range(5)]
    monkeypatch.setattr(suite, "free_web_search", AsyncMock(return_value={"results": [{"url": u} for u in urls]}))
    def get(url, **kwargs):
        n = url.split("/")[-1]
        return response(url, "<p>start_" + n + "x" * 7000 + "end_" + n + "</p>")
    monkeypatch.setattr(suite, "_call_safe_get", AsyncMock(side_effect=get))
    outcome = await executor.execute_outcome("web_search", {"query": "docs", "providers": ["exa"], "read_top": 5})
    assert outcome.ok and len(outcome.display_out) <= suite.MAX_TOOL_OUTPUT_CHARS
    assert all(f"start_{i}" in outcome.display_out and f"end_{i}" in outcome.raw_out for i in range(5))
    assert "next_offset" in outcome.display_out and outcome.display_out.endswith("⟦КОНЕЦ ДАННЫХ⟧")
