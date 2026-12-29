"""Tests for v37.27 Part 2 (37.27-C + 37.27-D):
- Telegram Public post & channel feed extractor (canonicalization, private rejection, albums, videos, pagination)
- Reverse image search EngineHealth (429 RFC 9110 Retry-After cooldown, public SauceNAO serialization, separate buckets)
- Yandex CBIR parser fixes (single-block cbirOcr/cbirOtherSizes, never HTML page as image)
- Independent op='ocr' in multi-region reverse_image_search / web_image_search
- Browser actions.mjs parallel bounded iframe scan, targeted frame_ref, clean Set-of-Mark (real Node.js test)
- Browser open(view=...), media(frame_ref=...), upload_file(artifact=...), timings_ms, and schema budgets
"""
from __future__ import annotations

import asyncio
import datetime
import io
import json
import subprocess
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from PIL import Image

from slavik_bot import link_digest, reverse_image_search as rev
from slavik_bot import social_media as sm
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.tool_domains import browser, browser_agent, browser_files
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


def _png_bytes(w: int = 80, h: int = 80, color: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    im = Image.new("RGB", (w, h), color)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


async def _make_executor(tmp_path: Path):
    db = Database(tmp_path / "test_v3727_p2.sqlite")
    await db.connect()
    settings = Settings(db_path=tmp_path / "test_v3727_p2.sqlite", owner_id=42)
    chat = {"chat_id": -100777, "allow_nsfw": 0, "allow_sandbox": 1, "title": "TestChat"}
    llm = SimpleNamespace(
        ocr_image=AsyncMock(return_value="t.me/vneUMAa перевод главы 12"),
        vision_describe=AsyncMock(return_value="Описание картинки"),
    )
    ctx = ToolContext(
        client=None,
        db=db,
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=None,
        settings=settings,
        llm=llm,
        chat=chat,
        chat_id=-100777,
        sender_id=42,
        sender_name="Embro",
        msg_id=100,
        browser_enabled=True,
    )
    return db, ToolExecutor(ctx)


# ------------------------------------------------------------------------------
# 1. Telegram Public Post & Channel Feed
# ------------------------------------------------------------------------------

def test_telegram_canonicalize_public_and_reject_private():
    assert sm.canonicalize_telegram_url("https://t.me/SteamNetwork/38994") == (
        "https://t.me/SteamNetwork/38994", "post", "SteamNetwork", "38994"
    )
    assert sm.canonicalize_telegram_url("https://t.me/s/vneumaa/2278?single") == (
        "https://t.me/vneumaa/2278", "post", "vneumaa", "2278"
    )
    assert sm.canonicalize_telegram_url("https://t.me/s/vneumaa?before=2278&q=uma&utm=1") == (
        "https://t.me/s/vneumaa?before=2278&q=uma", "feed", "vneumaa", None
    )
    assert sm.canonicalize_telegram_url("https://telegram.me/vneumaa") == (
        "https://t.me/s/vneumaa", "feed", "vneumaa", None
    )
    # Private & reserved links MUST be rejected
    for priv in (
        "https://t.me/+AbCdEfGhIjK",
        "https://t.me/joinchat/AAAAAE12345",
        "https://t.me/c/1234567890/42",
        "https://t.me/addstickers/MyPack",
        "https://t.me/share/url?url=https://example.com",
    ):
        assert sm.canonicalize_telegram_url(priv) is None
        assert sm.detect_social_platform(priv) is None

    assert sm.detect_social_platform("https://t.me/SteamNetwork/38994") == "telegram"
    assert sm.detect_social_platform("https://t.me/s/vneumaa") == "telegram"
    assert sm.resolve_platform_domains("telegram") == ["t.me", "telegram.me"]
    assert sm.is_telegram_media_host("https://cdn4.telesco.pe/file/abc.jpg")
    assert sm.social_download_headers("https://cdn4.telesco.pe/file/abc.jpg")["Referer"] == "https://t.me/"


def test_parse_telegram_post_album_video_forward_and_deleted():
    post_html = """
    <div class="tgme_widget_message js-widget_message" data-post="vneUMAa/2278">
      <div class="tgme_widget_message_author"><a class="tgme_widget_message_owner_name" href="https://t.me/vneUMAa"><span>Вне UMA</span></a></div>
      <div class="tgme_widget_message_forwarded_from">Forwarded from <a class="tgme_widget_message_forwarded_from_name" href="https://t.me/orig_chan">Orig Chan</a></div>
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/img1.jpg')"></a>
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/img2.jpg')"></a>
      <i class="tgme_widget_message_video_thumb" style="background-image:url('https://cdn4.telesco.pe/file/vthumb.jpg')"></i>
      <video src="https://cdn4.telesco.pe/file/clip.mp4?token=abc" class="tgme_widget_message_video"></video>
      <div class="tgme_widget_message_text">Перевод комикса<br/><b>Haru Urara</b></div>
      <span class="tgme_widget_message_views">4.2K</span>
      <a class="tgme_widget_message_date" href="https://t.me/vneUMAa/2278"><time datetime="2026-12-28T12:00:00+00:00">12:00</time></a>
    </div>
    """
    res = sm.parse_telegram_post_html(post_html, "https://t.me/vneUMAa/2278", "vneUMAa", "2278")
    assert res.ok is True
    assert res.platform == "telegram"
    assert res.author == "Вне UMA"
    assert res.author_handle == "vneUMAa"
    assert res.quoted_author == "Orig Chan"
    assert "Перевод комикса\nHaru Urara" in res.text
    assert res.published_at == "2026-12-28T12:00:00+00:00"
    assert res.stats["views"] == "4.2K"
    assert "https://cdn4.telesco.pe/file/img1.jpg" in res.image_urls
    assert "https://cdn4.telesco.pe/file/img2.jpg" in res.image_urls
    assert "https://cdn4.telesco.pe/file/vthumb.jpg" in res.image_urls
    assert res.video_urls == ["https://cdn4.telesco.pe/file/clip.mp4?token=abc"]

    deleted_html = '<div class="tgme_widget_message" data-post="chan/99"><div class="tgme_widget_message_error">Post not found</div></div>'
    del_res = sm.parse_telegram_post_html(deleted_html, "https://t.me/chan/99", "chan", "99")
    assert del_res.ok is False
    assert del_res.error_code == "deleted"


def test_parse_telegram_feed_posts_and_pagination():
    feed_html = """
    <html><head>
      <meta property="og:title" content="Вне UMA">
      <meta property="og:description" content="Переводы комиксов и новости">
    </head><body>
      <a class="tme_messages_more" href="/s/vneumaa?before=2270">Earlier</a>
      <div class="tgme_widget_message" data-post="vneUMAa/2271">
        <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/p1.jpg')"></a>
        <div class="tgme_widget_message_text">Первый пост ленты</div>
        <time datetime="2026-12-27T10:00:00+00:00"></time>
      </div>
      <div class="tgme_widget_message" data-post="vneUMAa/2272">
        <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/p2.jpg')"></a>
        <div class="tgme_widget_message_text">Второй пост ленты</div>
        <time datetime="2026-12-28T10:00:00+00:00"></time>
      </div>
      <a class="tme_messages_more" href="/s/vneumaa?after=2272">Newer</a>
    </body></html>
    """
    feed = sm.parse_telegram_feed_html(feed_html, "https://t.me/s/vneumaa", "vneumaa")
    assert isinstance(feed, sm.SocialFeedResult)
    assert isinstance(feed, sm.SocialPostResult)
    assert feed.ok is True
    assert feed.author == "Вне UMA"
    assert feed.description == "Переводы комиксов и новости"
    assert len(feed.posts) == 2
    assert feed.next_before == "https://t.me/s/vneumaa?before=2270"
    assert feed.next_after == "https://t.me/s/vneumaa?after=2272"
    assert feed.image_urls == ["https://cdn4.telesco.pe/file/p1.jpg", "https://cdn4.telesco.pe/file/p2.jpg"]
    rendered = feed.format_text()
    assert "Вне UMA" in rendered
    assert "https://t.me/vneUMAa/2272" in rendered
    assert "earlier=https://t.me/s/vneumaa?before=2270" in rendered


@pytest.mark.asyncio
async def test_extract_telegram_post_private_and_link_digest_integration():
    priv_res = await sm.extract_telegram_post("https://t.me/+SecretInvite123")
    assert priv_res.ok is False and priv_res.error_code == "private"

    fake_feed_html = """
    <meta property="og:title" content="Test Channel">
    <div class="tgme_widget_message" data-post="testchan/10">
      <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn4.telesco.pe/file/a10.jpg')"></a>
      <div class="tgme_widget_message_text">Пост 10 из публичного канала</div>
    </div>
    """
    fake_resp = SimpleNamespace(status_code=200, text=lambda: fake_feed_html)
    with patch("slavik_bot.social_media.safe_get", new=AsyncMock(return_value=fake_resp)):
        digest = await link_digest.fetch_link_content("https://t.me/s/testchan")
    assert digest["kind"] == "telegram"
    assert "Пост 10 из публичного канала" in digest["text"]
    assert digest["image_urls"] == ["https://cdn4.telesco.pe/file/a10.jpg"]


# ------------------------------------------------------------------------------
# 2. Reverse Image Search: EngineHealth Cooldown, CBIR fixes, and op='ocr'
# ------------------------------------------------------------------------------

def test_parse_retry_after_rfc9110_and_cbir_single_block_fixes():
    assert rev.parse_retry_after("42") == 42.0
    assert rev.parse_retry_after("") == 60.0
    assert rev.parse_retry_after("not-a-date", default=45.0) == 45.0
    future_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=90)
    secs = rev.parse_retry_after(format_datetime(future_dt, usegmt=True))
    assert 70.0 <= secs <= 105.0

    # Single-block cbirOcr-only HTML must be recognized
    ocr_state = json.dumps({"initialState": {"cbirOcr": {"plainText": "  JOB APPLICATION  "}}})
    ocr_html = f'<div data-state="{ocr_state.replace(chr(34), "&quot;")}"></div>'
    p_ocr = rev.parse_yandex_cbir_html(ocr_html)
    assert p_ocr["schema_recognized"] is True
    assert p_ocr["ocr_text"] == "JOB APPLICATION"

    # Single-block cbirOtherSizes-only HTML: NEVER emit webpage item['url'] as an image!
    os_state = json.dumps({
        "initialState": {
            "cbirOtherSizes": {
                "sites": [
                    {"title": "HTML only", "url": "https://example.org/post/123.html"},
                    {
                        "title": "Real hi-res",
                        "url": "https://example.org/post/456.html",
                        "originalImage": {"url": "https://cdn.example.org/orig.png", "width": 1600, "height": 1200},
                    },
                ]
            }
        }
    })
    os_html = f'<div data-state="{os_state.replace(chr(34), "&quot;")}"></div>'
    p_os = rev.parse_yandex_cbir_html(os_html)
    assert p_os["schema_recognized"] is True
    assert [im["url"] for im in p_os["images"]] == ["https://cdn.example.org/orig.png"]
    assert p_os["images"][0]["match_kind"] == "other_size"
    assert [pg["url"] for pg in p_os["pages"]] == ["https://example.org/post/123.html"]


@pytest.mark.asyncio
async def test_engine_health_429_cooldown_serialization_and_bucket_isolation():
    rev.reset_engine_health()
    calls = {"saucenao_public": 0, "saucenao_api": 0, "iqdb": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "saucenao.com":
            if "api_key" in request.url.params:
                calls["saucenao_api"] += 1
                return httpx.Response(200, json={"results": []})
            calls["saucenao_public"] += 1
            return httpx.Response(429, headers={"Retry-After": "120"}, text="Too Many Requests")
        if host == "iqdb.org":
            calls["iqdb"] += 1
            return httpx.Response(200, text="<html>iqdb No relevant matches</html>")
        return httpx.Response(200, text="<html></html>")

    jpg = _png_bytes(40, 40)
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        # 4 concurrent public SauceNAO calls: lock serializes them so ONLY 1 hits 429; 3 get instant cooldown!
        sn_outs = await asyncio.gather(*(
            rev._search_saucenao(client, jpg, api_key="", allow_nsfw=False)
            for _ in range(4)
        ))
        assert calls["saucenao_public"] == 1
        statuses = [o["status"] for o in sn_outs]
        assert statuses.count("rate_limited") == 1
        assert statuses.count("cooldown") == 3
        assert all(o.get("retry_after", 0) > 100 for o in sn_outs)

        # Public SauceNAO cooldown does NOT affect SauceNAO API bucket or IQDB!
        api_out = await rev._search_saucenao(client, jpg, api_key="secret-key", allow_nsfw=False)
        iqdb_out = await rev._search_iqdb(client, jpg, allow_nsfw=False)
        assert calls["saucenao_api"] == 1
        assert api_out["status"] == "no_matches"
        assert calls["iqdb"] == 1
        assert iqdb_out["status"] == "no_matches"

    rev.reset_engine_health()


@pytest.mark.asyncio
async def test_reverse_regions_independent_ocr_skips_reverse_engines(tmp_path: Path):
    db, ex = await _make_executor(tmp_path)
    try:
        img_bytes = _png_bytes(120, 120)
        ex._load_source_image_bytes = AsyncMock(return_value=(img_bytes, "msg:#47777", ""))
        fake_rev = AsyncMock(return_value={
            "ok": True,
            "images": [{"url": "https://cdn.example.org/p.jpg", "title": "Panel", "description": "Match", "match_kind": "other_size"}],
            "pages": [],
            "anime_matches": [],
            "visual_tags": ["manga"],
            "ocr_text": "",
            "backend_status": {"yandex_cbir": "ok", "iqdb": "no_matches", "saucenao": "cooldown (45s)", "tracemoe": "no_matches"},
        })
        with patch("slavik_bot.reverse_image_search.reverse_search_image", new=fake_rev):
            out = await ex.execute("web_image_search", {
                "source_msg_id": 47777,
                "regions": [
                    {"id": "watermark", "crop": [0.0, 0.8, 1.0, 0.2], "op": "ocr"},
                    {"id": "art_panel", "crop": [0.0, 0.0, 1.0, 0.8], "op": "search"},
                ],
            })
        assert fake_rev.await_count == 1  # OCR region did NOT hit reverse engines!
        assert ex.ctx.llm.ocr_image.await_count == 1
        assert "[OCR]" in out
        assert "t.me/vneUMAa перевод главы 12" in out
        assert "[other_size]" in out
        assert "cooldown (45s)" in out
    finally:
        await db.close()


# ------------------------------------------------------------------------------
# 3. Browser: Parallel Bounded Iframes, Targeted frame_ref, Clean SoM (Node.js)
# ------------------------------------------------------------------------------

def test_actions_mjs_parallel_iframe_budget_targeted_ref_and_clean_som():
    actions_path = Path(__file__).resolve().parents[1] / "deploy" / "browser" / "actions.mjs"
    script = f"""
import assert from 'node:assert/strict';
import {{ scan, scene, annotatedScreenshot }} from {json.dumps(actions_path.as_uri())};

// 1. Parallel bounded iframe budget: 1 fast main frame + 12 slow frames (3s each), childBudgetMs=450
let childEvalCount = 0;
const makeFrame = (url, delayMs, mediaUrl, tokenSeed) => ({{
  url: () => url,
  isDetached: () => false,
  async evaluate(fn, arg) {{
    if (delayMs > 0) {{
      childEvalCount++;
      await new Promise(r => setTimeout(r, delayMs));
    }}
    return {{
      token: tokenSeed,
      rows: [{{
        node: 1, legacy: 0, kind: 'img',
        variants: [{{ ref: 'v1', via: 'src', url: mediaUrl }}],
        rect: [0, 0, 400, 300], rendered: [400, 300], natural: [800, 600],
        visible: true, loaded: true, policy: '',
      }}],
      matches: [], overlays: [], anchors: [], screen: [1280, 800], legacy: 1,
    }};
  }},
}});

const mainF = makeFrame('https://knowyourmeme.com/memes/job-application', 0, 'https://i.kym-cdn.com/cover.jpg', 'tok_main');
const fastChild = makeFrame('https://embed.example.com/gallery', 20, 'https://embed.example.com/art.png', 'tok_child1');
const slowChildren = Array.from({{ length: 12 }}, (_, i) =>
  makeFrame(`https://slow-frame-${{i}}.example.net/ad`, 3000, `https://slow-frame-${{i}}.example.net/x.png`, `tok_s${{i}}`)
);
const page = {{
  url: () => 'https://knowyourmeme.com/memes/job-application',
  mainFrame: () => mainF,
  frames: () => [mainF, fastChild, ...slowChildren],
}};

const t0 = Date.now();
const sc = await scene(page, {{ childBudgetMs: 450 }});
const dt = Date.now() - t0;
assert.ok(dt < 1100, `expected bounded scan < 1100ms, got ${{dt}}ms`);
assert.equal(sc.frames_total, 14);
assert.equal(sc.frames_scanned, 2); // main + fastChild
assert.ok(sc.frames_failed >= 1, 'slow frames in first pool wave should fail timeout');
assert.ok(sc.frames_pending >= 4, 'queued slow frames should remain pending after shared deadline');
assert.equal(sc.partial, true);
assert.ok(sc.media.some(m => m.url === 'https://i.kym-cdn.com/cover.jpg'));
assert.ok(sc.media.some(m => m.url === 'https://embed.example.com/art.png'));

// 2. Targeted frame_ref evaluates ONLY that single frame (0 calls to slow iframes!)
const childRef = sc.frames.find(f => f.frame_url === 'https://embed.example.com/gallery').frame_ref;
const beforeCalls = childEvalCount;
const targeted = await scene(page, {{ frame_ref: childRef }});
assert.equal(targeted.frames_scanned, 1);
assert.equal(targeted.partial, false);
assert.equal(targeted.media.length, 1);
assert.equal(targeted.media[0].url, 'https://embed.example.com/art.png');
assert.equal(childEvalCount, beforeCalls + 1); // ONLY fastChild was evaluated!

// 3. Clean Set-of-Mark skips empty transparent wrappers and occluded controls, keeps real controls & SVG icon buttons
const mockElements = {{
  imgReal: {{ localName: 'img', currentSrc: 'https://cdn.example/pic.jpg', alt: 'Hero', title: '', rect: {{ left: 10, top: 10, right: 310, bottom: 210, width: 300, height: 200 }}, style: {{ visibility: 'visible', display: 'block', opacity: '1', pointerEvents: 'auto' }}, attrs: {{}}, children: [], parentElement: null }},
  emptyAdLink: {{ localName: 'a', innerText: '   ', rect: {{ left: 350, top: 10, right: 650, bottom: 210, width: 300, height: 200 }}, style: {{ visibility: 'visible', display: 'block', opacity: '1', pointerEvents: 'auto' }}, attrs: {{ href: 'https://ad.example' }}, children: [], parentElement: null }},
  occludedBtn: {{ localName: 'button', innerText: 'Hidden behind modal', rect: {{ left: 10, top: 240, right: 160, bottom: 280, width: 150, height: 40 }}, style: {{ visibility: 'visible', display: 'block', opacity: '1', pointerEvents: 'auto' }}, attrs: {{}}, children: [], parentElement: null, _occluded: true }},
  svgIconBtn: {{ localName: 'button', innerText: '', rect: {{ left: 200, top: 240, right: 240, bottom: 280, width: 40, height: 40 }}, style: {{ visibility: 'visible', display: 'inline-flex', opacity: '1', pointerEvents: 'auto' }}, attrs: {{ 'aria-label': 'Close' }}, children: [{{ localName: 'svg', rect: {{ left: 208, top: 248, right: 232, bottom: 272, width: 24, height: 24 }}, style: {{ visibility: 'visible', display: 'block', opacity: '1' }} }}], parentElement: null }},
  textLink: {{ localName: 'a', innerText: 'Read more', rect: {{ left: 260, top: 240, right: 380, bottom: 275, width: 120, height: 35 }}, style: {{ visibility: 'visible', display: 'inline', opacity: '1', pointerEvents: 'auto' }}, attrs: {{ href: 'https://example.com/more' }}, children: [], parentElement: null }},
}};
for (const e of Object.values(mockElements)) {{
  e.nodeType = 1;
  e.getBoundingClientRect = () => e.rect;
  e.getAttribute = (k) => e.attrs[k] ?? null;
  e.querySelectorAll = () => e.children;
  e.contains = (other) => other === e || e.children.includes(other);
  for (const ch of e.children) {{
    ch.nodeType = 1;
    ch.getBoundingClientRect = () => ch.rect;
    ch.parentElement = e;
  }}
}}
const modalBlocker = {{ nodeType: 1, contains: () => false }};
const somPage = {{
  async evaluate(fn, arg) {{
    globalThis.innerWidth = 1280;
    globalThis.innerHeight = 800;
    globalThis.getComputedStyle = (el) => el.style;
    globalThis.document = {{
      getElementById: () => null,
      createElement: () => ({{ style: {{}}, appendChild() {{}} }}),
      documentElement: {{ appendChild() {{}} }},
      querySelectorAll: (sel) => sel === 'img,canvas'
        ? [mockElements.imgReal]
        : [mockElements.emptyAdLink, mockElements.occludedBtn, mockElements.svgIconBtn, mockElements.textLink],
      elementFromPoint: (px, py) => {{
        for (const el of Object.values(mockElements)) {{
          const r = el.rect;
          if (px >= r.left && px <= r.right && py >= r.top && py <= r.bottom) {{
            return el._occluded ? modalBlocker : el;
          }}
        }}
        return null;
      }},
    }};
    return fn(arg);
  }},
  async screenshot() {{ return Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0, 0, 0, 0]); }},
}};
const somRes = await annotatedScreenshot(somPage, {{}});
const labels = somRes.meta.marks.map(m => `${{m.kind}}:${{m.text}}`);
assert.deepEqual(labels, ['image:Hero', 'control:Close', 'control:Read more']);
console.log('NODE_ACTIONS_TESTS_OK', JSON.stringify({{ dt, labels }}));
"""
    proc = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "NODE_ACTIONS_TESTS_OK" in proc.stdout


@pytest.mark.asyncio
async def test_browser_open_view_media_frame_ref_and_upload_artifact(tmp_path: Path):
    db, ex = await _make_executor(tmp_path)
    seen_ops: list[dict] = []
    uploaded_payloads: list[tuple[dict, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/tabs":
            return httpx.Response(200, json={"tabId": "t1", "url": "https://example.com/", "title": "Example"})
        if request.method == "GET" and request.url.path == "/tabs":
            return httpx.Response(200, json={"tabs": [{"tabId": "t1", "url": "https://example.com/", "title": "Example"}]})
        if request.method == "POST" and request.url.path == "/tabs/t1/slavik":
            body = json.loads(request.content.decode())
            seen_ops.append(body)
            if body.get("op") == "read":
                return httpx.Response(200, json={"url": "https://example.com/", "title": "Example", "text": "Hello", "totalChars": 5, "hasMore": False})
            if body.get("op") == "media":
                return httpx.Response(200, json={"media": [], "frames_total": 3, "frames_scanned": 1, "partial": False, "elapsed_ms": 12})
        if request.method == "POST" and request.url.path == "/tabs/t1/slavik-upload":
            uploaded_payloads.append((dict(request.url.params), request.content))
            return httpx.Response(200, json={"ok": True, "method": "input_file", "fileName": request.url.params.get("fileName"), "bytes": len(request.content)})
        return httpx.Response(404)

    api = httpx.AsyncClient(base_url="http://127.0.0.1:9381", transport=httpx.MockTransport(handler))
    try:
        with patch("slavik_bot.tool_domains.browser.assert_public_url", new=AsyncMock()):
            # 1. open(view="none") skips snapshot/read/media and records timings_ms
            r_none = await browser._run(api, "sl-testuser", ex.ctx, {"action": "open", "url": "https://example.com/", "view": "none"}, executor=ex)
            assert r_none["tab"] == "t1"
            assert "create_tab_ms" in r_none["timings_ms"]
            assert seen_ops == []

            # 2. open(view="read")
            r_read = await browser._run(api, "sl-testuser", ex.ctx, {"action": "open", "url": "https://example.com/", "view": "read"}, executor=ex)
            assert r_read["text"] == "Hello"
            assert "read_ms" in r_read["timings_ms"]

            # 3. media(frame_ref="f2") forwards frame_ref to /slavik
            r_med = await browser._run(api, "sl-testuser", ex.ctx, {"action": "media", "tab": "t1", "frame_ref": "f2"}, executor=ex)
            assert seen_ops[-1]["op"] == "media"
            assert seen_ops[-1]["frame_ref"] == "f2"
            assert r_med["frames_scanned"] == 1

            # 4. upload_file(artifact=...) reads actor-scoped artifact and posts bytes
            sample_png = _png_bytes(48, 48)
            with patch("slavik_bot.tool_domains.browser_files.read_artifact", new=AsyncMock(return_value=("panel.png", sample_png))):
                r_up = await browser._run(
                    api, "sl-testuser", ex.ctx,
                    {"action": "upload_file", "tab": "t1", "artifact": "a" * 24 + "_panel.png"},
                    executor=ex,
                )
            assert r_up["ok"] is True
            assert len(uploaded_payloads) == 1
            assert uploaded_payloads[0][1] == sample_png
            assert uploaded_payloads[0][0]["fileName"] == "panel.png"
    finally:
        await api.aclose()
        await db.close()


def test_schema_budgets_and_browser_agent_parity():
    assert len(TOOL_SCHEMAS) == 55
    ser = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(ser) < 30_850
    assert "anyOf" not in ser
    assert "anyOf" not in json.dumps(browser.TOOL_SCHEMA)
    assert "anyOf" not in json.dumps(browser_agent._SUB_TOOL_SCHEMA)
    sub_props = browser_agent._SUB_TOOL_SCHEMA[0]["function"]["parameters"]["properties"]
    assert "view" in sub_props
    assert "artifact" in sub_props
    assert "send" not in browser_agent._SUB_ACTIONS
    compact = browser_agent._browse_json({
        "tab": "t1", "frames_total": 10, "frames_scanned": 2, "frames_pending": 6,
        "frames_failed": 2, "partial": True, "elapsed_ms": 1820, "timings_ms": {"create_tab_ms": 900},
        "blob": "x" * 9000,
    }, budget=600)
    parsed = json.loads(compact)
    assert parsed["frames_total"] == 10
    assert parsed["frames_pending"] == 6
    assert parsed["partial"] is True
    assert parsed["timings_ms"] == {"create_tab_ms": 900}


@pytest.mark.asyncio
async def test_fetch_url_telegram_deleted_and_private_and_browser_cold_start_retry(tmp_path: Path):
    from slavik_bot.image_utils import build_vision_fallback_chain

    db, ex = await _make_executor(tmp_path)
    try:
        # 1. Private Telegram link returns factual message without touching HTTP
        out_priv = await ex._do_fetch_url("https://t.me/+InviteHash123")
        assert "Приватная ссылка Telegram" in out_priv

        # 2. Deleted Telegram post returns factual error without falling through to raw HTML
        deleted = sm.SocialPostResult(
            ok=False, platform="telegram", canonical_url="https://t.me/DeletedChan/999",
            backend="telegram_embed", error_code="deleted", error="Channel with username @DeletedChan not found",
        )
        with (
            patch("slavik_bot.tool_domains.web_suite.extract_social_post", new=AsyncMock(return_value=deleted)),
            patch("slavik_bot.tool_domains.web_suite._call_safe_get", new=AsyncMock(side_effect=AssertionError("should not fall through"))),
        ):
            out_del = await ex._do_fetch_url("https://t.me/DeletedChan/999")
        assert "DeletedChan not found" in out_del

        # 3. Browser POST /tabs retries once on HTTP 500 cold-start race
        attempts = {"post_tabs": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "POST" and request.url.path == "/tabs":
                attempts["post_tabs"] += 1
                if attempts["post_tabs"] == 1:
                    return httpx.Response(500, json={"error": "new page retry timed out"})
                return httpx.Response(200, json={"tabId": "t_warm", "url": "https://example.com/", "title": "Example"})
            return httpx.Response(404)

        api = httpx.AsyncClient(base_url="http://127.0.0.1:9381", transport=httpx.MockTransport(handler))
        try:
            with patch("slavik_bot.tool_domains.browser.assert_public_url", new=AsyncMock()):
                res_open = await browser._run(api, "sl-test", ex.ctx, {"action": "open", "url": "https://example.com/", "view": "none"}, executor=ex)
            assert attempts["post_tabs"] == 2
            assert res_open["tab"] == "t_warm"
        finally:
            await api.aclose()

        # 4. Vision fallback chain puts OpenCode Go AFTER primary google flash-lite
        s_oc = SimpleNamespace(
            google_genai_api_keys=("k1",),
            opencode_go_api_key="oc_sk_test",
            openrouter_api_key="",
            cliproxy_api_key="cp_test",
            custom_llm_base_url="",
            custom_llm_api_key="",
        )
        chain = build_vision_fallback_chain("gemini-3.5-flash-lite", settings=s_oc)
        assert chain[0] == "gemini-3.5-flash-lite"
        assert "opencode-go/muse-ember-1.1" in chain
        assert "opencode-go/deepseek-v4.1-flash" in chain
        assert chain.index("opencode-go/muse-ember-1.1") > chain.index("gemini-3.5-flash-lite")
    finally:
        await db.close()

