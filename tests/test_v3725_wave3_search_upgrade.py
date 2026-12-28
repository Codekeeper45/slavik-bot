"""Wave 3 (v37.25) Search Upgrade tests:
- Honest provenance (`discovery=grounding_chunk|generated_text`, `snippet_kind`, `time_filter`, `backend`, `search_queries`)
- Gemini non-empty answer with 0 URLs never suppresses free_web_search URL retrieval
- Parallel metasearch (`mode='multi'`) with RRF fusion and signed-CDN-safe URL deduplication
- `free_web_extract` partial-failure carryover across extract ring + bounded concurrency
- `free_image_search` / `free_image_search_ex` strict image-URL separation & explicit status codes
- `web_image_search` filters, `cursor`/`next_cursor`, pure-agency output hygiene (no imperative nudges)
- `fetch_url` HTML date extraction, `offset` pagination, batch partial-exception resilience & non-truncated images
- `reverse_image_search` `schema_unrecognized` vs `no_matches`, `by_provider` non-crowding, `providers` filter, multi-region `regions`
- `search_notebook.list_recent_inspected_urls` ignores skipped/failed URLs in body text
"""
from __future__ import annotations

import html as _html
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from PIL import Image

from slavik_bot import free_web_search as fws
from slavik_bot import gemini_web as gw
from slavik_bot import reverse_image_search as ris
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.quotas import QuotaManager
from slavik_bot.search_notebook import list_recent_inspected_urls, record_search_finding
from slavik_bot.tool_domains.schemas import REVERSE_IMAGE_SEARCH, TOOL_SCHEMAS
from slavik_bot.tool_domains.web_suite import extract_html_dates
from slavik_bot.tools import ToolContext, ToolExecutor


def _png_bytes(w: int = 200, h: int = 200, color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


async def _make_executor(tmp_path: Path, *, gkeys: tuple[str, ...] = (), allow_nsfw: int = 0) -> tuple[Database, ToolExecutor]:
    db = Database(tmp_path / "w3.db")
    await db.connect()
    cid = -100372500
    await db.upsert_chat(cid, title="Wave3 Chat", username="wave3", chat_type="supergroup")
    if allow_nsfw:
        await db.update_chat(cid, allow_nsfw=1)
    chat = await db.get_chat(cid)
    settings = Settings(
        db_path=tmp_path / "w3.db",
        cache_dir=tmp_path / "cache",
        google_genai_api_keys=gkeys,
        tavily_api_key="",
    )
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
        is_owner_verified=False,
    )
    return db, ToolExecutor(ctx)


def test_schema_budget_wave3_params_and_no_anyof():
    assert len(TOOL_SCHEMAS) == 55
    serialized = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(serialized) < 31_100
    assert '"anyOf"' not in serialized

    by_name = {t["function"]["name"]: t["function"]["parameters"]["properties"] for t in TOOL_SCHEMAS}
    assert {"mode", "providers"}.issubset(by_name["web_search"].keys())
    assert {"time_range", "region", "size", "image_type", "include_domains", "exclude_domains", "cursor", "providers", "regions"}.issubset(
        by_name["web_image_search"].keys()
    )
    assert "offset" in by_name["fetch_url"]

    rev_props = REVERSE_IMAGE_SEARCH["function"]["parameters"]["properties"]
    assert {"artifact", "crop", "regions", "providers", "max_results"}.issubset(rev_props.keys())
    assert '"anyOf"' not in json.dumps(REVERSE_IMAGE_SEARCH, ensure_ascii=False)


@pytest.mark.asyncio
async def test_gemini_web_search_marks_discovery_and_time_filter(tmp_path: Path):
    gw._COOLDOWN_UNTIL.clear()
    redir = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/TOK1"

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and ":generateContent" in str(req.url):
            return httpx.Response(
                200,
                json={
                    "candidates": [{
                        "content": {
                            "parts": [{
                                "text": "Пост: https://example.org/grounded и упомянутая ссылка https://example.org/invented"
                            }]
                        },
                        "groundingMetadata": {
                            "webSearchQueries": ["test query"],
                            "groundingChunks": [{"web": {"title": "Grounded Page", "uri": redir}}],
                            "groundingSupports": [
                                {"segment": {"text": "Краткая выжимка из чанка"}, "groundingChunkIndices": [0]},
                            ],
                        },
                    }]
                },
            )
        if req.method == "HEAD" and str(req.url) == redir:
            return httpx.Response(302, headers={"location": "https://example.org/grounded"})
        return httpx.Response(404)

    settings = Settings(db_path=tmp_path / "g.db", cache_dir=tmp_path / "c", google_genai_api_keys=("gkey1",))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as cl:
        res = await gw.gemini_web_search("test query", settings=settings, time_range="day", http_client=cl)

    assert res["requested_time_range"] == "day"
    assert res["time_filter"] == "prompt_only"
    by_url = {r["url"]: r for r in res["results"]}
    assert by_url["https://example.org/grounded"]["discovery"] == "grounding_chunk"
    assert by_url["https://example.org/grounded"]["snippet_kind"] == "generative_summary"
    assert by_url["https://example.org/grounded"]["published_at"] is None
    assert by_url["https://example.org/invented"]["discovery"] == "generated_text"
    assert by_url["https://example.org/invented"]["snippet_kind"] == "url_only"


@pytest.mark.asyncio
async def test_web_search_continues_when_gemini_returns_answer_without_urls(tmp_path: Path):
    db, ex = await _make_executor(tmp_path, gkeys=("gkey1",))
    try:
        fake_gemini = AsyncMock(return_value={
            "query": "rare manga author",
            "answer": "Короткая сводка Gemini без URL",
            "results": [],
            "images": [],
            "backend": "gemini_google_search:gemini-2.5-flash-lite",
            "search_queries": ["rare manga author"],
            "requested_time_range": "",
            "time_filter": "none",
        })
        fake_free = AsyncMock(return_value={
            "query": "rare manga author",
            "answer": "",
            "results": [{
                "title": "Author Pixiv",
                "url": "https://example.org/author/42",
                "provider": "parallel",
                "providers": ["parallel"],
                "provider_rank": 1,
                "discovery": "search_index",
                "snippet_kind": "search_snippet",
                "published_date": "",
                "score": 1.0,
                "content": "Official artist page",
            }],
            "images": [],
            "backend": "parallel",
            "requested_time_range": "",
            "time_filter": "none",
        })
        with (
            patch("slavik_bot.tool_domains.web_suite.gemini_web_search", fake_gemini),
            patch("slavik_bot.tool_domains.web_suite.free_web_search", fake_free),
            patch("slavik_bot.tool_domains.web_suite._ORIG_FREE_WEB_SEARCH", fake_free),
        ):
            res = await ex._do_web_search("rare manga author")
        assert fake_gemini.await_count == 1
        assert fake_free.await_count == 1
        assert res["answer"] == "Короткая сводка Gemini без URL"
        assert [r["url"] for r in res["results"]] == ["https://example.org/author/42"]
        assert res["backend"] == "parallel"
        assert "source_tier" not in res["results"][0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_free_web_search_multi_rrf_and_signed_cdn_preservation():
    # Signed CDN params MUST stay distinct while tracking utm_* params collapse cleanly
    assert fws._canonicalize_url_for_dedup("https://example.org/p?utm_source=x&id=7") == fws._canonicalize_url_for_dedup("https://www.example.org/p/?id=7&fbclid=abc")
    assert fws._canonicalize_url_for_dedup("https://cdn.example.org/i.jpg?sig=AAA&exp=1") != fws._canonicalize_url_for_dedup("https://cdn.example.org/i.jpg?sig=BBB&exp=1")

    with (
        patch("slavik_bot.free_web_search._next_order", return_value=["parallel", "keenable", "exa"]),
        patch(
            "slavik_bot.free_web_search._parallel_search",
            new=AsyncMock(return_value=[
                {"title": "Only Parallel", "url": "https://p.example/1", "published_date": "", "score": 1.0, "content": "P1"},
                {"title": "Shared Hit", "url": "https://shared.example/post?utm_source=par", "published_date": "2026-12-20", "score": 0.9, "content": "Short"},
            ]),
        ),
        patch(
            "slavik_bot.free_web_search._keenable_search",
            new=AsyncMock(return_value=[
                {"title": "Shared Hit", "url": "https://www.shared.example/post/", "published_date": "", "score": 1.0, "content": "Much richer snippet from keenable explaining everything in detail."},
                {"title": "Only Keenable", "url": "https://k.example/2", "published_date": "", "score": 0.9, "content": "K2"},
            ]),
        ),
        patch(
            "slavik_bot.free_web_search.ddgs_text_search",
            new=AsyncMock(return_value=[
                {"title": "DDGS Fresh", "url": "https://d.example/3", "published_date": "2026-12-28", "score": 1.0, "content": "Fresh news"},
            ]),
        ),
    ):
        res = await fws.free_web_search("test multi", mode="multi", time_range="week", max_results=5)

    assert res["backend"].startswith("multi:")
    assert set(res["backend"].removeprefix("multi:").split("+")) == {"parallel", "keenable", "ddgs"}
    assert res["requested_time_range"] == "week"
    assert res["time_filter"] == "partial_native"
    # Shared hit returned by BOTH parallel & keenable must outrank single-provider hits via RRF!
    assert "shared.example/post" in res["results"][0]["url"]
    assert set(res["results"][0]["providers"]) == {"parallel", "keenable"}
    assert res["results"][0]["published_date"] == "2026-12-20"
    assert "Much richer snippet" in res["results"][0]["content"]


@pytest.mark.asyncio
async def test_free_web_extract_carries_over_only_failed_urls():
    u1 = "https://a.example/one"
    u2 = "https://b.example/two"
    exa_calls: list[list[str]] = []
    keen_mock = AsyncMock(return_value=([], []))

    async def _fake_parallel(urls, *, timeout=25.0):
        return [{
            "pages": [{"url": u1, "title": "One", "content": "Body A"}],
            "failed": [{"url": u2, "error": "403"}],
        }]

    async def _fake_exa(urls, *, timeout=25.0):
        exa_calls.append(list(urls))
        return [{"url": u2, "title": "Two", "content": "Body B"}], []

    with (
        patch("slavik_bot.free_web_search._next_order", return_value=["parallel", "exa", "keenable"]),
        patch("slavik_bot.free_web_search._parallel_extract", side_effect=_fake_parallel),
        patch("slavik_bot.free_web_search._exa_extract", side_effect=_fake_exa),
        patch("slavik_bot.free_web_search._keenable_extract", keen_mock),
    ):
        res = await fws.free_web_extract([u1, u2])

    assert exa_calls == [[u2]]
    assert keen_mock.await_count == 0
    assert [p["url"] for p in res["pages"]] == [u1, u2]
    assert res["failed"] == []
    assert res["backend"] == "parallel+exa"


@pytest.mark.asyncio
async def test_free_image_search_ex_never_returns_html_url_and_reports_status():
    raw_rows = [
        {"title": "HTML only row", "url": "https://site.example/article.html", "image": ""},
        {
            "title": "Real Image",
            "image": "https://cdn.site.example/art.jpg",
            "thumbnail": "https://thumb.site.example/art_s.jpg",
            "url": "https://site.example/post/1",
            "width": 1200,
            "height": 800,
        },
        {
            "title": "Excluded Image",
            "image": "https://blocked.example/x.jpg",
            "url": "https://blocked.example/page",
            "width": 500,
            "height": 500,
        },
    ]
    with patch("slavik_bot.free_web_search._run_ddgs_subprocess", new=AsyncMock(return_value=raw_rows)):
        res = await fws.free_image_search_ex("art", max_results=5, exclude_domains=["blocked.example"])
    assert res["status"] == "ok"
    assert len(res["images"]) == 1
    im = res["images"][0]
    assert im["url"] == "https://cdn.site.example/art.jpg"
    assert im["thumbnail_url"] == "https://thumb.site.example/art_s.jpg"
    assert im["source_url"] == "https://site.example/post/1"
    assert im["provider"] == "ddgs_images"
    assert im["discovered_via"] == "image_index"

    with patch("slavik_bot.free_web_search._run_ddgs_subprocess", side_effect=fws.FreeWebError("ddgs images timed out after 18s")):
        err_res = await fws.free_image_search_ex("art")
    assert err_res["status"] == "timeout"
    assert err_res["images"] == []


@pytest.mark.asyncio
async def test_web_dispatch_pure_agency_no_imperative_nudges_and_cursor_pagination(tmp_path: Path):
    db, ex = await _make_executor(tmp_path)
    try:
        # 1. Sparse web_search result must NOT emit imperative coaching nudges
        sparse = {
            "query": "obscure topic",
            "answer": "",
            "results": [{"title": "One", "url": "https://one.example/a", "published_date": "", "score": 0.9, "content": "Tiny", "discovery": "generated_text"}],
            "images": [],
            "backend": "gemini_google_search:gemini-2.5-flash-lite",
            "requested_time_range": "day",
            "time_filter": "prompt_only",
            "search_queries": ["obscure topic"],
        }
        with patch("slavik_bot.tool_domains.web_suite.free_web_search", new=AsyncMock(return_value=sparse)):
            out_ws = await ex.execute("web_search", {"query": "obscure topic", "time_range": "day"})
        assert "НЕ сдавайся" not in out_ws
        assert "url_from_generated_text" in out_ws
        assert "time_range=day (prompt_only)" in out_ws

        # 2. web_image_search supports cursor pagination and has no bossy wiki priority directive
        fake_imgs = [{"url": f"https://cdn.example/i{i}.jpg", "title": f"Img {i}", "description": f"Desc {i}"} for i in range(6)]
        ex._do_web_search = AsyncMock(return_value={"results": [], "images": fake_imgs})
        page1 = await ex._do_web_image_search("manga panel", max_results=2, cursor=0)
        page2 = await ex._do_web_image_search("manga panel", max_results=2, cursor=2)
        assert [x["url"] for x in page1["images"]] == ["https://cdn.example/i0.jpg", "https://cdn.example/i1.jpg"]
        assert page1["next_cursor"] == 2
        assert [x["url"] for x in page2["images"]] == ["https://cdn.example/i2.jpg", "https://cdn.example/i3.jpg"]
        assert page2["next_cursor"] == 4

        out_img = await ex.execute("web_image_search", {"query": "manga panel", "max_results": 2, "cursor": 0})
        assert "next_cursor=2" in out_img
        assert "высший приоритет" not in out_img
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fetch_url_dates_offset_and_batch_survives_error_without_clipping_images(tmp_path: Path):
    html_sample = """
    <html><head>
      <script type="application/ld+json">
        {"@context":"https://schema.org","@type":"Article","datePublished":"2026-12-24T10:00:00Z","dateModified":"2026-12-25","author":{"name":"Mina"}}
      </script>
      <meta property="og:image" content="https://cdn.example.org/hero.png">
    </head><body>
      <article><p>""" + ("Очень длинный текст статьи о манге и искусстве. " * 200) + """</p></article>
    </body></html>
    """
    dates = extract_html_dates(html_sample)
    assert dates["published_at"] == "2026-12-24T10:00:00Z"
    assert dates["modified_at"] == "2026-12-25"
    assert dates["date_source"] == "json_ld"
    assert dates["author"] == "Mina"
    assert extract_html_dates("<html><body><p>No date here</p></body></html>")["published_at"] is None

    db, ex = await _make_executor(tmp_path)
    try:
        class _FakeResp:
            status_code = 200
            content_type = "text/html; charset=utf-8"
            truncated = False
            url = "https://site.example/article-final"

            def __init__(self, body: str) -> None:
                self._body = body
                self.content = body.encode("utf-8")

            def text(self) -> str:
                return self._body

            def raise_for_status(self) -> None:
                return None

        async def _fake_safe_get(url: str, **kw):
            if "broken" in url:
                raise RuntimeError("HTTP 403 Forbidden")
            return _FakeResp(html_sample)

        with patch("slavik_bot.tool_domains.web_suite._call_safe_get", side_effect=_fake_safe_get):
            # Single fetch includes dates + offset pagination
            single = await ex._do_fetch_url("https://site.example/article", offset=0)
            assert "published=2026-12-24T10:00:00Z (json_ld)" in single
            assert "author=Mina" in single
            assert "next_offset=" in single
            assert "https://cdn.example.org/hero.png" in single

            # Batch fetch: 1 failed URL must NOT crash batch AND image section of ok URL must NOT be clipped!
            batch_out = await ex.execute("fetch_url", {"urls": ["https://site.example/article", "https://broken.example/403"]})
            assert "⚠️ Ошибка загрузки" in batch_out
            assert "https://cdn.example.org/hero.png" in batch_out
            assert "ИЗОБРАЖЕНИЯ НА СТРАНИЦЕ" in batch_out
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_reverse_image_search_schema_unrecognized_non_crowding_and_multi_region(tmp_path: Path, monkeypatch):
    # 1. parse_yandex_cbir_html distinguishes schema_unrecognized vs recognized empty state
    unrec = ris.parse_yandex_cbir_html("<html><body>Completely changed layout</body></html>")
    assert unrec["schema_recognized"] is False

    empty_rec_html = f'<div data-state="{_html.escape(json.dumps({"initialState": {"cbirSites": {"sites": []}}}))}"></div>'
    rec = ris.parse_yandex_cbir_html(empty_rec_html)
    assert rec["schema_recognized"] is True

    # 2. SauceNAO thumbnails must NOT crowd out Yandex high-res images + by_provider + providers filter
    fake_sn = {
        "status": "ok (8 pages)",
        "pages": [{"title": f"SN {i}", "url": f"https://pixiv.net/art/{i}", "snippet": "sn", "backend": "saucenao"} for i in range(8)],
        "images": [{"url": f"https://img.saucenao.com/thumb_{i}.jpg", "title": f"SN {i}", "backend": "saucenao"} for i in range(8)],
    }
    fake_ydx = {
        "status": "ok (4 imgs, 2 pages)",
        "pages": [{"title": "Yandex Origin", "url": "https://origin.example/p1", "snippet": "ydx", "backend": "yandex_cbir"}],
        "images": [{"url": f"https://hd.example/full_{i}.png", "title": f"HD {i}", "backend": "yandex_cbir", "width": 1600, "height": 2200} for i in range(4)],
        "visual_tags": ["manga"],
        "ocr_text": "PANEL",
    }
    fake_tm = {"status": "no_high_conf_hits", "anime_matches": []}

    with (
        patch.object(ris, "_search_yandex_cbir", new=AsyncMock(return_value=fake_ydx)),
        patch.object(ris, "_search_saucenao", new=AsyncMock(return_value=fake_sn)),
        patch.object(ris, "_search_tracemoe", new=AsyncMock(return_value=fake_tm)),
    ):
        merged = await ris.reverse_search_image(_png_bytes(), max_results=8, saucenao_api_key="k")
        merged_urls = [im["url"] for im in merged["images"]]
        assert "https://hd.example/full_0.png" in merged_urls
        assert "https://img.saucenao.com/thumb_0.jpg" in merged_urls
        assert len(merged["by_provider"]["yandex_cbir"]["images"]) == 4
        assert len(merged["by_provider"]["saucenao"]["images"]) == 8

        only_y = await ris.reverse_search_image(_png_bytes(), providers=["yandex"])
        assert only_y["backend_status"]["saucenao"] == "skipped"
        assert only_y["backend_status"]["tracemoe"] == "skipped"

    # 3. Multi-region batch reverse via web_image_search
    db, ex = await _make_executor(tmp_path)
    try:
        ws = tmp_path / "ws"
        ws.mkdir()
        raw = _png_bytes(400, 300)
        (ws / "page.png").write_bytes(raw)
        ex._read_ws_file = lambda p: (ws / "page.png", raw)

        seen_sizes: list[tuple[int, int]] = []

        async def _fake_rev(img_bytes, **kw):
            sz = ris.probe_image_size(img_bytes)
            seen_sizes.append(sz)
            return {
                "ok": True,
                "images": [{"url": f"https://cdn.example/hit_{sz[0]}x{sz[1]}.png", "title": "Hit", "description": "ok"}],
                "pages": [],
                "anime_matches": [],
                "visual_tags": [],
                "ocr_text": f"TXT_{sz[0]}",
                "backend_status": {"yandex_cbir": "ok (1 imgs, 0 pages)", "tracemoe": "skipped", "saucenao": "skipped"},
                "by_provider": {},
            }

        monkeypatch.setattr("slavik_bot.reverse_image_search.reverse_search_image", _fake_rev)
        out = await ex.execute(
            "web_image_search",
            {
                "file_path": "page.png",
                "providers": ["yandex"],
                "regions": [
                    {"id": "full"},
                    {"id": "panel", "crop": [0.1, 0.2, 0.5, 0.5]},
                ],
            },
        )
        assert "пакет 2 областей" in out
        assert "Область full" in out
        assert "Область panel" in out
        assert (400, 300) in seen_sizes
        assert (200, 150) in seen_sizes
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_search_notebook_inspected_urls_ignores_skipped_urls_in_body(tmp_path: Path):
    db = Database(tmp_path / "nb.db")
    await db.connect()
    try:
        cid = -100555
        await db.upsert_chat(cid, "NB Chat")
        ok_u = "https://cdn.example/verified_ok.png"
        skip_u = "https://cdn.example/skipped_404.png"
        await record_search_finding(
            db,
            chat_id=cid,
            thread_id=0,
            tool_name="web_inspect_image",
            query_summary="1 URL",
            compact_digest="1 URL проверено: всё чисто",
            full_payload=f"URLs:\n{ok_u}\n\n[пропуск] {skip_u} — ПРОПУЩЕНО: 404\n[1] {ok_u} — OK",
        )
        seen = await list_recent_inspected_urls(db, cid)
        assert ok_u in seen
        assert skip_u not in seen
    finally:
        await db.close()
