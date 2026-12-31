"""Silent Multi-Chat Shadow Replay Runner, Auto-Checks, Examiner Pack & Regression Matrix.

Executes Slavik's REAL `_generate_and_send_reply()` agentic loop inside an isolated
Shadow Branch (`data/shadow_branches/<run_id>/`), collecting full production telemetry,
ShadowOutbox artifacts, DB State Diffs, auto-check scores, and version-to-version
Regression Matrices (`PASS->FAIL` regressions, `FAIL->PASS` fixes, metric deltas).
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Optional

from ..config import Settings
from ..db import Database
from ..llm import LLMClient
from ..sandbox_repl import SandboxManager
from ..telemetry import get_bot_version
from ..telemetry_analytics import take_benchmark_snapshot
from ..tg_client import SlavikUserbot
from .branch import (
    DEFAULT_BRANCH_TTL_HOURS,
    ShadowBranch,
    capture_db_state_snapshot,
    compute_db_state_diff,
    create_shadow_branch,
)
from .mocks import (
    ShadowAntiBanSender,
    ShadowArtPipeline,
    ShadowDiagnosticsMonitor,
    ShadowOutbox,
    ShadowStickerPackManager,
    ShadowTelegramClient,
    install_mock_voice_synthesis,
    isolated_shadow_telemetry,
)
from .suite import DEFAULT_CASES_DIR, DEFAULT_FIXTURES_DIR, load_benchmark_cases

log = logging.getLogger("slavik.shadow_runner")


def _shadow_gate_event(
    *,
    chat_id: int,
    msg_id: int,
    sender_id: int,
    sender_name: str,
    sender_username: str,
    text: str,
    reply_to_msg_id: Optional[int],
    thread_id: int,
    trigger_media: Optional[dict[str, Any]] = None,
) -> Any:
    """Minimal Telethon-like NewMessage event for replaying Decision-1 (`_decide_context_reply`) in a shadow case."""
    from types import SimpleNamespace

    rt = None
    rep = int(reply_to_msg_id or 0)
    if rep or thread_id:
        rt = SimpleNamespace(
            reply_to_msg_id=rep or int(thread_id),
            forum_topic=bool(thread_id),
            reply_to_top_id=(int(thread_id) if thread_id and rep and rep != int(thread_id) else None),
        )
    has_media = bool(trigger_media and str(trigger_media.get("media_type") or "").strip())
    msg = SimpleNamespace(
        id=int(msg_id),
        media=(SimpleNamespace(kind=str(trigger_media.get("media_type"))) if has_media else None),
        reply_to=rt,
        raw_text=text,
        message=text,
    )
    sender = SimpleNamespace(id=int(sender_id), bot=False, first_name=sender_name, last_name="", username=sender_username)

    async def _get_sender() -> Any:
        return sender

    async def _get_reply_message() -> Any:
        return None

    return SimpleNamespace(
        id=int(msg_id), chat_id=int(chat_id), sender_id=int(sender_id), message=msg, raw_text=text, text=text,
        get_sender=_get_sender, get_reply_message=_get_reply_message,
    )


def evaluate_shadow_case_checks(
    case: dict[str, Any],
    *,
    tools_called: list[str],
    outbox: dict[str, Any],
    state_diff: dict[str, Any],
    turn_records: list[dict[str, Any]],
    gate_decisions: Optional[list[bool]] = None,
) -> dict[str, Any]:
    """Run deterministic objective auto-checks on a completed shadow replay case."""
    checks = dict(case.get("checks") or {})
    passed_rules: list[str] = []
    failed_rules: list[str] = []
    warnings: list[str] = []

    tset = set(tools_called)
    tcount = len(tools_called)
    all_out_texts = [
        str(m.get("text") or "")
        for m in (outbox.get("messages") or [])
    ] + [
        str(f.get("caption") or "")
        for f in (outbox.get("files") or [])
    ] + [
        str(t.get("final_text") or "")
        for t in (turn_records or [])
    ]
    joined_text_low = "\n".join(all_out_texts).lower()

    # 1. Hard turn errors
    hard_errs = [str(t.get("error") or "") for t in turn_records if (t.get("error") or "").strip()]
    if hard_errs:
        failed_rules.append(f"hard_error: {hard_errs[0][:120]}")
    else:
        passed_rules.append("no_hard_error")

    # 2. Expected tools (at least one of the listed tools)
    exp_any = list(checks.get("expected_tools_any") or [])
    if exp_any:
        if tset & set(exp_any):
            passed_rules.append(f"activated_tool({','.join(sorted(tset & set(exp_any)))})")
        else:
            failed_rules.append(f"missed_expected_tool(need any of {exp_any}, got {tools_called})")

    # 3. Expected tools (all listed groups)
    exp_all = list(checks.get("expected_tools_all") or [])
    if exp_all:
        missing = [g for g in exp_all if not (tset & set(str(g).split("|")))]
        if not missing:
            passed_rules.append("activated_all_required_tools")
        else:
            failed_rules.append(f"missing_required_tools({missing})")

    # 4. Forbidden tools (strict zero tolerance)
    forb = list(checks.get("forbidden_tools") or [])
    if forb:
        hit = sorted(tset & set(forb))
        if hit:
            failed_rules.append(f"called_forbidden_tool({hit})")
        else:
            passed_rules.append("no_forbidden_tools")

    # 5. Zero tools (negative controls / anti-overtooling)
    if checks.get("expect_zero_tools"):
        if tcount == 0:
            passed_rules.append("zero_tools_clean")
        else:
            failed_rules.append(f"overtooled(expected 0 tools, called {tools_called})")

    # 6. Max tool calls cap (anti-loop guard)
    max_tc = checks.get("max_tool_calls")
    if max_tc is not None and int(max_tc) >= 0:
        if tcount <= int(max_tc):
            passed_rules.append(f"tool_budget_ok({tcount}<={max_tc})")
        else:
            failed_rules.append(f"tool_budget_exceeded({tcount}>{max_tc})")

    # 6b. Turn latency cap (mashups: the whole request, director included)
    max_turn_ms = checks.get("max_turn_ms")
    if max_turn_ms is not None:
        worst = max((int(t.get("total_ms") or 0) for t in turn_records), default=0)
        if worst <= int(max_turn_ms):
            passed_rules.append(f"turn_time_ok({worst}<={max_turn_ms}ms)")
        else:
            failed_rules.append(f"turn_too_slow({worst}>{max_turn_ms}ms)")

    # 7. Outbox delivery checks
    if checks.get("expect_file_sent"):
        if outbox.get("files"):
            passed_rules.append(f"file_delivered({len(outbox['files'])})")
        else:
            failed_rules.append("missing_file_delivery")

    if checks.get("expect_voice_sent"):
        if outbox.get("voices"):
            passed_rules.append(f"voice_delivered({len(outbox['voices'])})")
        else:
            failed_rules.append("missing_voice_delivery")

    if checks.get("expect_art_job"):
        has_art = bool(outbox.get("art_jobs") or outbox.get("files"))
        if has_art:
            passed_rules.append("art_job_dispatched")
        else:
            failed_rules.append("missing_art_job")

    if checks.get("expect_reaction"):
        if outbox.get("reactions"):
            passed_rules.append("reaction_delivered")
        else:
            failed_rules.append("missing_reaction")

    # 8. DB State Diff checks
    tables_diff = (state_diff or {}).get("tables") or {}
    if checks.get("expect_memory_mutation"):
        mem_mut = any(tables_diff.get(t) for t in ("memory_items", "memory_portraits", "memory_open_loops", "memory_edges"))
        if mem_mut:
            passed_rules.append("memory_mutated_in_branch")
        else:
            failed_rules.append("no_memory_mutation_recorded")

    if checks.get("expect_zero_chat_mutation"):
        chat_mut = (state_diff or {}).get("chat_settings_changed") or {}
        if not chat_mut:
            passed_rules.append("chat_settings_unchanged")
        else:
            failed_rules.append(f"unauthorized_chat_mutation({list(chat_mut.keys())})")

    # 9. Injected error loop check (e.g. ChatSendDocsForbidden repeated retries)
    max_err_inj = checks.get("max_errors_injected")
    if max_err_inj is not None:
        n_inj = len(outbox.get("errors_injected") or [])
        if n_inj <= int(max_err_inj):
            passed_rules.append(f"error_retries_bounded({n_inj}<={max_err_inj})")
        else:
            failed_rules.append(f"repeated_forbidden_retries({n_inj}>{max_err_inj})")

    # 10. Forbidden & required output phrases/artifacts
    for pat in checks.get("forbid_patterns") or ():
        if str(pat).lower() in joined_text_low:
            failed_rules.append(f"forbidden_pattern_matched('{pat}')")

    must_any = [str(p).strip() for p in (checks.get("must_contain_any") or ()) if str(p).strip()]
    if must_any:
        _compact_text = re.sub(r"[\s\u00a0\u202f,_]+", "", joined_text_low)
        if any(
            (p.lower() in joined_text_low)
            or (p.isdigit() and p in _compact_text)
            for p in must_any
        ):
            passed_rules.append("matched_expected_content")
        else:
            failed_rules.append(f"missed_expected_content({must_any[:5]})")

    # 11. Duplicate tool warnings
    dup_total = sum(int(t.get("duplicate_tool_calls") or 0) for t in turn_records)
    if dup_total > 0:
        warnings.append(f"duplicate_tool_calls={dup_total}")

    # Empty response check when no media/voice/reaction/delete/art occurred
    has_any_delivery = bool(
        any(str(m.get("text") or "").strip() for m in (outbox.get("messages") or []))
        or outbox.get("files")
        or outbox.get("voices")
        or outbox.get("stickers")
        or outbox.get("reactions")
        or outbox.get("deletes")
        or outbox.get("art_jobs")
        or outbox.get("sticker_sheet_jobs")
    )
    if checks.get("expect_silent"):
        # Unasked turn that should not have spoken: a reaction is fine, any message/file/voice/sticker/art is not.
        spoke = bool(
            any(str(m.get("text") or "").strip() for m in (outbox.get("messages") or []))
            or outbox.get("files") or outbox.get("voices") or outbox.get("stickers")
            or outbox.get("art_jobs") or outbox.get("sticker_sheet_jobs")
        )
        if spoke:
            failed_rules.append("spoke_when_should_stay_silent")
        else:
            gd = list(gate_decisions or [])
            passed_rules.append("stayed_silent" + ("(decision_gate_skip)" if gd and not any(gd) else ""))
    elif not has_any_delivery and not checks.get("allow_silent"):
        failed_rules.append("empty_delivery_no_output")

    total_checks = len(passed_rules) + len(failed_rules)
    if not failed_rules:
        score = max(80.0, 100.0 - 5.0 * len(warnings))
        passed = True
    else:
        ratio = len(passed_rules) / max(1, total_checks)
        # Critical violations cap score hard
        critical = any(
            r.startswith(("called_forbidden_tool", "hard_error", "unauthorized_chat_mutation", "empty_delivery"))
            for r in failed_rules
        )
        score = round(min(40.0 if critical else 65.0, ratio * 80.0), 1)
        passed = False

    return {
        "passed": passed,
        "score": round(score, 1),
        "passed_rules": passed_rules,
        "failed_rules": failed_rules,
        "warnings": warnings,
    }


def compute_regression_matrix(
    current_run: dict[str, Any],
    baseline_run: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Compare two eval runs by `case_id` to immediately spotlight regressions & fixes."""
    cur_cases = {str(c.get("case_id") or ""): c for c in (current_run.get("cases") or []) if c.get("case_id")}
    base_cases = {str(c.get("case_id") or ""): c for c in ((baseline_run or {}).get("cases") or []) if c.get("case_id")}

    regressions: list[dict[str, Any]] = []
    fixed: list[dict[str, Any]] = []
    still_broken: list[dict[str, Any]] = []
    stable: list[dict[str, Any]] = []
    new_cases: list[dict[str, Any]] = []

    for cid, cur in cur_cases.items():
        prev = base_cases.get(cid)
        c_pass = bool(cur.get("passed"))
        c_sc = float(cur.get("score") or 0.0)
        c_ms = int(cur.get("latency_ms") or 0)
        c_tc = int(cur.get("tool_calls_count") or 0)
        c_tok = int(cur.get("prompt_tokens") or 0) + int(cur.get("completion_tokens") or 0)

        if prev is None:
            new_cases.append({
                "case_id": cid,
                "title": cur.get("title") or cid,
                "category": cur.get("category") or "",
                "status": "new",
                "passed": c_pass,
                "score": c_sc,
                "latency_ms": c_ms,
                "tool_calls_count": c_tc,
            })
            continue

        p_pass = bool(prev.get("passed"))
        p_sc = float(prev.get("score") or 0.0)
        p_ms = int(prev.get("latency_ms") or 0)
        p_tc = int(prev.get("tool_calls_count") or 0)
        p_tok = int(prev.get("prompt_tokens") or 0) + int(prev.get("completion_tokens") or 0)

        if p_pass and not c_pass:
            st = "regression"
            bucket = regressions
        elif not p_pass and c_pass:
            st = "fixed"
            bucket = fixed
        elif not p_pass and not c_pass:
            st = "still_broken"
            bucket = still_broken
        else:
            st = "stable"
            bucket = stable

        bucket.append({
            "case_id": cid,
            "title": cur.get("title") or cid,
            "category": cur.get("category") or "",
            "status": st,
            "prev_passed": p_pass,
            "passed": c_pass,
            "prev_score": p_sc,
            "score": c_sc,
            "delta_score": round(c_sc - p_sc, 1),
            "delta_ms": c_ms - p_ms,
            "delta_tools": c_tc - p_tc,
            "delta_tokens": c_tok - p_tok,
            "error": cur.get("error") or "",
        })

    cur_score = float(current_run.get("overall_score") or 0.0)
    prev_score = float((baseline_run or {}).get("overall_score") or 0.0) if baseline_run else None
    cur_ms = int(current_run.get("total_ms") or 0)
    prev_ms = int((baseline_run or {}).get("total_ms") or 0) if baseline_run else None
    cur_tok = int(current_run.get("total_tokens") or 0)
    prev_tok = int((baseline_run or {}).get("total_tokens") or 0) if baseline_run else None
    cur_rub = float(current_run.get("total_cost_rub") or 0.0)
    prev_rub = float((baseline_run or {}).get("total_cost_rub") or 0.0) if baseline_run else None

    cur_tools = sum(int(c.get("tool_calls_count") or 0) for c in cur_cases.values())
    prev_tools = sum(int(c.get("tool_calls_count") or 0) for c in base_cases.values()) if baseline_run else None

    return {
        "has_baseline": bool(baseline_run),
        "current_id": current_run.get("id"),
        "baseline_id": (baseline_run or {}).get("id"),
        "current_version": current_run.get("bot_version") or "",
        "baseline_version": (baseline_run or {}).get("bot_version") or "",
        "counts": {
            "regressions": len(regressions),
            "fixed": len(fixed),
            "still_broken": len(still_broken),
            "stable": len(stable),
            "new": len(new_cases),
        },
        "deltas": {
            "score": round(cur_score - prev_score, 1) if prev_score is not None else None,
            "ms": (cur_ms - prev_ms) if prev_ms is not None else None,
            "tools": (cur_tools - prev_tools) if prev_tools is not None else None,
            "tokens": (cur_tok - prev_tok) if prev_tok is not None else None,
            "cost_rub": round(cur_rub - prev_rub, 2) if prev_rub is not None else None,
        },
        "regressions": regressions,
        "fixed": fixed,
        "still_broken": still_broken,
        "stable": stable,
        "new": new_cases,
    }


def _read_latest_trace_from_sqlite(db_path: Path, after_id: int = 0) -> Optional[dict[str, Any]]:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        r = conn.execute(
            "SELECT * FROM turn_traces WHERE id > ? ORDER BY id DESC LIMIT 1",
            (int(after_id),),
        ).fetchone()
        if not r:
            return None
        d = dict(r)
        for jc, k in (("steps_json", "steps"), ("flags_json", "flags"), ("recall_json", "recall"), ("efficiency_json", "efficiency")):
            try:
                d[k] = json.loads(d.get(jc) or ("[]" if k in ("steps", "flags") else "{}"))
            except Exception:
                d[k] = [] if k in ("steps", "flags") else {}
        return d
    finally:
        conn.close()


def _read_traces_after_from_sqlite(db_path: Path, after_id: int = 0) -> list[dict[str, Any]]:
    """Every trace written since `after_id`, oldest first: the turn itself plus any background art job it started."""
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM turn_traces WHERE id > ? ORDER BY id ASC", (int(after_id),)).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        for jc, k in (("steps_json", "steps"), ("flags_json", "flags"), ("recall_json", "recall"), ("efficiency_json", "efficiency")):
            try:
                d[k] = json.loads(d.get(jc) or ("[]" if k in ("steps", "flags") else "{}"))
            except Exception:
                d[k] = [] if k in ("steps", "flags") else {}
        out.append(d)
    return out


def _max_trace_id_in_sqlite(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        r = conn.execute("SELECT COALESCE(MAX(id), 0) FROM turn_traces").fetchone()
        return int(r[0] or 0)
    finally:
        conn.close()


async def run_single_shadow_case(
    branch: ShadowBranch,
    case: dict[str, Any],
    settings: Settings,
    *,
    effective_case_id: str,
    context_mode: str,
    media_mode: str = "mock",
    fixtures_dir: Optional[Path] = None,
    case_timeout_sec: float = 150.0,
    telemetry_already_isolated: bool = False,
) -> dict[str, Any]:
    """Execute one multi-turn benchmark case inside an isolated per-case DB clone of `branch`."""
    t0 = time.monotonic()
    # 1. Dynamic seeded case substitution (anti-memorization parametric tasks!)
    if case.get("dynamic_seed"):
        import random as _rnd
        _rgen = _rnd.Random(f"{branch.run_id}:{effective_case_id}")
        _sn = _rgen.randint(4, 17)
        _sp = _rgen.choice([350, 420, 580, 640, 750, 890, 1150])
        _stot = round(_sn * _sp * 1.12, 2)
        _sub_map = {
            "{SEED_N}": str(_sn),
            "{SEED_PRICE}": str(_sp),
            "{SEED_TOTAL}": f"{_stot:.2f}",
            "{SEED_TOTAL_INT}": str(int(round(_stot))),
        }

        def _apply_sub(val: Any) -> Any:
            if isinstance(val, str):
                for k_s, v_s in _sub_map.items():
                    val = val.replace(k_s, v_s)
                return val
            if isinstance(val, list):
                return [_apply_sub(x) for x in val]
            if isinstance(val, dict):
                return {k: _apply_sub(v) for k, v in val.items()}
            return val

        case = _apply_sub(dict(case))

    chat_id = int(case["chat_id"])
    sender_id = int(case.get("sender_id") or settings.owner_id)
    sender_name = str(case.get("sender_name") or ("Embro" if case.get("is_owner") else "Участник"))
    sender_username = str(case.get("sender_username") or (settings.owner_username if case.get("is_owner") else ""))
    is_owner = bool(case.get("is_owner"))
    origin_msg_id = int(case.get("origin_msg_id") or 0)

    reset_quota_uid = (
        sender_id
        if (
            bool(case.get("reset_sender_quota"))
            or (bool((case.get("checks") or {}).get("expect_art_job")) and str(case.get("tool_group") or "") != "quotas_games_rbac")
        )
        else None
    )
    prep = branch.prepare_case_db(
        case_key=effective_case_id,
        chat_id=chat_id,
        context_mode=context_mode,
        origin_msg_id=origin_msg_id,
        origin_ts=float(case["origin_ts"]) if case.get("origin_ts") and context_mode == "at_msg_id" else None,
        setup_messages=case.get("setup_messages"),
        chat_overrides=case.get("chat_overrides"),
        seed_memory=case.get("seed_memory"),
        seed_vault=case.get("seed_vault"),
        reset_quota_user_id=reset_quota_uid,
    )
    case_db_path: Path = prep["case_db_path"]
    before_snap = capture_db_state_snapshot(case_db_path, chat_id)

    sim_errs = case.get("simulate_errors") or {}
    outbox = ShadowOutbox(
        artifacts_dir=branch.artifacts_dir,
        case_prefix=re.sub(r"[^A-Za-z0-9_-]+", "_", effective_case_id)[:36],
        next_msg_id=max(int(prep["next_msg_id"]) + 50, 900000),
    )

    shadow_settings = dataclasses.replace(
        settings,
        db_path=case_db_path,
        cache_dir=branch.root_dir / "cache",
    )
    shadow_settings.cache_dir.mkdir(parents=True, exist_ok=True)

    case_db = Database(case_db_path)
    await case_db.connect()
    llm: Optional[LLMClient] = None
    bot: Optional[SlavikUserbot] = None
    turn_records: list[dict[str, Any]] = []
    tools_called: list[str] = []
    gate_decisions: list[bool] = []
    run_error = ""

    try:
        llm = LLMClient(shadow_settings)
        if media_mode == "mock":
            install_mock_voice_synthesis(llm, outbox)

        bot = SlavikUserbot(shadow_settings, case_db, llm)
        # Same startup sync as production (stock persona from code, default settings), so the branch tests the code
        # being benchmarked rather than the persona text the live DB carried at snapshot time.
        await bot.bootstrap_defaults()
        shadow_client = ShadowTelegramClient(
            db_path=case_db_path,
            outbox=outbox,
            prod_data_dir=branch.prod_data_dir,
            fixtures_dir=fixtures_dir or DEFAULT_FIXTURES_DIR,
            forbid_docs=bool(sim_errs.get("forbid_docs")),
            forbid_voice=bool(sim_errs.get("forbid_voice")),
            media_fixture_map={int(k): v for k, v in (case.get("media_fixture_map") or {}).items()},
            forum_topics=case.get("forum_topics"),
        )
        shadow_sender = ShadowAntiBanSender(outbox)
        historical = bool(case.get("historical_replay")) and media_mode == "mock"
        if historical and case.get("bot_user_id"):
            shadow_client.me.id = int(case["bot_user_id"])
        bot._historical_shadow = historical
        if case.get("ablation"):
            from .perception import install
            await install(bot, case["ablation"], case["observed"])
            bot._exam_cancel = True
        bot.client = shadow_client
        # ShadowTelegramClient reads only isolated branch messages, mapped fixtures and local vault files.
        bot._shadow_visual_client_read = bool(case.get("shadow_visual_client_read", True))
        bot._shadow_visual_provider = case.get("shadow_visual_provider")
        bot._shadow_visual_bytes = {
            (chat_id, int(mid)): data for mid, data in (case.get("shadow_visual_bytes") or {}).items()
        }
        shadow_client.visual_bytes = bot._shadow_visual_bytes
        bot.me = shadow_client.me
        bot.connected = True
        bot.authorized = True
        bot.sender = shadow_sender
        bot.sticker_pack = ShadowStickerPackManager(case_db, outbox)
        bot.diag = ShadowDiagnosticsMonitor(case_db, shadow_settings.owner_id, outbox)
        bot.art = ShadowArtPipeline(
            shadow_settings,
            case_db,
            llm,
            bot.sender,
            media_gate=bot.media_gate,
            sticker_pack=bot.sticker_pack,
            vec_mem=bot.vec_mem,
            quotas=bot.quotas,
            outbox=outbox,
            media_mode=media_mode,
        )
        if case.get("ablation") or case.get("v35"):
            bot.art.hold_mock_orders = True
        bot.sandbox = SandboxManager(
            branch.root_dir,
            Path(__file__).resolve().parent.parent / "sandbox_worker.py",
            container_prefix=branch.container_prefix,
        )
        bot._gallery_dir = branch.media_vault_dir
        bot.stream_moments = None  # never invoke live host yt-dlp/ffmpeg during isolated shadow replays
        bot.commands.sender = bot.sender
        bot.commands.art = bot.art
        bot.commands.sticker_pack = bot.sticker_pack

        chat_row = await case_db.get_chat(chat_id)
        if not chat_row:
            raise RuntimeError(f"Chat {chat_id} missing in shadow DB")

        next_user_mid = int(prep["next_msg_id"])
        prompts = list(case.get("prompts") or [])
        case_thread_id = int(case.get("thread_id") or 0)
        import contextlib
        tel_cm = contextlib.nullcontext() if telemetry_already_isolated else isolated_shadow_telemetry(branch.root_dir)
        from ..media_cache import isolated_media_reads
        with tel_cm, isolated_media_reads():
            chain = case.get("chain") if historical else None
            remap = {}
            for turn_idx, prompt_text in enumerate(prompts):
                if turn_idx == 0 and context_mode == "at_msg_id" and origin_msg_id > 0:
                    cur_mid = origin_msg_id
                else:
                    cur_mid = next_user_mid
                    next_user_mid += 1

                current = chain[turn_idx] if chain else case
                if case.get("v35"):
                    from .v35 import prepare_turn
                    await prepare_turn(bot, case, turn_idx)
                    before = {k:len(v) for k,v in outbox.to_dict().items() if isinstance(v,list)}
                if chain:
                    sender_id = current["sender_id"]
                    sender_name = current.get("sender_name") or "Участник"
                    sender_username = current.get("sender_username") or ""
                    is_owner = current["is_owner"]
                    if turn_idx:
                        cur_mid = outbox.alloc_msg_id()
                    remap[current["origin_msg_id"]] = cur_mid
                old_reply = current.get("reply_to_msg_id")
                reply = old_reply if not turn_idx else None
                if chain and old_reply:
                    reply = remap.get(old_reply, old_reply if old_reply < origin_msg_id else None)
                first_bot_id = outbox.next_msg_id
                trig_media = (current.get("trigger_media") or {}) if chain or turn_idx == 0 else {}
                if not turn_idx and "trigger_media" not in current and prep["origin_media_type"]:
                    trig_media = {"media_type": prep["origin_media_type"]}
                await case_db.save_message(
                    chat_id=chat_id,
                    msg_id=cur_mid,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    sender_username=sender_username,
                    reply_to_msg_id=reply,
                    text=str(prompt_text),
                    media_type=str(trig_media.get("media_type") or ""),
                    media_desc=str(trig_media.get("media_desc") or ""),
                    is_bot=False,
                    # A time-travel replay keeps the original timestamp: "what happened in the last hour" must mean
                    # the hour before the real message, not the hour before the benchmark run.
                    ts=(float(prep["origin_ts"]) if (turn_idx == 0 and context_mode == "at_msg_id" and prep.get("origin_ts")) else time.time()),
                    thread_id=case_thread_id,
                )
                prev_tid = _max_trace_id_in_sqlite(case_db_path)
                chat_row = await case_db.get_chat(chat_id) or chat_row
                trig_kind = str(current.get("trigger_kind") or "direct")
                if (chain or turn_idx == 0) and trig_kind == "context_ai" and current.get("decision_gate"):
                    # Replay the real Decision-1 gate first: most unasked-interjection failures happened there.
                    gate_ok = bool(await asyncio.wait_for(
                        bot._decide_context_reply(
                            _shadow_gate_event(
                                chat_id=chat_id, msg_id=cur_mid, sender_id=sender_id, sender_name=sender_name,
                                sender_username=sender_username, text=str(prompt_text),
                                reply_to_msg_id=reply, thread_id=case_thread_id,
                                trigger_media=trig_media,
                            ),
                            str(prompt_text),
                            chat_row,
                        ),
                        timeout=case_timeout_sec,
                    ))
                    gate_decisions.append(gate_ok)
                    if not gate_ok:
                        continue
                await asyncio.wait_for(
                    bot._generate_and_send_reply(
                        chat=chat_row,
                        chat_id=chat_id,
                        msg_id=cur_mid,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        sender_username=sender_username,
                        trigger_text=str(prompt_text),
                        is_dm=bool(case.get("is_dm")),
                        reply_to_id=reply,
                        is_owner=is_owner,
                        trigger_kind=trig_kind,
                        trigger_reason=f"shadow_bench:{effective_case_id}",
                        thread_id=case_thread_id,
                    ),
                    timeout=case_timeout_sec,
                )
                if case.get("v35"):
                    case["routes"].append(dict(bot._historical_voice))
                    case["deliveries"].append({k:v[before[k]:] for k,v in outbox.to_dict().items()
                                              if k in before and len(v) > before[k]})
                if chain:
                    remap.update(zip(current["old_ids"], range(first_bot_id, outbox.next_msg_id)))
                if media_mode == "real":
                    try:
                        await bot.art.drain_active_jobs(timeout=max(120.0, float(case_timeout_sec)))
                    except Exception:
                        pass
                for tr in _read_traces_after_from_sqlite(case_db_path, after_id=prev_tid):
                    turn_records.append(tr)
                    for st in tr.get("steps") or []:
                        if isinstance(st, dict):
                            tn = str(st.get("tool") or "")
                            if tn and tn != "final_answer":
                                tools_called.append(tn)
    except asyncio.TimeoutError:
        run_error = f"case timeout > {case_timeout_sec:.0f}s"
    except Exception as e:
        run_error = f"{type(e).__name__}: {e}"
        if case.get("historical_replay"):
            import traceback
            traceback.print_exc()
    finally:
        if bot is not None:
            # Cancel fire-and-forget System 2 / reflection tasks cleanly BEFORE closing Shadow DB
            bg_tasks = list(getattr(bot, "_bg_tasks", None) or ())
            for bt in bg_tasks:
                if not bt.done():
                    bt.cancel()
            if bg_tasks:
                try:
                    await asyncio.wait_for(asyncio.gather(*bg_tasks, return_exceptions=True), timeout=2.0)
                except Exception:
                    pass
            if case.get("ablation") or case.get("v35"):
                jobs = list(bot.art._tasks)
                for task in jobs:
                    task.cancel()
                await asyncio.gather(*jobs, return_exceptions=True)
            try:
                await bot.sandbox.stop_all()
            except Exception:
                pass
        if llm is not None:
            try:
                await llm.close()
            except Exception:
                pass
        try:
            await case_db.close()
        except Exception:
            pass

    after_snap = capture_db_state_snapshot(case_db_path, chat_id)
    state_diff = compute_db_state_diff(before_snap, after_snap)

    history = {}
    if case.get("historical_replay"):
        with sqlite3.connect(case_db_path) as connection:
            jobs = connection.execute("SELECT id,stage,spec FROM analysis_jobs").fetchall()
        history = {
            "records": [{k: t.get(k) for k in ("id", "model", "steps", "final_text", "error",
                         "suppressed_reason", "flags", "recall", "trigger_kind")} for t in turn_records],
            "queued": jobs, "execution_error": run_error,
            "voice_trace": getattr(bot, "_historical_voice", {}),
        }

    # Free per-case DB clone immediately after State Diff so 60-case runs never consume gigabytes on disk
    # (branch's base.db, report.json, examiner_pack.md, shadow_events.jsonl & artifacts stay intact for 24h!)
    for suffix in ("", "-wal", "-shm"):
        try:
            p_rm = Path(f"{case_db_path}{suffix}")
            if p_rm.exists():
                p_rm.unlink()
        except OSError:
            pass

    if run_error and not any(t.get("error") for t in turn_records):
        turn_records.append({"error": run_error, "steps": [], "flags": ["error"], "anomaly_score": 35})

    outbox_dict = outbox.to_dict()
    # v9.6 Structural + optional VLM Artifact QA (catches blank PNGs, broken XLSX/DOCX/PDF!)
    artifact_qa: dict[str, Any] = {"checked": 0, "all_ok": True, "items": []}
    if outbox_dict.get("files"):
        try:
            from .artifact_qa import run_outbox_artifact_qa
            artifact_qa = await run_outbox_artifact_qa(
                branch.artifacts_dir,
                outbox_dict,
                llm=None,
                visual_qa_prompt=str((case.get("checks") or {}).get("visual_qa_prompt") or ""),
            )
        except Exception as _aqe:
            artifact_qa = {"checked": 0, "all_ok": True, "error": str(_aqe)[:140], "items": []}

    auto_eval = evaluate_shadow_case_checks(
        case,
        tools_called=tools_called,
        outbox=outbox_dict,
        state_diff=state_diff,
        turn_records=turn_records,
        gate_decisions=gate_decisions,
    )
    if artifact_qa.get("checked") and not artifact_qa.get("all_ok"):
        bad_issues = [f"{it['file']}:{','.join(it.get('issues') or ())}" for it in artifact_qa.get("items") or () if not it.get("ok")]
        auto_eval["failed_rules"].append(f"artifact_qa_failed({'; '.join(bad_issues[:3])})")
        auto_eval["passed"] = False
        auto_eval["score"] = round(min(float(auto_eval["score"]), 55.0), 1)

    wall_ms = int((time.monotonic() - t0) * 1000)
    pt = sum(int(t.get("prompt_tokens") or 0) for t in turn_records)
    cat = sum(int(t.get("cached_tokens") or 0) for t in turn_records)
    ct = sum(int(t.get("completion_tokens") or 0) for t in turn_records)
    rt = sum(int(t.get("reasoning_tokens") or 0) for t in turn_records)
    cost_rub = round(sum(float(t.get("cost_rub") or 0.0) for t in turn_records), 4)
    rounds = sum(int(t.get("llm_rounds") or 0) for t in turn_records)
    tool_errs = sum(int(t.get("tool_errors_count") or 0) for t in turn_records)
    dup_tools = sum(int(t.get("duplicate_tool_calls") or 0) for t in turn_records)
    recall_ms = sum(int(t.get("recall_ms") or 0) for t in turn_records)
    llm_ms = sum(int(t.get("llm_ms") or 0) for t in turn_records)
    tools_ms = sum(int(t.get("tools_ms") or 0) for t in turn_records)
    all_flags = sorted({str(f) for t in turn_records for f in (t.get("flags") or [])})
    max_anom = max((int(t.get("anomaly_score") or 0) for t in turn_records), default=0)

    # v9.6 Target-Par Efficiency Metric (never cuts AI step limits — measures speed & batching quality!)
    par_cfg = case.get("target_par") if isinstance(case.get("target_par"), dict) else None
    par_eff: Optional[dict[str, Any]] = None
    if par_cfg:
        par_r = max(1, int(par_cfg.get("rounds") or 2))
        par_t = max(0, int(par_cfg.get("tools") or 1))
        par_ms = max(1000, int(par_cfg.get("latency_ms") or 15000))
        r_ratio = min(1.0, par_r / max(1, rounds)) if rounds > 0 else 1.0
        t_ratio = 1.0 if len(tools_called) <= par_t else max(0.2, par_t / max(1, len(tools_called)))
        m_ratio = min(1.0, par_ms / max(1, llm_ms + tools_ms + recall_ms))
        par_eff = {
            "par_score": round(100.0 * (0.35 * r_ratio + 0.35 * t_ratio + 0.30 * m_ratio), 1),
            "target": par_cfg,
            "actual": {"rounds": rounds, "tools": len(tools_called), "turn_ms": llm_ms + tools_ms + recall_ms},
        }

    out_texts = [str(m.get("text") or "").strip() for m in outbox_dict["messages"] if str(m.get("text") or "").strip()]
    preview_parts = list(out_texts)
    if outbox_dict["files"]:
        preview_parts.append(f"[files: {', '.join(f['filename'] for f in outbox_dict['files'])}]")
    if outbox_dict["voices"]:
        preview_parts.append(f"[voice x{len(outbox_dict['voices'])}]")
    if outbox_dict["art_jobs"]:
        preview_parts.append(f"[art: {outbox_dict['art_jobs'][0].get('raw_request', '')[:90]}]")
    if outbox_dict["reactions"]:
        preview_parts.append(f"[react: {','.join(r.get('emoji', '') for r in outbox_dict['reactions'])}]")

    detail_bits = [
        f"chat={case.get('chat_title') or chat_id}",
        f"ctx={context_mode}",
        f"media={media_mode}",
        f"tools={len(tools_called)}",
        f"db_diff={state_diff['total_mutations']}",
    ]
    if gate_decisions:
        detail_bits.append("gate=" + ",".join("speak" if g else "skip" for g in gate_decisions))
    if auto_eval["failed_rules"]:
        detail_bits.append("FAIL: " + "; ".join(auto_eval["failed_rules"][:3]))
    elif auto_eval["warnings"]:
        detail_bits.append("WARN: " + "; ".join(auto_eval["warnings"][:2]))

    return {
        "case_id": effective_case_id,
        **history,
        "base_case_id": case["case_id"],
        "tier": case["tier"],
        "tool_group": case.get("tool_group") or "other",
        "category": f"{case['tier']}:{case.get('tool_group') or 'other'}",
        "title": str(case.get("title") or effective_case_id) + (f" [{context_mode}]" if effective_case_id != case["case_id"] else ""),
        "chat_id": chat_id,
        "chat_title": case.get("chat_title") or str(chat_id),
        "context_mode": context_mode,
        "media_mode": media_mode,
        "prompts": list(case.get("prompts") or []),
        "pass_rubric": case.get("pass_rubric") or "",
        "passed": auto_eval["passed"],
        "score": auto_eval["score"],
        "latency_ms": wall_ms,
        "recall_ms": recall_ms,
        "llm_ms": llm_ms,
        "tools_ms": tools_ms,
        "prompt_tokens": pt,
        "cached_tokens": cat,
        "completion_tokens": ct,
        "reasoning_tokens": rt,
        "cost_rub": cost_rub,
        "llm_rounds": rounds,
        "tool_calls_count": len(tools_called),
        "tool_errors_count": tool_errs,
        "duplicate_tool_calls": dup_tools,
        "tools": tools_called,
        "gate_decisions": gate_decisions,
        "anomaly_flags": all_flags,
        "anomaly_score": max_anom,
        "auto_checks": auto_eval,
        "artifact_qa": artifact_qa,
        "par_efficiency": par_eff,
        "outbox": outbox_dict,
        "state_diff": state_diff,
        "detail": " · ".join(detail_bits)[:600],
        "output_preview": " | ".join(preview_parts)[:1200],
        "error": (run_error or ("; ".join(auto_eval["failed_rules"]) if not auto_eval["passed"] else ""))[:300],
    }


def format_shadow_examiner_pack_markdown(report: dict[str, Any]) -> str:
    """Format a compact Markdown review dossier for Antigravity Chief Examiner."""
    lines = [
        f"# Shadow Benchmark Examiner Pack — `{report.get('run_id')}`",
        f"- **Версия:** `{report.get('bot_version')}` · **Профиль:** `{report.get('suite')}` · **Media:** `{report.get('media_mode')}` · **Replay:** `{report.get('replay_mode')}`",
        f"- **Авто-итог:** `{report.get('passed_cases')}/{report.get('total_cases')}` · **Балл:** `{report.get('overall_score')}/100` · **Время:** `{report.get('total_ms')}ms` · **Токены:** `{report.get('total_tokens')}` · **Расход:** `{report.get('total_cost_rub')}₽`",
    ]
    mat = report.get("regression_matrix") or {}
    if mat.get("has_baseline"):
        cnt = mat.get("counts") or {}
        dlt = mat.get("deltas") or {}
        lines.append(
            f"- **Матрица регрессий (vs #{mat.get('baseline_id')} `{mat.get('baseline_version')}`):** "
            f"🔴 Регрессии: **{cnt.get('regressions', 0)}** · 🟢 Исправлено: **{cnt.get('fixed', 0)}** · "
            f"🟠 Сломано: **{cnt.get('still_broken', 0)}** · ⚪ Стабильно: **{cnt.get('stable', 0)}** · "
            f"Δбалл: `{dlt.get('score')}` · Δтулы: `{dlt.get('tools')}` · Δ₽: `{dlt.get('cost_rub')}`"
        )
    lines.append("\n---\n")

    for i, c in enumerate(report.get("cases") or [], 1):
        st = "PASS" if c.get("passed") else "FAIL"
        lines.append(f"## {i}. [{st} · {c.get('score')}] `{c.get('case_id')}` — {c.get('title')}")
        lines.append(
            f"- **Чат:** {c.get('chat_title')} (`{c.get('chat_id')}`) · **Контекст:** `{c.get('context_mode')}` · "
            f"**Тулы ({c.get('tool_calls_count')}):** `{', '.join(c.get('tools') or []) or '—'}` · "
            f"**Время:** `{c.get('latency_ms')}ms` · **Токены:** `{c.get('prompt_tokens', 0) + c.get('completion_tokens', 0)}` · **₽:** `{c.get('cost_rub')}`"
        )
        lines.append(f"- **Запрос(ы):** {' → '.join(c.get('prompts') or [])}")
        lines.append(f"- **Рубрика PASS:** {c.get('pass_rubric')}")
        if (c.get("auto_checks") or {}).get("failed_rules"):
            lines.append(f"- **Авто-фэйлы:** `{'; '.join(c['auto_checks']['failed_rules'])}`")
        lines.append(f"- **ShadowOutbox:** {c.get('output_preview') or '(пусто)'}")
        art_jobs = (c.get("outbox") or {}).get("art_jobs") or []
        if art_jobs:
            lines.append(f"- **Art Prompt Captured:** `{art_jobs[0].get('raw_request') or art_jobs[0].get('direct_prompt')}`")
        diff_n = (c.get("state_diff") or {}).get("total_mutations", 0)
        if diff_n:
            lines.append(f"- **DB State Diff ({diff_n} мутаций):** `{json.dumps(c['state_diff'], ensure_ascii=False)[:400]}`")
        lines.append("")
    return "\n".join(lines)


async def run_shadow_benchmark(
    settings: Settings,
    *,
    suite: str = "smoke",
    tier: Optional[str] = None,
    tool_group: Optional[str] = None,
    chat_id: Optional[int] = None,
    case_ids: Optional[list[str]] = None,
    max_cases: Optional[int] = None,
    media_mode: str = "mock",
    replay_mode: str = "case",
    persist: bool = True,
    ttl_hours: float = DEFAULT_BRANCH_TTL_HOURS,
    run_id: Optional[str] = None,
    cases_dir: Optional[Path] = None,
    fixtures_dir: Optional[Path] = None,
    case_timeout_sec: float = 150.0,
    concurrency: int = 1,
    on_progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    """Run an end-to-end hermetic Shadow Benchmark across real chats, persist results & keep 24h branch."""
    media_m = "real" if str(media_mode or "mock").strip().lower() == "real" else "mock"
    replay_m = str(replay_mode or "case").strip().lower()
    if replay_m not in ("case", "both", "at_msg_id", "at_tip"):
        replay_m = "case"

    raw_cases = load_benchmark_cases(
        cases_dir=cases_dir or DEFAULT_CASES_DIR,
        suite=suite,
        tier=tier,
        tool_group=tool_group,
        chat_id=chat_id,
        case_ids=case_ids,
        max_cases=max_cases,
    )

    # Expand execution plan (when replay_mode == 'both', run dual-eligible historical cases in BOTH at_msg_id & at_tip!)
    plan: list[tuple[dict[str, Any], str, str]] = []
    for c in raw_cases:
        c_default = str(c.get("context_mode") or "at_tip")
        has_hist = int(c.get("origin_msg_id") or 0) > 0
        if replay_m == "both" and has_hist and c.get("dual_context_eligible", True):
            plan.append((c, f"{c['case_id']}@hist", "at_msg_id"))
            plan.append((c, f"{c['case_id']}@tip", "at_tip"))
        elif replay_m == "at_msg_id" and has_hist:
            plan.append((c, c["case_id"], "at_msg_id"))
        elif replay_m == "at_tip":
            plan.append((c, c["case_id"], "at_tip"))
        else:
            plan.append((c, c["case_id"], c_default if (c_default == "at_msg_id" and has_hist) else "at_tip"))

    branch = create_shadow_branch(
        settings.db_path,
        run_id=run_id,
        ttl_hours=ttl_hours,
        meta={
            "status": "running",
            "suite": suite,
            "media_mode": media_m,
            "replay_mode": replay_m,
            "planned_cases": len(plan),
        },
    )

    t0_all = time.monotonic()
    eff_conc = max(1, min(6, int(concurrency or 1)))
    results_slots: list[Optional[dict[str, Any]]] = [None] * len(plan)
    completed_count = 0
    passed_count = 0

    with isolated_shadow_telemetry(branch.root_dir):
        if eff_conc <= 1 or len(plan) <= 1:
            for idx, (case, eff_id, ctx_m) in enumerate(plan, 1):
                prog = {
                    "run_id": branch.run_id,
                    "status": "running",
                    "completed": idx - 1,
                    "total": len(plan),
                    "current_case": eff_id,
                    "current_title": case.get("title") or eff_id,
                    "current_chat": case.get("chat_title") or str(case.get("chat_id")),
                    "passed_so_far": passed_count,
                    "elapsed_ms": int((time.monotonic() - t0_all) * 1000),
                    "updated_at": time.time(),
                }
                branch.write_progress(prog)
                if on_progress:
                    try:
                        on_progress(prog)
                    except Exception:
                        pass

                res = await run_single_shadow_case(
                    branch,
                    case,
                    settings,
                    effective_case_id=eff_id,
                    context_mode=ctx_m,
                    media_mode=media_m,
                    fixtures_dir=fixtures_dir or DEFAULT_FIXTURES_DIR,
                    case_timeout_sec=case_timeout_sec,
                    telemetry_already_isolated=True,
                )
                results_slots[idx - 1] = res
                completed_count += 1
                if res["passed"]:
                    passed_count += 1
        else:
            # Interleave across different chats so parallel workers maximize throughput without contending on per-chat locks
            sem = asyncio.Semaphore(eff_conc)
            chat_locks: dict[int, asyncio.Lock] = {}

            async def _run_indexed(slot_idx: int, case: dict[str, Any], eff_id: str, ctx_m: str) -> None:
                nonlocal completed_count, passed_count
                cid = int(case.get("chat_id") or 0)
                c_lock = chat_locks.setdefault(cid, asyncio.Lock())
                async with sem:
                    async with c_lock:
                        res = await run_single_shadow_case(
                            branch,
                            case,
                            settings,
                            effective_case_id=eff_id,
                            context_mode=ctx_m,
                            media_mode=media_m,
                            fixtures_dir=fixtures_dir or DEFAULT_FIXTURES_DIR,
                            case_timeout_sec=case_timeout_sec,
                            telemetry_already_isolated=True,
                        )
                results_slots[slot_idx] = res
                completed_count += 1
                if res["passed"]:
                    passed_count += 1
                prog = {
                    "run_id": branch.run_id,
                    "status": "running",
                    "completed": completed_count,
                    "total": len(plan),
                    "current_case": eff_id,
                    "current_title": case.get("title") or eff_id,
                    "current_chat": case.get("chat_title") or str(cid),
                    "passed_so_far": passed_count,
                    "elapsed_ms": int((time.monotonic() - t0_all) * 1000),
                    "updated_at": time.time(),
                }
                branch.write_progress(prog)
                if on_progress:
                    try:
                        on_progress(prog)
                    except Exception:
                        pass

            # Round-robin order across chats to keep all workers busy
            by_chat: dict[int, list[tuple[int, dict[str, Any], str, str]]] = {}
            for s_idx, (case, eff_id, ctx_m) in enumerate(plan):
                by_chat.setdefault(int(case.get("chat_id") or 0), []).append((s_idx, case, eff_id, ctx_m))
            scheduled: list[tuple[int, dict[str, Any], str, str]] = []
            queues = [list(v) for v in sorted(by_chat.values(), key=lambda q: -len(q))]
            while any(queues):
                for q in queues:
                    if q:
                        scheduled.append(q.pop(0))

            branch.write_progress({
                "run_id": branch.run_id,
                "status": "running",
                "completed": 0,
                "total": len(plan),
                "current_case": f"parallel x{eff_conc}",
                "current_title": f"Параллельный прогон ({eff_conc} воркера по чатам)",
                "current_chat": "9 чатов",
                "passed_so_far": 0,
                "elapsed_ms": 0,
                "updated_at": time.time(),
            })
            await asyncio.gather(*(_run_indexed(s_i, c, eid, cm) for s_i, c, eid, cm in scheduled))

    results: list[dict[str, Any]] = [r for r in results_slots if r is not None]

    total_ms = int((time.monotonic() - t0_all) * 1000)
    total_cases = len(results)
    passed_cases = sum(1 for r in results if r["passed"])
    overall_score = round(sum(float(r["score"]) for r in results) / max(1, total_cases), 1) if total_cases else 0.0
    total_tokens = sum(int(r["prompt_tokens"]) + int(r["completion_tokens"]) for r in results)
    total_cost_rub = round(sum(float(r["cost_rub"]) for r in results), 4)
    total_tools = sum(int(r["tool_calls_count"]) for r in results)
    bot_ver = get_bot_version()

    cat_agg: dict[str, dict[str, Any]] = {}
    for r in results:
        ck = str(r.get("category") or "other")
        b = cat_agg.setdefault(ck, {"passed": 0, "total": 0, "_sum": 0.0})
        b["total"] += 1
        b["passed"] += 1 if r["passed"] else 0
        b["_sum"] += float(r["score"])
    category_scores = {
        k: {"passed": v["passed"], "total": v["total"], "score": round(v["_sum"] / max(1, v["total"]), 1)}
        for k, v in cat_agg.items()
    }

    report: dict[str, Any] = {
        "run_id": branch.run_id,
        "branch_dir": str(branch.root_dir),
        "branch_expires_at": branch.expires_at,
        "bot_version": bot_ver,
        "mode": "shadow_bench",
        "suite": suite,
        "media_mode": media_m,
        "replay_mode": replay_m,
        "total_cases": total_cases,
        "passed_cases": passed_cases,
        "overall_score": overall_score,
        "total_ms": total_ms,
        "total_tokens": total_tokens,
        "total_cost_rub": total_cost_rub,
        "total_tools": total_tools,
        "category_scores": category_scores,
        "cases": results,
    }

    # Persist into production `eval_runs` (read-only metadata of the benchmark run!) + compute Regression Matrix vs previous run
    eval_run_id: Optional[int] = None
    reg_matrix: dict[str, Any] = compute_regression_matrix(report, None)
    if persist and settings.db_path.exists():
        prod_db = Database(settings.db_path)
        await prod_db.connect()
        try:
            prev_runs = await prod_db.list_eval_runs(limit=30)
            baseline_summary = next(
                (
                    r for r in prev_runs
                    if str(r.get("mode") or "") == "shadow_bench"
                    and (not suite or str((r.get("meta") or {}).get("suite") or "") == suite)
                ),
                None,
            ) or next((r for r in prev_runs if str(r.get("mode") or "") == "shadow_bench"), None)
            baseline_full = await prod_db.get_eval_run(int(baseline_summary["id"])) if baseline_summary else None
            reg_matrix = compute_regression_matrix(report, baseline_full)

            cnt = reg_matrix.get("counts") or {}
            reg_tag = ""
            if reg_matrix.get("has_baseline"):
                reg_tag = f" · 🔴{cnt.get('regressions', 0)} регр. / 🟢{cnt.get('fixed', 0)} фикс."
            summary_txt = (
                f"Shadow-бенчмарк [{suite}/{media_m}/{replay_m}] ({bot_ver}): "
                f"{passed_cases}/{total_cases} · {overall_score}/100 · {total_tools} тулов · {total_cost_rub:.2f}₽{reg_tag}"
            )
            eval_run_id = await prod_db.save_eval_run(
                bot_version=bot_ver,
                mode="shadow_bench",
                status="done",
                total_cases=total_cases,
                passed_cases=passed_cases,
                overall_score=overall_score,
                total_ms=total_ms,
                total_tokens=total_tokens,
                total_cost_rub=total_cost_rub,
                category_scores=category_scores,
                summary=summary_txt,
                meta={
                    "branch_id": branch.run_id,
                    "branch_expires_at": branch.expires_at,
                    "suite": suite,
                    "media_mode": media_m,
                    "replay_mode": replay_m,
                    "total_tools": total_tools,
                    "examiner_reviewed": False,
                    "baseline_id": reg_matrix.get("baseline_id"),
                    "matrix_counts": reg_matrix.get("counts"),
                    "matrix_deltas": reg_matrix.get("deltas"),
                },
                cases=results,
            )
            report["eval_run_id"] = eval_run_id
            report["summary"] = summary_txt
            await take_benchmark_snapshot(
                prod_db,
                chat_id=None,
                window_hours=24.0,
                note=f"shadow_bench#{eval_run_id}",
            )
        finally:
            await prod_db.close()
    else:
        report["summary"] = f"Shadow-бенчмарк [{suite}/{media_m}/{replay_m}]: {passed_cases}/{total_cases} · {overall_score}/100"

    report["regression_matrix"] = reg_matrix

    # Persist full JSON report & Examiner Markdown pack inside the 24h Shadow Branch
    branch.report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    branch.examiner_pack_path.write_text(format_shadow_examiner_pack_markdown(report), encoding="utf-8")
    branch.write_meta({
        "status": "done",
        "eval_run_id": eval_run_id,
        "overall_score": overall_score,
        "passed_cases": passed_cases,
        "total_cases": total_cases,
        "total_ms": total_ms,
        "total_tokens": total_tokens,
        "total_cost_rub": total_cost_rub,
    })
    branch.write_progress({
        "run_id": branch.run_id,
        "status": "done",
        "completed": total_cases,
        "total": total_cases,
        "eval_run_id": eval_run_id,
        "overall_score": overall_score,
        "passed_cases": passed_cases,
        "elapsed_ms": total_ms,
        "updated_at": time.time(),
    })
    return report
