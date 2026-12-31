"""Offline sidecar, extraction pipeline, schema and Telegram shadow contracts."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from telethon.tl.types import ChannelParticipantsAdmins, InputDocument

from scripts.pre_deploy_check import check_budgets
from slavik_bot import blood_browser as bb, dm_bridge
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.netguard import SSRFError, SafeResponse
from slavik_bot.shadow_bench.mocks import (
    ShadowAntiBanSender, ShadowOutbox, ShadowSenderEntity, ShadowTelegramClient,
)
from slavik_bot.tool_domains import web_suite as suite
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor

# Public IP literal exercises the real netguard without DNS.
BASE = "https://1.1.1.1"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    for key in ("TOKEN", "URL", "ENABLED"):
        monkeypatch.delenv("SLAVIK_BLOOD_BROWSER_" + key, raising=False)
    monkeypatch.setattr(bb, "BASE", "http://sidecar.test")
    monkeypatch.setattr(bb, "TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr(bb, "_UNAVAILABLE_UNTIL", 0.0)


def transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))


def test_configuration(monkeypatch):
    assert not bb.available()
    bb.TOKEN_FILE.write_text(" \n BLOOD_BROWSER_TOKEN= file-secret \nignored\n")
    assert bb._read_token() == "file-secret" and bb.available()
    monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_TOKEN", " env-secret ")
    assert bb._read_token() == "env-secret"
    for disabled in ("0", " False ", "NO"):
        monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_ENABLED", disabled)
        assert not bb.available()
    monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_ENABLED", "1")
    monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_TOKEN", "")
    bb.TOKEN_FILE.write_text("\n")
    assert not bb.available()
    monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_URL", "http://sidecar.test")
    assert bb.available()


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_connect_backoff_and_recovery(monkeypatch, error):
    monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_TOKEN", "test")
    calls = []

    def handler(request):
        calls.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer test"
        if len(calls) == 1:
            raise error("connection failed")
        return httpx.Response(200, json={"ready": True})

    transport(monkeypatch, handler)
    assert bb.available()
    assert not (await bb.render_markdown(BASE))["ok"]
    assert not bb.available()
    assert not (await bb.render_markdown(BASE))["ok"]
    assert not (await bb.extract_links(BASE))["ok"]
    assert calls == ["/v1/markdown"]
    assert (await bb.health())["ok"] and bb.available()
    assert calls[1:] == ["/health", "/ready"]


@pytest.mark.parametrize("url", ["http://127.0.0.1", "http://192.168.1.1", "file:///etc/passwd"])
async def test_reject_before_http(url, monkeypatch):
    send = AsyncMock()
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    for method in (bb.render_markdown, bb.extract_links):
        with pytest.raises(SSRFError):
            await method(url)
    assert (await bb.render_markdown_batch([url]))["failed"] == [{"url": url, "error": "SSRFError"}]
    send.assert_not_awaited()


async def test_markdown_envelope(monkeypatch):
    monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_TOKEN", "test")

    def handler(request):
        assert request.method == "POST" and request.url.path == "/v1/markdown"
        assert request.headers["authorization"] == "Bearer test"
        assert json.loads(request.content) == {
            "url": BASE, "main_only": True, "prefer_markdown": True, "timeout_ms": 12000,
            "json": True, "block": ["image", "font", "media"],
        }
        return httpx.Response(200, json={"url": BASE + "/final", "content": "abcdef", "title": "A", "status": 200})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await bb.render_markdown(BASE, max_chars=3, client=client)
        assert not client.is_closed
    assert result == {
        "ok": True, "url": BASE + "/final", "requested_url": BASE, "content": "abc", "total_chars": 6,
        "truncated": True, "title": "A", "status": 200, "provider": "blood_browser",
    }


@pytest.mark.parametrize("status,title,body,reason,stealth", [
    (403, "", "no", "http_403", True), (429, "", "", "http_429", True),
    (503, "", "", "http_503", True), (404, "", "missing", "http_404", False),
    (200, "Just a moment...", "", "waf_challenge", True),
    (200, "", "Verify you are human", "waf_challenge", True),
    (200, "", "  ", "empty_content", False),
])
async def test_target_status_inside_successful_job(monkeypatch, status, title, body, reason, stealth):
    transport(monkeypatch, lambda req: httpx.Response(200, json={
        "url": BASE + "/gate", "content": body, "title": title, "status": status,
    }))
    assert await bb.render_markdown(BASE) == {
        "ok": False, "requested_url": BASE, "url": BASE + "/gate", "status": status,
        "error": reason, "needs_stealth_fallback": stealth,
    }
    assert bb._is_blocked_or_empty(200, "captcha" + "x" * 2500) is None


@pytest.mark.parametrize("cap,peak", [(20, 10), (3, 3), (0, 1)])
async def test_bounded_batch(monkeypatch, cap, peak):
    urls = [f"{BASE}/{i}" for i in range(10)]
    clients = set()
    active = high = 0

    async def post(client, endpoint, *, json, **kwargs):
        nonlocal active, high
        clients.add(client)
        active += 1
        high = max(high, active)
        await asyncio.sleep(0)
        active -= 1
        status = 403 if json["url"] == urls[2] else 200
        return httpx.Response(200, request=httpx.Request("POST", endpoint), json={"content": "text", "status": status})

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    result = await bb.render_markdown_batch(urls + urls, max_concurrency=cap)
    assert high == peak and len(clients) == 1 and next(iter(clients)).is_closed
    assert result["backend"] == "blood_browser"
    assert [p["url"] for p in result["pages"]] == urls[:2] + urls[3:]
    assert result["failed"] == [{"url": urls[2], "requested_url": urls[2], "error": "http_403", "needs_stealth_fallback": True}]


async def test_links(monkeypatch):
    def handler(request):
        assert request.url.path == "/v1/links"
        assert json.loads(request.content) == {
            "url": BASE, "block": ["image", "font", "media"], "timeout_ms": 12000, "json": True,
        }
        return httpx.Response(200, json={"status": 200, "data": [
            {"href": BASE + "/one#top", "text": "first"}, {"href": BASE + "/one#other"},
            {"url": "https://other.example/"}, "mailto:a@example.org", "javascript:void(0)",
            "https://[", BASE + "/two",
        ]})

    transport(monkeypatch, handler)
    result = await bb.extract_links(BASE)
    assert result["ok"] and result["urls"] == [BASE + "/one", BASE + "/two"]
    assert result["links"][0] == {"href": BASE + "/one", "text": "first"}
    assert (await bb.extract_links(BASE, same_host_only=False, limit=2))["urls"] == [
        BASE + "/one", "https://other.example/",
    ]


@pytest.fixture
def web(monkeypatch):
    monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_TOKEN", "test")
    instance = suite.WebSuiteMixin()
    instance.ctx = SimpleNamespace(chat={})
    return instance


async def test_static_then_render_then_external(web, monkeypatch):
    urls = [f"{BASE}/{i}" for i in range(11)]
    active = peak = 0
    calls = []

    async def static(url, **kw):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        assert not kw["_allow_tavily_fallback"]
        if url == urls[0]:
            raise TimeoutError()
        return "Please enable JavaScript" if url == urls[1] else "article"

    async def local(pending, **kw):
        calls.append(("local", pending, kw))
        return {"pages": [{"requested_url": urls[0], "url": BASE + "/redirect", "content": "rendered"}],
                "failed": [{"url": urls[1], "error": "http_403"}]}

    async def external(pending, **kw):
        calls.append(("external", pending))
        return {"pages": [{"url": urls[1], "content": "external"}]}

    monkeypatch.setattr(web, "_do_fetch_url", static)
    monkeypatch.setattr(bb, "render_markdown_batch", local)
    monkeypatch.setattr(suite, "free_web_extract", external)
    result = await web._do_web_extract([urls[0], *urls])
    assert peak == 10 and not result["failed"]
    assert [p["content"] for p in result["pages"]] == ["rendered", "external"] + ["article"] * 8
    assert calls == [
        ("local", urls[:2], {"max_chars": suite.WEB_EXTRACT_MAX_CHARS, "timeout_ms": 14000, "max_concurrency": 2}),
        ("external", urls[1:2]),
    ]


async def test_cached_shell_backup_and_ssrf(web, monkeypatch):
    shell = '<div id="root"></div>'
    web.ctx._turn_web_doc_cache = {BASE: {"url": BASE, "text": shell}}
    local = AsyncMock(side_effect=httpx.ConnectError("offline"))
    external = AsyncMock(return_value={"pages": [], "failed": [{"url": BASE, "error": "offline"}]})
    monkeypatch.setattr(bb, "render_markdown_batch", local)
    monkeypatch.setattr(suite, "free_web_extract", external)
    private = "http://127.0.0.1"
    result = await web._do_web_extract([BASE, private])
    assert local.await_args.args[0] == external.await_args.args[0] == [BASE]
    assert result["pages"][0]["content"] == shell
    assert [f["url"] for f in result["failed"]] == [private]
    assert not suite._looks_like_js_shell("Loading..." + "x" * 300)


async def test_map_and_crawl(web, monkeypatch):
    urls = [BASE] + [f"{BASE}/{i}" for i in range(12)]
    links = AsyncMock(return_value={"ok": True, "urls": urls + urls})
    search = AsyncMock()
    monkeypatch.setattr(suite, "_call_safe_get", AsyncMock(return_value=SafeResponse(BASE, 200, {}, b"<html/>")))
    monkeypatch.setattr(bb, "extract_links", links)
    monkeypatch.setattr(suite, "free_web_search", search)
    assert (await web._do_web_map(BASE, limit=8))["urls"] == urls[:8]
    links.assert_awaited_once_with(BASE, same_host_only=True, limit=8, timeout_ms=12000)
    monkeypatch.setattr(web, "_do_fetch_url", AsyncMock(return_value="article"))
    result = await web._do_web_crawl(BASE, limit=20)
    assert [p["url"] for p in result["pages"]] == urls[:10]
    search.assert_not_awaited()


def test_schema_contracts():
    assert not check_budgets()
    tools = {item["function"]["name"]: item["function"] for item in TOOL_SCHEMAS}
    assert "appearance=поиск по чертам" in tools["find_chat_references"]["description"]
    assert "looks(query='*'|черты)=каталог образов" in tools["media_vault"]["description"]
    assert "10 URL" in tools["web_extract"]["description"]
    assert "≤10" in tools["web_crawl"]["description"]
    assert tools["web_search"]["parameters"]["properties"]["read_top"] == {
        "type": "integer", "minimum": 1, "maximum": 10,
    }


@pytest.fixture
async def shadow(tmp_path, monkeypatch):
    monkeypatch.setattr(dm_bridge, "_COMMON_CHATS_CACHE", {})
    settings = Settings(db_path=tmp_path / "shadow.db", cache_dir=tmp_path / "cache", owner_id=900)
    db = Database(settings.db_path)
    await db.connect()
    try:
        for cid in (-407, -408):
            await db.upsert_chat(cid, title="Test", chat_type="group")
        await db.save_message(-407, 1, 11, "Анна Тест", "ann", None, "Один")
        await db.save_message(-407, 2, 11, "Анна Тест", "ann", None, "Два")
        await db.save_message(-407, 3, 12, "Иван", "ivan", None, "Три")
        await db.save_message(-408, 1, 13, "Анна", "other", None, "Другой чат")
        outbox = ShadowOutbox(tmp_path / "artifacts")
        client = ShadowTelegramClient(db_path=settings.db_path, outbox=outbox)
        yield ToolExecutor(ToolContext(
            client=client, db=db, settings=settings, sender=ShadowAntiBanSender(outbox),
            llm=None, memory=None, quotas=None, art=None, fish=None, sandbox=None,
            chat=await db.get_chat(-407), chat_id=-407, msg_id=3, sender_id=12, sender_name="Иван",
        ))
    finally:
        await db.close()


async def test_shadow_participant_scope_and_forward(shadow):
    client = shadow.ctx.client
    participants = await client.get_participants(-407)
    assert [p.id for p in participants] == [11, 12]
    assert all(isinstance(p, ShadowSenderEntity) for p in participants)
    assert (await client.get_participants(-407, search="АННА"))[0].last_name == "Тест"
    assert (await client.get_participants(-407, search="@IVAN", limit=1))[0].id == 12
    assert not await client.get_participants(-407, search="other")
    assert not await client.get_participants(-407, filter=ChannelParticipantsAdmins())
    src = await client.get_messages(-407, ids=2)
    sent = await client.forward_messages(11, [1, src], from_peer=-407)
    records = client.outbox.messages
    assert [row["source_msg_id"] for row in records] == [1, 2]
    assert [row["msg_id"] for row in records] == [m.id for m in sent]
    assert len({m.id for m in sent}) == 2
    assert all(row["chat_id"] == 11 and row["from_peer"] == -407 for row in records)


async def test_shadow_dm_delivery_and_membership(shadow):
    args = {"user": "@ann", "reason": "По просьбе участника", "text": "Привет", "forward_msg_ids": [2]}
    receipt = json.loads(await dm_bridge.execute_send_dm(shadow, args))
    assert receipt["ok"] and receipt["target_user_id"] == 11, receipt
    records = shadow.ctx.client.outbox.messages
    assert receipt["dm_msg_ids"] == [r["msg_id"] for r in records]
    assert records[0]["text"] == "Привет" and records[1]["source_msg_id"] == 2
    assert all(row["chat_id"] == 11 for row in records)
    other = json.loads(await dm_bridge.execute_send_dm(shadow, {**args, "user": "13"}))
    assert other["error"] == "not_in_current_group" and len(records) == 2
    shadow.ctx.is_shadow = True
    dry = json.loads(await dm_bridge.execute_send_dm(shadow, args))
    assert dry["error"] == "shadow_dry_run" and len(records) == 2


async def test_shadow_sticker_reference_no_empty_artifact(shadow):
    client = shadow.ctx.client
    sticker = InputDocument(id=42, access_hash=123, file_reference=b"test")
    sent = await client.send_file(-407, sticker, reply_to=3)
    assert client.outbox.stickers[0]["doc_id"] == 42
    assert client.outbox.stickers[0]["msg_id"] == sent.id
    assert not client.outbox.files and not client.outbox.artifacts_dir.exists()
    await client.send_file(-407, b"data")
    assert client.outbox.files[0]["size_bytes"] == 4


async def test_real_parser_and_sidecar_client_with_offline_transports(web, monkeypatch):
    urls = [BASE + path for path in ("/article", "/app", "/denied")]
    rendered = []

    async def fetch(url, **kwargs):
        text = "Loading..." if url == urls[1] else "article"
        return SafeResponse(url, 403 if url == urls[2] else 200, {"content-type": "text/html"},
                            f"<html><body><p>{text}</p></body></html>".encode())

    def handler(request):
        url = json.loads(request.content)["url"]
        rendered.append(url)
        return httpx.Response(200, json={"status": 403 if url == urls[2] else 200, "content": "full text"})

    transport(monkeypatch, handler)
    monkeypatch.setattr(suite, "_call_safe_get", fetch)
    external = AsyncMock(return_value={"failed": [{"url": urls[2], "error": "no result"}]})
    monkeypatch.setattr(suite, "free_web_extract", external)
    result = await web._do_web_extract(urls)
    assert rendered == urls[1:] and external.await_args.args[0] == urls[2:]
    assert [page["content"] for page in result["pages"]] == ["article", "full text"]
    assert result["failed"] == [{"url": urls[2], "error": "http_403; no result"}]


async def test_disabled_sidecar_and_search_read_cap(web, monkeypatch):
    monkeypatch.setenv("SLAVIK_BLOOD_BROWSER_ENABLED", "0")
    render = AsyncMock()
    monkeypatch.setattr(bb, "render_markdown_batch", render)
    monkeypatch.setattr(web, "_do_fetch_url", AsyncMock(side_effect=TimeoutError()))
    external = AsyncMock(return_value={"pages": [{"url": BASE, "content": "ok"}]})
    monkeypatch.setattr(suite, "free_web_extract", external)
    assert (await web._do_web_extract([BASE]))["pages"][0]["content"] == "ok"
    render.assert_not_awaited()
    urls = [f"{BASE}/{i}" for i in range(15)]
    fetch = AsyncMock(return_value={"text": "document"})
    monkeypatch.setattr(suite.web_documents, "fetch_document", fetch)
    docs = await web._read_search_documents([{"results": [{"url": url} for url in urls]}], 15)
    assert len(docs) == fetch.await_count == suite.WEB_READ_TOP_MAX == 10


async def test_map_search_after_render_failure(web, monkeypatch):
    monkeypatch.setattr(suite, "_call_safe_get", AsyncMock(return_value=SafeResponse(BASE, 200, {}, b"")))
    monkeypatch.setattr(bb, "extract_links", AsyncMock(return_value={"ok": False, "urls": [], "error": "http_403"}))
    search = AsyncMock(return_value={"results": [{"url": BASE + "/fallback"}]})
    monkeypatch.setattr(suite, "free_web_search", search)
    assert (await web._do_web_map(BASE))["urls"] == [BASE, BASE + "/fallback"]
    assert search.await_args.args[0] == "site:1.1.1.1"
