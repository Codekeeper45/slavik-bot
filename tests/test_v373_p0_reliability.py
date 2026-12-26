"""Regression tests for v37.3 P0 Reliability & Honesty (r25_1, r25_2, r25_3, r25_4)."""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from slavik_bot import llm as llm_mod
from slavik_bot import style_coach
from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.chat_scan import ScanReport
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.harness import begin_call_scratch, end_call_scratch
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.tools import ToolContext, ToolExecutor
from slavik_bot.video_director import run_video_director


def _make_settings(**overrides: Any) -> Settings:
    base = dict(
        custom_llm_base_url="https://custom.test/v1",
        custom_llm_api_key="sk-custom-test",
        custom_llm_models="glm-5.4,glm-5.3-flash,gemini-4-hydrogen,gpt-6.1-terra,deepseek-v4.1-flash-1017",
        cliproxy_base_url="http://127.0.0.1:8317/v1",
        cliproxy_api_key="sk-cliproxy-test",
        opencode_go_api_key="",
        openrouter_api_key="",
    )
    base.update(overrides)
    return Settings(**base)


# ---------------------------------------------------------------------------
# r25_1: Account-level 402 circuit breaker + StyleCoach cooldown & reserve
# ---------------------------------------------------------------------------

def test_r25_1_custom_402_account_breaker_and_fallback(monkeypatch):
    monkeypatch.setattr(llm_mod, "_OPENCODE_429_UNTIL", 0.0)
    client = llm_mod.LLMClient(_make_settings())
    calls: list[tuple[str, str]] = []

    async def fake_http_post(url: str, **kwargs: Any) -> httpx.Response:
        mdl = str((kwargs.get("json") or {}).get("model") or "")
        calls.append((url, mdl))
        req = httpx.Request("POST", url)
        if url.startswith("https://custom.test/v1/"):
            return httpx.Response(402, json={"error": {"message": "Insufficient balance"}}, request=req)
        return httpx.Response(
            200,
            json={
                "model": mdl,
                "choices": [{"message": {"content": "ok from cliproxy"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
            request=req,
        )

    monkeypatch.setattr(client._http, "post", fake_http_post)

    async def _run():
        res = await client.chat_complete(
            [{"role": "user", "content": "hi"}],
            model="custom/gpt-6.1-terra",
            session_key="chat_-1001",
            allow_fallback=True,
        )
        assert res["content"] == "ok from cliproxy"
        assert res["model"] == "gpt-6.1-terra"
        # Account-level 402 must immediately cool ALL sibling custom/* models
        assert client._cooldown_remaining("custom/glm-5.4") > 0
        assert client._cooldown_remaining("custom/gemini-4-hydrogen") > 0
        assert client._cooldown_remaining("custom/deepseek-v4.1-flash-1017") > 0
        # Calling another custom model must NOT hit custom.test again while breaker is open
        prev_custom_calls = sum(1 for u, _ in calls if u.startswith("https://custom.test/v1/"))
        assert prev_custom_calls == 1
        with pytest.raises(llm_mod.DecisionProviderCooldownError):
            await client.chat_complete(
                [{"role": "user", "content": "hi2"}],
                model="custom/glm-5.4",
                allow_fallback=False,
            )
        assert sum(1 for u, _ in calls if u.startswith("https://custom.test/v1/")) == 1

        # Reconfiguring to a different account key cleanly resets breaker state
        client.configure_custom_provider(base_url="https://custom.test/v1", api_key="sk-custom-new")
        assert client._cooldown_remaining("custom/glm-5.4") == 0.0

    asyncio.run(_run())


def test_r25_1_provider_post_race_falls_back_in_chat_complete(monkeypatch):
    monkeypatch.setattr(llm_mod, "_OPENCODE_429_UNTIL", 0.0)
    client = llm_mod.LLMClient(_make_settings())

    async def fake_provider_post(url: str, **kwargs: Any) -> httpx.Response:
        req = httpx.Request("POST", url)
        if url.startswith("https://custom.test/v1/"):
            raise llm_mod.DecisionProviderCooldownError("provider_402")
        return httpx.Response(
            200,
            json={
                "model": "gpt-6.1-terra",
                "choices": [{"message": {"content": "survived race"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            },
            request=req,
        )

    monkeypatch.setattr(client, "_provider_post", fake_provider_post)

    async def _run():
        res = await client.chat_complete(
            [{"role": "user", "content": "ping"}],
            model="custom/gpt-6.1-terra",
            session_key="chat_-1001",
            allow_fallback=True,
        )
        assert res["content"] == "survived race"
        assert res["model"] == "gpt-6.1-terra"

    asyncio.run(_run())


def test_r25_1_style_coach_never_reenables_all_cands_and_uses_reserve(monkeypatch):
    monkeypatch.setattr(llm_mod, "_OPENCODE_429_UNTIL", 0.0)

    # Case 1: All candidates cooled and NO cliproxy reserve -> immediate fail with 0 HTTP calls
    client_no_res = llm_mod.LLMClient(_make_settings(cliproxy_api_key=""))
    client_no_res._mark_model_cooldown("custom/glm-5.4", 402)
    attempted: list[str] = []

    async def fake_chat_fail(*args: Any, **kwargs: Any) -> dict[str, Any]:
        attempted.append(str(kwargs.get("model") or ""))
        raise RuntimeError("should not be called")

    monkeypatch.setattr(client_no_res, "chat_complete", fake_chat_fail)

    async def _run_no_reserve():
        with pytest.raises(RuntimeError, match="all_providers_cooled"):
            await style_coach._call_style_llm(
                client_no_res,
                mdl="custom/glm-5.4",
                sys_msg="sys",
                user_msg="test",
                temperature=0.5,
                max_tokens=120,
                reasoning_effort="none",
                session_key="style_coach",
                timeout=5.0,
            )
        assert attempted == []

    asyncio.run(_run_no_reserve())

    # Case 2: All custom/* cooled by 402, CliProxy reserve available -> skips custom/*, hits gpt-6-luna
    client_res = llm_mod.LLMClient(_make_settings())
    client_res._mark_model_cooldown("custom/glm-5.4", 402)
    attempted_res: list[str] = []

    async def fake_chat_ok(*args: Any, **kwargs: Any) -> dict[str, Any]:
        m = str(kwargs.get("model") or "")
        attempted_res.append(m)
        return {"content": "коротко и сухо", "model": m}

    monkeypatch.setattr(client_res, "chat_complete", fake_chat_ok)

    async def _run_with_reserve():
        out = await style_coach._call_style_llm(
            client_res,
            mdl="custom/glm-5.4",
            sys_msg="sys",
            user_msg="test",
            temperature=0.5,
            max_tokens=120,
            reasoning_effort="none",
            session_key="style_coach",
            timeout=5.0,
        )
        assert attempted_res == ["gpt-6-luna"]
        assert out["content"] == "коротко и сухо"

    asyncio.run(_run_with_reserve())


def test_r25_1_decision_evaluate_uses_cliproxy_reserve_on_outage(monkeypatch):
    monkeypatch.setattr(llm_mod, "_OPENCODE_429_UNTIL", 0.0)
    client = llm_mod.LLMClient(_make_settings())
    client._mark_model_cooldown("custom/jev-1.14", 402)

    async def fake_native(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise llm_mod.DecisionProviderCooldownError("provider_402")

    async def fake_http_post(url: str, **kwargs: Any) -> httpx.Response:
        req = httpx.Request("POST", url)
        assert url.startswith("http://127.0.0.1:8317/v1/chat/completions")
        body = {
            "answers": {
                "warm": {"noul": 0.72},
                "mood": {"probabilities": {"calm": 0.7, "annoyed": 0.3}},
            }
        }
        return httpx.Response(
            200,
            json={
                "model": "gpt-6-luna",
                "choices": [{"message": {"content": json.dumps(body)}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
            request=req,
        )

    monkeypatch.setattr(client, "_native_decision", fake_native)
    monkeypatch.setattr(client._http, "post", fake_http_post)

    async def _run():
        res = await client.decision_evaluate(
            "Привет, как дела?",
            {
                "warm": {"type": "noul", "question": "Is tone warm?"},
                "mood": {"type": "choice", "criteria": {"calm": "calm", "annoyed": "annoyed"}},
            },
            session_key="emotion_v35",
            timeout=8.0,
        )
        assert res["model"] == "gpt-6-luna"
        assert res["answers"]["warm"]["noul"] == pytest.approx(0.72)
        assert res["answers"]["mood"]["probabilities"]["calm"] == pytest.approx(0.7)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# r25_2: Honest chat_ant_search contract & zero fake range-header findings
# ---------------------------------------------------------------------------

def test_r25_2_chat_ant_search_unavailable_marks_not_ok_and_records_no_fake_ids(monkeypatch):
    recorded: list[dict[str, Any]] = []

    def fake_record_finding(ctx: Any, **kwargs: Any) -> None:
        recorded.append(kwargs)

    monkeypatch.setattr("slavik_bot.search_notebook.record_search_finding", fake_record_finding)

    ctx = ToolContext(
        settings=_make_settings(owner_id=1),
        db=SimpleNamespace(),
        llm=SimpleNamespace(),
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=None,
        client=None,
        chat_id=-100123456,
        chat={"chat_id": -100123456, "title": "Test"},
        msg_id=999,
        sender_id=1,
        sender_name="Embro",
    )
    executor = ToolExecutor(ctx)

    # Case A: 0 windows scored -> ok=False, status='unavailable', 0 findings even though text contains #100/#500
    async def fake_ant_unavail(*args: Any, **kwargs: Any) -> ScanReport:
        return ScanReport(
            "[Охват: #100 … #500]\nНи одно окно не проверено (402/429)",
            "unavailable",
            hit_ids=(),
            windows_total=12,
            windows_scored=0,
        )

    monkeypatch.setattr(executor, "_do_chat_ant_search", fake_ant_unavail)

    async def _run():
        out_fail = await executor.execute_outcome(
            "chat_ant_search", {"query": "поиск чего-то"}, call_id="c1"
        )
        assert out_fail.ok is False
        assert out_fail.side_effects.get("status") == "unavailable"
        assert recorded == []

        # Case B: scored ok with exact hit_ids=(234,) -> ONLY 234 recorded, NEVER header #100/#500
        async def fake_ant_ok(*args: Any, **kwargs: Any) -> ScanReport:
            return ScanReport(
                "[Охват: #100 … #500]\n• #234: точное совпадение",
                "complete",
                hit_ids=(234,),
                windows_total=12,
                windows_scored=12,
            )

        monkeypatch.setattr(executor, "_do_chat_ant_search", fake_ant_ok)
        out_ok = await executor.execute_outcome(
            "chat_ant_search", {"query": "поиск чего-то 2"}, call_id="c2"
        )
        assert out_ok.ok is True
        assert out_ok.side_effects.get("status") == "complete"
        assert len(recorded) == 1
        assert recorded[0]["msg_ids"] == [234]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# r25_3: Separated execution vs delivery statuses (video_director & art_bg)
# ---------------------------------------------------------------------------

def test_r25_3_video_director_undelivered_is_never_ok(monkeypatch):
    class _FakeDirectorLLM:
        def __init__(self, reply_text: str) -> None:
            self.reply_text = reply_text

        async def chat_complete(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            return {
                "content": self.reply_text,
                "tool_calls": [],
                "raw_message": {"role": "assistant", "content": self.reply_text},
                "prompt_tokens": 100,
                "cached_tokens": 0,
                "completion_tokens": 30,
                "reasoning_tokens": 0,
            }

    async def _run():
        # Case A: deliver=True, no send_video happened -> ok MUST be False, delivery_status='not_delivered'
        ctx = ToolContext(
            settings=_make_settings(owner_id=10),
            db=SimpleNamespace(),
            llm=_FakeDirectorLLM("Я попытался, но видео не отправил."),
            memory=None,
            quotas=None,
            sender=None,
            art=None,
            fish=None,
            sandbox=None,
            client=None,
            chat_id=-100555,
            chat={"chat_id": -100555, "title": "TestChat"},
            msg_id=42,
            sender_id=10,
            sender_name="User",
        )
        ex = ToolExecutor(ctx)
        scratch, tok = begin_call_scratch()
        try:
            res_txt = await run_video_director(ex, ctx, {"brief": "сделай клип", "deliver": True})
        finally:
            end_call_scratch(tok)
        assert "ВИДЕО НЕ ОТПРАВЛЕНО" in res_txt
        assert scratch.ok is False
        assert scratch.side_effects.get("delivery_status") == "not_delivered"
        assert scratch.side_effects.get("status") == "not_delivered"

        # Case B: deliver=False and clean report -> ok=True, delivery_status='saved_only'
        scratch2, tok2 = begin_call_scratch()
        try:
            await run_video_director(ex, ctx, {"brief": "сохрани в workspace", "deliver": False})
        finally:
            end_call_scratch(tok2)
        assert scratch2.ok is True
        assert scratch2.side_effects.get("delivery_status") == "saved_only"

    asyncio.run(_run())


def test_r25_3_art_pipeline_drain_skips_delivering_and_resume_dedupes(tmp_path):
    async def _run():
        db = Database(tmp_path / "art_r25.db")
        await db.connect()
        try:
            await db.upsert_chat(-100777, "ArtChat", "", "supergroup")
            await db.update_chat(-100777, enabled=1, allow_art=1)
            pipe = ArtPipeline(_make_settings(), db, SimpleNamespace(), SimpleNamespace())

            # Simulate 2 active tasks: 1 still running, 1 already in 'delivering'
            job_run = ArtJob(job_id="j_run", chat_id=-100777, user_id=1, user_name="U", raw_request="cat", status="running", reply_to_msg_id=100)
            job_deliv = ArtJob(job_id="j_deliv", chat_id=-100777, user_id=1, user_name="U", raw_request="dog", status="delivering", reply_to_msg_id=101)
            t1 = asyncio.create_task(asyncio.sleep(10))
            t2 = asyncio.create_task(asyncio.sleep(10))
            pipe._tasks.update({t1, t2})
            pipe._task_specs[t1] = (job_run, {"kind": "art", "chat_id": -100777, "reply_to_msg_id": 100, "raw_request": "cat", "created_at": time.time()})
            pipe._task_specs[t2] = (job_deliv, {"kind": "art", "chat_id": -100777, "reply_to_msg_id": 101, "raw_request": "dog", "created_at": time.time()})

            res = await pipe.drain_active_jobs(timeout=0.02)
            assert res["persisted"] == 1
            saved = json.loads(await db.get_setting("pending_art_jobs", "[]"))
            assert len(saved) == 1
            assert saved[0]["reply_to_msg_id"] == 100

            # Duplicate persisted specs for the same (chat_id, reply_to_msg_id, kind) must resume only ONCE
            dup_specs = [saved[0], dict(saved[0])]
            await db.set_setting("pending_art_jobs", json.dumps(dup_specs))
            spawned: list[int] = []
            pipe.spawn_background_art = lambda **kw: spawned.append(int(kw["reply_to_msg_id"]))  # type: ignore[method-assign]
            resumed = await pipe.resume_interrupted_jobs(SimpleNamespace())
            assert resumed == 1
            assert spawned == [100]
        finally:
            await db.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# r25_4: Per-lesson provenance & atomic SQLite SAVEPOINT rollback in S2
# ---------------------------------------------------------------------------

def test_r25_4_s2_consolidation_per_lesson_provenance_and_atomic_rollback(tmp_path):
    async def _run():
        db = Database(tmp_path / "mem_r25.db")
        await db.connect()
        try:
            class _StubLLM:
                def __init__(self, payload: dict[str, Any]) -> None:
                    self.payload = payload

                async def chat_complete(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                    return {"content": json.dumps(self.payload, ensure_ascii=False)}

            llm = _StubLLM({})
            st = _make_settings()
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            mem = MemoryManager(db, llm, st, memory_engine=eng)

            ids: list[int] = []
            for idx in range(14):
                r = await eng.upsert_memory_item(
                    chat_id=0,
                    family="experience",
                    kind="insight",
                    statement=f"Урок номер {idx + 1}: конкретное наблюдение {idx + 1}",
                    provenance="inferred",
                    authority_tier=int(AuthorityTier.PEER_ASSERTION),
                    salience=6,
                )
                assert r["ok"]
                ids.append(int(r["id"]))

            # 1) Atomic rollback when a batch proposal fails midway (e.g. second lesson duplicates an existing active statement)
            llm.payload = {
                "merged_lessons": [
                    {
                        "source_ids": [ids[0], ids[1]],
                        "episode_type": "insight",
                        "situation": "группа А",
                        "lesson": "Новый чистый объединённый урок А",
                        "salience": 8,
                    },
                    {
                        "source_ids": [ids[2], ids[3]],
                        "episode_type": "insight",
                        "situation": "",
                        # Exact duplicate of ids[5] triggers ValueError inside replace_lessons SAVEPOINT!
                        "lesson": "Урок номер 6: конкретное наблюдение 6",
                        "salience": 8,
                    },
                ]
            }
            res_rb = await mem.consolidate_experiences(chat_id=0)
            assert res_rb["archived"] == 0 and res_rb["merged"] == 0
            # ALL 14 parent lessons MUST remain active after rollback!
            active_after_rb = await eng.list_active_lessons(chat_id=0, include_global=False, limit=30)
            assert {int(x["id"]) for x in active_after_rb} == set(ids)

            # 2) Valid consolidation -> each merged lesson gets ONLY its own source_ids as parent derivations
            llm.payload = {
                "merged_lessons": [
                    {
                        "source_ids": [ids[0], ids[1]],
                        "episode_type": "insight",
                        "situation": "группа А",
                        "lesson": "Принцип А по первым двум урокам",
                        "salience": 8,
                    },
                    {
                        "source_ids": [ids[2], ids[3]],
                        "episode_type": "correction",
                        "situation": "группа Б",
                        "lesson": "Принцип Б по третьему и четвёртому урокам",
                        "salience": 9,
                    },
                ]
            }
            res_ok = await mem.consolidate_experiences(chat_id=0)
            assert res_ok["archived"] == 4 and res_ok["merged"] == 2

            # Verify exact per-lesson derivation edges in memory_item_derivations!
            active_now = await eng.list_active_lessons(chat_id=0, include_global=False, limit=30)
            by_stmt = {x["statement"]: int(x["id"]) for x in active_now}
            id_a = next(v for k, v in by_stmt.items() if "Принцип А" in k)
            id_b = next(v for k, v in by_stmt.items() if "Принцип Б" in k)

            cur_a = await db.conn.execute(
                "SELECT parent_version_id FROM memory_derivations WHERE derived_version_id=? ORDER BY parent_version_id",
                (id_a,),
            )
            cur_b = await db.conn.execute(
                "SELECT parent_version_id FROM memory_derivations WHERE derived_version_id=? ORDER BY parent_version_id",
                (id_b,),
            )
            parents_a = [int(r[0]) for r in await cur_a.fetchall()]
            parents_b = [int(r[0]) for r in await cur_b.fetchall()]
            assert parents_a == sorted([ids[0], ids[1]])
            assert parents_b == sorted([ids[2], ids[3]])
            # Unrelated lessons ids[4], ids[5] must stay active untouched
            assert ids[4] in {int(x["id"]) for x in active_now}
            assert ids[5] in {int(x["id"]) for x in active_now}
        finally:
            await db.close()

    asyncio.run(_run())
