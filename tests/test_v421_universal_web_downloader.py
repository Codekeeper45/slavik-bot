"""v42.1 verification suite: Universal Web & Media Downloader.

Tests:
1. netguard domain-aware UA (POLITE_BOT_UA for Wikimedia/Archive, Chrome UA elsewhere) + 429/403 retry.
2. web_fetcher URL rewrites (Wikimedia File/Special:Redirect, GitHub blob, GitLab blob, Google Drive,
   Dropbox dl=1, Pixeldrain, Pastebin) + Cloud APIs (Yandex Disk, Internet Archive metadata) +
   HTML5 embedded `<audio>`/`<video>`/`<a download>`/HLS extraction.
3. sandbox_bridge cascading `fetch_file`: resolves Wikimedia/HTML5/Cloud/yt-dlp/Camofox 429 fallback,
   still cleanly rejects plain HTML landing pages with zero downloadable assets.
4. video_studio unlocked yt-dlp extractors (`["default", "-generic"]`), Wikimedia Commons audio search,
   and multi-source `download_audio_track` cascade (youtube -> soundcloud -> wikimedia).
5. browser(action="download", url=...) escalates on 429/503 and auto-opens/closes an ephemeral
   Camofox tab when no tab is currently open.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from slavik_bot import netguard, video_studio, web_fetcher
from slavik_bot.netguard import BROWSER_UA, POLITE_BOT_UA, SafeResponse, default_ua_for_url
from slavik_bot.tool_domains import browser, browser_files, sandbox_bridge as sb


# ---------------------------------------------------------------------------
# 1. Domain-aware UA + safe_get 429/403 profile-switch retry
# ---------------------------------------------------------------------------

def test_netguard_domain_aware_user_agent():
    assert default_ua_for_url("https://commons.wikimedia.org/wiki/File:Gymnopedie_No._1..ogg") == POLITE_BOT_UA
    assert default_ua_for_url("https://upload.wikimedia.org/wikipedia/commons/b/b7/Gymnopedie_No._1..ogg") == POLITE_BOT_UA
    assert default_ua_for_url("https://archive.org/metadata/Gymnopedie_201309") == POLITE_BOT_UA
    assert default_ua_for_url("https://example.com/file.mp3") == BROWSER_UA
    assert "Chrome/" in BROWSER_UA
    assert "http" in POLITE_BOT_UA


@pytest.mark.asyncio
async def test_netguard_safe_get_retries_429_with_alternate_ua(monkeypatch):
    seen_uas: list[str] = []
    seen_refs: list[str] = []

    async def _fake_once(hc, url, *, cap, max_redirects, return_redirect, base_headers, ua_override=None):
        ua = ua_override or default_ua_for_url(url)
        seen_uas.append(ua)
        seen_refs.append(base_headers.get("Referer", ""))
        if len(seen_uas) == 1:
            return SafeResponse(url=url, status_code=429, headers={"retry-after": "0"}, content=b"too many", truncated=False)
        return SafeResponse(url=url, status_code=200, headers={"content-type": "audio/ogg"}, content=b"OggS1234", truncated=False)

    monkeypatch.setattr(netguard, "_safe_get_once", _fake_once)
    res = await netguard.safe_get("https://cdn.example.org/song.ogg", timeout=15.0)
    assert res.status_code == 200
    assert res.content == b"OggS1234"
    assert len(seen_uas) == 2
    assert seen_uas[0] == BROWSER_UA and seen_uas[1] == POLITE_BOT_UA
    assert seen_refs[1] == "https://cdn.example.org/"


# ---------------------------------------------------------------------------
# 2. web_fetcher: Rewrites, Cloud APIs & HTML5 Embedded Media Extraction
# ---------------------------------------------------------------------------

def test_web_fetcher_direct_rewrites():
    u1, r1 = web_fetcher.rewrite_direct_download_url("https://commons.wikimedia.org/wiki/File:Gymnopedie_No._1..ogg")
    assert r1 == "wikimedia_filepath" and u1 == "https://commons.wikimedia.org/wiki/Special:FilePath/Gymnopedie_No._1..ogg"

    u2, r2 = web_fetcher.rewrite_direct_download_url("https://commons.wikimedia.org/wiki/Special:Redirect/file/Gymnopedie_No._1..ogg")
    assert r2 == "wikimedia_filepath" and u2.endswith("/Special:FilePath/Gymnopedie_No._1..ogg")

    u3, r3 = web_fetcher.rewrite_direct_download_url("https://github.com/org/repo/blob/main/data/sample.csv")
    assert r3 == "github_raw" and u3 == "https://raw.githubusercontent.com/org/repo/main/data/sample.csv"

    u4, r4 = web_fetcher.rewrite_direct_download_url("https://drive.google.com/file/d/1AbCdEfGhIjKlMnOpQr/view?usp=sharing")
    assert r4 == "gdrive_direct" and "id=1AbCdEfGhIjKlMnOpQr" in u4 and "confirm=t" in u4

    u5, r5 = web_fetcher.rewrite_direct_download_url("https://www.dropbox.com/s/abc123/track.mp3?dl=0")
    assert r5 == "dropbox_dl1" and "dl=1" in u5

    u6, r6 = web_fetcher.rewrite_direct_download_url("https://pixeldrain.com/u/XyZ12345")
    assert r6 == "pixeldrain_direct" and u6 == "https://pixeldrain.com/api/file/XyZ12345?download"

    u7, r7 = web_fetcher.rewrite_direct_download_url("https://pastebin.com/AbCd1234")
    assert r7 == "pastebin_raw" and u7 == "https://pastebin.com/raw/AbCd1234"

    u8, r8 = web_fetcher.rewrite_direct_download_url("https://docs.google.com/document/d/1AbCdEfGhIjKlMn/edit", preferred_ext=".docx")
    assert r8 == "google_document_export" and u8 == "https://docs.google.com/document/d/1AbCdEfGhIjKlMn/export?format=docx"

    u9, r9 = web_fetcher.rewrite_direct_download_url("https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMn/edit")
    assert r9 == "google_spreadsheets_export" and u9.endswith("/export?format=xlsx")

    u10, r10 = web_fetcher.rewrite_direct_download_url("https://huggingface.co/org/model/blob/main/config.json")
    assert r10 == "huggingface_resolve" and u10 == "https://huggingface.co/org/model/resolve/main/config.json"

    u11, r11 = web_fetcher.rewrite_direct_download_url("https://github.com/org/repo/tree/main")
    assert r11 == "github_branch_zip" and u11 == "https://github.com/org/repo/archive/refs/heads/main.zip"

    u12, r12 = web_fetcher.rewrite_direct_download_url("https://sourceforge.net/projects/proj/files/v1/app.zip")
    assert r12 == "sourceforge_download" and u12.endswith("/app.zip/download")


@pytest.mark.asyncio
async def test_web_fetcher_cloud_apis_yandex_and_archive():
    async def _fake_get(url, **kw):
        if "cloud-api.yandex.net" in url:
            return SafeResponse(
                url=url, status_code=200, headers={"content-type": "application/json"},
                content=json.dumps({"href": "https://downloader.disk.yandex.ru/disk/abc/book.pdf"}).encode(),
            )
        if "archive.org/metadata/Gymnopedie_201309" in url:
            return SafeResponse(
                url=url, status_code=200, headers={"content-type": "application/json"},
                content=json.dumps({
                    "files": [
                        {"name": "Gymnopedie_201309_meta.xml", "size": "1200"},
                        {"name": "Satie.flac", "size": "25000000"},
                        {"name": "Satie.mp3", "size": "4200000"},
                    ]
                }).encode(),
            )
        if "api.github.com/repos/org/tool/releases/latest" in url:
            return SafeResponse(
                url=url, status_code=200, headers={"content-type": "application/json"},
                content=json.dumps({
                    "tag_name": "v2.0",
                    "assets": [
                        {"name": "tool-v2.0.sha256", "size": 64, "browser_download_url": "https://github.com/org/tool/releases/download/v2.0/tool-v2.0.sha256"},
                        {"name": "tool-v2.0.apk", "size": 5000000, "browser_download_url": "https://github.com/org/tool/releases/download/v2.0/tool-v2.0.apk"},
                    ],
                }).encode(),
            )
        return SafeResponse(url=url, status_code=404, headers={}, content=b"")

    ya = await web_fetcher.resolve_cloud_api_url("https://disk.yandex.ru/i/abc123", get_fn=_fake_get)
    assert ya == ("https://downloader.disk.yandex.ru/disk/abc/book.pdf", "", "yandex_disk_api")

    ar = await web_fetcher.resolve_cloud_api_url("https://archive.org/details/Gymnopedie_201309", get_fn=_fake_get)
    assert ar == ("https://archive.org/download/Gymnopedie_201309/Satie.mp3", "Satie.mp3", "archive_org_metadata")

    gh = await web_fetcher.resolve_cloud_api_url("https://github.com/org/tool/releases/latest", get_fn=_fake_get)
    assert gh == ("https://github.com/org/tool/releases/download/v2.0/tool-v2.0.apk", "tool-v2.0.apk", "github_release_asset")


def test_web_fetcher_extract_html5_embedded_assets():
    html_page = """
    <html><head>
      <meta property="og:audio" content="https://cdn.music.example/tracks/satie.mp3" />
    </head><body>
      <audio controls><source src="/media/gymnopedie.ogg" type="audio/ogg"></audio>
      <a download href="/files/sheet.pdf">Download PDF</a>
    </body></html>
    """
    cands = web_fetcher.extract_direct_download_candidates(html_page, "https://music.example/piece/1")
    urls = [c["url"] for c in cands]
    assert "https://music.example/media/gymnopedie.ogg" in urls
    assert "https://cdn.music.example/tracks/satie.mp3" in urls
    assert "https://music.example/files/sheet.pdf" in urls
    # Preferring .pdf boosts sheet.pdf to the top
    cands_pdf = web_fetcher.extract_direct_download_candidates(html_page, "https://music.example/piece/1", preferred_ext=".pdf")
    assert cands_pdf[0]["url"] == "https://music.example/files/sheet.pdf"


# ---------------------------------------------------------------------------
# 3. Cascading fetch_file in sandbox_bridge (HTML5 embed + Camofox 429 fallback)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sandbox_fetch_file_cascades_html5_and_browser_fallback(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()

    class _DummyBridge(sb.SandboxBridgeMixin):
        def __init__(self):
            self.ctx = SimpleNamespace(
                chat_id=-10,
                is_owner=True,
                browser_enabled=True,
                chat={"allow_nsfw": 0},
                settings=SimpleNamespace(cache_dir=tmp_path / "cache"),
                sandbox=SimpleNamespace(
                    resolve_workspace_path=lambda cid, fn, is_owner=False, for_write=False: ws / fn,
                ),
            )

        def _consume_rpc_budget(self, *a, **kw):
            pass

        def _ws_root(self):
            return ws

        def _sniff_img_bytes(self, data):
            return (False, "")

    bridge = _DummyBridge()

    async def _fake_safe_get(url, **kw):
        if url == "https://music.example/page":
            return SafeResponse(
                url=url, status_code=200,
                headers={"content-type": "text/html; charset=utf-8"},
                content=b'<html><body><audio src="https://music.example/raw/satie.mp3"></audio></body></html>',
            )
        if url == "https://music.example/raw/satie.mp3":
            return SafeResponse(
                url=url, status_code=200,
                headers={"content-type": "audio/mpeg"},
                content=b"ID3" + b"\x00" * 512,
            )
        if url == "https://protected.example/archive.zip":
            return SafeResponse(url=url, status_code=429, headers={}, content=b"rate limited")
        return SafeResponse(url=url, status_code=200, headers={"content-type": "text/html"}, content=b"<html>empty</html>")

    monkeypatch.setattr(sb, "safe_get", _fake_safe_get)
    monkeypatch.setattr(browser, "fetch_bytes_via_browser", AsyncMock(return_value=("archive.zip", b"PK\x03\x04zipdata", "application/zip")))

    # A) HTML page with <audio src=...> automatically downloads the real MP3!
    p1 = await bridge._sandbox_rpc("fetch_file", {"url": "https://music.example/page", "filename": "satie.mp3"})
    assert p1 == "/workspace/satie.mp3"
    assert (ws / "satie.mp3").read_bytes().startswith(b"ID3")

    # B) HTTP 429 automatically escalates to Camofox browser fetch_bytes_via_browser!
    p2 = await bridge._sandbox_rpc("fetch_file", {"url": "https://protected.example/archive.zip"})
    assert p2 == "/workspace/archive.zip"
    assert (ws / "archive.zip").read_bytes().startswith(b"PK\x03\x04")

    # C) Plain HTML page with zero downloadable assets still cleanly raises HTML error
    with pytest.raises(RuntimeError, match="HTML-страница"):
        await bridge._sandbox_rpc("fetch_file", {"url": "https://plain.example/article"})


# ---------------------------------------------------------------------------
# 4. video_studio: unlocked yt-dlp + Wikimedia Commons audio + multi-source cascade
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_video_studio_unlocked_extractors_and_wikimedia_cascade(monkeypatch, tmp_path):
    assert video_studio.ALLOWED_STUDIO_EXTRACTORS == ["default", "-generic"]

    async def _fake_wiki_get(url, **kw):
        return SafeResponse(
            url=url, status_code=200, headers={"content-type": "application/json"},
            content=json.dumps({
                "query": {
                    "search": [
                        {"pageid": 1, "title": "File:Gymnopedie_No._1..ogg"},
                        {"pageid": 2, "title": "File:Ignore_me.png"},
                    ]
                }
            }).encode(),
        )

    monkeypatch.setattr(video_studio, "safe_get", _fake_wiki_get)
    wres = await video_studio.search_music_tracks("Gymnopedie Satie", limit=5, source="wikimedia")
    assert wres["ok"] is True and wres["count"] == 1
    assert wres["results"][0]["url"] == "https://commons.wikimedia.org/wiki/Special:FilePath/Gymnopedie_No._1..ogg"

    # Multi-source cascade: YouTube & SoundCloud empty -> falls back seamlessly to Wikimedia!
    called_sources: list[str] = []

    async def _fake_search(q, *, limit=6, source="youtube", max_duration_sec=900):
        called_sources.append(source)
        if source == "wikimedia":
            return wres
        return {"ok": False, "source": source, "results": [], "error": "empty"}

    fake_ogg = tmp_path / "satie.ogg"
    fake_ogg.write_bytes(b"OggS" + b"\x00" * 600)
    monkeypatch.setattr(video_studio, "search_music_tracks", _fake_search)
    monkeypatch.setattr(
        video_studio,
        "download_external_media",
        AsyncMock(return_value={"ok": True, "path": fake_ogg, "platform": "web", "duration": 180.0}),
    )

    dl = await video_studio.download_audio_track("Erik Satie Gymnopedie 1", cache_dir=tmp_path)
    assert dl["ok"] is True
    assert called_sources == ["youtube", "soundcloud", "wikimedia"]


# ---------------------------------------------------------------------------
# 5. browser(action="download", url=...) auto-escalates 429 & opens ephemeral tab
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_browser_download_escalates_429_and_uses_ephemeral_tab(tmp_path, monkeypatch):
    monkeypatch.setattr(browser, "assert_public_url", AsyncMock(return_value=None))

    async def _fail_429(url):
        req = httpx.Request("GET", url)
        raise httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))

    monkeypatch.setattr(browser_files, "public_file", _fail_429)

    meta_hdr = base64.b64encode(json.dumps({
        "method": "context",
        "capture_kind": "original_resource",
        "status": 200,
        "mime": "audio/ogg",
        "url": "https://upload.wikimedia.org/wikipedia/commons/b/b7/Gymnopedie_No._1..ogg",
    }).encode()).decode()

    events: list[tuple[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        events.append((req.method, req.url.path))
        if req.method == "GET" and req.url.path == "/tabs":
            return httpx.Response(200, json={"tabs": []})
        if req.method == "POST" and req.url.path == "/tabs":
            return httpx.Response(200, json={"tabId": "tmp_t1", "url": "https://upload.wikimedia.org/"})
        if req.method == "POST" and req.url.path == "/tabs/tmp_t1/slavik":
            return httpx.Response(200, content=b"OggS" + b"\x00" * 512, headers={"Content-Type": "application/octet-stream", "X-Slavik-Meta": meta_hdr})
        if req.method == "DELETE" and req.url.path == "/tabs/tmp_t1":
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"unexpected {req.method} {req.url.path}")

    ws = tmp_path / "ws"
    ws.mkdir()
    ctx = SimpleNamespace(
        chat_id=-1001, thread_id=0, sender_id=42, is_owner=True, browser_enabled=True,
        chat={"allow_sandbox": 1},
        settings=SimpleNamespace(db_path=tmp_path / "slavik.db"),
        sandbox=SimpleNamespace(_enforce_workspace_quota=lambda p: None),
    )
    ex = SimpleNamespace(ctx=ctx, _ws_root=lambda: ws)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="http://127.0.0.1:9381") as api:
        res = await browser._run(
            api,
            "sl-" + "b" * 32,
            ctx,
            {"action": "download", "url": "https://upload.wikimedia.org/wikipedia/commons/b/b7/Gymnopedie_No._1..ogg", "workspace": True},
            ex,
        )
    assert res["method"] == "context"
    assert res["bytes"] == 516
    assert res["path"].startswith("/workspace/web_")
    assert ("POST", "/tabs") in events
    assert ("DELETE", "/tabs/tmp_t1") in events


@pytest.mark.asyncio
async def test_fetch_bytes_via_browser_direct_helper(tmp_path, monkeypatch):
    acc = tmp_path / "access"
    acc.write_text("CAMOFOX_ACCESS_KEY=secret123", encoding="utf-8")
    monkeypatch.setattr(browser, "ACCESS", acc)
    monkeypatch.setattr(browser, "assert_public_url", AsyncMock(return_value=None))

    meta_hdr = base64.b64encode(json.dumps({
        "mime": "audio/mpeg",
        "url": "https://cdn.site.example/tracks/song%201.mp3",
    }).encode()).decode()

    closed = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/tabs":
            return httpx.Response(200, json={"tabId": "fb1", "url": "https://cdn.site.example/"})
        if req.method == "POST" and req.url.path == "/tabs/fb1/slavik":
            return httpx.Response(200, content=b"ID3mp3data", headers={"Content-Type": "application/octet-stream", "X-Slavik-Meta": meta_hdr})
        if req.method == "DELETE" and req.url.path == "/tabs/fb1":
            closed.append("fb1")
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"unexpected {req.method} {req.url.path}")

    orig_ac = httpx.AsyncClient
    monkeypatch.setattr(browser.httpx, "AsyncClient", lambda **kw: orig_ac(transport=httpx.MockTransport(handler), base_url=kw.get("base_url", "http://127.0.0.1:9381"), headers=kw.get("headers")))
    ex = SimpleNamespace(ctx=SimpleNamespace(chat_id=-1001, thread_id=0, sender_id=42, browser_enabled=True))
    res = await browser.fetch_bytes_via_browser(ex, "https://cdn.site.example/tracks/song%201.mp3")
    assert res == ("song 1.mp3", b"ID3mp3data", "audio/mpeg")
    assert closed == ["fb1"]


@pytest.mark.asyncio
async def test_download_gallery_rpc_and_mediafire_extraction(tmp_path, monkeypatch):
    # MediaFire button extraction
    mf_html = '<a id="downloadButton" href="https://download1234.mediafire.com/xyz/modpack.zip">Download</a>'
    cands = web_fetcher.extract_direct_download_candidates(mf_html, "https://www.mediafire.com/file/xyz/modpack.zip/file")
    assert cands and cands[0]["kind"] == "mediafire_direct"
    assert cands[0]["url"] == "https://download1234.mediafire.com/xyz/modpack.zip"

    # download_gallery RPC moves files cleanly into /workspace/gallery and cleans up staging temp dir
    ws = tmp_path / "ws"
    ws.mkdir()
    stage = tmp_path / "stage_gdl"
    stage.mkdir()
    (stage / "art1.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 200)
    (stage / "art2.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 200)

    monkeypatch.setattr(
        web_fetcher,
        "download_gallery_items",
        AsyncMock(return_value={
            "ok": True,
            "files": [stage / "art1.png", stage / "art2.jpg"],
            "temp_dir": stage,
            "backend": "gallery-dl",
        }),
    )

    class _DummyBridge(sb.SandboxBridgeMixin):
        def __init__(self):
            self.ctx = SimpleNamespace(
                chat_id=-10, is_owner=True, chat={"allow_nsfw": 1},
                sandbox=SimpleNamespace(
                    resolve_workspace_path=lambda cid, fn, is_owner=False, for_write=False: ws / fn,
                ),
            )

        def _consume_rpc_budget(self, *a, **kw):
            pass

        def _ws_root(self):
            return ws

        def _sniff_img_bytes(self, data):
            return (False, "")

    res = await _DummyBridge()._sandbox_rpc("download_gallery", {"url": "https://www.pixiv.net/en/artworks/123456", "max_items": 5})
    assert res["ok"] is True
    assert res["count"] == 2
    assert res["ready_for_send_album"] is True
    assert not stage.exists()
    assert all((ws / p.removeprefix("/workspace/")).is_file() for p in res["paths"])
