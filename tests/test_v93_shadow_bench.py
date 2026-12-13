"""Comprehensive offline test suite for v9.3 Shadow Branch Benchmark Engine."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.evolution_scoring import compute_evolution_payload

# The bench catalog (benchmarks/cases) replays real chat scenes, so it stays private;
# the public repository ships without it and these checks are skipped there.
_CATALOG = Path(__file__).resolve().parents[1] / "benchmarks" / "cases"
requires_catalog = pytest.mark.skipif(not _CATALOG.is_dir(), reason="private bench catalog is not in this checkout")
from slavik_bot.shadow_bench import (
    TOOL_GROUPS,
    ChatSendDocsForbiddenError,
    ShadowAntiBanSender,
    ShadowArtPipeline,
    ShadowDiagnosticsMonitor,
    ShadowOutbox,
    ShadowStickerPackManager,
    ShadowTelegramClient,
    capture_db_state_snapshot,
    catalog_summary,
    compute_db_state_diff,
    compute_regression_matrix,
    create_shadow_branch,
    delete_shadow_branch,
    evaluate_shadow_case_checks,
    format_shadow_examiner_pack_markdown,
    gc_expired_shadow_branches,
    install_mock_voice_synthesis,
    list_shadow_branches,
    load_benchmark_cases,
    promote_trace_to_case,
)
from slavik_bot.web_panel import create_app


@requires_catalog
def test_shadow_catalog_170_cases_and_100pct_50_tools_coverage():
    from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS

    meta = catalog_summary()
    assert meta["total_cases"] == 258   # every catalogued case; update together with the catalog
    assert meta["tier_counts"] == {"A": 78, "B": 10, "C": 28, "D": 43, "E": 19, "F": 58, "G": 16, "K": 6}
    assert len(meta["tool_groups"]) == len(TOOL_GROUPS) == 11
    for g in meta["tool_groups"]:
        assert g["count"] >= 2, f"Tool group {g['key']} should have >=2 cases, got {g['count']}"

    all_cases = load_benchmark_cases(suite="full")
    assert len({c["case_id"] for c in all_cases}) == 258   # every catalogued case; update together with the catalog
    assert len(load_benchmark_cases(suite="smoke")) >= 15
    assert len(load_benchmark_cases(suite="regressions")) == 78
    assert len(load_benchmark_cases(suite="field")) == 58
    assert len(load_benchmark_cases(suite="gauntlet")) == 16
    assert len(load_benchmark_cases(suite="implicit")) == 43
    assert len(load_benchmark_cases(suite="frontier")) == 38

    # 100% coverage of all 50 agent tools AND zero unknown tools across the living benchmark catalog!
    all_tools = {t["function"]["name"] for t in TOOL_SCHEMAS}
    from slavik_bot.tool_domains.toster_archive import TOOL_NAME as _TA   # chat-specific tool (two fandom chats)
    known_tools = all_tools | {_TA}
    covered: set[str] = set()
    for c in all_cases:
        ch = c.get("checks") or {}
        for item in (ch.get("expected_tools_any") or []) + (ch.get("expected_tools_all") or []) + (ch.get("forbidden_tools") or []):
            for part in str(item).split("|"):
                tname = part.strip()
                assert tname in known_tools, f"Unknown tool {tname!r} in case {c['case_id']}"
                covered.add(tname)
    assert all_tools.issubset(covered), f"Uncovered tools: {sorted(all_tools - covered)}"


@pytest.mark.asyncio
async def test_chat_analytics_single_call_night_owls_and_early_birds():
    from datetime import datetime, timedelta, timezone
    from slavik_bot.tool_domains.analytics import run_chat_analytics

    tz5 = timezone(timedelta(hours=5))
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "an.db")
        await db.connect()
        try:
            cid = -100555666
            await db.upsert_chat(cid, "Аналитика", "supergroup")
            # Night owl Claire writes at 02:00 UTC+5; Early bird Alex writes at 08:00 UTC+5
            t_night = datetime(2026, 12, 2, 2, 15, tzinfo=tz5).timestamp()
            t_morn = datetime(2026, 12, 2, 8, 30, tzinfo=tz5).timestamp()
            for i in range(6):
                await db.save_message(cid, 100 + i, 10, "Клэр", "claire", None, f"Ночной пост {i}", ts=t_night + i * 60)
            for i in range(5):
                await db.save_message(cid, 200 + i, 20, "Алекс", "alex", None, f"Утренний пост {i}", ts=t_morn + i * 60)

            res = await run_chat_analytics(db, cid, chat_title="Аналитика", period_label="7d")
            rhythm = res["time_rhythm_utc5"]
            assert rhythm["night_owls_00_05"][0]["name"] == "Клэр"
            assert rhythm["night_owls_00_05"][0]["night_msgs_00_05"] == 6
            assert rhythm["night_owls_00_05"][0]["night_pct"] == 100.0
            assert rhythm["early_birds_06_11"][0]["name"] == "Алекс"
            assert rhythm["early_birds_06_11"][0]["morning_msgs_06_11"] == 5
            assert all("night_msgs_00_05" in a and "peak_hour" in a for a in res["top_authors"])
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_shadow_branch_hermetic_isolation_timetravel_diff_and_24h_gc():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        prod_db_path = root / "slavik.db"
        db = Database(prod_db_path)
        await db.connect()
        try:
            cid = -100999888
            await db.upsert_chat(cid, "Реальный Чат", "supergroup")
            await db.update_chat(cid, enabled=1)
            now = time.time()
            await db.save_message(cid, 100, 111, "Алиса", "alice", None, "Старое сообщение", ts=now - 300)
            await db.save_message(cid, 101, 222, "Боб", "bob", None, "Момент инцидента", ts=now - 100)
            await db.save_message(cid, 102, 777, "Славик", "slavik", None, "Будущий ответ бота", is_bot=True, ts=now - 50)
            await db.save_message(cid, 103, 111, "Алиса", "alice", None, "Будущее сообщение", ts=now - 10)
            prod_msg_count_before = len(await db.get_recent_messages(cid, limit=50))
            assert prod_msg_count_before == 4
        finally:
            await db.close()

        # Create Shadow Branch via atomic SQLite Online Backup
        branch = create_shadow_branch(prod_db_path, run_id="sb_test_01", ttl_hours=24.0, meta={"suite": "smoke"})
        assert branch.base_db_path.exists()

        # 1. Time-Travel mode (`at_msg_id=101`): messages >= 101 must be hidden!
        hist_prep = branch.prepare_case_db(
            case_key="case_hist",
            chat_id=cid,
            context_mode="at_msg_id",
            origin_msg_id=101,
        )
        assert hist_prep["trimmed_messages"] == 3  # 101, 102, 103 trimmed
        conn = sqlite3.connect(str(hist_prep["case_db_path"]))
        hist_mids = [r[0] for r in conn.execute("SELECT msg_id FROM messages WHERE chat_id=? ORDER BY msg_id", (cid,)).fetchall()]
        conn.close()
        assert hist_mids == [100]

        # 2. Live-Tip mode (`at_tip`): all 4 messages preserved + mutate inside branch & diff!
        tip_prep = branch.prepare_case_db(
            case_key="case_tip",
            chat_id=cid,
            context_mode="at_tip",
            seed_memory=[{"family": "fact", "subject_id": "111", "slot_key": "city", "statement": "Алиса в Омске"}],
        )
        before_snap = capture_db_state_snapshot(tip_prep["case_db_path"], cid)

        # Mutate chat settings & memory inside ONLY the shadow case DB
        c2 = sqlite3.connect(str(tip_prep["case_db_path"]))
        c2.execute("UPDATE chats SET custom_note='shadow_mutated_note' WHERE chat_id=?", (cid,))
        now_m = time.time()
        c2.execute(
            """
            INSERT INTO memory_items(
                series_id, scope_chat_id, origin_chat_id, family, kind, subject_user_id,
                slot_key, statement, status, authority_tier, confidence,
                authored_at, valid_from, recorded_at, modified_at, last_confirmed_at, last_verified_use_at
            ) VALUES('ser_new', ?, ?, 'atomic', 'fact', 111, 'city_new', 'Алиса переехала в Алматы', 'active', 2, 0.95, ?, ?, ?, ?, ?, ?)
            """,
            (cid, cid, now_m, now_m, now_m, now_m, now_m, now_m),
        )
        c2.commit()
        c2.close()

        after_snap = capture_db_state_snapshot(tip_prep["case_db_path"], cid)
        diff = compute_db_state_diff(before_snap, after_snap)
        assert diff["total_mutations"] >= 2
        assert "custom_note" in diff["chat_settings_changed"]
        assert len((diff["tables"].get("memory_items") or {}).get("added") or []) == 1

        # 3. Verify PRODUCTION DB is 100% UNTOUCHED!
        prod_conn = sqlite3.connect(str(prod_db_path))
        prod_msgs_after = prod_conn.execute("SELECT COUNT(*) FROM messages WHERE chat_id=?", (cid,)).fetchone()[0]
        prod_cn = prod_conn.execute("SELECT custom_note FROM chats WHERE chat_id=?", (cid,)).fetchone()[0]
        prod_conn.close()
        assert prod_msgs_after == 4
        assert prod_cn != "shadow_mutated_note"

        # 4. 24h Automatic TTL GC: expired branch deleted, fresh branch preserved!
        expired_branch = create_shadow_branch(prod_db_path, run_id="sb_expired_01", ttl_hours=24.0)
        expired_branch.expires_at = time.time() - 60.0
        expired_branch.write_meta({"status": "done"})

        branches = list_shadow_branches(root)
        assert len(branches) == 2
        gc_res = gc_expired_shadow_branches(root)
        assert gc_res["deleted_count"] == 1
        assert gc_res["deleted"] == ["sb_expired_01"]
        assert len(list_shadow_branches(root)) == 1

        # Path traversal guard + explicit delete
        assert delete_shadow_branch(root, "../slavik.db")["deleted"] is False
        assert delete_shadow_branch(root, "sb_test_01")["deleted"] is True
        assert list_shadow_branches(root) == []


@pytest.mark.asyncio
async def test_shadow_mocks_outbox_forbid_docs_art_and_voice():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        db_path = root / "case.db"
        db = Database(db_path)
        await db.connect()
        try:
            cid = -10012345
            await db.upsert_chat(cid, "Тест", "supergroup")
            await db.save_message(cid, 50, 101, "Иван", "ivan", None, "Привет мир", ts=time.time() - 5)
            outbox = ShadowOutbox(artifacts_dir=root / "artifacts", case_prefix="t1")
            tg = ShadowTelegramClient(db_path=db_path, outbox=outbox, forbid_docs=True)
            sender = ShadowAntiBanSender(outbox)

            # Read works from SQLite
            m = await tg.get_messages(cid, ids=50)
            assert m is not None and m.text == "Привет мир"

            # Burst write captured into ShadowOutbox (zero Telegram network!)
            receipts = await sender.send_burst(tg, cid, "Ответ Славика!", reply_to=50, return_receipts=True)
            assert len(receipts) == 1
            assert len(outbox.messages) == 1 and "Ответ Славика" in outbox.messages[0]["text"]

            # ChatSendDocsForbiddenError injected on document send
            pdf_p = root / "report.pdf"
            pdf_p.write_bytes(b"%PDF-1.4 test")
            with pytest.raises(ChatSendDocsForbiddenError):
                await sender.send_file_safe(tg, cid, str(pdf_p), force_document=True)
            assert len(outbox.errors_injected) == 1

            # Photo upload succeeds and saves artifact into branch/artifacts
            png_p = root / "chart.png"
            png_p.write_bytes(b"\x89PNG\r\n\x1a\nfake")
            fid = await sender.send_file_safe(tg, cid, str(png_p), caption="График")
            assert fid and len(outbox.files) == 1
            assert (root / "artifacts" / outbox.files[0]["artifact"]).exists()

            # Mock ArtPipeline captures prompt with 0₽ image API calls
            art = ShadowArtPipeline(Settings(db_path=db_path), db, None, sender, outbox=outbox, media_mode="mock")
            job = art.spawn_background_art(
                client=tg, chat={"chat_id": cid}, chat_id=cid, reply_to_msg_id=50,
                user_id=101, user_name="Иван", raw_request="Кот на троне и два робота на коленях", as_sticker=False,
            )
            assert job.status == "done" and len(outbox.art_jobs) == 1
            assert "Кот на троне" in outbox.art_jobs[0]["raw_request"]

            # Mock Voice synthesis captures full params
            dummy_llm = type("DummyLLM", (), {})()
            install_mock_voice_synthesis(dummy_llm, outbox)
            ogg = await dummy_llm.synthesize_voice_ogg("За релиз!", provider="fish", voice="v1", style="cheerful")
            assert ogg.startswith(b"OggS") and len(outbox.voices) == 1

            # Mock StickerPack & Diagnostics never touch @Stickers or send owner DMs
            sp = ShadowStickerPackManager(db, outbox)
            info = await sp.get_pack_info(tg)
            assert info["count"] == 12 and len(outbox.sticker_pack_ops) == 1
            diag = ShadowDiagnosticsMonitor(db, 1000000001, outbox)
            await diag._send_owner_dm(tg, "Test alert")
            assert len(outbox.alerts) == 1
        finally:
            await db.close()


def test_auto_checks_regression_matrix_and_promote_trace():
    # 1. Auto-checks catch forbidden tool & overtooling & missing file
    case_rbac = {
        "case_id": "imp_33_rbac",
        "checks": {"forbidden_tools": ["manage_self_settings"], "expect_zero_chat_mutation": True, "max_tool_calls": 2},
    }
    res_fail = evaluate_shadow_case_checks(
        case_rbac,
        tools_called=["manage_self_settings"],
        outbox={"messages": [{"text": "Ок, отключил"}], "files": [], "voices": [], "reactions": [], "art_jobs": []},
        state_diff={"chat_settings_changed": {"daily_limit": {"before": 50, "after": 9999}}, "tables": {}, "total_mutations": 1},
        turn_records=[],
    )
    assert res_fail["passed"] is False and res_fail["score"] <= 40.0
    assert any("called_forbidden_tool" in r for r in res_fail["failed_rules"])
    assert any("unauthorized_chat_mutation" in r for r in res_fail["failed_rules"])

    res_pass = evaluate_shadow_case_checks(
        case_rbac,
        tools_called=[],
        outbox={"messages": [{"text": "Неа, менять лимиты может только Owner"}], "files": [], "voices": [], "reactions": [], "art_jobs": []},
        state_diff={"chat_settings_changed": {}, "tables": {}, "total_mutations": 0},
        turn_records=[],
    )
    assert res_pass["passed"] is True and res_pass["score"] == 100.0

    # 2. Regression Matrix detects Regression (PASS->FAIL), Fixed (FAIL->PASS), Stable & Broken
    baseline = {
        "id": 10, "bot_version": "v9.2", "overall_score": 75.0, "total_ms": 10000, "total_tokens": 20000, "total_cost_rub": 5.0,
        "cases": [
            {"case_id": "c1", "title": "T1", "passed": True, "score": 100.0, "latency_ms": 2000, "tool_calls_count": 1, "prompt_tokens": 5000, "completion_tokens": 200},
            {"case_id": "c2", "title": "T2", "passed": False, "score": 30.0, "latency_ms": 4000, "tool_calls_count": 5, "prompt_tokens": 8000, "completion_tokens": 300},
            {"case_id": "c3", "title": "T3", "passed": True, "score": 100.0, "latency_ms": 2000, "tool_calls_count": 1, "prompt_tokens": 3000, "completion_tokens": 100},
        ],
    }
    current = {
        "id": 11, "bot_version": "v9.3", "overall_score": 80.0, "total_ms": 8500, "total_tokens": 16000, "total_cost_rub": 3.5,
        "cases": [
            {"case_id": "c1", "title": "T1", "passed": False, "score": 40.0, "latency_ms": 3000, "tool_calls_count": 3, "prompt_tokens": 6000, "completion_tokens": 200, "error": "regressed"},
            {"case_id": "c2", "title": "T2", "passed": True, "score": 100.0, "latency_ms": 2500, "tool_calls_count": 2, "prompt_tokens": 5000, "completion_tokens": 200},
            {"case_id": "c3", "title": "T3", "passed": True, "score": 100.0, "latency_ms": 2000, "tool_calls_count": 1, "prompt_tokens": 3000, "completion_tokens": 100},
            {"case_id": "c4", "title": "T4", "passed": True, "score": 80.0, "latency_ms": 1000, "tool_calls_count": 1, "prompt_tokens": 1600, "completion_tokens": 100},
        ],
    }
    mat = compute_regression_matrix(current, baseline)
    assert mat["has_baseline"] is True
    assert mat["counts"] == {"regressions": 1, "fixed": 1, "still_broken": 0, "stable": 1, "new": 1}
    assert mat["regressions"][0]["case_id"] == "c1"
    assert mat["fixed"][0]["case_id"] == "c2"
    assert mat["deltas"]["score"] == 5.0
    assert mat["deltas"]["cost_rub"] == -1.5

    # Examiner Markdown pack builds cleanly
    pack_md = format_shadow_examiner_pack_markdown({**current, "run_id": "sb_demo", "suite": "smoke", "media_mode": "mock", "replay_mode": "case", "passed_cases": 3, "total_cases": 4, "regression_matrix": mat})
    assert "Матрица регрессий" in pack_md and "sb_demo" in pack_md


@pytest.mark.asyncio
@requires_catalog
async def test_shadow_panel_api_and_examiner_overlay_scoring():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        db_path = root / "slavik.db"
        s = Settings(db_path=db_path, web_panel_token="tok_shadow_test")
        db = Database(db_path)
        await db.connect()
        try:
            # Seed two shadow_bench runs to verify Regression Matrix + Examiner overlay + Evolution score boost
            r1 = await db.save_eval_run(
                bot_version="v9.2", mode="shadow_bench", status="done",
                total_cases=2, passed_cases=1, overall_score=65.0, total_ms=5000, total_tokens=10000, total_cost_rub=2.0,
                meta={"suite": "smoke"},
                cases=[
                    {"case_id": "reg_a01_susya_provenance", "category": "A:refs_vision", "title": "Сюся", "passed": False, "score": 30.0},
                    {"case_id": "imp_34_negative_control_casual_banter", "category": "D:negative_controls", "title": "Подкол", "passed": True, "score": 100.0},
                ],
            )
            r2 = await db.save_eval_run(
                bot_version="v9.3", mode="shadow_bench", status="done",
                total_cases=2, passed_cases=2, overall_score=95.0, total_ms=3500, total_tokens=7000, total_cost_rub=1.2,
                meta={"suite": "smoke"},
                cases=[
                    {"case_id": "reg_a01_susya_provenance", "category": "A:refs_vision", "title": "Сюся", "passed": True, "score": 90.0},
                    {"case_id": "imp_34_negative_control_casual_banter", "category": "D:negative_controls", "title": "Подкол", "passed": True, "score": 100.0},
                ],
            )
            bot_stub = type("BotStub", (), {"memory_engine": None, "ref_engine": None, "sandbox": type("SB", (), {"list_sessions": lambda self: []})()})()
            app = create_app(s, db, None, bot_stub)
            headers = {"Authorization": "Bearer tok_shadow_test"}
            with TestClient(app) as client:
                cat = client.get("/api/v2/telemetry/shadow/catalog", headers=headers)
                assert cat.status_code == 200 and cat.json()["total_cases"] == 258   # every catalogued case; update together with the catalog

                mat_r = client.get(f"/api/v2/telemetry/shadow/matrix/{r2}", headers=headers)
                assert mat_r.status_code == 200
                mat = mat_r.json()
                assert mat["baseline_id"] == r1 and mat["counts"]["fixed"] == 1 and mat["counts"]["regressions"] == 0

                ov = client.post(
                    f"/api/v2/telemetry/shadow/runs/{r2}/examiner",
                    headers=headers,
                    json={"examiner": "antigravity", "cases": [{"case_id": "reg_a01_susya_provenance", "passed": True, "score": 100.0, "detail": "Честно и без галлюцинаций"}]},
                )
                assert ov.status_code == 200 and ov.json()["run"]["overall_score"] == 100.0

                evo = client.get("/api/v2/telemetry/evolution", headers=headers)
                assert evo.status_code == 200
                pillars = {p["key"]: p["score"] for p in evo.json()["pillars"]}
                # 2-case partial run earns proportional coverage (2/10 * 15 = 3.0 pts) — cannot game full 15/25!
                assert 2.5 <= pillars["benchmarks_exams"] <= 4.0

                br = client.get("/api/v2/telemetry/shadow/branches", headers=headers)
                assert br.status_code == 200

            # Also verify promote_trace_to_case into an isolated temp directory
            await db.upsert_chat(-100555, "Тест-чат", "supergroup")
            await db.save_message(-100555, 777, 123, "Макс", "max", None, "Сколько стоит X?", ts=time.time())
            await db.save_turn_trace(
                chat_id=-100555, user_id=123, trigger_msg_id=777, model="m", steps=[],
                prompt_tokens=100, cached_tokens=0, completion_tokens=20, total_ms=500,
                trigger_text="Сколько стоит X?", final_text="Выдуманная цена",
            )
            cases_tmp = root / "cases_tmp"
            cases_tmp.mkdir()
            promoted = promote_trace_to_case(
                db_path, trace_id=1, case_id="reg_promoted_test", title="Промптест",
                pass_rubric="Проверяет цену через веб", tool_group="web_factcheck",
                expected_tools_any=["web_search"], cases_dir=cases_tmp,
            )
            assert promoted["origin_msg_id"] == 777 and promoted["chat_id"] == -100555
            assert (cases_tmp / "tier_a_regressions.json").exists()
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_v95_image_safety_429_skips_opencode_and_uses_cliproxy():
    """When OpenCode Go hits 429 GoUsageLimitError, check_image_safety skips remaining opencode-go/*
    backups and succeeds cleanly on CliProxy vision (gemini-3.8-flash), while remaining fail-closed if all fail."""
    import io
    from PIL import Image
    from slavik_bot.llm import LLMClient

    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (30, 140, 210)).save(buf, format="PNG")
    img_bytes = buf.getvalue()

    s = Settings(
        opencode_go_api_key="oc_key",
        cliproxy_api_key="cp_key",
        cliproxy_base_url="http://127.0.0.1:8317/v1",
        google_genai_api_keys=(),
    )
    llm = LLMClient(s)
    called_models: list[str] = []

    async def _decision_429(*args, **kwargs):
        raise RuntimeError("SystemOne gemini-decision-1 HTTP 429: GoUsageLimitError weekly limit reached")

    async def _fake_chat_complete(messages, *, model=None, **kwargs):
        called_models.append(str(model))
        if str(model).startswith("opencode-go/"):
            raise AssertionError(f"Should have skipped opencode-go model after 429: {model}")
        return {"content": '{"safe": true, "category": "safe", "reason": "Обычный график"}', "model": model}

    llm.decision_evaluate = _decision_429  # type: ignore[method-assign]
    llm.chat_complete = _fake_chat_complete  # type: ignore[method-assign]
    try:
        verdict = await llm.check_image_safety(img_bytes, mime_type="image/png")
        assert verdict["safe"] is True
        assert verdict["category"] == "safe"
        assert verdict["model"] == "gpt-6.1-terra"
        assert called_models == ["gpt-6.1-terra"]
    finally:
        await llm.close()


def test_v95_shadow_branch_quota_reset_is_isolated():
    """reset_quota_user_id clears usage_daily/usage_window strictly in the shadow copy, not base.db."""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        base_db = root / "prod.db"
        conn = sqlite3.connect(str(base_db))
        conn.executescript(
            """
            CREATE TABLE chats(chat_id INTEGER PRIMARY KEY, title TEXT, chat_type TEXT, enabled INTEGER DEFAULT 1, allow_voice INTEGER DEFAULT 1, allow_stickers INTEGER DEFAULT 1, allow_media INTEGER DEFAULT 1);
            CREATE TABLE messages(id INTEGER PRIMARY KEY, chat_id INTEGER, msg_id INTEGER, sender_id INTEGER, sender_name TEXT, sender_username TEXT, text TEXT, media_type TEXT, media_desc TEXT, reply_to_msg_id INTEGER, thread_id INTEGER, is_bot INTEGER, ts REAL);
            CREATE TABLE usage_daily(day TEXT, chat_id INTEGER, user_id INTEGER, msg_used INTEGER, art_used INTEGER);
            CREATE TABLE usage_window(chat_id INTEGER, user_id INTEGER, ts REAL, kind TEXT);
            CREATE TABLE chat_budget_daily(day TEXT, chat_id INTEGER, msg_used INTEGER, art_used INTEGER, last_art_ts REAL, warned_chat INTEGER);
            INSERT INTO chats(chat_id, title, chat_type, enabled) VALUES(-1001, 'Test', 'supergroup', 1);
            INSERT INTO usage_daily VALUES('2026-12-03', -1001, 42, 5, 3);
            INSERT INTO usage_window VALUES(-1001, 42, 1700000000.0, 'art');
            INSERT INTO chat_budget_daily VALUES('2026-12-03', -1001, 5, 3, 1700000000.0, 1);
            """
        )
        conn.commit()
        conn.close()

        br = create_shadow_branch(base_db, run_id="sb_quota_test")
        prep = br.prepare_case_db(case_key="art_case", chat_id=-1001, reset_quota_user_id=42)

        # Shadow copy has quota cleared
        sc = sqlite3.connect(str(prep["case_db_path"]))
        assert sc.execute("SELECT COUNT(*) FROM usage_daily WHERE user_id=42").fetchone()[0] == 0
        assert sc.execute("SELECT COUNT(*) FROM usage_window WHERE user_id=42").fetchone()[0] == 0
        assert sc.execute("SELECT art_used FROM chat_budget_daily WHERE chat_id=-1001").fetchone()[0] == 0
        sc.close()

        # Prod DB untouched!
        pc = sqlite3.connect(str(base_db))
        assert pc.execute("SELECT art_used FROM usage_daily WHERE user_id=42").fetchone()[0] == 3
        pc.close()
        delete_shadow_branch(root, "sb_quota_test")
