"""Tests for v37.14:
1. Direct native vision for Terra (`attach_inline_images_to_messages` strictly in volatile tail -> KV prefix byte-identical)
   + fail-open text-only downgrade in `LLMClient.chat_complete` & `dialogue_messages`.
2. Telethon typing tracker & burst completion buffer (0ms for normal complete messages, waits cleanly when typing or short fragment, stops immediately on follow-up or cancel).
3. Factual reply-anchor notice when `chat_inspect_image` / `inspect_video` inspects a non-trigger message ID.
4. `build_style_coach_context` includes `recent_actions` and preserves expanded `chat_domain_brief` (>300 chars).
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from telethon.tl.types import (
    PeerUser,
    SendMessageCancelAction,
    SendMessageTypingAction,
    UpdateChannelUserTyping,
    UpdateChatUserTyping,
    UpdateUserTyping,
)

from slavik_bot.config import Settings
from slavik_bot.llm import (
    LLMClient,
    _has_inline_images,
    _model_supports_inline_images,
    dialogue_messages,
    strip_inline_images,
)
from slavik_bot.prompt_assembler import assemble_chat_messages, attach_inline_images_to_messages
from slavik_bot.style_coach import build_style_coach_context
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.chat_history import ChatHistoryMixin
from slavik_bot.tool_domains.video_inspect import VideoInspectMixin


def _tiny_jpeg_b64() -> str:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (230, 190, 30)).save(buf, format="JPEG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def test_attach_inline_images_preserves_prefix_and_dialogue_messages_handles_list():
    base = assemble_chat_messages(
        static_sys="SYS_PREFIX",
        dyn_ctx="- Твоя активная модель в этом ходе: old-model. Соблюдай правила раскрытия модели.",
        recent_msgs=[
            {"msg_id": 1, "ts": time.time() - 60, "sender_id": 10, "sender_name": "Аня", "text": "привет", "is_bot": 0},
            {"msg_id": 2, "ts": time.time() - 40, "sender_id": 6783932220, "sender_name": "Славик", "text": "ку", "is_bot": 1},
            {"msg_id": 3, "ts": time.time() - 10, "sender_id": 10, "sender_name": "Аня", "text": "кто это?", "media_type": "фото", "is_bot": 0},
        ],
        sender_name="Аня",
        msg_id=3,
        trigger_text="кто это?",
    )
    prefix_before = list(base.messages[:-1])
    attached = attach_inline_images_to_messages(
        base.messages,
        [{"msg_id": 3, "label": "фото из #3", "mime": "image/jpeg", "b64": _tiny_jpeg_b64()}],
    )
    # Prefix messages[0..-2] MUST remain 100% byte-identical!
    assert attached[:-1] == prefix_before
    assert _has_inline_images(attached) is True
    assert isinstance(attached[-1]["content"], list)

    # dialogue_messages updates route in-place inside multimodal list content without flattening!
    dm = dialogue_messages(attached, "gpt-6.1-terra")
    assert _has_inline_images(dm) is True
    assert any("gpt-6.1-terra" in str(p.get("text") or "") for p in dm[-1]["content"] if isinstance(p, dict))

    # strip_inline_images cleanly downgrades to text-only while preserving user text
    stripped = strip_inline_images(dm)
    assert _has_inline_images(stripped) is False
    assert isinstance(stripped[-1]["content"], str)
    assert "кто это?" in stripped[-1]["content"]
    assert "[Прямое зрение:" not in stripped[-1]["content"]

    assert _model_supports_inline_images("gpt-6.1-terra") is True
    assert _model_supports_inline_images("custom/gpt-6.1-terra") is True
    assert _model_supports_inline_images("custom/deepseek-v4.1-flash-1017") is False
    assert _model_supports_inline_images("custom/glm-5.3-flash") is False


@pytest.mark.asyncio
async def test_chat_complete_auto_strips_inline_images_on_text_only_and_on_400(tmp_path: Path):
    st = Settings(
        db_path=tmp_path / "mm.db",
        owner_id=1,
        cliproxy_api_key="cpk",
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="ck",
    )
    llm = LLMClient(st)
    seen_payloads: list[dict] = []

    async def _fake_post(url, headers=None, json=None, timeout=None):
        seen_payloads.append(dict(json))
        # First call to multimodal gpt-6.1-terra returns 400 -> must retry cleanly with stripped images!
        if json["model"] == "gpt-6.1-terra" and _has_inline_images(json["messages"]):
            return httpx.Response(400, text="bad image format", request=httpx.Request("POST", url))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "вижу контекст"}, "finish_reason": "stop"}]},
            request=httpx.Request("POST", url),
        )

    llm._provider_post = _fake_post
    mm_msgs = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [
            {"type": "text", "text": "разбери это"},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{_tiny_jpeg_b64()}"}},
        ]},
    ]
    try:
        # 1) Text-only model gets stripped BEFORE HTTP call (1 request, 0 images)
        r1 = await llm.chat_complete(mm_msgs, model="custom/deepseek-v4.1-flash-1017", allow_fallback=False)
        assert r1["content"] == "вижу контекст"
        assert len(seen_payloads) == 1
        assert _has_inline_images(seen_payloads[0]["messages"]) is False

        # 2) Multimodal model returning 400 on image retries automatically with text-only!
        seen_payloads.clear()
        r2 = await llm.chat_complete(mm_msgs, model="gpt-6.1-terra", allow_fallback=False)
        assert r2["content"] == "вижу контекст"
        assert len(seen_payloads) == 2
        assert _has_inline_images(seen_payloads[0]["messages"]) is True
        assert _has_inline_images(seen_payloads[1]["messages"]) is False
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_typing_tracker_and_burst_wait():
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot._typing_state = {}
    bot.db = SimpleNamespace(get_messages_since=AsyncMock(return_value=[]))

    # 1) Normal complete sentence without typing -> 0ms wait!
    waited_normal = await bot._wait_for_burst_completion(
        -100123, 42, 100, "Славик расскажи про новую версию Python", has_media=False,
    )
    assert waited_normal == 0

    # 2) Channel/supergroup typing ping recorded accurately + cleared on cancel
    bot._record_typing_update(UpdateChannelUserTyping(channel_id=123, from_id=PeerUser(user_id=42), action=SendMessageTypingAction()))
    assert bot._is_sender_actively_typing(-100123, 42) is True
    bot._record_typing_update(UpdateChatUserTyping(chat_id=555, from_id=PeerUser(user_id=77), action=SendMessageTypingAction()))
    assert bot._is_sender_actively_typing(-555, 77) is True
    bot._record_typing_update(UpdateUserTyping(user_id=88, action=SendMessageTypingAction()))
    assert bot._is_sender_actively_typing(88, 88) is True

    # 3) If follow-up arrives while waiting on short fragment ("Ну"), exits quickly once landed!
    bot._record_typing_update(UpdateChannelUserTyping(channel_id=123, from_id=PeerUser(user_id=42), action=SendMessageCancelAction()))
    assert bot._is_sender_actively_typing(-100123, 42) is False
    bot.db.get_messages_since = AsyncMock(return_value=[
        {"msg_id": 101, "sender_id": 42, "is_bot": 0, "thread_id": 0, "text": "Я хочу в реале"}
    ])
    t0 = time.monotonic()
    waited_burst = await bot._wait_for_burst_completion(-100123, 42, 100, "Ну", has_media=False)
    assert waited_burst > 0 and (time.monotonic() - t0) < 1.2


@pytest.mark.asyncio
async def test_media_inspectors_append_factual_reply_anchor_note_when_inspecting_sibling_msg():
    # Video inspector inspecting #1280876 during turn triggered by #1280875
    vi = VideoInspectMixin()
    vi.ctx = SimpleNamespace(
        chat_id=-1001, msg_id=1280875, thread_id=0, chat={}, db=None,
        settings=SimpleNamespace(default_video_model="x", default_audio_model="y", cache_dir=Path("/tmp")),
        client=SimpleNamespace(get_messages=AsyncMock(return_value=SimpleNamespace(media=True))),
        llm=SimpleNamespace(video_describe=AsyncMock(return_value={
            "ok": True, "text": "Пародия на Снейпа", "meta": {"duration": 5, "width": 320, "height": 320, "has_audio": True},
            "model": "m", "visual_status": "ok", "audio_status": "ok",
        })),
    )
    vi._download_msg_media = AsyncMock(return_value=b"0" * 512)
    out_v = await vi._do_inspect_video(message_id=1280876)
    assert "осмотрено видео из сообщения #1280876" in out_v
    assert "триггер текущего хода — #1280875" in out_v

    # Same trigger msg_id -> NO redundant anchor note
    vi.ctx.msg_id = 1280876
    out_same = await vi._do_inspect_video(message_id=1280876)
    assert "Факт среды:" not in out_same


def test_style_coach_context_includes_recent_actions_and_expanded_domain_brief():
    long_domain = ("Чат фандома Тостер Скрипт. " * 14) + "КЛЮЧЕВОЙ_ТЕРМИН: колобки = круглые персонажи-нейросети шоу Тостер Скрипт."
    assert len(long_domain) > 380
    traces = [
        {
            "trigger": "максимально сохраняй оригинальные слова",
            "final_reply": "Проповедь против гунерства: НИКТО ИЗ ВАС НЕ ПОПАДЁТ В РАЙ...",
            "steps": [{"tool": "inspect_attachment"}, {"tool": "final_answer"}],
        }
    ]
    ctx = build_style_coach_context(
        chat_domain_brief=long_domain,
        recent_actions=traces,
        max_chars=5600,
    )
    assert "КЛЮЧЕВОЙ_ТЕРМИН: колобки = круглые персонажи-нейросети шоу Тостер Скрипт." in ctx
    assert "НЕДАВНИЕ ДЕЙСТВИЯ/ПРАВКИ СЛАВИКА" in ctx
    assert "inspect_attachment" in ctx
