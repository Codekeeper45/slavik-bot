"""Regression tests for v37.19 Sharys Team task fixes (S-1..S-4, F-1, R-1, V-1..V-4)."""
from __future__ import annotations

import io
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw
from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
)

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.reverse_image_search import (
    apply_image_crop,
    parse_yandex_cbir_html,
    probe_image_size,
)
from slavik_bot.search_notebook import list_recent_inspected_urls, record_search_finding
from slavik_bot.tool_domains import browser, browser_agent, primitives
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_ctx(client, db, *, sender=None, llm=None, chat=None, chat_id=-1002882360485, msg_id=47572, sender_id=2, sender_name="ST", sender_username="strelok", thread_id=0):
    return ToolContext(
        client=client,
        db=db,
        llm=llm,
        memory=None,
        quotas=None,
        sender=sender,
        art=None,
        fish=None,
        sandbox=None,
        settings=Settings(),
        chat=chat or {"chat_id": chat_id, "title": "Sharys Team", "allow_tg_links": 1},
        chat_id=chat_id,
        msg_id=msg_id,
        sender_id=sender_id,
        sender_name=sender_name,
        sender_username=sender_username,
        thread_id=thread_id,
    )


def _make_test_image(w: int = 400, h: int = 300) -> bytes:
    im = Image.new("RGB", (w, h), (240, 240, 240))
    d = ImageDraw.Draw(im)
    d.rectangle([200, 120, 380, 270], fill=(20, 40, 200))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _make_fake_doc_msg(
    msg_id: int,
    *,
    fname: str = "propoved.txt",
    mime: str = "text/plain",
    size: int = 2048,
    text: str = "",
    sender_id: int = 100,
    sender_name: str = "Славик",
    gif: bool = False,
    video: bool = False,
    sticker: bool = False,
    thread_id: int = 0,
):
    attrs = [DocumentAttributeFilename(file_name=fname)] if fname else []
    if gif:
        attrs.append(DocumentAttributeAnimated())
    if video:
        attrs.append(DocumentAttributeVideo(duration=5, w=320, h=240))
    if sticker:
        attrs.append(DocumentAttributeSticker(alt="😂", stickerset=None))
    doc = SimpleNamespace(mime_type=mime, size=size, attributes=attrs)
    media = SimpleNamespace(document=doc)
    reply_to = SimpleNamespace(forum_topic=True, reply_to_top_id=thread_id, reply_to_msg_id=thread_id) if thread_id else None
    return SimpleNamespace(
        id=msg_id,
        date=datetime.now(timezone.utc),
        raw_text=text,
        text=text,
        entities=[],
        sender_id=sender_id,
        sender=SimpleNamespace(id=sender_id, first_name=sender_name, last_name="", username="slavik"),
        media=media,
        document=doc,
        photo=None,
        gif=(doc if gif else None),
        video=(doc if video else None),
        video_note=None,
        sticker=(doc if sticker else None),
        voice=None,
        action=None,
        reply_to=reply_to,
        pinned=False,
    )


@pytest.mark.asyncio
async def test_chat_search_finds_old_documents_with_translit_and_excludes_gifs_videos(tmp_path):
    """Covers S-1 (live filename + empty caption), S-2 (SQLite doc search >400 msgs + translit), S-3 (no GIF/video)."""
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        cid = -1002882360485
        await db.upsert_chat(cid, "Sharys Team")
        now = time.time()
        # Insert an old document (#46843 propoved.txt) with empty caption, THEN 450 newer text messages!
        await db.save_message(
            cid, 46843, 1, "Славик", "slavik", None, "",
            media_type="файл:text/plain", media_desc="файл: propoved.txt (2.1 КБ)", is_bot=True,
            ts=now - 86400, prune=False,
        )
        await db.save_message(
            cid, 45999, 2, "ST", "strelok", None, "",
            media_type="файл:text/plain", media_desc="файл: propoved_potat_s_imenami.txt (4.3 КБ)", is_bot=False,
            ts=now - 90000, prune=False,
        )
        await db.save_message(
            cid, 46900, 2, "ST", "strelok", None, "",
            media_type="файл:video/mp4", media_desc="файл: clip.mp4", is_bot=False,
            ts=now - 50000, prune=False,
        )
        # Insert 420 newer chatter messages (pushing documents well past limit=400 recent window)
        rows = [
            (cid, 47000 + i, 3, "User", "u", None, f"обычное сообщение {i}", "", "", 0, now - 420 + i, 0)
            for i in range(420)
        ]
        await db.save_messages_batch(rows)

        # Fake live client returning a GIF, a video, and a real document with empty caption
        live_msgs = [
            _make_fake_doc_msg(47123, fname="video.mp4", mime="video/mp4", size=900_000, gif=True, video=True),
            _make_fake_doc_msg(46597, fname="clip.mp4", mime="video/mp4", size=10_500_000, video=True),
            _make_fake_doc_msg(46844, fname="propoved_live.txt", mime="text/plain", size=3072, text=""),
        ]

        class _FakeClient:
            async def iter_messages(self, chat_id, **kw):
                for m in live_msgs:
                    yield m

            async def get_me(self):
                return SimpleNamespace(id=1, username="slavik")

        ctx = _make_ctx(_FakeClient(), db, chat_id=cid, msg_id=47572)
        ex = ToolExecutor(ctx)

        # 1. Cyrillic query 'проповедь' must match Latin filenames in BOTH SQLite (>400 msgs old!) and live TG (empty caption!)
        hits = await ex._do_chat_search(query="проповедь", media_filter="document", limit=20)
        hit_ids = {h["msg_id"] for h in hits}
        assert 46843 in hit_ids, f"Old SQLite doc #46843 missed: {hits}"
        assert 45999 in hit_ids, f"Old SQLite doc #45999 missed: {hits}"
        assert 46844 in hit_ids, f"Live TG doc #46844 with empty caption missed: {hits}"
        assert 47123 not in hit_ids, "GIF leaked into media_filter='document'!"
        assert 46597 not in hit_ids, "Video leaked into media_filter='document'!"

        live_hit = next(h for h in hits if h["msg_id"] == 46844)
        assert "propoved_live.txt" in live_hit["media_desc"], f"Live media_desc hid filename: {live_hit}"
        assert live_hit.get("filename") == "propoved_live.txt"

        # 2. Empty query media_filter='document' also finds docs older than 400 recent messages and excludes GIF/video
        hits_all = await ex._do_chat_search(query="", media_filter="document", limit=20)
        ids_all = {h["msg_id"] for h in hits_all}
        assert {46843, 45999, 46844}.issubset(ids_all)
        assert 47123 not in ids_all and 46597 not in ids_all and 46900 not in ids_all
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_inspect_attachment_pre_download_guard_and_timeout_ok_false(tmp_path, monkeypatch):
    """Covers S-4: instant metadata for video/GIF without downloading + set_call_ok(False) on download failure."""
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        cid = -100123
        await db.upsert_chat(cid, "Test")
        vid_msg = _make_fake_doc_msg(46597, fname="clip.mp4", mime="video/mp4", size=10_500_000, video=True)
        gif_msg = _make_fake_doc_msg(47123, fname="video.mp4", mime="video/mp4", size=500_000, gif=True)
        txt_msg = _make_fake_doc_msg(46843, fname="propoved.txt", mime="text/plain", size=2048)

        download_called = []

        async def _fake_dl(*a, **kw):
            download_called.append(kw.get("msg_id"))
            return b""

        monkeypatch.setattr("slavik_bot.media_cache.download_media_cached", _fake_dl)

        class _FakeClient:
            async def get_messages(self, chat_id, ids):
                return {46597: vid_msg, 47123: gif_msg, 46843: txt_msg}.get(ids)

        ctx = _make_ctx(_FakeClient(), db, chat_id=cid, chat={"chat_id": cid}, msg_id=1)
        ex = ToolExecutor(ctx)

        out_vid = await ex.execute_outcome("inspect_attachment", {"message_id": 46597})
        assert "видео" in out_vid.display_out.lower()
        assert "Скачивание не выполнялось" in out_vid.display_out
        assert not download_called, "Video should NOT trigger download_media_cached!"

        out_gif = await ex.execute_outcome("inspect_attachment", {"message_id": 47123})
        assert "gif" in out_gif.display_out.lower()
        assert not download_called, "GIF should NOT trigger download_media_cached!"

        out_fail = await ex.execute_outcome("inspect_attachment", {"message_id": 46843})
        assert download_called == [46843]
        assert out_fail.ok is False, "Download timeout must mark ToolOutcome.ok = False!"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_forward_messages_native_and_scope_guard(tmp_path):
    """Covers F-1: native forward_messages preserves filenames, respects topic & DM shared-group perimeter."""
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        cid = -1002882360485
        await db.upsert_chat(cid, "Sharys Team")
        m1 = _make_fake_doc_msg(45999, fname="propoved_potat_s_imenami.txt", mime="text/plain", size=4300)
        m2 = _make_fake_doc_msg(46843, fname="propoved.txt", mime="text/plain", size=2100)
        forwarded_calls = []

        class _FakeClient:
            async def get_messages(self, chat_id, ids):
                mp = {45999: m1, 46843: m2}
                return [mp.get(i) for i in ids] if isinstance(ids, list) else mp.get(ids)

            async def forward_messages(self, entity, messages, from_peer=None, drop_author=False):
                forwarded_calls.append((entity, list(messages), from_peer, drop_author))
                return [SimpleNamespace(id=48001 + idx) for idx, _ in enumerate(messages)]

            async def get_me(self):
                return SimpleNamespace(id=1, username="slavik")

        ctx = _make_ctx(_FakeClient(), db, chat_id=cid, msg_id=47572)
        ex = ToolExecutor(ctx)

        # 1. Batch forward both files in current chat
        out = await ex.execute_outcome("forward_messages", {"message_ids": [45999, 46843]})
        assert out.ok is True
        data = json.loads(out.display_out)
        assert data["ok"] is True
        assert data["forwarded_source_ids"] == [45999, 46843]
        assert data["sent_msg_ids"] == [48001, 48002]
        assert [f["filename"] for f in data["files"]] == ["propoved_potat_s_imenami.txt", "propoved.txt"]
        assert forwarded_calls == [(cid, [45999, 46843], cid, False)]

        # 2. Group chat must block forwarding from a foreign source_chat_id
        out_bad = await ex.execute_outcome("forward_messages", {"message_ids": [45999], "source_chat_id": -100999})
        assert out_bad.ok is False
        assert "только для сообщений из этого же чата" in out_bad.display_out
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_reply_to_message_blocks_cross_topic_leak_from_general(tmp_path, monkeypatch):
    """Covers R-1 (Sharys #8706): reply_to_message(target_user=...) from General MUST read 'topic_id', not 'thread_id'."""
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        cid = -1002882360485
        await db.upsert_chat(cid, "Sharys Team")
        sent_calls = []

        class _FakeSender:
            async def send_burst(self, *a, **kw):
                sent_calls.append(kw)
                return [{"msg_id": 49001, "text": "Красава", "reply_to": kw.get("reply_to")}]

        ctx = _make_ctx(
            SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=1, username="slavik"))),
            db, sender=_FakeSender(), chat_id=cid, msg_id=47500, thread_id=0,
        )
        ex = ToolExecutor(ctx)

        # Simulate _do_chat_search returning key 'topic_id' (NOT 'thread_id'!) from a foreign topic #14794
        async def _fake_search(**kw):
            return [{"msg_id": 47248, "sender": "Дмитрий Поленов", "topic_id": 14794, "text": "Привет"}]

        monkeypatch.setattr(ex, "_do_chat_search", _fake_search)

        res = await ex._do_reply_to_message(target_user="Дмитрий Поленов", text="Красава")
        assert res["ok"] is False, f"Foreign topic message leaked into General reply: {res}"
        assert "14794" in res["error"]
        assert not sent_calls, "Must NEVER send reply into foreign topic #14794!"
    finally:
        await db.close()


def test_image_crop_normalized_and_pixels():
    """Covers V-2: crop works with normalized [0..1] ratios and pixels, upscaling tiny crops cleanly."""
    raw = _make_test_image(400, 300)
    assert probe_image_size(raw) == (400, 300)

    # Normalized crop: bottom-right quadrant (blue box) -> 200x150 -> upscaled 2x to 400x300
    c_bytes, c_mime, meta = apply_image_crop(raw, [0.5, 0.4, 0.45, 0.5], upscale_small=True)
    assert c_mime == "image/png"
    assert meta["orig_size"] == [400, 300]
    assert meta["crop_px"] == [200, 120, 180, 150]
    assert meta["upscaled"] is True
    assert meta["out_size"] == [360, 300]
    assert probe_image_size(c_bytes) == (360, 300)

    # Pixel crop without upscale
    _, _, meta_px = apply_image_crop(raw, [10, 20, 100, 80], upscale_small=False)
    assert meta_px["crop_px"] == [10, 20, 100, 80]
    assert meta_px["out_size"] == [100, 80]


def test_parse_yandex_cbir_html_extracts_sites_similar_tags_and_ocr():
    """Covers V-1: Yandex CBIR parser extracts exact sites, unwrapped direct img_url, tags, and OCR."""
    state = {
        "initialState": {
            "cbirTags": {"tags": [{"text": "job application meme"}, {"text": "blank form"}]},
            "cbirOcr": {"plainText": "JOB APPLICATION FORM"},
            "cbirOtherSizes": {"items": {"0": {"url": "https://example.org/hd.png", "title": "HD"}}},
            "cbirSites": {
                "sites": [
                    {
                        "title": "Job Application Meme Blank",
                        "description": "Original blank template",
                        "url": "https://example.org/job-form",
                        "domain": "example.org",
                        "originalImage": {"url": "https://example.org/blank.png", "width": 800, "height": 1100},
                    }
                ]
            },
            "cbirSimilar": {
                "thumbs": [
                    {
                        "imageUrl": "//avatars.mds.yandex.net/i?id=abc",
                        "width": 600,
                        "height": 800,
                        "title": "Similar Blank",
                        "linkUrl": "/images/search?rpt=imageview&img_url=https%3A%2F%2Fcdn.example.net%2Fform1.jpg",
                    }
                ]
            },
        }
    }
    import html as _html
    fake_html = f'<div data-state="{_html.escape(json.dumps(state))}"></div>'
    parsed = parse_yandex_cbir_html(fake_html, allow_nsfw=False, max_results=8)
    assert parsed["ocr_text"] == "JOB APPLICATION FORM"
    assert "job application meme" in parsed["visual_tags"]
    assert parsed["pages"][0]["url"] == "https://example.org/job-form"
    img_urls = [im["url"] for im in parsed["images"]]
    assert "https://example.org/blank.png" in img_urls
    assert "https://cdn.example.net/form1.jpg" in img_urls


@pytest.mark.asyncio
async def test_search_notebook_remembers_inspected_urls_across_calls(tmp_path):
    """Covers V-3: web_inspect_image persists checked URLs into search_notebook and web_image_search tags them."""
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        cid = -1002882360485
        await db.upsert_chat(cid, "Sharys Team")
        u_checked = "https://cdn.example.net/already-seen-blank.jpg"
        await record_search_finding(
            db,
            chat_id=cid,
            thread_id=7931,
            tool_name="web_inspect_image",
            query_summary="1 URL",
            compact_digest="1 URL проверено: не тот бланк (2 колонки вместо 1)",
            full_payload=f"URLs:\n{u_checked}\n\nНе совпадает.",
        )
        seen = await list_recent_inspected_urls(db, cid, max_age_sec=3600.0)
        assert u_checked in seen
        assert "не тот бланк" in seen[u_checked]
    finally:
        await db.close()


def test_browser_and_subagent_expose_upload_file_and_bg_wall_budget():
    """Covers V-1 browser upload exposure in both browser and browser_agent schemas."""
    assert "upload_file" in browser.ACTIONS
    assert "upload_file" in browser_agent._SUB_ACTIONS
    props = browser.TOOL_SCHEMA["function"]["parameters"]["properties"]
    assert {"message_id", "media_id", "file_path", "selector", "crop"}.issubset(props.keys())


@pytest.mark.asyncio
async def test_chat_inspect_image_crop_passes_cropped_bytes_to_vision(tmp_path):
    """Covers V-2 end-to-end: chat_inspect_image(crop=...) crops full image before Vision and reports dimensions."""
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        cid = -1002882360485
        await db.upsert_chat(cid, "Sharys Team")
        raw_png = _make_test_image(400, 300)
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "meme.png").write_bytes(raw_png)

        seen_sizes = []

        async def _fake_vision(img_bytes, **kw):
            seen_sizes.append(probe_image_size(img_bytes))
            return "Виден синий бланк."

        ctx = _make_ctx(
            client=None,
            db=db,
            llm=SimpleNamespace(vision_describe=_fake_vision),
            chat_id=cid,
        )
        ex = ToolExecutor(ctx)
        ex._read_ws_file = lambda p: (ws / "meme.png", raw_png)

        out = await ex.execute_outcome("chat_inspect_image", {"file_path": "meme.png", "crop": [0.5, 0.4, 0.45, 0.5], "question": "прочитай"})
        assert out.ok is True
        assert "[Кроп [200, 120, 180, 150] из 400×300 px → 360×300 px]" in out.display_out
        assert seen_sizes == [(360, 300)]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_web_image_search_reverse_mode_and_already_inspected_tag(tmp_path, monkeypatch):
    """Covers V-1 + V-3 end-to-end: reverse search via web_image_search tags previously inspected URLs."""
    db = Database(tmp_path / "t.db")
    await db.connect()
    try:
        cid = -1002882360485
        await db.upsert_chat(cid, "Sharys Team")
        seen_url = "https://cdn.example.org/old_blank.jpg"
        fresh_url = "https://cdn.example.org/exact_blank.jpg"
        await record_search_finding(
            db, chat_id=cid, thread_id=7931, tool_name="web_inspect_image",
            query_summary="1 URL", compact_digest="1 URL проверено: не тот бланк",
            full_payload=f"URLs:\n{seen_url}\n\nМимо.",
        )
        raw_png = _make_test_image(400, 300)
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "art.png").write_bytes(raw_png)

        async def _fake_rev(image_bytes, **kw):
            assert probe_image_size(image_bytes) == (180, 150)
            return {
                "ok": True,
                "images": [
                    {"url": seen_url, "title": "Old", "description": "similar", "width": 600, "height": 800},
                    {"url": fresh_url, "title": "Exact", "description": "exact", "width": 800, "height": 1100},
                ],
                "pages": [{"title": "Origin", "url": "https://example.org/origin", "snippet": "orig", "backend": "yandex_cbir"}],
                "anime_matches": [],
                "visual_tags": ["job application"],
                "ocr_text": "JOB APPLICATION",
                "backend_status": {"yandex_cbir": "ok (2 imgs, 1 pages)", "tracemoe": "no_high_conf_hits", "saucenao": "not_configured"},
            }

        monkeypatch.setattr("slavik_bot.reverse_image_search.reverse_search_image", _fake_rev)
        ctx = _make_ctx(client=None, db=db, chat_id=cid)
        ex = ToolExecutor(ctx)
        ex._read_ws_file = lambda p: (ws / "art.png", raw_png)

        out = await ex.execute_outcome("web_image_search", {"file_path": "art.png", "crop": [0.5, 0.4, 0.45, 0.5]})
        assert out.ok is True
        assert "ОБРАТНЫЙ ВИЗУАЛЬНЫЙ ПОИСК" in out.display_out
        assert "OCR-текст на фрагменте: JOB APPLICATION" in out.display_out
        assert f"[already_inspected (600x800): 1 URL проверено: не тот бланк] URL: {seen_url}" in out.display_out
        assert f"[candidate_uninspected (800x1100)] URL: {fresh_url}" in out.display_out
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_browser_upload_file_sends_raw_octet_stream_with_crop(tmp_path, monkeypatch):
    """Covers V-1 browser upload_file end-to-end: sends raw PNG bytes to /tabs/:id/slavik-upload."""
    import httpx

    key = tmp_path / "access"
    key.write_text("CAMOFOX_ACCESS_KEY=test-key")
    monkeypatch.setattr(browser, "ACCESS", key)
    monkeypatch.setattr(browser, "BASE", "http://127.0.0.1:9381")

    raw_png = _make_test_image(400, 300)
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "art.png").write_bytes(raw_png)

    captured = {}

    def _respond(req):
        if req.url.path == "/tabs":
            return httpx.Response(200, json={"tabs": [{"tabId": "t1", "url": "https://example.org/upload"}]})
        if req.url.path == "/tabs/t1/slavik-upload":
            captured["content_type"] = req.headers.get("content-type")
            captured["params"] = dict(req.url.params)
            captured["size"] = probe_image_size(req.content)
            return httpx.Response(200, json={"ok": True, "method": "input_file", "fileName": "art_crop.png", "bytes": len(req.content), "url": "https://example.org/upload"})
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(browser.httpx, "AsyncClient", lambda **kw: orig_client(transport=httpx.MockTransport(_respond), **kw))

    ctx = ToolContext(
        client=None, db=None, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
        sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "qa.db"),
        chat={}, chat_id=-10055, msg_id=5, sender_id=2, sender_name="ST", thread_id=0, browser_enabled=True,
    )
    ex = ToolExecutor(ctx)
    ex._read_ws_file = lambda p: (ws / "art.png", raw_png)

    out = await ex.execute_outcome(
        "browser",
        {"action": "upload_file", "tab": "t1", "file_path": "art.png", "crop": [0.5, 0.4, 0.45, 0.5], "query": "Upload"},
    )
    assert out.ok is True
    assert captured["content_type"] == "application/octet-stream"
    assert captured["params"]["fileName"] == "art_crop.png"
    assert captured["params"]["query"] == "Upload"
    assert captured["size"] == (180, 150)

