"""Tests for v33 batched Decision chat scanner (`chat_scan.py`), pause classes, NSFW routing,
`chat_ant_search(criteria, before_id)`, `chat_read_history` author footer, and `analysis_job(sender)`."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from slavik_bot import analysis_jobs as jobs
from slavik_bot import chat_scan
from slavik_bot import llm as llm_mod
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import (
    DecisionProviderCooldownError,
    DecisionSafetyRefusalError,
    LLMClient,
    _opencode_cooldown_duration,
)
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor


def _reset_opencode_cooldown() -> None:
    llm_mod._OPENCODE_429_UNTIL = 0.0
    chat_scan.clear_slice_cache()


def test_pack_matrix_batches_respects_24_questions_and_k_max():
    windows = [
        chat_scan.ScanWindow(
            idx=i,
            first_id=i * 10 + 1,
            last_id=i * 10 + 10,
            first_date="2026-12-20 10:00",
            last_date="2026-12-20 10:10",
            msg_ids=list(range(i * 10 + 1, i * 10 + 11)),
            text=f"[#{i*10+1} 2026-12-20 10:00] User: hello {i}",
        )
        for i in range(40)
    ]
    # 7 criteria -> floor(24 / 7) = 3 windows per batch -> 21 questions/call <= 24
    b7 = chat_scan.pack_matrix_batches(windows, 7)
    assert all(len(b) <= 3 and len(b) * 7 <= 24 for b in b7)
    assert sum(len(b) for b in b7) == 40

    # 1 criterion -> bounded by K_max=12 (never exceeds 12 before benchmark proves higher K)
    b1 = chat_scan.pack_matrix_batches(windows, 1)
    assert all(len(b) <= chat_scan.K_MAX_WINDOWS for b in b1)
    assert sum(len(b) for b in b1) == 40


def test_pause_classes_distinguish_monthly_vs_transient_429():
    monthly_body = '{"type":"error","error":{"type":"GoUsageLimitError","message":"OpenCode Go usage limit reached (monthly, resets in 18d 18h)."}}'
    transient_body = '{"error":"rate limit exceeded, retry later"}'
    assert _opencode_cooldown_duration(monthly_body) >= 21600.0
    assert _opencode_cooldown_duration(transient_body) == 180.0


@pytest.mark.asyncio
async def test_decision_evaluate_nsfw_prefers_luna_and_pauses_on_monthly_429():
    _reset_opencode_cooldown()
    settings = Settings()
    settings.opencode_go_api_key = "og-test"
    settings.openrouter_api_key = ""
    client = LLMClient(settings)
    seen_models: list[str] = []

    class _FakeResp:
        def __init__(self, code: int, payload: dict | str):
            self.status_code = code
            self._payload = payload
            self.text = payload if isinstance(payload, str) else json.dumps(payload)

        def json(self):
            return self._payload if isinstance(self._payload, dict) else json.loads(self._payload)

    async def _post(url, *, headers=None, json=None, timeout=None):
        seen_models.append(str((json or {}).get("model") or ""))
        if json["model"] == "gpt-6-luna-decision":
            return _FakeResp(200, {"model": "gpt-6-luna-decision", "answers": {"q1": {"noul": 0.88}}, "usage": {"input_tokens": 50}})
        return _FakeResp(400, "Input blocked: Google Prohibited Use policy")

    client._http = NS(post=_post)
    res = await client.decision_evaluate(
        "spicy text",
        {"q1": {"type": "noul", "instructions": "match?"}},
        allow_nsfw=True,
    )
    assert seen_models == ["gpt-6-luna-decision"]
    assert res["answers"]["q1"]["noul"] == 0.88

    # Monthly GoUsageLimitError sets >=6h cooldown immediately after 1st hit (without trying 2nd candidate)
    seen_models.clear()

    async def _post_monthly(url, *, headers=None, json=None, timeout=None):
        seen_models.append(str((json or {}).get("model") or ""))
        return _FakeResp(429, '{"type":"error","error":{"type":"GoUsageLimitError","message":"OpenCode Go usage limit reached (monthly, resets in 18d 18h)"}}')

    client._http = NS(post=_post_monthly)
    with pytest.raises(DecisionProviderCooldownError):
        await client.decision_evaluate("text", {"q1": {"type": "noul", "instructions": "match?"}}, allow_nsfw=False)
    assert len(seen_models) == 1
    assert client.is_opencode_go_cooled() is True
    assert (llm_mod._OPENCODE_429_UNTIL - time.monotonic()) > 20000.0
    _reset_opencode_cooldown()


@pytest.mark.asyncio
async def test_scan_matrix_circuit_breaker_fast_cliproxy_fallback_and_refusal_vs_not_found():
    _reset_opencode_cooldown()
    settings = Settings()
    settings.opencode_go_api_key = "og-test"
    settings.openrouter_api_key = ""

    windows = [
        chat_scan.ScanWindow(
            idx=i,
            first_id=100 + i * 10,
            last_id=109 + i * 10,
            first_date="2026-12-20 10:00",
            last_date="2026-12-20 10:05",
            msg_ids=list(range(100 + i * 10, 110 + i * 10)),
            text=f"[#{100+i*10} 2026-12-20 10:00] Цифра: реплика {i}",
        )
        for i in range(12)
    ]
    criteria = ["обжорство", "похоть", "зависть", "жадность"]

    dec_calls = 0
    fb_models_called: list[str] = []

    async def _dec_fail(*a, **kw):
        nonlocal dec_calls
        dec_calls += 1
        raise DecisionProviderCooldownError("SystemOne HTTP 429 GoUsageLimitError")

    async def _cc_fast(messages, *, model=None, **kw):
        fb_models_called.append(str(model))
        assert "terra" not in str(model).lower()
        # Return realistic scores where window 2 matches gluttony (c0) with low calibrated p=0.22 and window 7 matches lust (c1)
        payload = {"scores": {}}
        for w in windows:
            if f"W{w.idx} (" in messages[0]["content"]:
                payload["scores"][f"W{w.idx}"] = {
                    "c0": 0.22 if w.idx == 2 else 0.02,
                    "c1": 0.81 if w.idx == 7 else 0.01,
                    "c2": 0.03,
                    "c3": 0.02,
                }
        return {"content": json.dumps(payload), "model": model, "usage": {"prompt_tokens": 300}}

    fake_llm = NS(
        settings=settings,
        decision_evaluate=_dec_fail,
        chat_complete=_cc_fast,
        is_opencode_go_cooled=lambda: False,
        _decisions_402_until=0.0,
    )
    scan = await chat_scan.scan_matrix(
        windows,
        criteria,
        llm=fake_llm,
        allow_nsfw=True,
        fallback_models=["gemini-3.5-flash-lite", "gpt-6-luna", "grok-3-mini-fast"],
    )
    # 12 windows, 4 criteria -> 2 Decision batches fail -> repacked into 1 macro CliProxy fallback batch -> 3 batches total
    assert scan.batches_total == 3
    # Circuit breaker trips on Decision 429 and fast fallback uses gemini-3.5-flash-lite FIRST (never terra)
    assert fb_models_called == ["gemini-3.5-flash-lite"]
    assert "gemini-3.5-flash-lite" in scan.circuit.models_used

    sel = chat_scan.select_hits_by_rank(scan, len(criteria))
    # Gluttony hit at p=0.22 (below legacy 0.28!) MUST survive via rank/median threshold!
    assert sel[0]["hits"] and sel[0]["hits"][0][0] == 2
    assert sel[1]["hits"] and sel[1]["hits"][0][0] == 7
    assert sel[2]["hits"] == []

    # Test refusal distinction: when all providers refuse by safety policy, format_evidence says provider refused (NOT "not found")
    async def _cc_refuse(messages, *, model=None, **kw):
        return {"content": "Sorry, I cannot process explicit content.", "model": model, "usage": {}}

    async def _dec_safety(*a, **kw):
        raise DecisionSafetyRefusalError("Input blocked: Prohibited Use policy")

    ref_llm = NS(
        settings=settings,
        decision_evaluate=_dec_safety,
        chat_complete=_cc_refuse,
        is_opencode_go_cooled=lambda: False,
        _decisions_402_until=0.0,
    )
    scan_ref = await chat_scan.scan_matrix(
        windows[:3],
        ["похоть"],
        llm=ref_llm,
        allow_nsfw=False,
        fallback_models=["gemini-3.5-flash-lite"],
    )
    assert len(scan_ref.refused_window_indices) == 3
    fake_slice = chat_scan.SliceResult(
        rows=[{"msg_id": 100, "ts": time.time(), "date_local": "2026-12-20 10:00"}],
        windows=windows[:3],
        sqlite_count=3,
        tg_count=0,
        cache_status="none",
        cache_time_str="",
        archive_floor=100,
        oldest_id=100,
        newest_id=129,
        has_more=False,
        next_before_id=0,
        scope_desc="весь чат",
        label="последние",
    )
    rep, _ = chat_scan.format_evidence(fake_slice, ["похоть"], scan_ref, chat_scan.select_hits_by_rank(scan_ref, 1))
    assert "провайдер отказал" in rep.lower()


@pytest.mark.asyncio
async def test_load_slice_sqlite_first_interval_cache_reply_parent_and_author_footer(tmp_path: Path):
    _reset_opencode_cooldown()
    settings = Settings()
    settings.db_path = tmp_path / "scan_test.db"
    settings.opencode_go_api_key = "og-test"
    settings.openrouter_api_key = ""
    db = Database(settings.db_path)
    await db.connect()
    cid = -100777123
    try:
        await db.upsert_chat(cid, "SharysTest", "supergroup")
        await db.update_chat(cid, enabled=1, allow_nsfw=1)
        now = time.time() - 600
        # Parent message from another user (must appear as inline reply parent attributed to Боб, NEVER Цифра!)
        await db.save_message(cid, 500, 20, "Боб", "bob", reply_to_msg_id=None, text="Вот арт с аниме-девочкой", ts=now)
        # 20 messages from Цифра in SQLite (archive floor = 500)
        for i in range(1, 21):
            mid = 500 + i
            rep_id = 500 if i == 5 else None
            txt = "Не ну я бы трахнул ^~^" if i == 5 else f"обычное сообщение {i}"
            await db.save_message(cid, mid, 10, "Греческий Цифра", "oguri_caps", reply_to_msg_id=rep_id, text=txt, ts=now + i * 10)

        tg_fetch_calls = 0

        async def _fake_tg_fetch(**kw):
            nonlocal tg_fetch_calls
            tg_fetch_calls += 1
            return (
                [
                    {
                        "msg_id": 300,
                        "ts": now - 86400,
                        "date_local": "2026-12-09 20:00",
                        "sender_id": 10,
                        "sender_name": "Греческий Цифра",
                        "sender_username": "oguri_caps",
                        "text": "Я сейчас столько сожрал набора",
                        "reply_to_msg_id": None,
                        "media_type": "video_note",
                        "media_kind": "video_note",
                        "media_desc": "",
                        "is_bot": False,
                        "topic_id": 0,
                        "topic_title": "",
                    }
                ],
                "последние",
            )

        async def _fake_dec(state, questions, **kw):
            ans = {}
            for qk, qv in questions.items():
                w_tag = qk.split("_")[0].upper()
                ci = int(qk.split("_c")[1])
                hit = (ci == 0 and "#300" in state and w_tag == "W0") or (ci == 1 and "#505" in state and w_tag == "W0")
                ans[qk] = {"noul": 0.91 if hit else 0.02}
            return {"model": "gpt-6-luna-decision", "answers": ans, "usage": {"input_tokens": 200}}

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=NS(),  # non-None to enable Telegram tail backfill below floor=500
            db=db,
            llm=NS(settings=settings, decision_evaluate=_fake_dec, is_opencode_go_cooled=lambda: False, _decisions_402_until=0.0),
            memory=NS(),
            quotas=NS(),
            sender=NS(),
            art=NS(),
            fish=NS(),
            sandbox=NS(),
            settings=settings,
            chat=chat,
            chat_id=cid,
            msg_id=525,
            sender_id=10,
            sender_name="Греческий Цифра",
            thread_id=0,
        )
        ex = ToolExecutor(ctx)
        ex._resolve_user = AsyncMock(return_value=(10, "Греческий Цифра", "oguri_caps"))
        ex._fetch_tg_history = _fake_tg_fetch

        # 1st call: SQLite (20) + Telegram tail (1, #300) -> cache miss
        out1 = await ex.execute(
            "chat_ant_search",
            {"query": "грехи Цифры", "criteria": ["обжорство", "похоть"], "sender": "Греческий Цифра", "limit": 100},
        )
        assert tg_fetch_calls == 1
        assert "sqlite=20, tg=1, кэш=miss" in out1
        assert "#300" in out1 and "сожрал набора" in out1
        assert "#505" in out1 and "→#500 (Боб: «Вот арт с аниме-девочкой»)" in out1

        # Old TG row #300 MUST NOT have been written into SQLite messages table!
        assert await db.get_message_by_id(cid, 300) is None

        # 2nd call in same turn/TTL with different criteria -> CACHE HIT, 0 Telegram RPCs!
        out2 = await ex.execute(
            "chat_ant_search",
            {"query": "ещё грехи", "criteria": ["лень"], "sender": "Греческий Цифра", "limit": 100},
        )
        assert tg_fetch_calls == 1
        assert "кэш=hit" in out2

        # chat_read_history author footer shows total archive count vs read count
        ex._fetch_tg_history = AsyncMock(
            return_value=(
                [
                    {
                        "msg_id": 520,
                        "ts": now + 200,
                        "date_local": "2026-12-21 10:00",
                        "sender_id": 10,
                        "sender_name": "Греческий Цифра",
                        "sender_username": "oguri_caps",
                        "text": "последнее",
                        "reply_to_msg_id": None,
                        "media_kind": "",
                        "media_desc": "",
                        "is_bot": False,
                        "topic_id": 0,
                        "topic_title": "",
                        "reactions": [],
                    }
                ],
                "последние",
            )
        )
        rh = await ex.execute("chat_read_history", {"mode": "latest", "sender": "Греческий Цифра", "limit": 5})
        assert "У автора в архиве 20 сообщ., прочитано 1." in rh
        assert "chat_ant_search" in rh
    finally:
        await db.close()
        _reset_opencode_cooldown()


@pytest.mark.asyncio
async def test_analysis_job_sender_and_sqlite_first_respecting_erasure(tmp_path: Path):
    db = Database(tmp_path / "aj_sender.sqlite")
    await db.connect()
    cid = -100999888
    try:
        await db.upsert_chat(cid, "JobTest")
        await jobs.write(db, "UPDATE chats SET enabled=1")
        now = time.time() - 500
        # Seed SQLite with two users: Alice (uid=11) and Bob (uid=22)
        for i in range(1, 11):
            await db.save_message(cid, 100 + i, 11, "Алиса", "alice", None, f"алиса {i}", ts=now + i)
            await db.save_message(cid, 200 + i, 22, "Боб", "bob", None, f"боб {i}", ts=now + 100 + i)
        # Erase Alice's messages at or before now + 5
        await jobs.write(db, "INSERT INTO analysis_erasure VALUES(?,?,?)", cid, 11, now + 5)

        tg_iter_called = 0

        class _FailIfTgCalled:
            async def iter_messages(self, *a, **kw):
                nonlocal tg_iter_called
                tg_iter_called += 1
                if False:
                    yield None

        ctx = ToolContext(
            client=_FailIfTgCalled(),
            db=db,
            llm=None,
            memory=None,
            quotas=None,
            sender=None,
            art=None,
            fish=None,
            sandbox=None,
            settings=NS(owner_id=1, db_path=db.path),
            chat=await db.get_chat(cid),
            chat_id=cid,
            msg_id=300,
            sender_id=77,
            sender_name="Автор",
            trigger_text="Разбери Алису",
            jobs_enabled=True,
        )
        res = json.loads(await jobs.command(ctx, {"action": "start", "sender": "Алиса", "limit": 5, "instructions": "оценка"}))
        jid = res["id"]
        assert res["requested"]["sender"] == "Алиса"

        bot = NS(db=db, client=_FailIfTgCalled(), me=NS(id=999))
        # Single collect tick pulls all 5 non-erased Alice messages straight from SQLite (0 Telegram calls!)
        await jobs.collect(bot, (await jobs.rows(db, "SELECT * FROM analysis_jobs WHERE id=?", jid))[0], json.loads((await jobs.rows(db, "SELECT spec FROM analysis_jobs WHERE id=?", jid))[0]["spec"]))
        assert tg_iter_called == 0
        collected = await jobs.rows(db, "SELECT msg_id, sender_id FROM analysis_rows WHERE job_id=? ORDER BY msg_id", jid)
        assert [r["msg_id"] for r in collected] == [106, 107, 108, 109, 110]
        assert all(r["sender_id"] == 11 for r in collected)
    finally:
        await db.close()


def test_schema_budget_preserved():
    assert len(TOOL_SCHEMAS) == 55
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31100
