"""v15.1: any OpenAI-compatible provider (URL + key) set in the panel; its models are `custom/<name>`."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.web_panel import create_app


def _llm(**env) -> LLMClient:
    st = Settings()
    st.custom_llm_base_url = env.get("url", "")
    st.custom_llm_api_key = env.get("key", "")
    st.custom_llm_models = env.get("models", "")
    return LLMClient(st)


@pytest.mark.asyncio
async def test_custom_models_go_to_the_custom_url_with_its_key():
    llm = _llm(url="https://llm.example.test/v1/", key="test-key-1", models="qwen-x, llama-y\nqwen-x")
    base, headers, wire = llm._resolve_endpoint("custom/qwen-x", session_key="chat:1")
    assert base == "https://llm.example.test/v1"
    assert headers["Authorization"] == "Bearer test-key-1"
    assert wire == "qwen-x"
    assert llm.custom_models == ["qwen-x", "llama-y"]
    # other prefixes keep their providers; an unconfigured provider never catches custom/ silently
    assert llm._resolve_endpoint("gpt-6.1-terra")[0] == llm.settings.cliproxy_base_url
    assert _llm()._resolve_endpoint("custom/qwen-x")[0] == llm.settings.cliproxy_base_url

    seen: list[tuple[str, dict, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/models"):
            seen.append((str(request.url), {}, request.headers.get("authorization", "")))
            return httpx.Response(200, json={"data": [{"id": "qwen-x"}, {"id": "deep-z"}]})
        body = json.loads(request.content)
        seen.append((str(request.url), body, request.headers.get("authorization", "")))
        return httpx.Response(200, json={
            "model": body["model"],
            "choices": [{"message": {"role": "assistant", "content": "Ку"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1},
        })

    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await llm.chat_complete([{"role": "user", "content": "привет"}], model="custom/qwen-x",
                                      session_key="chat:1", allow_fallback=False)
        assert res["content"] == "Ку"
        url, body, auth = seen[-1]
        assert url == "https://llm.example.test/v1/chat/completions"
        assert body["model"] == "qwen-x" and auth == "Bearer test-key-1"
        assert "prompt_cache_key" not in body and "user" not in body   # CliProxy-only fields stay off

        models = await llm.list_models()
        assert models[:3] == ["custom/qwen-x", "custom/llama-y", "custom/deep-z"]
    finally:
        await llm._http.aclose()


@pytest.mark.asyncio
async def test_panel_stores_the_provider_and_never_returns_the_key(tmp_path: Path):
    settings = SimpleNamespace(
        db_path=tmp_path / "panel_v1510.db",
        web_panel_token="tok-v1510",
        owner_id=1,
        owner_username="owner",
        live_context_char_budget=24000,
        fish_audio_model="s2.1-pro-free",
        toster_archive_db="",
        toster_archive_chats="",
    )
    db = Database(settings.db_path)
    await db.connect()
    llm = _llm()
    bot = SimpleNamespace(started_at=0.0, connected=True, authorized=True, me=None, diag=None, fish=None)
    app = create_app(settings=settings, db=db, llm=llm, bot=bot)
    headers = {"Authorization": f"Bearer {settings.web_panel_token}"}
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8790") as client:
            bad = await client.post("/api/settings", headers=headers, json={"values": {"custom_llm_base_url": "ftp://x"}})
            assert bad.status_code == 400

            r = await client.post("/api/settings", headers=headers, json={"values": {
                "custom_llm_base_url": "http://127.0.0.1:11434/v1/",
                "custom_llm_api_key": "sk-test-secret-123",
                "custom_llm_models": "llama3, qwen2.5",
            }})
            assert r.status_code == 200
            assert "sk-test-secret-123" not in r.text and "custom_llm_api_key" not in r.json()["settings"]
            assert await db.get_setting("custom_llm_api_key", "") == "sk-test-secret-123"
            assert llm.custom_base_url == "http://127.0.0.1:11434/v1"
            assert llm.custom_api_key == "sk-test-secret-123"
            assert llm.custom_models == ["llama3", "qwen2.5"]

            # an empty key field keeps the stored key, "-" clears it
            await client.post("/api/settings", headers=headers, json={"values": {"custom_llm_api_key": "", "custom_llm_models": "llama3"}})
            assert llm.custom_api_key == "sk-test-secret-123" and llm.custom_models == ["llama3"]
            await client.post("/api/settings", headers=headers, json={"values": {"custom_llm_api_key": "-"}})
            assert llm.custom_api_key == "" and await db.get_setting("custom_llm_api_key", "x") == ""
    finally:
        await db.close()
