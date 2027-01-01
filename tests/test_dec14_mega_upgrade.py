"""Comprehensive regression & feature tests for Dec 14 mega upgrade:
- Block 1: Art pipeline, image routing/fallbacks, EXIF/alpha flattening, NOOP_EDIT QA, in-place repair, circular stickers, WebP delivery
- Block 2: resolve_vision_model, StyleCoach budgeting & custom/glm-5.4, Latin BPE EOS sanitizer, audit_receipts, nightly art lessons
- Block 3: Camofox Browser-Use v2 (read/find/hover/scroll_to/select/wait_text/batch/crop/timeout fallback/sandbox guard/WebP->photo)
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import numpy as np
import pytest
from PIL import Image

from slavik_bot import art_evidence, art_lessons, art_review
from slavik_bot.art_pipeline import (
    ArtPipeline,
    _build_qa_repair_prompt,
    _check_noop_edit_diff,
    convert_image_to_sticker_webp,
)
from slavik_bot.burst_sender import AntiBanSender
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import (
    LLMClient,
    _aspect_ratio_to_openai_size,
    _normalize_ref_image,
    _validate_decoded_image,
    flatten_image_for_vision,
    resolve_vision_model,
)
from slavik_bot.ref_engine import RefEngine
from slavik_bot.style_coach import build_style_coach_context, generate_style_coach_hint
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains import browser, browser_files
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.typos import is_bpe_latin_eos_glitch


def _make_img_bytes(w: int = 320, h: int = 320, fmt: str = "PNG", *, mode: str = "RGB", color=(80, 140, 220), gradient: bool = True) -> bytes:
    im = Image.new(mode, (w, h), color)
    if gradient and mode in ("RGB", "RGBA"):
        px = im.load()
        for y in range(0, h, 4):
            for x in range(0, w, 4):
                if mode == "RGBA":
                    px[x, y] = ((x * 255) // max(1, w), (y * 255) // max(1, h), 120, 255 if x > w // 2 else 0)
                else:
                    px[x, y] = ((x * 255) // max(1, w), (y * 255) // max(1, h), 140)
    buf = io.BytesIO()
    im.save(buf, format=fmt)
    return buf.getvalue()


# ==================== BLOCK 1: ART PIPELINE & IMAGE ROUTING ====================

def test_aspect_ratio_mapping_and_alpha_flattening():
    assert _aspect_ratio_to_openai_size("16:9") == "1536x1024"
    assert _aspect_ratio_to_openai_size("3:2") == "1536x1024"
    assert _aspect_ratio_to_openai_size("9:16") == "1024x1536"
    assert _aspect_ratio_to_openai_size("1:1") == "1024x1024"
    assert _aspect_ratio_to_openai_size("", edit_mode=True) == "auto"
    assert _aspect_ratio_to_openai_size("16:9", edit_mode=True) == "1536x1024"

    # Transparent PNG must flatten onto light neutral (#F0F0F0), NOT black (0,0,0)!
    trans = Image.new("RGBA", (120, 120), (0, 0, 0, 0))
    for y in range(40, 80):
        for x in range(40, 80):
            trans.putpixel((x, y), (200, 30, 30, 255))
    buf = io.BytesIO()
    trans.save(buf, format="PNG")
    flat_bytes, flat_mime = flatten_image_for_vision(buf.getvalue(), "image/png", max_side=120)
    assert flat_mime == "image/jpeg"
    with Image.open(io.BytesIO(flat_bytes)) as im_out:
        corner = im_out.getpixel((5, 5))
        assert min(corner) >= 220, f"Transparent background turned dark: {corner}"


def test_validate_decoded_image_and_normalize_webp_ref():
    # Reject flat single-color blank 512x512 image
    blank = _make_img_bytes(512, 512, "PNG", color=(0, 0, 0), gradient=False)
    assert _validate_decoded_image(blank) is None

    # Accept real varied image & sniff real JPEG MIME even when fallback says image/png
    good_jpg = _make_img_bytes(320, 320, "JPEG", gradient=True)
    ok_res = _validate_decoded_image(good_jpg, "image/png")
    assert ok_res is not None and ok_res[1] == "image/jpeg"

    # Normalize WebP ref -> real JPEG/PNG with matching extension (never WebP bytes as .jpg!)
    webp_raw = _make_img_bytes(300, 300, "WEBP", gradient=True)
    out_b, out_m, out_ext = _normalize_ref_image(webp_raw, "image/webp")
    assert out_m in ("image/jpeg", "image/png")
    assert out_ext in ("jpg", "png")
    assert out_b[:4] != b"RIFF"


@pytest.mark.asyncio
async def test_generate_image_forwards_params_strips_400_and_never_drops_edit_refs():
    good_png = _make_img_bytes(320, 320, "PNG", gradient=True)
    good_b64 = base64.b64encode(good_png).decode("ascii")
    calls = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict, text: str = ""):
            self.status_code = status_code
            self.is_success = 200 <= status_code < 300
            self._payload = payload
            self.text = text or json.dumps(payload)

        def json(self):
            return self._payload

    llm = LLMClient(Settings(cliproxy_api_key="k", default_image_model="gpt-image-2.6"))
    try:
        # 1. Verify /images/edits forwards size/quality/background (and omits deprecated input_fidelity on gpt-image-2.6)
        #    and gracefully strips optional params on HTTP 400
        async def _post_400_then_ok(url, **kw):
            calls.append((url, kw))
            if len(calls) == 1:
                return _FakeResp(400, {"error": {"message": "unknown field background"}})
            return _FakeResp(200, {"data": [{"b64_json": good_b64}]})

        llm._http.post = _post_400_then_ok  # type: ignore[method-assign]
        out_b, out_m = await llm.generate_image(
            "sticker", ref_images=[(good_png, "image/png")],
            aspect_ratio="16:9", transparent_bg=True, edit_mode=True,
        )
        assert out_b == good_png and out_m == "image/png"
        assert len(calls) == 2
        first_data = calls[0][1]["data"]
        assert first_data["size"] == "1536x864", "GPT Image 2 draws a real 16:9"
        assert first_data["quality"] == "high"
        assert "input_fidelity" not in first_data
        assert first_data["background"] == "transparent"
        # The canvas stays in the words: the CLIProxy gateway reads it there and ignores the `size` field.
        assert calls[1][1]["data"] == {"model": "gpt-image-2.6", "prompt": "Canvas: wide 16:9 landscape.\nsticker", "n": "1"}

        # 2. In edit_mode=True, if ALL ref-capable models fail (503), MUST raise loudly & NEVER call /images/generations!
        calls.clear()
        async def _post_all_fail(url, **kw):
            calls.append((url, kw))
            return _FakeResp(503, {"error": {"message": "Service Unavailable"}})

        llm._http.post = _post_all_fail  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="отредактировать"):
            await llm.generate_image("fix hand", ref_images=[(good_png, "image/png")], edit_mode=True)
        assert not any("/images/generations" in u for u, _ in calls)
        # Several gpt-image models are tried; CLIProxy Gemini never is (Embro's Antigravity account, v33.1)
        assert len({str((kw.get("data") or {}).get("model")) for u, kw in calls if "/images/edits" in u}) >= 2
        assert not any("/chat/completions" in u for u, _ in calls)
    finally:
        await llm.close()


def test_model_cooldown_handles_free_503_html_and_plain_429():
    llm = LLMClient(Settings())
    llm._mark_model_cooldown("openrouter/meta/muse-ember-1.1:free", 503, "<!DOCTYPE html><html>Facebook 503</html>")
    assert llm._cooldown_remaining("openrouter/meta/muse-ember-1.1:free") > 200.0
    llm._mark_model_cooldown("openrouter/meta/muse-ember", 429, "Too Many Requests")
    assert llm._cooldown_remaining("openrouter/meta/muse-ember") > 30.0
    ordered = llm._order_candidates_by_cooldown(["openrouter/meta/muse-ember-1.1:free", "gpt-6.1-terra"])
    assert ordered == ["gpt-6.1-terra"]


def test_art_evidence_crop_and_circular_sticker_outline():
    src = _make_img_bytes(400, 400, "PNG", gradient=True)
    # Accepts float coordinates and adds 5% padding
    cropped = art_evidence.crop(src, [250.0, 250.0, 750.0, 750.0])
    assert cropped is not None
    with Image.open(io.BytesIO(cropped[0])) as cim:
        assert cim.width >= 210 and cim.height >= 210  # 200px + 5% padding on both sides
    # Rejects tiny <4% area crops
    assert art_evidence.crop(src, [10, 10, 50, 50]) is None

    # Circular die-cut outline: solid white square centered on transparent canvas -> outline corners are rounded, NOT square!
    sq = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    for y in range(50, 150):
        for x in range(50, 150):
            sq.putpixel((x, y), (40, 120, 220, 255))
    buf = io.BytesIO()
    sq.save(buf, format="PNG")
    st_webp = convert_image_to_sticker_webp(buf.getvalue(), outline=True)
    with Image.open(io.BytesIO(st_webp)) as stim:
        assert stim.size == (512, 512) and stim.mode == "RGBA"
        # Outer diagonal corner of the 512x512 bbox (ox-8, oy-8) should be transparent (rounded circle), whereas (ox-8, 256) is opaque white!
        a = stim.getchannel("A")
        assert a.getpixel((17, 256)) > 150
        assert a.getpixel((16, 16)) < 30


@pytest.mark.asyncio
async def test_noop_edit_detection_and_in_place_repair_prompt(tmp_path: Path):
    img_a = _make_img_bytes(320, 320, "PNG", gradient=True)
    is_noop, mean_d, _ = _check_noop_edit_diff(img_a, img_a)
    assert is_noop is True and mean_d == 0.0

    img_b = _make_img_bytes(320, 320, "PNG", color=(240, 40, 40), gradient=False)
    is_noop2, _, _ = _check_noop_edit_diff(img_a, img_b)
    assert is_noop2 is False

    rep = _build_qa_repair_prompt(
        "Dottore standing by clinic",
        "bad fingers || FIX: Fix right hand to 5 clean fingers",
        edit_mode=True, in_place=True,
        ref_labels=["Reference image #1 (char ref)"],
    )
    assert "IN-PLACE TARGETED REPAIR OF IMAGE #1" in rep
    assert "Image #2: original reference" in rep

    # Visual QA returns NOOP_EDIT immediately without calling LLM when edit_mode=True and 320x320 images are identical
    db = Database(tmp_path / "qa_noop.db")
    await db.connect()
    try:
        llm = SimpleNamespace(chat_complete=AsyncMock())
        st = SimpleNamespace(default_aux_model="gpt-6.1-terra", default_image_model="gpt-image-2.6", db_path=tmp_path / "qa_noop.db")
        pipe = ArtPipeline(st, db, llm, None)  # type: ignore[arg-type]
        ok, hint = await pipe.visual_qa_check(img_a, "image/png", "edit", "gpt-6.1-terra", False, ref_images=[(img_a, "image/png")], edit_mode=True)
        assert ok is False and "NOOP_EDIT" in hint
        assert llm.chat_complete.await_count == 0
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_ref_engine_deep_visual_search_accepts_precision(tmp_path: Path):
    db = Database(tmp_path / "ref_prec.db")
    await db.connect()
    try:
        re_eng = RefEngine(db, SimpleNamespace())
        res = await re_eng.deep_visual_search(
            client=None, chat_id=-1001, query="test", precision="relaxed", local_pack_items=[],
        )
        assert isinstance(res, dict) and "exact_matches" in res
    finally:
        await db.close()


# ==================== BLOCK 2: VOICE, VISION RESOLVER, STYLECOACH, BPE, ART LESSONS ====================

@pytest.mark.asyncio
async def test_resolve_vision_model_and_stylecoach_budget_and_glm54(tmp_path: Path):
    db = Database(tmp_path / "vis.db")
    await db.connect()
    try:
        st = Settings(default_aux_model="gpt-6-luna", default_chat_model="gpt-6.1-terra")
        await db.set_setting("vision_model", "gpt-6.1-terra")
        assert await resolve_vision_model(db, {}, st) == "gpt-6.1-terra"
        assert await resolve_vision_model(db, {"vision_model_override": "gpt-6.2-sol"}, st) == "gpt-6.2-sol"

        # StyleCoach budgets visual_note + chat_domain_brief inside max_chars without slicing off recalled_memory!
        ctx_sc = build_style_coach_context(
            chat_domain_brief="Чат любителей Тостера и нейросетей",
            visual_note="Крупная картинка: " + "деталь " * 200,
            recalled_memory="[M-1] Макс любит эспрессо",
            matched_stickers=[{"doc_id": 123, "emoji": "🔥", "description": "огонь"}],
            max_chars=4400,
        )
        assert len(ctx_sc) <= 4400
        assert "ПРОФИЛЬ И СПЕЦИФИКА ЭТОГО ЧАТА" in ctx_sc
        assert "ТЕКУЩАЯ КАРТИНКА" in ctx_sc
        assert "Макс любит эспрессо" in ctx_sc

        # custom/glm-5.4 runs fast StyleCoach on reasoning_effort="none" (max_tokens=900)
        mock_llm = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "Ок, погнали", "model": "custom/glm-5.4"}))
        res_sc = await generate_style_coach_hint(
            mock_llm, chat_id=-1, chat_title="Test", sender_name="Embro", trigger_text="привет",
            recent_msgs=[], model="custom/glm-5.4",
        )
        assert res_sc["ok"] is True
        kw = mock_llm.chat_complete.call_args.kwargs
        assert kw["reasoning_effort"] == "none" and kw["max_tokens"] == 900
    finally:
        await db.close()


def test_bpe_latin_eos_glitch_sanitizer():
    assert is_bpe_latin_eos_glitch("aquts") is True
    assert is_bpe_latin_eos_glitch("xzqw") is True
    assert is_bpe_latin_eos_glitch("kjqv") is True
    # Valid English/tech/chat terms MUST be preserved!
    for valid in ("python", "docker", "json", "linux", "telegram", "github", "http", "html", "hello", "grok", "claude", "embro", "bro", "lol"):
        assert is_bpe_latin_eos_glitch(valid) is False, f"False positive on {valid!r}"

    assert SlavikUserbot._clean_final_text("Пожалуйста aquts", trigger_text="спасибо") == "Пожалуйста"
    assert SlavikUserbot._clean_final_text("Пожалуйстаaquts", trigger_text="спасибо") == "Пожалуйста"
    assert SlavikUserbot._clean_final_text("Запускаю скрипт на python", trigger_text="запусти") == "Запускаю скрипт на python"


@pytest.mark.asyncio
async def test_art_review_uses_vision_model_and_preserves_english_fix_hint(tmp_path: Path):
    db = Database(tmp_path / "ar.db")
    await db.connect()
    try:
        await db.set_setting("vision_model", "gpt-6.1-terra")
        mock_llm = SimpleNamespace(
            chat_complete=AsyncMock(return_value={
                "content": '{"do": "redo", "mode": "in_place", "fix": "поправь правую кисть"}'
            })
        )
        call = await art_review.ask_slavik_about_art(
            db=db, llm=mock_llm, settings=Settings(), chat={"chat_id": -1001},
            author="Embro", order="Доктор у клиники",
            remark="шесть пальцев || FIX: Fix right hand to 5 anatomical fingers",
            image_part={"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,abc"}},
            ref_parts=[("Ref #1", {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,def"}})],
            can_redo=True,
        )
        assert call.redo is True and call.repair_mode == "in_place"
        assert "5 anatomical fingers" in call.fix and "поправь правую кисть" in call.fix
        args_c = mock_llm.chat_complete.call_args.args
        kw = mock_llm.chat_complete.call_args.kwargs
        assert kw["model"] == "gpt-6.1-terra" and kw["temperature"] == 0.35
        # Verify ref_parts thumbnail was attached to the multimodal user message!
        msgs_c = kw.get("messages") or args_c[0]
        img_parts = [p for p in msgs_c[1]["content"] if p.get("type") == "image_url"]
        assert len(img_parts) == 2
    finally:
        await db.close()


# ==================== BLOCK 3: CAMOFOX BROWSER-USE V2 ====================

@pytest.fixture
def browser_exec(tmp_path, monkeypatch):
    key = tmp_path / "access"
    key.write_text("CAMOFOX_ACCESS_KEY=test-key")
    monkeypatch.setattr(browser, "ACCESS", key)
    monkeypatch.setattr(browser, "BASE", "http://127.0.0.1:9381")
    return ToolExecutor(ToolContext(
        client=None, db=None, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
        sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "br.db", default_aux_model="gpt-6.1-terra"),
        chat={"allow_sandbox": 1, "allow_nsfw": 1}, chat_id=-10055, msg_id=5, sender_id=2, sender_name="User", thread_id=7,
        browser_enabled=True,
    ))


@pytest.mark.asyncio
async def test_browser_v2_read_find_batch_submit_timeout_fallback_and_stale_tab(browser_exec, monkeypatch):
    # 1. read & find actions hit /tabs/:tab/slavik
    req_mock = AsyncMock(side_effect=[
        {"tabs": [{"tabId": "t1", "title": "Example", "url": "https://example.org/"}]},
        {"url": "https://example.org/", "title": "Example", "text": "Hello world", "totalChars": 11, "hasMore": False, "nextOffset": None, "scrollY": 0, "scrollHeight": 800, "innerHeight": 800, "linksCount": 1, "imagesCount": 0},
        {"tabs": [{"tabId": "t1", "title": "Example", "url": "https://example.org/"}]},
        {"url": "https://example.org/", "title": "Example", "screen": [1280, 800], "matches": [{"tag": "button", "text": "Search", "rect": [10, 20, 80, 30], "center": [50, 35]}]},
    ])
    monkeypatch.setattr(browser, "_request", req_mock)
    r1 = json.loads(await browser.run(browser_exec.ctx, {"action": "read", "tab": "t1"}, executor=browser_exec))
    assert r1["text"] == "Hello world" and r1["tab"] == "t1"
    r2 = json.loads(await browser.run(browser_exec.ctx, {"action": "find", "tab": "t1", "query": "search"}, executor=browser_exec))
    assert r2["matches"][0]["center"] == [50, 35]

    # 2. Stale/missing tab error lists live open tabs!
    monkeypatch.setattr(browser, "_request", AsyncMock(return_value={"tabs": [{"tabId": "live9", "title": "Manga", "url": "https://example.org/"}]}))
    with pytest.raises(ValueError, match="live9"):
        await browser.run(browser_exec.ctx, {"action": "read", "tab": "dead1"}, executor=browser_exec)

    # 3. type(clear=True, submit=True) executes click -> clear -> type -> press Enter in 1 turn!
    seq_calls = []
    async def _fake_req(client, user, method, path, **fields):
        seq_calls.append((method, path, fields))
        if path == "/tabs":
            return {"tabs": [{"tabId": "t1", "url": "https://example.org/"}]}
        if path.endswith("/snapshot"):
            return {"url": "https://example.org/", "snapshot": "done"}
        return {"ok": True}

    monkeypatch.setattr(browser, "_request", _fake_req)
    r3 = json.loads(await browser.run(browser_exec.ctx, {"action": "type", "tab": "t1", "ref": "e5", "text": "hello", "clear": True, "submit": True}, executor=browser_exec))
    assert r3["snapshot"] == "done"
    paths = [p for _, p, _ in seq_calls]
    assert paths == ["/tabs", "/tabs/t1/click", "/tabs/t1/slavik", "/tabs/t1/type", "/tabs/t1/press", "/tabs/t1/snapshot"]

    # 4. Snapshot TimeoutError auto-falls back to DOM read + find (no blind snapshot_timeout!)
    async def _timeout_snap(api, user, tab, offset):
        raise TimeoutError("slow aria")

    monkeypatch.setattr(browser, "_snapshot", _timeout_snap)
    monkeypatch.setattr(browser, "_request", AsyncMock(side_effect=[
        {"tabs": [{"tabId": "t1", "url": "https://example.org/"}]},
        {"ok": True},  # click
        {"url": "https://example.org/", "title": "SPA", "text": "Loaded SPA body", "totalChars": 15, "nextOffset": None, "scrollY": 0, "scrollHeight": 900},
        {"url": "https://example.org/", "title": "SPA", "matches": [{"tag": "a", "text": "Next", "center": [100, 200]}]},
    ]))
    r4 = json.loads(await browser.run(browser_exec.ctx, {"action": "click", "tab": "t1", "ref": "e2"}, executor=browser_exec))
    assert r4["snapshot_fallback"] == "dom_read" and r4["text"] == "Loaded SPA body" and len(r4["elements"]) == 1


@pytest.mark.asyncio
async def test_browser_files_sandbox_guard_and_webp_to_photo(browser_exec):
    webp_raw = _make_img_bytes(160, 120, "WEBP", gradient=True)
    # 1. workspace=True blocked when allow_sandbox=0!
    browser_exec.ctx.chat["allow_sandbox"] = 0
    with pytest.raises(PermissionError, match="песочница|запрещена"):
        await browser_files.deliver(browser_exec, "sl-abc", {"action": "download", "workspace": True}, "page.webp", webp_raw)

    # 2. send=True with as_file=False converts .webp to PNG and sends via send_photo (NOT sticker!)
    browser_exec.ctx.chat["allow_sandbox"] = 1
    captured = {}
    async def _fake_rpc(method, params, browser_file=None):
        captured["method"] = method
        captured["name"] = browser_file[0].name
        captured["raw"] = browser_file[1]
        return {"ok": True, "sent_msg_id": 777, "kind": "photo"}

    browser_exec._sandbox_rpc = _fake_rpc  # type: ignore[method-assign]
    res = await browser_files.deliver(browser_exec, "sl-abc", {"action": "download", "send": True}, "manga.webp", webp_raw)
    assert res["sent"] is True and res["sent_msg_id"] == 777
    assert captured["method"] == "send_photo"
    assert captured["name"].endswith(".png")
    assert captured["raw"].startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_browser_links_unwraps_google_filters_query_and_click_recovers_on_500(browser_exec, monkeypatch):
    # 1. links(query=...) unwraps google.com/url?q=... and filters out support.google.com & /goto?url=...
    monkeypatch.setattr(browser, "_request", AsyncMock(side_effect=[
        {"tabs": [{"tabId": "t1", "url": "https://www.google.com/search?q=urara"}]},
        {"links": [
            {"url": "https://support.google.com/websearch/answer/181196", "text": "Accessibility help"},
            {"url": "https://www.google.com/goto?url=CAESiAEBxCJF17JH", "text": "Haru Urara opaque redirect"},
            {"url": "https://www.google.com/url?q=https://reddit.com/r/UmaMusume/comments/abc/haru_urara&sa=U", "text": "Haru Urara Cheers Up Trainer"},
        ], "total": 3},
    ]))
    r_links = json.loads(await browser.run(browser_exec.ctx, {"action": "links", "tab": "t1", "query": "Haru Urara", "limit": 20}, executor=browser_exec))
    assert len(r_links["links"]) == 1
    assert r_links["links"][0]["url"] == "https://reddit.com/r/UmaMusume/comments/abc/haru_urara"

    # 2. click(ref="e9") recovers via cached snapshot URL when Camofox /click raises 500/422!
    user_key = browser._scope(browser_exec.ctx, "test-key")
    browser._cache_snapshot_refs(
        user_key, "t1",
        '- link "Haru Urara Comic" [e9]:\n  - /url: https://www.google.com/url?q=https://example.org/comic&sa=U\n',
    )
    seq = []
    async def _fake_click_500(client, user, method, path, **fields):
        seq.append((method, path, fields))
        if path == "/tabs":
            return {"tabs": [{"tabId": "t1", "url": "https://www.google.com/search?q=urara"}]}
        if path == "/tabs/t1/click":
            raise ValueError("Браузер отклонил действие (Internal server error)")
        if path == "/tabs/t1/navigate":
            return {"ok": True}
        if path == "/tabs/t1/snapshot":
            return {"url": "https://example.org/comic", "snapshot": "Comic page loaded"}
        return {"ok": True}

    monkeypatch.setattr(browser, "_request", _fake_click_500)
    monkeypatch.setattr(browser, "assert_public_url", AsyncMock())
    r_clk = json.loads(await browser.run(browser_exec.ctx, {"action": "click", "tab": "t1", "ref": "e9"}, executor=browser_exec))
    assert r_clk["url"] == "https://example.org/comic"
    assert any(p == "/tabs/t1/navigate" and f.get("url") == "https://example.org/comic" for _, p, f in seq)


def test_order_line_keeps_full_marked_user_script():
    from slavik_bot.art_pipeline import _order_line

    long_script = "Нарисуй комикс: " + ("подробность сцены и реплика " * 22) + "ФИНАЛЬНЫЙ_ПОВОРОТ"
    assert len(long_script) > 600
    line_marked = _order_line({"msg_id": 781134, "sender_name": "Nds", "text": long_script}, mark=True)
    assert "ФИНАЛЬНЫЙ_ПОВОРОТ" in line_marked
    line_unmarked = _order_line({"msg_id": 781130, "sender_name": "Other", "text": long_script}, mark=False)
    assert "ФИНАЛЬНЫЙ_ПОВОРОТ" not in line_unmarked
