"""Regression tests for v37.5 Expressiveness, Redaction, Honest Billing & Research/Voice Polish (r25_8, r25_12, r25_13)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.flight import Recorder, bootstrap
from slavik_bot.harness import begin_call_scratch, end_call_scratch
from slavik_bot.pricing import evaluate_turn_anomalies
from slavik_bot.tools import ToolContext, ToolExecutor


# ---------------------------------------------------------------------------
# r25_12: Token-boundary trace redaction + explicit suppressed_reason='redacted'
# ---------------------------------------------------------------------------

def test_r25_12_flight_redaction_uses_token_boundaries_and_sets_redacted_status(tmp_path):
    async def _run():
        db = Database(tmp_path / "flight_r25.db")
        await db.connect()
        try:
            await bootstrap(db)
            rec = Recorder(db)

            # Trace A references #12345 (must NOT be redacted when #123 is deleted!)
            await db.conn.execute(
                """INSERT INTO turn_traces(
                    ts, chat_id, user_id, trigger_msg_id, turn_id, trigger_kind, model,
                    trigger_text, final_text, steps_json, sent_msg_ids_json, recall_json,
                    reasoning_preview, suppressed_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    time.time(), -1001, 10, 500, "t_keep", "direct", "gpt-6.1-terra",
                    "посмотри #12345 пожалуйста", "в #12345 всё ок",
                    '[{"step":1,"tool":"chat_search"}]', "[501]", '{"k":1}', "think", "",
                ),
            )
            # Trace B references #123 (MUST be redacted and tagged suppressed_reason='redacted'!)
            await db.conn.execute(
                """INSERT INTO turn_traces(
                    ts, chat_id, user_id, trigger_msg_id, turn_id, trigger_kind, model,
                    trigger_text, final_text, steps_json, sent_msg_ids_json, recall_json,
                    reasoning_preview, suppressed_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    time.time(), -1001, 10, 600, "t_redact", "direct", "gpt-6.1-terra",
                    "глянь #123 тут", "да, в #123 было фото",
                    '[{"step":1,"tool":"chat_search"}]', "[601]", '{"k":2}', "think2", "",
                ),
            )
            await db.conn.executemany(
                "INSERT INTO trace_sources(turn_id, chat_id, msg_id) VALUES (?, ?, ?)",
                [("t_keep", -1001, 123), ("t_redact", -1001, 123)],
            )
            await db.conn.commit()

            await rec._erase_traces_for_mids(-1001, [123])

            cur = await db.conn.execute(
                "SELECT turn_id, trigger_text, final_text, steps_json, suppressed_reason FROM turn_traces ORDER BY id"
            )
            rows = {r["turn_id"]: dict(r) for r in await cur.fetchall()}

            assert rows["t_keep"]["trigger_text"] == "посмотри #12345 пожалуйста"
            assert rows["t_keep"]["suppressed_reason"] == ""
            assert rows["t_keep"]["steps_json"] != "[]"

            assert rows["t_redact"]["trigger_text"] == ""
            assert rows["t_redact"]["final_text"] == ""
            assert rows["t_redact"]["steps_json"] == "[]"
            assert rows["t_redact"]["suppressed_reason"] == "redacted"
        finally:
            await db.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# r25_12: Honest billing — pre-execution HTTP 402 never bills phantom $0.10
# ---------------------------------------------------------------------------

def test_r25_12_rejected_402_music_request_logs_zero_cost(tmp_path):
    async def _run():
        db = Database(tmp_path / "billing_r25.db")
        await db.connect()
        try:
            # 1) Rejected HTTP 402 with 0 tokens & 0 images -> MUST be $0.00!
            await db.log_model_usage(
                subsystem="music_gen",
                model="openrouter/google/lyria-4",
                latency_ms=186,
                ok=False,
                error="HTTP 402: Insufficient credits",
            )
            # 2) Successful Lyria generation -> bills estimated $0.10 per_request!
            await db.log_model_usage(
                subsystem="music_gen",
                model="openrouter/google/lyria-4",
                input_tokens=100,
                output_tokens=200,
                latency_ms=12000,
                ok=True,
            )
            cur = await db.conn.execute(
                "SELECT ok, cost_usd, cost_rub, error FROM model_usage_log ORDER BY id"
            )
            rows = [dict(r) for r in await cur.fetchall()]
            assert len(rows) == 2
            assert rows[0]["ok"] == 0 and rows[0]["cost_usd"] == 0.0 and rows[0]["cost_rub"] == 0.0
            assert rows[1]["ok"] == 1 and rows[1]["cost_usd"] == pytest.approx(0.10)
        finally:
            await db.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# r25_12: Nuanced wasted_autonomy — cheap clean silent_opt_out is NOT an error
# ---------------------------------------------------------------------------

def test_r25_12_wasted_autonomy_only_flags_expensive_silent_opt_outs():
    # Clean, fast, zero-tool silent_opt_out -> NOT flagged as wasted_autonomy!
    flags_ok, score_ok, _ = evaluate_turn_anomalies(
        tool_steps=[],
        prompt_tokens=3000,
        cached_tokens=2400,
        completion_tokens=12,
        total_ms=3500,
        llm_rounds=1,
        tool_calls_count=0,
        trigger_kind="context_ai",
        suppressed_reason="silent_opt_out",
    )
    assert "wasted_autonomy" not in flags_ok

    # Expensive multi-tool / slow silent_opt_out -> STILL flagged!
    flags_bad, score_bad, _ = evaluate_turn_anomalies(
        tool_steps=[{"tool": "chat_search", "ok": True}, {"tool": "web_search", "ok": True}],
        prompt_tokens=20000,
        cached_tokens=2000,
        completion_tokens=40,
        total_ms=22000,
        llm_rounds=3,
        tool_calls_count=2,
        trigger_kind="context_ai",
        suppressed_reason="silent_opt_out",
    )
    assert "wasted_autonomy" in flags_bad
    assert score_bad > score_ok


# ---------------------------------------------------------------------------
# r25_8 & r25_13: No random sticker filler in tg_client + structured voice delivery
# ---------------------------------------------------------------------------

def test_r25_8_no_random_sticker_or_gif_filler_in_tg_client():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "tg_client.py").read_text(encoding="utf-8")
    assert "random.shuffle(_pk_list)" not in src
    assert "matched_stickers.append(random.choice" not in src
    assert "random.shuffle(_cand_gf)" not in src
    assert '"media_funnel": {' in src


def test_r25_13_send_voice_records_explicit_delivery_status():
    async def _run():
        class _FakeLLM:
            gemini_tts = SimpleNamespace(available=False)

            async def synthesize_voice_ogg(self, text: str, **kwargs: Any) -> bytes:
                meta = kwargs.get("meta_out")
                if isinstance(meta, dict):
                    meta["provider"] = "fish"
                    meta["model"] = "s3-pro-free"
                    meta["voice"] = str(kwargs.get("voice") or "v_test")
                return b"OggS" + b"\x00" * 128

        class _FakeSender:
            async def send_file_safe(self, *args: Any, **kwargs: Any) -> int:
                return 819900

        class _FakeDB:
            async def get_setting(self, key: str, default: str = "") -> str:
                return default

        ctx = ToolContext(
            settings=Settings(owner_id=1, fish_audio_api_key="sk-fish"),
            db=_FakeDB(),
            llm=_FakeLLM(),
            memory=None,
            quotas=None,
            sender=_FakeSender(),
            art=None,
            fish=SimpleNamespace(available=True),
            sandbox=None,
            client=SimpleNamespace(),
            chat_id=-1001,
            chat={"chat_id": -1001, "title": "T", "allow_voice": 1},
            msg_id=10,
            sender_id=1,
            sender_name="Embro",
        )
        ex = ToolExecutor(ctx)

        async def noop_rec(*args: Any, **kwargs: Any) -> None:
            return None

        ex._record_bot_media = noop_rec  # type: ignore[method-assign]
        scratch, tok = begin_call_scratch()
        try:
            res = await ex._do_send_voice("Привет проверка", voice_id="a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4")
        finally:
            end_call_scratch(tok)
        assert "Голосовое отправлено" in res
        assert "msg_id=#819900" in res
        assert scratch.ok is True
        assert scratch.side_effects.get("delivery_status") == "delivered"
        assert scratch.side_effects.get("sent_media_ids") == [819900]

    asyncio.run(_run())
