"""v33.6: Gemini goes to the official Google keys everywhere and never to the CLIProxy gateway (Antigravity accounts)."""

import json
from types import SimpleNamespace

import httpx
import pytest

from slavik_bot import gemini_web as gw
from slavik_bot.config import Settings
from slavik_bot.llm import LLMClient

KEYS = ("g0", "g1", "g2")


def _st(keys=KEYS) -> Settings:
    return Settings(cliproxy_base_url="http://127.0.0.1:8317/v1", cliproxy_api_key="gate", google_genai_api_keys=keys, openrouter_api_key="",
                    opencode_go_api_key="")


async def _ask(llm: LLMClient, answer, **kw):
    seen: list[httpx.Request] = []

    def _h(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return answer(req, len(seen))

    await llm._http.aclose()
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(_h))
    try:
        return await llm.chat_complete([{"role": "user", "content": "привет"}], model="gemini-3.5-flash-lite", session_key="s", allow_fallback=False, **kw), seen
    finally:
        await llm.close()


def _ok(text="да"):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": "stop"}]})


@pytest.mark.asyncio
async def test_chat_gemini_uses_google_and_walks_the_keys():
    res, seen = await _ask(LLMClient(_st()), lambda _r, n: httpx.Response(429, text="quota") if n < 3 else _ok())
    assert res["content"] == "да"
    assert {r.url.host for r in seen} == {"generativelanguage.googleapis.com"}
    assert len({r.headers["authorization"] for r in seen}) == 3
    body = json.loads(seen[0].content)
    assert body["model"] == "gemini-3.5-flash-lite" and "prompt_cache_key" not in body and "user" not in body


@pytest.mark.asyncio
async def test_without_google_keys_gemini_still_never_reaches_the_gateway():
    llm = LLMClient(_st(()))
    try:
        for m in ("gemini-3.8-flash", "google/gemini-3.8-flash", "gemini-3.1-flash-image"):
            assert llm._resolve_endpoint(m)[0].startswith("https://generativelanguage.googleapis.com")
        assert llm._resolve_endpoint("gpt-6.1-terra")[0] == "http://127.0.0.1:8317/v1"
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_voice_with_spent_keys_does_not_fall_to_the_gateway(monkeypatch):
    llm = LLMClient(_st())

    async def _spent(*_a, **_kw):
        return ""

    async def _never(*_a, **_kw):
        raise AssertionError("the gateway must not hear voices")

    monkeypatch.setattr(llm, "_transcribe_gemini_direct", _spent)
    monkeypatch.setattr(llm, "chat_complete", _never)
    try:
        assert await llm.transcribe_audio(b"OggS" + b"0" * 200) == ""
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_search_and_youtube_only_ask_google_and_remember_closed_models():
    gw._COOLDOWN_UNTIL.clear()
    asked: list[tuple[str, str]] = []

    def _h(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "generativelanguage.googleapis.com"
        asked.append((req.headers["x-goog-api-key"], req.url.path.rsplit("/", 1)[-1]))
        if req.headers["x-goog-api-key"] != "g2":
            return httpx.Response(404, text="no longer available to new users")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "ответ"}]}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_h)) as cl:
        for models in (gw.SEARCH_MODELS, gw.SEARCH_MODELS):
            data, used = await gw._call_gemini_v1beta(_st(), payload={"contents": []}, models=models, http_client=cl)
            assert used == "gemini-2.5-flash-lite" and data["candidates"]
    assert sum(1 for k, _m in asked if k != "g2") <= 2, "a key without the model is asked once, not at every search"
    assert not gw.is_available(SimpleNamespace(cliproxy_base_url="http://x/v1", cliproxy_api_key="k", google_genai_api_keys=()))
    gw._COOLDOWN_UNTIL.clear()
