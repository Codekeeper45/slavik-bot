"""External browser contract. No Telegram, model or network traffic."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from slavik_bot.tool_domains import browser
from slavik_bot.tools import ToolContext, ToolExecutor


@pytest.fixture
def executor(tmp_path, monkeypatch):
    key = tmp_path / "access"
    key.write_text("CAMOFOX_ACCESS_KEY=example-key")
    monkeypatch.setattr(browser, "ACCESS", key)
    monkeypatch.setattr(browser, "BASE", "http://127.0.0.1:9381")
    return ToolExecutor(ToolContext(
        client=None, db=None, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None,
        sandbox=None, settings=SimpleNamespace(owner_id=1, db_path=tmp_path / "qa.db"),
        chat={}, chat_id=-10055, msg_id=5, sender_id=2, sender_name="А", thread_id=7, browser_enabled=True,
    ))


def test_distinct_sessions_per_speaker_topic_and_chat(executor):
    c = executor.ctx
    ids = set()
    for c.chat_id, c.sender_id, c.thread_id in [(-1, 2, 3), (-1, 2, 4), (-1, 5, 3), (-2, 2, 3)]:
        ids.add(browser._scope(c, "key"))
    assert len(ids) == 4 and browser._scope(c, "other_key") not in ids


async def test_browser_dispatch_refreshes_state_and_isolates_tabs(executor, monkeypatch):
    calls = []

    def respond(req):
        assert req.headers["Authorization"] == "Bearer example-key"
        calls.append(req.url.path)
        if req.url.path == "/tabs":
            return httpx.Response(200, json={"tabs": [{"tabId": "abc"}]})
        if req.url.path == "/tabs/abc/click":
            data = json.loads(req.content)
            assert data["ref"] == "e3" and set(data) == {"ref", "userId"}
            return httpx.Response(200, json={"ok": True})
        assert req.url.path == "/tabs/abc/snapshot"
        return httpx.Response(200, json={"snapshot": str(len(calls)), "url": "https://example.org/"})

    client = httpx.AsyncClient
    monkeypatch.setattr(browser.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    args = {"action": "click", "ref": "[e3]", "tab": "abc"}
    assert not executor.is_read_only_call("browser", args)
    results = [await executor.execute_outcome("browser", args) for _ in range(2)]
    assert all(r.ok and "НЕДОВЕРЕННЫЕ" in r.display_out for r in results)
    assert results[0].display_out != results[1].display_out
    assert calls.count("/tabs/abc/click") == 2
    attempt = await executor.execute_outcome("browser", {**args, "tab": "other"})
    assert not attempt.ok and calls[-1] == "/tabs"
    executor.ctx.browser_enabled = False
    assert not (await executor.execute_outcome("browser", args)).ok
    assert len(calls) == 7


async def test_browser_rejects_local_or_non_web_input(executor):
    for url in ["file:///example", "http://127.0.0.1/", "https://user@example.org/"]:
        result = await executor.execute_outcome("browser", {"action": "open", "url": url})
        assert not result.ok and "заблокирован" in result.display_out


async def test_uncertain_click_never_repeated(executor, monkeypatch):
    request = AsyncMock(side_effect=[{"tabs": [{"tabId": "abc"}]}, {"ok": True}, httpx.ReadTimeout("timeout")])
    monkeypatch.setattr(browser, "_request", request)
    result = await executor.execute_outcome("browser", {"action": "click", "ref": "e2"})
    assert not result.ok and "перед повтором" in result.display_out
    assert [a.args[2] for a in request.await_args_list] == ["GET", "POST", "GET"]


async def test_long_page_offset_matches_browser_utf16(monkeypatch):
    data = {"url": "https://example.org/", "snapshot": "😃" + "x" * browser.PAGE}
    monkeypatch.setattr(browser, "_request", AsyncMock(return_value=data))
    page = await browser._snapshot(None, "qa", "abc", 20)
    assert page["next_offset"] == 21 + browser.PAGE
