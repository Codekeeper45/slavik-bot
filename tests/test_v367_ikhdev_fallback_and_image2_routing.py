"""v36.7: ikhdev (custom/*) as primary fallback for Slavik chat/vision/images + GPT Image 2 (new) vs GPT Image 2.6 (edit) routing."""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from slavik_bot.config import Settings
from slavik_bot.image_utils import FALLBACK_REF_IMAGE_MODELS, FALLBACK_TEXT_IMAGE_MODELS
from slavik_bot.llm import LLMClient

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


@pytest.mark.asyncio
async def test_ikhdev_is_primary_chat_fallback_when_configured_and_skipped_when_unset():
    # 1) With custom_* (ikhdev) configured: 503 on CLIProxy gpt-6.1-terra -> immediately falls back to custom/gpt-6.1-terra!
    st_custom = Settings(
        cliproxy_base_url="https://cliproxy.test/v1",
        cliproxy_api_key="cp-key",
        opencode_go_api_key="oc-key",
        custom_llm_base_url="https://ikhdev.test/v1",
        custom_llm_api_key="ik-key",
        default_chat_model="gpt-6.1-terra",
    )
    llm = LLMClient(st_custom)
    seen: list[tuple[str, str]] = []

    async def fake_post(url, **kw):
        body = kw.get("json") or {}
        mdl = str(body.get("model") or "")
        seen.append((url, mdl))
        if "cliproxy.test" in url:
            return httpx.Response(503, text="auth_unavailable", request=httpx.Request("POST", url))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "живой ответ с ikhdev"}, "finish_reason": "stop"}], "usage": {}},
            request=httpx.Request("POST", url),
        )

    llm._http.post = fake_post  # type: ignore[method-assign]
    try:
        res = await llm.chat_complete(
            [{"role": "user", "content": "привет"}],
            model="gpt-6.1-terra",
            session_key="chat_-1001",
        )
        assert res["content"] == "живой ответ с ikhdev"
        assert res["model"] == "custom/gpt-6.1-terra"
        assert seen[0] == ("https://cliproxy.test/v1/chat/completions", "gpt-6.1-terra")
        assert seen[1] == ("https://ikhdev.test/v1/chat/completions", "gpt-6.1-terra")
    finally:
        await llm.close()

    # 2) Without custom_* configured: keeps original opencode-go fallback order
    st_plain = Settings(
        cliproxy_base_url="https://cliproxy.test/v1",
        cliproxy_api_key="cp-key",
        opencode_go_base_url="https://opencode.test/v1",
        opencode_go_api_key="oc-key",
        default_chat_model="gpt-6.1-terra",
    )
    llm2 = LLMClient(st_plain)
    seen2: list[tuple[str, str]] = []

    async def fake_post2(url, **kw):
        body = kw.get("json") or {}
        seen2.append((url, str(body.get("model") or "")))
        if "cliproxy.test" in url:
            return httpx.Response(503, text="auth_unavailable", request=httpx.Request("POST", url))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}},
            request=httpx.Request("POST", url),
        )

    llm2._http.post = fake_post2  # type: ignore[method-assign]
    try:
        res2 = await llm2.chat_complete(
            [{"role": "user", "content": "привет"}],
            model="gpt-6.1-terra",
            session_key="chat_-1001",
        )
        assert res2["model"] == "opencode-go/glm-5.3-flash"
        assert "opencode.test" in seen2[1][0]
    finally:
        await llm2.close()


@pytest.mark.asyncio
async def test_image_routing_new_scene_uses_gpt_image_2_and_edit_uses_gpt_image_26_with_ikhdev_fallback():
    b64 = base64.b64encode(_TINY_PNG).decode("ascii")
    st = Settings(
        cliproxy_base_url="https://cliproxy.test/v1",
        cliproxy_api_key="cp-key",
        custom_llm_base_url="https://ikhdev.test/v1",
        custom_llm_api_key="ik-key",
        default_image_model="custom/gpt-image-2",
    )
    llm = LLMClient(st)
    calls: list[tuple[str, str]] = []

    async def fake_post(url, **kw):
        payload = kw.get("json") or kw.get("data") or {}
        mdl = str(payload.get("model") or "")
        calls.append((url, mdl))
        return httpx.Response(200, json={"data": [{"b64_json": b64}]}, request=httpx.Request("POST", url))

    llm._http.post = fake_post  # type: ignore[method-assign]
    try:
        # 1) New scene (edit_mode=False) without refs -> custom/gpt-image-2 on ikhdev!
        meta_new: dict = {}
        await llm.generate_image("creative tavern scene", model="custom/gpt-image-2", edit_mode=False, meta_out=meta_new)
        assert meta_new["actual_model"] == "custom/gpt-image-2"
        assert calls[-1] == ("https://ikhdev.test/v1/images/generations", "gpt-image-2")

        # 2) New scene WITH character ref (edit_mode=False) -> STILL custom/gpt-image-2 on ikhdev!
        calls.clear()
        meta_ref: dict = {}
        await llm.generate_image(
            "new scene with ref",
            ref_images=[(_TINY_PNG, "image/png")],
            model="custom/gpt-image-2",
            edit_mode=False,
            meta_out=meta_ref,
        )
        assert meta_ref["actual_model"] == "custom/gpt-image-2"
        assert calls[-1] == ("https://ikhdev.test/v1/images/edits", "gpt-image-2")

        # 3) Explicit edit (edit_mode=True) -> automatically promotes to gpt-image-2.6!
        calls.clear()
        meta_ed: dict = {}
        await llm.generate_image(
            "change hat color",
            ref_images=[(_TINY_PNG, "image/png")],
            model="custom/gpt-image-2",
            edit_mode=True,
            meta_out=meta_ed,
        )
        assert meta_ed["actual_model"] == "gpt-image-2.6"
        assert calls[-1] == ("https://cliproxy.test/v1/images/edits", "gpt-image-2.6")
    finally:
        await llm.close()

    # 4) Explicit edit when CLIProxy is 503 -> falls back cleanly to ikhdev custom/gpt-image-2.5-sunburst!
    llm2 = LLMClient(st)
    calls2: list[tuple[str, str]] = []

    async def fake_post_503(url, **kw):
        payload = kw.get("json") or kw.get("data") or {}
        mdl = str(payload.get("model") or "")
        calls2.append((url, mdl))
        if "cliproxy.test" in url:
            return httpx.Response(503, text="auth_unavailable", request=httpx.Request("POST", url))
        return httpx.Response(200, json={"data": [{"b64_json": b64}]}, request=httpx.Request("POST", url))

    llm2._http.post = fake_post_503  # type: ignore[method-assign]
    try:
        meta_ed_fb: dict = {}
        await llm2.generate_image(
            "fix hand",
            ref_images=[(_TINY_PNG, "image/png")],
            model="custom/gpt-image-2",
            edit_mode=True,
            meta_out=meta_ed_fb,
        )
        assert calls2[0] == ("https://cliproxy.test/v1/images/edits", "gpt-image-2.6")
        assert meta_ed_fb["actual_model"] == "custom/gpt-image-2.5-sunburst"
        assert calls2[-1][0].startswith("https://ikhdev.test/v1/")
    finally:
        await llm2.close()

    # Pools include flare too without Gemini
    for pool in (FALLBACK_REF_IMAGE_MODELS, FALLBACK_TEXT_IMAGE_MODELS):
        assert "custom/gpt-image-2.5-flare" in pool
        assert not any("gemini" in m.lower() for m in pool)
