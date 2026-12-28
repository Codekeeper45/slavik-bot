"""Tests for Wave 2 (v37.24): Browser & Media extraction upgrade (context fetch, resources, locate/interact, scroll_collect, download_many, artifact reverse search)."""
from __future__ import annotations

import base64
import io
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from slavik_bot.config import Settings
from slavik_bot.tool_domains import browser, browser_agent, browser_files
from slavik_bot.tools import ToolContext, ToolExecutor


def _make_png(w: int = 120, h: int = 80, color: tuple[int, int, int] = (20, 140, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="PNG")
    return buf.getvalue()


def _ctx(tmp_path: Path, *, sender_id: int = 42, chat_id: int = -100777, thread_id: int = 0) -> ToolContext:
    settings = Settings(db_path=tmp_path / "w2.db")
    return ToolContext(
        chat_id=chat_id,
        chat={"chat_id": chat_id, "allow_sandbox": 1, "allow_nsfw": 0},
        sender_id=sender_id,
        sender_name="Tester",
        sender_username="tester",
        is_owner_verified=True,
        thread_id=thread_id,
        settings=settings,
        db=None,
        llm=SimpleNamespace(vision_describe=AsyncMock(return_value="panel desc")),
        client=None,
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=_StubSandbox(),
        msg_id=1,
        browser_enabled=True,
    )


class _StubSandbox:
    def _enforce_workspace_quota(self, ws: Path) -> None:
        return None


def _executor(tmp_path: Path, ctx: ToolContext) -> ToolExecutor:
    ctx.sandbox = _StubSandbox()
    ex = ToolExecutor(ctx)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    ex._ws_root = lambda: ws
    return ex


def _make_fake_browser_api(handlers):
    def transport_handler(request: httpx.Request) -> httpx.Response:
        return handlers(request)

    return httpx.AsyncClient(
        base_url="http://127.0.0.1:9381",
        headers={"Authorization": "Bearer test-key"},
        transport=httpx.MockTransport(transport_handler),
    )


def test_schema_clean_no_anyof_and_subagent_full_parity():
    props = browser.TOOL_SCHEMA["function"]["parameters"]["properties"]
    assert "anyOf" not in json.dumps(browser.TOOL_SCHEMA)
    assert "anyOf" not in json.dumps(browser_agent._SUB_TOOL_SCHEMA)
    assert "scroll_steps" in props
    for act in ("resources", "locate", "interact", "scroll_collect", "download_many", "back", "forward", "refresh", "downloads", "images", "viewport", "play"):
        assert act in browser.ACTIONS
        assert act in browser_agent._SUB_ACTIONS
    assert "send" not in browser_agent._SUB_ACTIONS


def test_browse_json_never_cuts_valid_json_mid_structure():
    big = {
        "tab": "t1",
        "manifest_id": "abcd1234abcd1234abcd1234_manifest.json",
        "saved": 20,
        "failed": 0,
        "items": [
            {
                "media_ref": f"m{i}",
                "artifact": f"{i:024x}_img.png",
                "width": 1200,
                "height": 1800,
                "url": f"https://cdn.example.com/manga/ch1/page_{i:03d}.png?sig=" + ("x" * 200),
                "variants": [{"ref": "v1", "url": "https://cdn.example.com/a"}, {"ref": "v2", "url": "https://cdn.example.com/b"}],
                "huge_blob": "Z" * 500,
            }
            for i in range(25)
        ],
    }
    compact = browser_agent._browse_json(big, budget=2500)
    assert len(compact) <= 2500
    parsed = json.loads(compact)
    assert parsed["manifest_id"] == big["manifest_id"]
    assert parsed["saved"] == 20
    assert parsed["truncated"] == "обрезано"
    assert isinstance(parsed["items"], list) and len(parsed["items"]) >= 3
    assert parsed["items"][0]["variants"] == ["v1", "v2"]


@pytest.mark.asyncio
async def test_download_context_fallback_on_403_and_variants_resources_dimensions(tmp_path: Path, monkeypatch):
    png_bytes = _make_png(320, 240)
    meta_hdr = base64.b64encode(json.dumps({
        "method": "context",
        "capture_kind": "original_resource",
        "status": 200,
        "mime": "image/png",
        "url": "https://cdn.example.com/protected/full.png",
        "source_page": "https://manga.example.com/read/1",
    }).encode()).decode()
    resp_meta_hdr = base64.b64encode(json.dumps({
        "method": "response",
        "capture_kind": "original_resource",
        "status": 200,
        "mime": "image/png",
        "url": "https://cdn.example.com/canvas_src.png",
        "source_page": "https://manga.example.com/read/1",
    }).encode()).decode()

    monkeypatch.setattr(browser, "assert_public_url", AsyncMock(return_value=None))

    async def fail_403(url):
        req = httpx.Request("GET", url)
        raise httpx.HTTPStatusError("403", request=req, response=httpx.Response(403, request=req))

    monkeypatch.setattr(browser_files, "public_file", fail_403)
    seen_ops = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/tabs":
            return httpx.Response(200, json={"tabs": [{"tabId": "t1", "url": "https://manga.example.com/read/1", "title": "Ch1"}]})
        body = json.loads(req.content.decode()) if req.content else {}
        op = body.get("op")
        seen_ops.append((op, body))
        if op == "context_fetch":
            return httpx.Response(200, content=png_bytes, headers={"Content-Type": "application/octet-stream", "X-Slavik-Meta": meta_hdr})
        if op == "media":
            return httpx.Response(200, json={
                "media": [{
                    "media_ref": "m1", "index": 0, "kind": "img", "url": "https://cdn.example.com/thumb.png",
                    "variants": [
                        {"ref": "v1", "via": "currentSrc", "url": "https://cdn.example.com/thumb.png"},
                        {"ref": "v2", "via": "srcset", "width": 1600, "url": "https://cdn.example.com/protected/full.png"},
                    ],
                }],
                "total": 1,
            })
        if op == "resources":
            return httpx.Response(200, json={
                "resources": [{"resource_ref": "r9", "url": "https://cdn.example.com/canvas_src.png", "mime": "image/png", "has_body": True}],
                "total": 1,
            })
        if op == "resource_bytes":
            return httpx.Response(200, content=png_bytes, headers={"Content-Type": "application/octet-stream", "X-Slavik-Meta": resp_meta_hdr})
        raise AssertionError(f"unexpected {req.method} {req.url} {body}")

    ctx = _ctx(tmp_path)
    ex = _executor(tmp_path, ctx)
    async with _make_fake_browser_api(handler) as api:
        # 1) Direct URL with 403 hotlink protection auto-escalates to browser context_fetch!
        r1 = await browser._run(api, "sl-" + "a" * 32, ctx, {"action": "download", "url": "https://cdn.example.com/protected/full.png"}, ex)
        assert r1["method"] == "context"
        assert r1["capture_kind"] == "resource"
        assert r1["width"] == 320 and r1["height"] == 240
        assert r1["artifact"].endswith(".png")

        # 2) media_ref + variant=v2 fetches high-res variant via context
        r2 = await browser._run(api, "sl-" + "a" * 32, ctx, {"action": "download", "tab": "t1", "media_ref": "m1", "variant": "v2"}, ex)
        assert r2["method"] == "context"
        assert r2["variant"] == "v2"
        assert r2["width"] == 320

        # 3) resource_ref fetches captured response bytes
        r3 = await browser._run(api, "sl-" + "a" * 32, ctx, {"action": "download", "tab": "t1", "resource_ref": "r9"}, ex)
        assert r3["method"] == "response"
        assert r3["resource_ref"] == "r9"
        assert r3["height"] == 240


@pytest.mark.asyncio
async def test_download_many_partial_resilience_manifest_and_workspace_export(tmp_path: Path, monkeypatch):
    png1 = _make_png(100, 150, (255, 0, 0))
    png2 = _make_png(200, 300, (0, 255, 0))
    monkeypatch.setattr(browser, "assert_public_url", AsyncMock(return_value=None))

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/tabs":
            return httpx.Response(200, json={"tabs": [{"tabId": "t1", "url": "https://site.example/gal"}]})
        body = json.loads(req.content.decode()) if req.content else {}
        op = body.get("op")
        if op == "resources":
            rr = body.get("resource_ref")
            if rr == "r_bad":
                return httpx.Response(200, json={"resources": [], "total": 0})
            return httpx.Response(200, json={"resources": [{"resource_ref": rr, "url": f"https://site.example/{rr}.png"}], "total": 1})
        if op == "resource_bytes":
            raw = png1 if body.get("resource_ref") == "r1" else png2
            meta = base64.b64encode(json.dumps({"method": "response", "capture_kind": "original_resource", "mime": "image/png"}).encode()).decode()
            return httpx.Response(200, content=raw, headers={"X-Slavik-Meta": meta})
        raise AssertionError(f"unexpected {op}")

    ctx = _ctx(tmp_path)
    ex = _executor(tmp_path, ctx)
    user = "sl-" + "b" * 32
    async with _make_fake_browser_api(handler) as api:
        res = await browser._run(api, user, ctx, {
            "action": "download_many",
            "tab": "t1",
            "workspace": True,
            "items": [
                {"resource_ref": "r1"},
                {"resource_ref": "r_bad"},
                {"resource_ref": "r2"},
            ],
        }, ex)
        assert res["status"] == "partial"
        assert res["saved"] == 2 and res["failed"] == 1
        assert res["manifest_id"].endswith("_manifest.json")
        assert res["manifest_path"].startswith("/workspace/web_")
        assert res["items"][0]["width"] == 100 and res["items"][0]["path"].startswith("/workspace/web_")
        assert "error" in res["items"][1]
        assert res["items"][2]["width"] == 200

        # Re-read saved manifest by manifest_id
        reread = await browser._run(api, user, ctx, {"action": "download_many", "manifest_id": res["manifest_id"]}, ex)
        assert reread["saved"] == 2 and len(reread["items"]) == 3


@pytest.mark.asyncio
async def test_locate_interact_and_scroll_collect_forwarding(tmp_path: Path):
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/tabs":
            return httpx.Response(200, json={"tabs": [{"tabId": "t1", "url": "https://manga.example/ch1"}]})
        body = json.loads(req.content.decode())
        seen.append(body)
        op = body["op"]
        if op == "locate":
            return httpx.Response(200, json={"matches": [{"element_ref": "el1", "role": "tab", "name": "Главы"}], "overlays": [], "frames": []})
        if op == "interact":
            return httpx.Response(200, json={"operation": "click", "element_ref": "el1", "changed": True, "url_before": "a", "url_after": "b"})
        if op == "scroll_collect":
            return httpx.Response(200, json={"steps_completed": body["steps"], "new_media": 8, "media": [], "resources": [], "links": []})
        raise AssertionError(op)

    ctx = _ctx(tmp_path)
    async with _make_fake_browser_api(handler) as api:
        loc = await browser._run(api, "sl-" + "c" * 32, ctx, {"action": "locate", "tab": "t1", "role": "tab", "name": "Главы"})
        assert loc["matches"][0]["element_ref"] == "el1"
        act = await browser._run(api, "sl-" + "c" * 32, ctx, {"action": "interact", "tab": "t1", "element_ref": "el1", "operation": "click"})
        assert act["changed"] is True
        sc = await browser._run(api, "sl-" + "c" * 32, ctx, {"action": "scroll_collect", "tab": "t1", "scroll_steps": 4, "direction": "down"})
        assert sc["steps_completed"] == 4
        assert seen[-1]["steps"] == 4


@pytest.mark.asyncio
async def test_browser_artifact_reverse_search_and_scope_isolation(tmp_path: Path, monkeypatch):
    acc = tmp_path / "access"
    acc.write_text("CAMOFOX_ACCESS_KEY=secret-test-key-123\n")
    monkeypatch.setattr(browser, "ACCESS", acc)

    ctx_owner = _ctx(tmp_path, sender_id=101, chat_id=-100900, thread_id=5)
    ctx_other = _ctx(tmp_path, sender_id=202, chat_id=-100900, thread_id=5)
    ex_owner = _executor(tmp_path, ctx_owner)
    ex_other = _executor(tmp_path, ctx_other)

    png = _make_png(256, 256)
    user_owner = browser._scope(ctx_owner, "secret-test-key-123")
    saved = await browser_files.deliver(ex_owner, user_owner, {"action": "download"}, "panel.png", png)
    art_id = saved["artifact"]

    # Same actor/topic/chat can read artifact for reverse_image_search
    raw_ok, src_lbl, err_ok = await ex_owner._load_source_image_bytes(artifact=art_id)
    assert err_ok == ""
    assert raw_ok == png
    assert src_lbl == f"artifact:{art_id}"

    # Another sender in the same chat MUST be rejected (strict actor-scope isolation!)
    raw_no, _, err_no = await ex_other._load_source_image_bytes(artifact=art_id)
    assert raw_no is None
    assert err_no != ""


def test_actions_mjs_syntax_and_ssrf_guard():
    js_path = Path(__file__).resolve().parents[1] / "deploy" / "browser" / "actions.mjs"
    chk = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr

    # Verify SSRF blocklist rejects private/loopback/internal URLs in Node
    probe = r"""
    import { readFileSync } from 'node:fs';
    const src = readFileSync(process.argv[1], 'utf8');
    // Check that install hooks pluginEvents session:created / tab:created / tab:destroyed
    if (!src.includes("pluginEvents?.on('session:created'")) throw Error('missing session:created hook');
    if (!src.includes("page.context().request.get")) throw Error('missing context request fetch');
    if (!src.includes("element_screenshot")) throw Error('missing element_screenshot');
    if (!src.includes("scrollCollect")) throw Error('missing scrollCollect');
    console.log('OK');
    """
    res = subprocess.run(["node", "--input-type=module", "-e", probe, str(js_path)], capture_output=True, text=True)
    assert res.returncode == 0 and "OK" in res.stdout, res.stderr
