"""v8.8 Regression & E2E Tests: Universal LLM Metering, Cost Analytics, Irrationality Detector,
Historical Snapshots, «Экзамен Славика» Suite, Antigravity AI Reviewer Closed Loop & CLI."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from slavik_bot.benchmark_suite import run_slavik_exam
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.diagnostics import DiagnosticsMonitor
from slavik_bot.llm import LLMClient, extract_reasoning_tokens
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.pricing import (
    estimate_usage_cost,
    evaluate_turn_anomalies,
    infer_subsystem_from_session,
    merge_pricing_config,
    normalize_tool_signature,
)
from slavik_bot.telemetry import init_telemetry, telemetry_scope
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.web_panel import create_app


def test_pricing_math_and_irrationality_detector():
    # Cached input must be significantly cheaper than uncached input
    c_in, r_in = estimate_usage_cost(
        model="opencode-go/deepseek-v4.1-flash", input_tokens=1_000_000, cached_tokens=0, output_tokens=0
    )
    c_cat, _ = estimate_usage_cost(
        model="opencode-go/deepseek-v4.1-flash", input_tokens=1_000_000, cached_tokens=1_000_000, output_tokens=0
    )
    assert c_in > c_cat > 0
    assert r_in == pytest.approx(c_in * 95.0, rel=1e-2)

    custom = merge_pricing_config({"usd_to_rub": 100.0, "models": {"custom/test": {"in": 1.0, "cached_in": 0.1, "out": 2.0}}})
    cu, cr = estimate_usage_cost(
        model="custom/test", input_tokens=500_000, cached_tokens=200_000, output_tokens=250_000, pricing_cfg=custom
    )
    assert cu == pytest.approx(0.30 + 0.02 + 0.50, abs=1e-4)
    assert cr == pytest.approx(82.0, abs=0.1)

    # Reasoning token extraction
    assert extract_reasoning_tokens({"completion_tokens_details": {"reasoning_tokens": 312}}) == 312
    assert extract_reasoning_tokens({"thoughts_token_count": 144}) == 144
    assert extract_reasoning_tokens({}) == 0

    # Subsystem inference
    assert infer_subsystem_from_session("chat_-1001000001504") == "main_llm"
    assert infer_subsystem_from_session("image_safety") == "image_safety"
    assert infer_subsystem_from_session("scout_b0") == "chunk_scout"
    assert infer_subsystem_from_session("vision") == "vision"

    # Normalized tool signature detects duplicate args regardless of key order
    assert normalize_tool_signature("web_search", {"b": 2, "a": 1}) == normalize_tool_signature("web_search", {"a": 1, "b": 2})

    # Irrationality detector flags 0-error wasteful turn
    flags, score, eff = evaluate_turn_anomalies(
        prompt_tokens=30000,
        cached_tokens=1500,
        completion_tokens=400,
        reasoning_tokens=250,
        total_ms=28000,
        llm_ms=19000,
        tools_ms=8900,
        recall_ms=18,
        llm_rounds=5,
        tool_calls_count=6,
        tool_errors_count=0,
        duplicate_tool_calls=2,
        tool_names=["web_search", "web_search", "chat_search", "chat_search", "recall", "recall"],
        final_text_len=80,
        error="",
    )
    assert score >= 60
    assert {"duplicate_tool_call", "high_steps", "token_burn", "cache_drop", "heavy_tools_short_reply"}.issubset(set(flags))
    assert eff["reasoning_share_pct"] == pytest.approx(62.5, abs=0.2)

    # Clean turn produces 0 flags
    f_ok, s_ok, _ = evaluate_turn_anomalies(
        prompt_tokens=3500, cached_tokens=2900, completion_tokens=140,
        total_ms=2100, llm_ms=2050, tools_ms=0, recall_ms=10,
        llm_rounds=1, tool_calls_count=0, final_text_len=260, error="",
    )
    assert f_ok == []
    assert s_ok == 0


async def test_llm_universal_usage_metering_and_db_analytics(tmp_path):
    init_telemetry(tmp_path)
    db = Database(tmp_path / "usage.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()

        cfg = Settings(
            db_path=tmp_path / "usage.db",
            opencode_go_api_key="test_key",
            cliproxy_api_key="test_cliproxy",
        )
        llm = LLMClient(cfg)
        captured: list[dict] = []

        async def _sink(rec: dict) -> None:
            captured.append(rec)
            await db.log_model_usage(**rec)

        llm.set_usage_callback(_sink)

        # Mock HTTP responses for chat_complete, decision_evaluate, and embed_texts
        async def _fake_post(url: str, headers=None, json=None, timeout=None, **kw):
            if url.endswith("/chat/completions"):
                return SimpleNamespace(
                    status_code=200,
                    is_success=True,
                    text="ok",
                    json=lambda: {
                        "choices": [{"message": {"content": "Нормальный живой ответ"}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": 4200,
                            "prompt_tokens_details": {"cached_tokens": 3000},
                            "completion_tokens": 180,
                            "completion_tokens_details": {"reasoning_tokens": 60},
                        },
                    },
                )
            if url.endswith("/systemone"):
                return SimpleNamespace(
                    status_code=200,
                    text="ok",
                    json=lambda: {
                        "model": "gemini-decision-1",
                        "answers": {"should_reply": {"noul": 0.77}},
                        "usage": {"input_tokens": 650},
                    },
                )
            if url.endswith("/embeddings"):
                return SimpleNamespace(
                    status_code=200,
                    raise_for_status=lambda: None,
                    json=lambda: {
                        "data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}],
                        "usage": {"prompt_tokens": 42},
                    },
                )
            raise AssertionError(f"Unexpected URL {url}")

        llm._http.post = _fake_post  # type: ignore[method-assign]

        with telemetry_scope(turn_id="t_meter_1", chat_id=-10077, user_id=501, msg_id=88):
            res_c = await llm.chat_complete(
                [{"role": "user", "content": "привет"}],
                model="opencode-go/deepseek-v4.1-flash",
                session_key="chat_-10077",
            )
            assert res_c["reasoning_tokens"] == 60
            await llm.decision_evaluate("state", {"should_reply": {"type": "noul", "instructions": "q"}}, session_key="context_ai")
            await llm.embed_texts(["тестовая строка"])
            await asyncio.sleep(0.05)

        assert len(captured) == 3
        subs = {c["subsystem"] for c in captured}
        assert subs == {"main_llm", "decision_1", "embeddings"}
        assert all(c["turn_id"] == "t_meter_1" and c["chat_id"] == -10077 for c in captured)

        an = await db.get_model_usage_analytics(chat_id=-10077, hours=24.0)
        assert an["source"] == "model_usage_log"
        assert an["summary"]["total_requests"] == 3
        assert an["summary"]["reasoning_tokens"] == 60
        assert an["summary"]["total_cost_rub"] > 0
        assert len(an["by_model"]) == 3
        assert len(an["by_subsystem"]) == 3

        # GDPR forget_user erases model_usage_log rows for user 501
        await eng.forget_user(chat_id=-10077, user_id=501, all_chats=False)
        an_after = await db.get_model_usage_analytics(chat_id=-10077, hours=24.0)
        assert an_after["summary"]["total_requests"] == 0
        await llm.close()
    finally:
        await db.close()


async def test_panel_v88_usage_snapshots_exams_and_antigravity_reviewer_loop(tmp_path):
    init_telemetry(tmp_path)
    db_path = tmp_path / "panel_v88.db"
    db = Database(db_path)
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(-10088, title="BenchChat", chat_type="group")

        diag = DiagnosticsMonitor(db, owner_id=1000000001)
        # Insert 3 clean turns + 2 irrational/anomalous zero-error turns
        for i in range(1, 4):
            await diag.record_turn_trace(
                chat_id=-10088, user_id=10, trigger_msg_id=100 + i,
                model="opencode-go/deepseek-v4.1-flash",
                steps=[{"step": 1, "tool": "final_answer", "ms": 900, "ok": True}],
                prompt_tokens=3200, cached_tokens=2600, completion_tokens=110,
                total_ms=950, turn_id=f"t_clean_{i}", trigger_kind="direct",
                trigger_text=f"вопрос {i}", final_text=f"короткий чистый ответ {i}",
                llm_rounds=1, tool_calls_count=0, recall_ms=12, llm_ms=900, tools_ms=0,
                cost_usd=0.0005, cost_rub=0.05, bot_version="abc1234",
                flags=[], anomaly_score=0,
            )
        for j in range(1, 3):
            await diag.record_turn_trace(
                chat_id=-10088, user_id=10, trigger_msg_id=200 + j,
                model="opencode-go/deepseek-v4.1-flash",
                steps=[
                    {"step": 1, "tool": "web_search", "args": '{"q":"курс"}', "out": "ok", "ms": 1400, "ok": True, "dup": False},
                    {"step": 2, "tool": "web_search", "args": '{"q":"курс"}', "out": "dup", "ms": 20, "ok": True, "dup": True},
                ],
                prompt_tokens=29000, cached_tokens=2000, completion_tokens=300,
                total_ms=24000, turn_id=f"t_waste_{j}", trigger_kind="direct",
                trigger_text=f"нерациональный вопрос {j}", final_text="коротко",
                llm_rounds=4, tool_calls_count=5, duplicate_tool_calls=1,
                recall_ms=15, llm_ms=18000, tools_ms=5900,
                cost_usd=0.009, cost_rub=0.85, bot_version="abc1234",
                flags=["duplicate_tool_call", "high_steps", "token_burn"], anomaly_score=65,
            )

        cfg = Settings(db_path=db_path, web_panel_token="secret_tok", owner_id=1000000001)
        llm = LLMClient(cfg)
        bot = SlavikUserbot(cfg, db, llm)
        app = create_app(cfg, db, llm, bot)
        hdrs = {"Authorization": "Bearer secret_tok"}

        with TestClient(app) as client:
            # 1. Usage analytics (backfills gracefully from turn_traces!)
            r_u = client.get("/api/v2/telemetry/usage?chat_id=-10088&hours=24", headers=hdrs)
            assert r_u.status_code == 200
            ju = r_u.json()
            assert ju["summary"]["total_requests"] == 5
            assert ju["summary"]["total_cost_rub"] > 0

            # 2. Pricing update
            r_pr = client.post("/api/v2/telemetry/pricing", headers=hdrs, json={"usd_to_rub": 100.0})
            assert r_pr.status_code == 200
            assert r_pr.json()["pricing"]["usd_to_rub"] == 100.0

            # 3. Turns anomaly filter
            r_tr = client.get("/api/v2/telemetry/turns?chat_id=-10088&only_anomalies=true", headers=hdrs)
            assert r_tr.status_code == 200
            assert r_tr.json()["count"] == 2

            # 4. Configure reviewer threshold low so needs_review triggers on 2 anomalies!
            r_cfg = client.post(
                "/api/v2/telemetry/reviews/config",
                headers=hdrs,
                json={"threshold_turns": 10, "threshold_anomalies": 2, "dm_enabled": True},
            )
            assert r_cfg.status_code == 200
            st = r_cfg.json()["status"]
            assert st["needs_review"] is True
            assert st["unreviewed_turns"] == 5
            assert st["unreviewed_anomalies"] == 2

            # 5. Quiet owner DM trigger fires once, then throttles for 24h
            sent_dms: list[str] = []

            async def _fake_dm(txt: str) -> None:
                sent_dms.append(txt)

            bot._send_owner_alert = _fake_dm  # type: ignore[method-assign]
            await bot._maybe_notify_ai_reviewer()
            await bot._maybe_notify_ai_reviewer()
            assert len(sent_dms) == 1
            assert "Antigravity" in sent_dms[0]

            # 6. Review pack (JSON + Markdown) includes both anomalous turns and clean sample
            r_pk = client.get("/api/v2/telemetry/review-pack?chat_id=-10088&format=json", headers=hdrs)
            assert r_pk.status_code == 200
            pk = r_pk.json()
            assert len(pk["anomalous_turns"]) == 2
            assert len(pk["normal_sample_turns"]) >= 1
            assert pk["anomalous_turns"][0]["flags"] == ["duplicate_tool_call", "high_steps", "token_burn"]

            r_md = client.get("/api/v2/telemetry/review-pack?chat_id=-10088&format=md", headers=hdrs)
            assert r_md.status_code == 200
            assert "Подозрительные / Нерациональные ходы" in r_md.text
            assert "t_waste_1" in r_md.text

            # 7. Submit Antigravity AI Review -> advances watermark, resets counter to 0, drops AI-stamped snapshot!
            r_sub = client.post(
                "/api/v2/telemetry/reviews",
                headers=hdrs,
                json={
                    "chat_id": -10088,
                    "from_trace_id": pk["page"]["turns"][0]["id"],
                    "to_trace_id": pk["page"]["turns"][-1]["id"],
                    "turns_reviewed": len(pk["page"]["turns"]),
                    "overall_score": 68.5,
                    "scores": {
                        "tool_rationality": 55,
                        "memory_quality": 85,
                        "decision_precision": 80,
                        "persona_antislop": 82,
                        "token_efficiency": 48,
                    },
                    "summary": "Ошибок нет, но на 2 ходах Славик дублировал web_search и сжёг по 29k токенов.",
                    "findings": [
                        {
                            "turn_id": "t_waste_1",
                            "severity": "P0",
                            "category": "tool_rationality",
                            "title": "Повторный web_search с теми же аргументами",
                            "detail": "Два вызова web_search(q='курс') подряд в одном ходе.",
                            "suggestion": "Усилить инструкцию использовать кэш первого ответа.",
                        }
                    ],
                    "action_items": [
                        {"id": "act_1", "priority": "P0", "title": "Ограничить повторные web_search", "detail": "Добавить жёсткий стоп после дубля"}
                    ],
                },
            )
            assert r_sub.status_code == 200
            rev_obj = r_sub.json()["review"]
            assert rev_obj["overall_score"] == 68.5
            assert r_sub.json()["status"]["unreviewed_turns"] == 0
            assert r_sub.json()["status"]["needs_review"] is False

            # 8. Toggle action item status
            r_act = client.patch(
                f"/api/v2/telemetry/reviews/{rev_obj['id']}/action/act_1",
                headers=hdrs,
                json={"status": "done"},
            )
            assert r_act.status_code == 200
            assert r_act.json()["review"]["action_items"][0]["status"] == "done"

            # 9. Snapshots trend includes the AI review point + manual snapshot
            r_sn1 = client.post("/api/v2/telemetry/snapshots", headers=hdrs, json={"chat_id": -10088, "hours": 24, "note": "test"})
            assert r_sn1.status_code == 200
            r_sn = client.get("/api/v2/telemetry/snapshots?chat_id=-10088&hours=168", headers=hdrs)
            assert r_sn.status_code == 200
            assert r_sn.json()["count"] >= 2
            assert len(r_sn.json()["ai_reviews_points"]) == 1
            assert r_sn.json()["ai_reviews_points"][0]["overall_score"] == 68.5

            # 10. Slavik Exam Suite runs twice -> produces diff!
            r_e1 = client.post("/api/v2/telemetry/evals/run", headers=hdrs, json={"mode": "deterministic"})
            assert r_e1.status_code == 200
            run1 = r_e1.json()["run"]
            assert run1["passed_cases"] == run1["total_cases"] >= 16
            assert run1["overall_score"] == 100.0

            r_e2 = client.post("/api/v2/telemetry/evals/run", headers=hdrs, json={"mode": "deterministic"})
            assert r_e2.status_code == 200

            r_el = client.get("/api/v2/telemetry/evals", headers=hdrs)
            assert r_el.status_code == 200
            assert r_el.json()["count"] == 2
            assert r_el.json()["latest_diff"]["overall_delta"] == 0.0

            r_ed = client.get(f"/api/v2/telemetry/evals/{run1['id']}", headers=hdrs)
            assert r_ed.status_code == 200
            assert len(r_ed.json()["cases"]) == 21

        await llm.close()
    finally:
        await db.close()


def test_cli_ai_review_and_exam_scripts(tmp_path):
    db_path = tmp_path / "cli_v88.db"
    repo_root = Path(__file__).resolve().parent.parent

    # 1. Run exam CLI and save into temp DB
    p_exam = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "run_slavik_exam.py"), "--save", "--db", str(db_path), "--json"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert p_exam.returncode == 0, p_exam.stderr
    exam_out = json.loads(p_exam.stdout)
    assert exam_out["passed_cases"] == exam_out["total_cases"] == 21
    assert exam_out["id"] >= 1

    # 2. Run ai_review_cli.py status + pack + submit via stdin
    p_st = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "ai_review_cli.py"), "--db", str(db_path), "status"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert p_st.returncode == 0, p_st.stderr
    assert "unreviewed_turns" in json.loads(p_st.stdout)

    p_pk = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "ai_review_cli.py"), "--db", str(db_path), "pack", "--format", "md"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert p_pk.returncode == 0, p_pk.stderr
    assert "Пакет для ИИ-Оценщика (Antigravity)" in p_pk.stdout

    review_json = json.dumps({
        "overall_score": 88.0,
        "scores": {"tool_rationality": 90, "memory_quality": 86},
        "summary": "CLI review smoke check passed.",
        "findings": [],
        "action_items": [{"id": "cli_1", "priority": "P2", "title": "Тест CLI"}],
    })
    p_sub = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "ai_review_cli.py"), "--db", str(db_path), "submit", "--file", "-"],
        input=review_json,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert p_sub.returncode == 0, p_sub.stderr
    sub_out = json.loads(p_sub.stdout)
    assert sub_out["ok"] is True
    assert sub_out["review_id"] >= 1
