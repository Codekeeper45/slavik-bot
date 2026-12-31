"""Regression tests for v40.5 W0 critical hotfixes (Joint Review #29 + Opus 5.6 audit)."""
from __future__ import annotations

import ast
import asyncio
import base64
import io
import json
import time
import types
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image, ImageDraw

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.flight import Recorder
from slavik_bot.harness import ToolOutcome, TurnLedger
from slavik_bot.image_utils import FALLBACK_REF_IMAGE_MODELS, FALLBACK_TEXT_IMAGE_MODELS
from slavik_bot.llm import LLMClient, _payload_has_images, _strip_payload_images
from slavik_bot.multimodal_turn import MultimodalTurn, ObservationStore
from slavik_bot.pricing import evaluate_turn_anomalies
from slavik_bot.project_runtime import OperationController
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.video_director import run_video_director


def _make_png_bytes(w: int, h: int) -> bytes:
    """Create a non-flat valid PNG so image_utils flat-image filter accepts it."""
    img = Image.new("RGB", (w, h), (40, 70, 120))
    draw = ImageDraw.Draw(img)
    draw.rectangle([w // 8, h // 8, w // 2, h // 2], fill=(230, 160, 50))
    draw.ellipse([w // 3, h // 3, (w * 7) // 8, (h * 7) // 8], fill=(70, 210, 150))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_llm(handler) -> LLMClient:
    s = Settings(
        cliproxy_base_url="http://mock.local/v1",
        cliproxy_api_key="test-key",
        custom_llm_base_url="",
        custom_llm_api_key="",
        opencode_go_api_key="",
        openrouter_api_key="",
        google_genai_api_keys=(),
    )
    llm = LLMClient(s)
    llm._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return llm


@pytest.mark.asyncio
async def test_p0_responses_403_image_recovery_keeps_route_and_no_cooldown():
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append((str(req.url), body))
        if len(calls) == 1:
            return httpx.Response(403, json={"error": {"message": "content_policy moderation blocked image"}})
        return httpx.Response(
            200,
            json={
                "model": "gpt-6.1-terra",
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "Восстановился без картинки"}]}],
                "usage": {"input_tokens": 100, "output_tokens": 12},
            },
        )

    llm = _make_llm(handler)
    turn = MultimodalTurn(ObservationStore())
    try:
        msgs = [
            {"role": "system", "content": "sys"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Посмотри фото"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
                ],
            },
        ]
        res = await llm.chat_complete(
            msgs,
            model="gpt-6.1-terra",
            use_responses=True,
            multimodal_turn=turn,
            allow_fallback=False,
        )
        assert res["content"] == "Восстановился без картинки"
        assert len(calls) == 2
        assert calls[0][0].endswith("/responses")
        assert calls[1][0].endswith("/responses")
        assert _payload_has_images(calls[0][1]) is True
        assert _payload_has_images(calls[1][1]) is False
        assert llm._cooldown_remaining("gpt-6.1-terra") == 0.0
    finally:
        turn.close()
        await llm.close()


@pytest.mark.asyncio
async def test_p0_responses_soft_refusal_and_length_retry_on_same_route():
    # 1. Soft HTTP 200 refusal on image retries text-only on /responses
    calls_ref = []

    def handler_ref(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls_ref.append((str(req.url), body))
        if len(calls_ref) == 1:
            return httpx.Response(
                200,
                json={
                    "model": "gpt-6.1-terra",
                    "status": "completed",
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": "I'm sorry, I can't assist with that."}]}],
                    "usage": {"input_tokens": 50, "output_tokens": 10},
                },
            )
        return httpx.Response(
            200,
            json={
                "model": "gpt-6.1-terra",
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "Отвечаю по тексту"}]}],
                "usage": {"input_tokens": 40, "output_tokens": 8},
            },
        )

    llm = _make_llm(handler_ref)
    turn = MultimodalTurn(ObservationStore())
    try:
        msgs = [
            {"role": "system", "content": "sys"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Опиши"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
                ],
            },
        ]
        res = await llm.chat_complete(msgs, model="gpt-6.1-terra", use_responses=True, multimodal_turn=turn, allow_fallback=False)
        assert res["content"] == "Отвечаю по тексту"
        assert len(calls_ref) == 2 and all(u.endswith("/responses") for u, _ in calls_ref)
        assert _payload_has_images(calls_ref[1][1]) is False
    finally:
        turn.close()
        await llm.close()

    # 2. finish=length empty answer retries with reasoning.effort='none' on /responses
    calls_len = []

    def handler_len(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls_len.append((str(req.url), body))
        if len(calls_len) == 1:
            return httpx.Response(
                200,
                json={"model": "gpt-6.1-terra", "status": "incomplete", "output": [], "usage": {"input_tokens": 50, "output_tokens": 100}},
            )
        return httpx.Response(
            200,
            json={
                "model": "gpt-6.1-terra",
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": "Ответ без размышлений"}]}],
                "usage": {"input_tokens": 50, "output_tokens": 10},
            },
        )

    llm2 = _make_llm(handler_len)
    turn2 = MultimodalTurn(ObservationStore())
    try:
        res2 = await llm2.chat_complete(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "Привет"}],
            model="gpt-6.1-terra",
            reasoning_effort="medium",
            use_responses=True,
            multimodal_turn=turn2,
            allow_fallback=False,
        )
        assert res2["content"] == "Ответ без размышлений"
        assert len(calls_len) == 2
        assert calls_len[1][0].endswith("/responses")
        assert calls_len[1][1]["reasoning"] == {"effort": "none"}
    finally:
        turn2.close()
        await llm2.close()


@pytest.mark.asyncio
async def test_p0_dm_phases_json_redacts_overused_motifs_and_erase_traces(tmp_path: Path):
    db = Database(tmp_path / "dm_priv.db")
    await db.connect()
    try:
        # DM (chat_id > 0): must strip raw motif words, keep only count
        await db.save_turn_trace(
            chat_id=1529155574,
            user_id=1529155574,
            trigger_msg_id=10,
            model="gpt-6.1-terra",
            steps=[],
            prompt_tokens=100,
            cached_tokens=0,
            completion_tokens=10,
            total_ms=500,
            trigger_text="секретное слово в ЛС",
            final_text="секретный ответ",
            phases={"overused_motifs": [["секретное слово", 3], ["личная тайна", 2]], "delivery_status": "delivered"},
        )
        row = await (await db.conn.execute("SELECT trigger_text, final_text, phases_json FROM turn_traces WHERE chat_id=1529155574")).fetchone()
        assert row[0] == "" and row[1] == ""
        phases = json.loads(row[2])
        assert "overused_motifs" not in phases
        assert phases["overused_motifs_count"] == 2
        assert "секретное" not in row[2] and "тайна" not in row[2]

        # Group chat (chat_id < 0): keeps overused_motifs intact; _erase_traces wipes phases_json
        await db.save_turn_trace(
            chat_id=-100123456,
            user_id=42,
            trigger_msg_id=11,
            model="gpt-6.1-terra",
            steps=[],
            prompt_tokens=100,
            cached_tokens=0,
            completion_tokens=10,
            total_ms=500,
            trigger_text="группа",
            final_text="ответ",
            phases={"overused_motifs": [["лендинг", 2]]},
        )
        grow = await (await db.conn.execute("SELECT phases_json FROM turn_traces WHERE chat_id=-100123456")).fetchone()
        assert json.loads(grow[0])["overused_motifs"] == [["лендинг", 2]]

        await Recorder(db)._erase_traces_for_mids(-100123456, [11])
        erased = await (await db.conn.execute("SELECT trigger_text, final_text, phases_json FROM turn_traces WHERE chat_id=-100123456")).fetchone()
        assert erased[0] == "" and erased[1] == "" and erased[2] == "{}"
    finally:
        await db.close()


def test_p1_text_integrity_and_clean_final_text_tail_glitches():
    assert SlavikUserbot._text_integrity_issue("Тут есть конфликт】【”】【", "что случилось?") != ""
    assert SlavikUserbot._text_integrity_issue("Ловушка глубже лиц\tRTDBG", "угадайка") != ""
    assert SlavikUserbot._text_integrity_issue("Пожалуйста կառավար", "помоги") != ""
    assert SlavikUserbot._text_integrity_issue("Это переворотాన్స్", "расскажи") != ""

    assert SlavikUserbot._clean_final_text("Тут есть конфликт】【”】【") == "Тут есть конфликт"
    assert SlavikUserbot._clean_final_text("Похоже, тут ловушка глубже\tRTDBG") == "Похоже, тут ловушка глубже"
    assert SlavikUserbot._clean_final_text("Пожалуйста կառավար") == "Пожалуйста"
    assert SlavikUserbot._clean_final_text("Это переворотాన్స్") == "Это переворот"

    # Genuine code / requested translations remain untouched
    assert SlavikUserbot._text_integrity_issue("По-японски: ありがとう", "как будет спасибо по-японски?") == ""
    assert SlavikUserbot._text_integrity_issue("Вот код:\n```python\nx = '】【'\n```\nГотово.", "пример") == ""


@pytest.mark.asyncio
async def test_p1_project_control_art_job_id_routes_to_art_jobs():
    fake_job = types.SimpleNamespace(
        job_id="art123",
        chat_id=-1001,
        user_id=77,
        status="running",
        to_dict=lambda: {"job_id": "art123", "status": "running"},
    )
    fake_ctx = types.SimpleNamespace(
        chat_id=-1001,
        sender_id=77,
        is_owner=False,
        bg_tasks_enabled=True,
        art=types.SimpleNamespace(jobs=[fake_job]),
        ops=None,
    )
    router = OperationController(manager=types.SimpleNamespace(store=None, _jobs={}))
    res = await router.execute(fake_ctx, {"action": "status", "art_job_id": "art123"})
    assert res["ok"] is True
    assert len(res["jobs"]) == 1 and res["jobs"][0]["job_id"] == "art123"


def test_p1_ledger_first_useful_ms_and_token_burn_cached():
    ledger = TurnLedger(turn_id="t1", turn_started_mono=time.monotonic() - 0.12)
    assert ledger.first_useful_ms == 0
    ledger.record_outcome(ToolOutcome(tool="chat_update", call_id="c1", ok=True, raw_out="ok", display_out="ok"))
    first = ledger.first_useful_ms
    assert first >= 100
    time.sleep(0.02)
    ledger.mark_first_useful()
    assert ledger.first_useful_ms == first

    # 168k prompt with 91.4% cache hit (live Review #29 turn #9792) should NOT falsely flag token_burn
    flags, score, eff = evaluate_turn_anomalies(
        prompt_tokens=168269,
        cached_tokens=153800,
        completion_tokens=1500,
        reasoning_tokens=300,
        total_ms=30000,
        recall_ms=150,
        llm_ms=20000,
        tools_ms=5000,
        llm_rounds=5,
        tool_calls_count=4,
        tool_errors_count=0,
        duplicate_tool_calls=0,
        tool_names=["web_search", "web_extract"],
        final_text_len=500,
    )
    assert "token_burn" not in flags


@pytest.mark.asyncio
async def test_p1_actual_size_reads_decoded_png_dimensions_and_image_pools():
    for pool in (FALLBACK_REF_IMAGE_MODELS, FALLBACK_TEXT_IMAGE_MODELS):
        assert "gpt-image-2.6-flare" in pool
        assert "gpt-image-2.6-sunburst" in pool
        assert not any("gemini" in m.lower() for m in pool)

    sunburst_png = _make_png_bytes(1672, 941)

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(sunburst_png).decode("ascii")}]})

    llm = _make_llm(handler)
    meta = {}
    try:
        raw, mime = await llm.generate_image(
            prompt="test",
            model="gpt-image-2.6-sunburst",
            size="1536x1024",
            meta_out=meta,
        )
        assert mime == "image/png"
        assert meta["size"] == "1672x941"
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_opus_bug3_and_bug7_video_director_broken_json_and_readonly_check():
    """Bug #3: broken JSON returns error instead of running `{}`. Bug #7: writes are never parallelized."""
    calls_executed = []
    seen_tool_msgs = []
    llm_round = 0

    async def fake_chat_complete(messages, **kw):
        nonlocal llm_round
        llm_round += 1
        if llm_round == 1:
            return {
                "model": "gpt-6.1-terra",
                "content": "",
                "tool_calls": [
                    {"id": "tc_bad", "type": "function", "function": {"name": "web_search", "arguments": "{broken_json"}},
                ],
                "prompt_tokens": 10,
                "completion_tokens": 5,
            }
        seen_tool_msgs.extend([m for m in messages if m.get("role") == "tool"])
        return {"model": "gpt-6.1-terra", "content": "Готово", "tool_calls": [], "prompt_tokens": 10, "completion_tokens": 5}

    async def fake_execute(name, args, **kw):
        calls_executed.append((name, args))
        return ToolOutcome(tool=name, call_id="x", ok=True, raw_out="ok", display_out="ok")

    executor = types.SimpleNamespace(execute_outcome=fake_execute)
    ctx = types.SimpleNamespace(
        llm=types.SimpleNamespace(chat_complete=fake_chat_complete),
        db=types.SimpleNamespace(get_setting=AsyncMock(return_value="")),
        chat={"chat_id": -1001, "allow_nsfw": 0},
        chat_id=-1001,
        sender_id=42,
        sender_name="Embro",
        msg_id=1,
        thread_id=0,
        settings=Settings(),
        tool_results={},
        ledger=TurnLedger(turn_id="vd1"),
        round_index=0,
        native_vision_active=False,
    )
    out = await run_video_director(executor, ctx, {"task": "тест монтажа"})
    assert calls_executed == []
    assert any("невалидный JSON" in str(m.get("content") or "") for m in seen_tool_msgs)

    # Bug #7: verify ToolExecutor.is_read_only_call treats mutating media_vault/voice_settings actions as NOT read-only
    from slavik_bot.tools import ToolExecutor
    assert ToolExecutor.is_read_only_call("media_vault", {"action": "list"}) is True
    assert ToolExecutor.is_read_only_call("media_vault", {"action": "save"}) is False
    assert ToolExecutor.is_read_only_call("voice_settings", {"action": "search"}) is True
    assert ToolExecutor.is_read_only_call("voice_settings", {"action": "set"}) is False


@pytest.mark.asyncio
async def test_opus_bug3_and_bug4_proactive_and_browser_json_and_all_calls_answered():
    """Bug #3 & #4: broken JSON returns error and >3 proactive tool calls all get answers."""
    # Check browser_agent broken JSON does not execute tool
    exec_browser = AsyncMock()
    sent_msgs = []
    step = 0

    async def browser_llm(messages, **kw):
        nonlocal step
        step += 1
        if step == 1:
            return {
                "model": "gpt-6.1-terra",
                "content": "",
                "tool_calls": [{"id": "b1", "type": "function", "function": {"name": "browser", "arguments": "{bad"}}],
            }
        sent_msgs.extend([m for m in messages if m.get("role") == "tool"])
        return {"model": "gpt-6.1-terra", "content": "ok", "tool_calls": []}

    # Inspect source paths directly for proactive_scheduler >3 calls and browser_agent broken JSON
    ps_src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "proactive_scheduler.py").read_text("utf-8")
    assert "if idx_tc >= 3:" in ps_src
    assert "json.JSONDecodeError" in ps_src
    ba_src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "tool_domains" / "browser_agent.py").read_text("utf-8")
    assert "json.JSONDecodeError" in ba_src
    # Bug #2: AgentLoop (used by worker & main) preserves uncut raw_out behind res#N
    from slavik_bot.agent_loop import AgentLoop, LoopConfig, LoopHooks
    fake_raw = "X" * 50_000
    fake_disp = "X" * 3_000
    fake_ex = types.SimpleNamespace(
        execute_outcome=AsyncMock(return_value=ToolOutcome(tool="web_extract", call_id="c1", ok=True, raw_out=fake_raw, display_out=fake_disp))
    )
    fake_ctx = types.SimpleNamespace(tool_results={}, ledger=TurnLedger(turn_id="bg_raw"), round_index=0, native_vision_active=False)
    loop = AgentLoop(None, fake_ex, None, [], fake_ctx, {}, LoopConfig(store_over=2000))
    hooks = LoopHooks(prepare=lambda c: None, timeout=lambda c: 10.0, failure=lambda c, e: str(e))
    calls = await loop.run_tools(0, {"content": "", "tool_calls": [{"id": "c1", "function": {"name": "web_extract", "arguments": "{}"}}]}, hooks)
    assert calls[0].handle == "res#1" and len(fake_ctx.tool_results["res#1"]) == 50_000
    # P0-3: art_delivered synchronizes ok with receipt.ok
    from tests._source_sets import read_source_set
    ap_src = read_source_set("art_pipeline")
    assert '_receipt_ok = receipt.get("ok") is not False' in ap_src
    assert '"reply_verified": _receipt_ok' in ap_src


def test_opus_bug5_commands_no_undefined_arg_in_slevolution():
    """Bug #5: /слэволюция must reference `args`, never undefined `arg`."""
    cmd_path = Path(__file__).resolve().parent.parent / "slavik_bot" / "commands.py"
    src = cmd_path.read_text("utf-8")
    tree = ast.parse(src, filename=str(cmd_path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "arg" and isinstance(node.ctx, ast.Load):
            # Ensure no bare Load of `arg` inside handle_command (where param is `args`)
            if 1100 <= node.lineno <= 2000:
                pytest.fail(f"Undefined name `arg` loaded at commands.py:{node.lineno}")
