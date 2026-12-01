"""Wave 1 production reliability regression tests:
- Media quota not consumed on failed send_file + ChatSendDocsForbidden caching
- Strict per-turn caps: max 1 generate_art & max 1 chat_update per turn
- Instant image_safety policy block on Google HTTP 400 'Input blocked' (no slow backup cascade)
- Same-model reasoning_effort=none retry on finish=length empty answers (preserves KV-cache)
- Audio STT default model & dead gemini-2.5-flash removal
"""
from __future__ import annotations

import io
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from slavik_bot.config import Settings
from slavik_bot.llm import LLMClient
from slavik_bot.sandbox_repl import SandboxManager
from slavik_bot.tools import ToolContext, ToolExecutor


class ChatSendDocsForbiddenError(Exception):
    pass


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (41, 82, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _make_ctx(tmp_path: Path, *, sender_mock, art_mock=None, is_owner: bool = False) -> ToolContext:
    settings = Settings(
        telegram_api_id=12345,
        telegram_api_hash="hash",
        owner_id=1000000001,
        db_path=tmp_path / "w1.db",
    )
    sb = SandboxManager(tmp_path, Path(__file__))
    return ToolContext(
        client=SimpleNamespace(),
        db=SimpleNamespace(get_message_by_id=AsyncMock(return_value=None)),
        llm=SimpleNamespace(),
        memory=SimpleNamespace(),
        quotas=SimpleNamespace(
            record_extra_outgoing=AsyncMock(),
            check_and_consume=AsyncMock(return_value=SimpleNamespace(allowed=True, reason="")),
        ),
        sender=sender_mock,
        art=art_mock or SimpleNamespace(get_active_jobs=lambda cid: [], spawn_background_art=lambda **kw: SimpleNamespace(job_id="j1")),
        fish=SimpleNamespace(),
        sandbox=sb,
        settings=settings,
        chat={
            "chat_id": -1009991,
            "enabled": 1,
            "allow_art": 1,
            "allow_voice": 1,
            "allow_stickers": 1,
            "allow_nsfw": 1,
            "allow_progress_updates": 1,
            "allow_tg_links": 1,
        },
        chat_id=-1009991,
        msg_id=101,
        sender_id=1000000001 if is_owner else 424242,
        sender_name="Owner" if is_owner else "Tester",
        is_owner_verified=is_owner,
    )


@pytest.mark.asyncio
async def test_1_send_file_docs_forbidden_preserves_quota_and_caches(tmp_path: Path):
    ToolExecutor._docs_forbidden_chats.clear()
    send_calls = []

    async def _send_file_safe(client, chat_id, bio, **kw):
        send_calls.append(bio.name)
        if bio.name.endswith(".html"):
            raise ChatSendDocsForbiddenError("You can't send documents in this chat")
        return 777

    sender = SimpleNamespace(send_file_safe=_send_file_safe)
    ctx = _make_ctx(tmp_path, sender_mock=sender, is_owner=False)
    ex = ToolExecutor(ctx)
    ex._record_bot_media = AsyncMock()
    ws = ctx.sandbox.workspace_for(ctx.chat_id, is_owner=False)
    (ws / "game.html").write_text("<html>hi</html>", encoding="utf-8")
    (ws / "chart.png").write_bytes(_make_png_bytes())

    # 1st attempt: Telegram rejects doc -> quota NOT consumed, cached as docs_forbidden
    r1 = await ex._sandbox_rpc("send_file", {"path": "/workspace/game.html"})
    assert r1["ok"] is False and r1["docs_forbidden"] is True
    assert ctx.media_sends_in_turn == 0
    assert len(send_calls) == 1
    assert ToolExecutor.is_chat_docs_forbidden(ctx.chat_id) is True

    # 2nd attempt: short-circuits from cache WITHOUT calling Telegram again!
    r2 = await ex._sandbox_rpc("send_file", {"path": "/workspace/game.html"})
    assert r2["ok"] is False and r2["docs_forbidden"] is True
    assert ctx.media_sends_in_turn == 0
    assert len(send_calls) == 1

    # Sending a photo still works and DOES increment media_sends_in_turn to 1
    r3 = await ex._sandbox_rpc("send_photo", {"path": "/workspace/chart.png"})
    assert r3["ok"] is True and r3["sent_msg_id"] == 777
    assert ctx.media_sends_in_turn == 1
    ToolExecutor._docs_forbidden_chats.clear()


@pytest.mark.asyncio
async def test_2_generate_art_and_chat_update_capped_at_one_per_turn(tmp_path: Path):
    spawned = []

    def _spawn(**kw):
        spawned.append(kw["raw_request"])
        return SimpleNamespace(job_id=f"job_{len(spawned)}")

    burst_calls = []

    async def _send_burst(client, chat_id, text, **kw):
        burst_calls.append(text)
        return [{"msg_id": 500 + len(burst_calls), "text": text, "reply_to": kw.get("reply_to")}]

    sender = SimpleNamespace(send_burst=_send_burst)
    art = SimpleNamespace(
        get_active_jobs=lambda cid: [],
        spawn_background_art=_spawn,
        extract_requested_participants=AsyncMock(return_value=[]),
    )
    ctx = _make_ctx(tmp_path, sender_mock=sender, art_mock=art, is_owner=True)
    ctx.used_research_in_turn = True
    ex = ToolExecutor(ctx)
    ex._record_bot_media = AsyncMock()

    # 1st chat_update succeeds, 2nd is blocked
    u1 = await ex.execute("chat_update", {"text": "Собираю данные"})
    u2 = await ex.execute("chat_update", {"text": "Ещё секунду, рисую график"})
    assert "1/1" in u1 and len(burst_calls) == 1
    assert "уже отправлен" in u2 and len(burst_calls) == 1

    # 1st generate_art spawns job, 2nd parallel panel in same turn is blocked
    a1 = await ex.execute("generate_art", {"prompt": "4-panel comic page of cats building a PC"})
    a2 = await ex.execute("generate_art", {"prompt": "Panel 2 close-up of RGB motherboard"})
    assert "job_1" in a1 and len(spawned) == 1
    assert "1 арт за ход" in a2 and len(spawned) == 1


@pytest.mark.asyncio
async def test_3_image_safety_instant_block_on_provider_policy_400(tmp_path: Path):
    settings = Settings(
        telegram_api_id=12345,
        telegram_api_hash="hash",
        opencode_go_api_key="test-key",
        db_path=tmp_path / "w1.db",
    )
    llm = LLMClient(settings)
    backup_called = False

    async def _decision_fail(*args, **kwargs):
        raise RuntimeError(
            "SystemOne gemini-decision-1 HTTP 400: Input blocked: The model could not generate output "
            "because the input image violates Google's Generative AI Prohibited Use policy"
        )

    async def _backup_should_not_run(*args, **kwargs):
        nonlocal backup_called
        backup_called = True
        return {"content": '{"safe": true}'}

    llm.decision_evaluate = _decision_fail
    llm.chat_complete = _backup_should_not_run
    try:
        verdict = await llm.check_image_safety(_make_png_bytes(), mime_type="image/png")
        assert verdict["safe"] is False
        assert verdict["category"] == "provider_policy_block"
        assert backup_called is False
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_4_chat_complete_finish_length_retries_same_model_reasoning_none(tmp_path: Path):
    settings = Settings(
        telegram_api_id=12345,
        telegram_api_hash="hash",
        opencode_go_api_key="test-key",
        db_path=tmp_path / "w1.db",
    )
    llm = LLMClient(settings)
    seen_payloads = []

    async def _fake_post(url, *, headers=None, json=None, timeout=None):
        seen_payloads.append(dict(json or {}))
        if len(seen_payloads) == 1:
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": ""}, "finish_reason": "length"}], "usage": {}},
                request=httpx.Request("POST", url),
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Готово, вот код"}, "finish_reason": "stop"}], "usage": {}},
            request=httpx.Request("POST", url),
        )

    llm._http.post = _fake_post
    try:
        res = await llm.chat_complete(
            [{"role": "user", "content": "напиши игру"}],
            model="opencode-go/deepseek-v4.1-flash",
            reasoning_effort="medium",
            allow_fallback=True,
        )
        assert res["content"] == "Готово, вот код"
        assert res["model"] == "opencode-go/deepseek-v4.1-flash"
        assert len(seen_payloads) == 2
        assert seen_payloads[0]["model"] == seen_payloads[1]["model"]
        assert seen_payloads[0]["reasoning_effort"] == "medium"
        assert seen_payloads[1]["reasoning_effort"] == "none"
    finally:
        await llm.close()


def test_5_default_audio_model_and_no_dead_gemini25_stt():
    assert Settings().default_audio_model == "gemini-3.8-flash"
    src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "llm.py").read_text(encoding="utf-8")
    assert '"gemini-2.5-flash"' not in src
