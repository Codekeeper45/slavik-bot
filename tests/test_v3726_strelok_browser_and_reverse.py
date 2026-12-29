"""v37.26 tests: STRELOK live-benchmark fixes:
- Fast actions.mjs media scan & resources-first downloadMedia (Danbooru/CDN 403 fix)
- Set-of-Mark screenshot(annotate=True) returning marks
- Passive JS loader settle on browser open
- IQDB HTML parser + SauceNAO public HTML fallback (>=60% similarity) + 4-engine reverse_search_image
"""
from __future__ import annotations

import base64
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from PIL import Image

from slavik_bot import reverse_image_search as ris
from slavik_bot.tool_domains import browser
from slavik_bot.tools import ToolContext


def _png_bytes(w: int = 120, h: int = 120) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (90, 140, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_parse_iqdb_html_filters_similarity_and_nsfw():
    sample_html = """
    <html><head><title>IQDB</title></head><body>
      <table><tr><th>Your image</th></tr></table>
      <table>
        <tr><th>Best match</th></tr>
        <tr><td class="image"><a href="//anime-pictures.net/posts/11259376"><img src="/ap/a/b/c.jpg"></a></td></tr>
        <tr><td>1200×1200 [Safe]</td></tr>
        <tr><td>92% similarity</td></tr>
      </table>
      <table>
        <tr><th>Additional match</th></tr>
        <tr><td class="image"><a href="//danbooru.donmai.us/posts/99"><img src="/danbooru/x.jpg"></a></td></tr>
        <tr><td>1000×1000 [Explicit]</td></tr>
        <tr><td>88% similarity</td></tr>
      </table>
      <table>
        <tr><th>Possible match</th></tr>
        <tr><td class="image"><a href="//konachan.com/post/show/1"><img src="/k/1.jpg"></a></td></tr>
        <tr><td>800×600 [Safe]</td></tr>
        <tr><td>43% similarity</td></tr>
      </table>
    </body></html>
    """
    sfw = ris.parse_iqdb_html(sample_html, allow_nsfw=False)
    assert sfw["schema_recognized"] is True
    assert len(sfw["pages"]) == 1
    assert sfw["pages"][0]["url"] == "https://anime-pictures.net/posts/11259376"
    assert sfw["pages"][0]["similarity"] == 92.0
    assert sfw["images"][0]["url"] == "https://iqdb.org/ap/a/b/c.jpg"

    nsfw = ris.parse_iqdb_html(sample_html, allow_nsfw=True)
    assert len(nsfw["pages"]) == 2
    assert any("danbooru.donmai.us" in p["url"] for p in nsfw["pages"])

    broken = ris.parse_iqdb_html("<html><body>unrelated</body></html>")
    assert broken["schema_recognized"] is False


def test_parse_saucenao_html_strict_threshold_and_links():
    sample_html = """
    <html><body><div class="resulttable">
      <div class="result">
        <div class="resultimage"><img data-src="https://img3.saucenao.com/res/pixiv/123.jpg" src="blank.gif"></div>
        <div class="resultsimilarityinfo">89.42%</div>
        <div class="resulttitle"><strong>Haru Urara Comic</strong></div>
        <a href="https://www.pixiv.net/artworks/12345678">Pixiv</a>
        <a href="https://twitter.com/#!/SauceNAO">ignore</a>
      </div>
      <div class="result">
        <div class="resultsimilarityinfo">45.10%</div>
        <div class="resulttitle"><strong>Noise Hit</strong></div>
        <a href="https://www.pixiv.net/artworks/99999999">Noise</a>
      </div>
    </div></body></html>
    """
    parsed = ris.parse_saucenao_html(sample_html, allow_nsfw=False)
    assert parsed["schema_recognized"] is True
    assert len(parsed["pages"]) == 1
    assert parsed["pages"][0]["url"] == "https://www.pixiv.net/artworks/12345678"
    assert parsed["pages"][0]["title"] == "Haru Urara Comic"
    assert parsed["images"][0]["url"] == "https://img3.saucenao.com/res/pixiv/123.jpg"


@pytest.mark.asyncio
async def test_reverse_search_image_runs_iqdb_and_supports_provider_filter():
    fake_y = {"status": "no_matches", "images": [], "pages": [], "visual_tags": [], "ocr_text": ""}
    fake_t = {"status": "no_high_conf_hits", "anime_matches": []}
    fake_s = {"status": "no_matches", "images": [], "pages": []}
    fake_i = {
        "status": "ok (1 pages)",
        "pages": [{"title": "IQDB (danbooru.donmai.us)", "url": "https://danbooru.donmai.us/posts/77", "snippet": "sim=94%", "backend": "iqdb", "similarity": 94.0}],
        "images": [{"url": "https://iqdb.org/danbooru/77.jpg", "source_url": "https://danbooru.donmai.us/posts/77", "title": "IQDB", "backend": "iqdb"}],
    }
    with (
        patch.object(ris, "_search_yandex_cbir", new=AsyncMock(return_value=fake_y)),
        patch.object(ris, "_search_tracemoe", new=AsyncMock(return_value=fake_t)),
        patch.object(ris, "_search_saucenao", new=AsyncMock(return_value=fake_s)),
        patch.object(ris, "_search_iqdb", new=AsyncMock(return_value=fake_i)),
    ):
        res = await ris.reverse_search_image(_png_bytes())
        assert res["ok"] is True
        assert res["backend_status"]["iqdb"] == "ok (1 pages)"
        assert res["pages"][0]["url"] == "https://danbooru.donmai.us/posts/77"
        assert len(res["by_provider"]["iqdb"]["pages"]) == 1

        iqdb_only = await ris.reverse_search_image(_png_bytes(), providers=["iqdb"])
        assert iqdb_only["backend_status"]["yandex_cbir"] == "skipped"
        assert iqdb_only["backend_status"]["iqdb"] == "ok (1 pages)"


@pytest.mark.asyncio
async def test_browser_annotate_and_js_loader_passive_wait(tmp_path: Path, monkeypatch):
    key = tmp_path / "access"
    key.write_text("CAMOFOX_ACCESS_KEY=test-key")
    monkeypatch.setattr(browser, "ACCESS", key)
    monkeypatch.setattr(browser, "BASE", "http://127.0.0.1:9381")
    monkeypatch.setattr(browser, "assert_public_url", AsyncMock())

    png = _png_bytes(320, 240)
    calls: list[tuple[str, str, dict]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        calls.append((req.method, req.url.path, body))
        if req.url.path == "/tabs" and req.method == "POST":
            return httpx.Response(200, json={"tabId": "t1", "url": "https://example.org/", "title": "Just a moment..."})
        if req.url.path == "/tabs" and req.method == "GET":
            return httpx.Response(200, json={"tabs": [{"tabId": "t1", "url": "https://example.org/", "title": "Loaded"}]})
        if req.url.path == "/tabs/t1/wait":
            return httpx.Response(200, json={"ready": True})
        if req.url.path == "/tabs/t1/snapshot":
            return httpx.Response(200, json={"url": "https://example.org/", "snapshot": "Loaded page"})
        if req.url.path == "/tabs/t1/slavik" and body.get("op") == "screen":
            assert body.get("annotate") is True
            meta = {"method": "screenshot", "capture_kind": "rendered_screenshot", "mime": "image/png",
                    "marks": [{"mark": 1, "kind": "image", "tag": "img", "rect": [10, 10, 100, 100], "center": [60, 60]}]}
            hdr = base64.b64encode(json.dumps(meta).encode()).decode()
            return httpx.Response(200, content=png, headers={"X-Slavik-Meta": hdr})
        raise AssertionError(f"Unexpected {req.method} {req.url}")

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(browser.httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(_handler), **kw))

    ctx = ToolContext(
        client=None, db=None, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
        sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "b.db", cache_dir=tmp_path / "c"),
        chat={}, chat_id=-10055, msg_id=5, sender_id=2, sender_name="ST", thread_id=0, browser_enabled=True,
    )
    ex = SimpleNamespace(ctx=ctx)
    op_res = json.loads(await browser.run(ctx, {"action": "open", "url": "https://example.org/"}, executor=ex))
    assert op_res["tab"] == "t1"
    assert any(p == "/tabs/t1/wait" for _, p, _ in calls)

    sc_res = json.loads(await browser.run(ctx, {"action": "screenshot", "tab": "t1", "annotate": True}, executor=ex))
    assert sc_res["marks"][0]["mark"] == 1
    assert sc_res["marks"][0]["center"] == [60, 60]


def test_actions_mjs_syntax_and_resources_first_present():
    js_path = Path(__file__).resolve().parents[1] / "deploy" / "browser" / "actions.mjs"
    src = js_path.read_text(encoding="utf-8")
    assert "cachedResourceByUrl" in src
    assert "annotatedScreenshot" in src
    assert "evalWithTimeout" in src
    proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
