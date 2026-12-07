"""v11.1 Codex Audit Acceptance Fixes — Exhaustive Real-DB Regression Suite.

Covers every single P1 & P2 defect reported in the Codex audit of 9f2ef4a..f5c6f46:
- P1-1: `recall(lane='artifact_history', msg_id=...)` schema/prompt/handler alignment, `reply_to_id` lookup,
        strict explicit-link lineage (no 30-min time-proximity bleed across unrelated drawings `#401` vs `#701`),
        and explicit history gap on missing `#777`.
- P1-2: `get_chat_digest` honest fetched vs summarizer-processed coverage on 1,000 messages, no false
        «Полная сводка», and continuation cursor anchored to first uncovered `#msg_id`.
- P1-3: Promise (`unresolved_note`) linked to `agenda_items.source_event_id`, survives failed/unconfirmed
        delivery, closes ONLY on confirmed delivery or deliberate `[SILENT]`; `_is_topic_already_exhausted`
        negation safety («Я ещё не разобрался с переводом») + full episode/author context in proactive turn.
- P1-4: Late in-flight art clarification (`stage_generation_started=True`) executes a real post-render
        `clarification_edit` pass inside `ArtPipeline._run_job`; fresh standalone orders containing words
        like «фон»/«очки» are NEVER hijacked as clarifications.
- P2-5: Association usage 3-tier classification (`cited` / `likely_used` / `lexical_only`); single common
        word overlap («Макс переводит комиксы в школе» vs «Друзья, какие комиксы почитать?») is strictly
        `lexical_only` and NEVER triggers cooldown.
- P2-6: `my_trace` depth raised to 400 and unconfirmed delivery (`sent_msg_ids=[]`, no delivery tool)
        reported as «доставка не подтверждена», never «выполнено».
- P2-7: Cross-topic forum deep-links use target message's own `thread_id` (or omit topic ID if unknown),
        never substituting the current reply's foreign `thread_id`.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.burst_sender import AntiBanSender, render_telegram_html
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.memory_engine.associations import AssociationEngine
from slavik_bot.proactive_scheduler import (
    _is_topic_already_exhausted,
    deliver_due_agenda_item,
    evaluate_proactive_candidate,
    run_proactive_agenda_turn,
    run_proactive_sweep_once,
)
from slavik_bot.tool_domains.chat_history_digest import run_chat_digest
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


async def _make_env(tmp_path: Path, chat_id: int = -100777111):
    db_path = tmp_path / "slavik_v111.db"
    db = Database(db_path)
    await db.connect()
    await db.upsert_chat(chat_id, "Codex Acceptance Lab", "", "supergroup")
    await db.update_chat(
        chat_id,
        enabled=1,
        allow_context_ai=1,
        allow_proactive=1,
        allow_tg_links=1,
        allow_art=1,
        allow_stickers=1,
    )
    settings = Settings(
        telegram_api_id=1,
        telegram_api_hash="h",
        telegram_phone="",
        cliproxy_base_url="http://127.0.0.1:1/v1",
        cliproxy_api_key="k",
        opencode_go_api_key="ok",
        owner_id=1529155574,
        owner_username="Embir1",
        db_path=db_path,
    )
    mem = MemoryEngine(db)
    await mem.ensure_schema()
    return db, settings, mem


# ---------------------------------------------------------------------------
# P1-1: artifact_history schema, reply_to_id, strict lineage, no bleed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_1_artifact_history_schema_reply_id_strict_lineage_and_missing_gap(tmp_path: Path):
    # 1. `recall` schema explicitly exposes `msg_id` while staying within 53 tools / <31,100 chars budget
    assert len(TOOL_SCHEMAS) == 54
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31100
    recall_schema = next(t for t in TOOL_SCHEMAS if (t.get("function") or {}).get("name") == "recall")
    assert "msg_id" in recall_schema["function"]["parameters"]["properties"]

    db, settings, mem = await _make_env(tmp_path)
    cid = -100777111
    try:
        now = time.time() - 60
        # Two completely UNRELATED drawings created 10 seconds apart by different people (#401 comic vs #701 train)
        await db.save_message(cid, 400, 10, "Алиса", "alice", reply_to_msg_id=None, text="Нарисуй комикс про кота", is_bot=False, ts=now)
        await db.save_message(cid, 401, 999, "Славик", "slavik", reply_to_msg_id=400, text="", media_type="photo", media_desc="Комикс 4 панели про кота", is_bot=True, ts=now + 5)
        await db.save_art_generation(
            chat_id=cid, msg_id=401, job_id="j_comic_1", kind="art", model="img-pro", edit_mode=False,
            raw_request="Нарисуй комикс про кота на 4 панели", scene_prompt="4-panel cat comic", ref_notes="Keep text crisp",
            refs=[], participants=["Алиса"], qa_verdict="OK",
        )
        # Revision #402 explicitly linked to #401
        await db.save_message(cid, 402, 999, "Славик", "slavik", reply_to_msg_id=401, text="", media_type="photo", media_desc="Комикс правка", is_bot=True, ts=now + 12)
        await db.save_art_generation(
            chat_id=cid, msg_id=402, job_id="j_comic_2", kind="art", model="img-pro", edit_mode=True,
            raw_request="Поправь реплику в панели 3", scene_prompt="Fix panel 3 text", ref_notes="Preserve panels 1-2",
            refs=[{"kind": "chat_msg", "msg_id": 401}], participants=["Алиса"], qa_verdict="OK",
        )
        # Unrelated drawing #701 (steam train) created right next in time!
        await db.save_message(cid, 700, 20, "Боб", "bob", reply_to_msg_id=None, text="Нарисуй паровоз в горах", is_bot=False, ts=now + 8)
        await db.save_message(cid, 701, 999, "Славик", "slavik", reply_to_msg_id=700, text="", media_type="photo", media_desc="Паровоз в горах", is_bot=True, ts=now + 15)
        await db.save_art_generation(
            chat_id=cid, msg_id=701, job_id="j_train_1", kind="art", model="img-pro", edit_mode=False,
            raw_request="Нарисуй паровоз в горах на закате", scene_prompt="Mountain steam train", ref_notes="",
            refs=[], participants=["Боб"], qa_verdict="OK",
        )

        chat = await db.get_chat(cid)

        def _make_exec(*, reply_to_id: int | None = None) -> ToolExecutor:
            ctx = ToolContext(
                client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
                quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
                sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
                msg_id=750, sender_id=10, sender_name="Алиса", reply_to_id=reply_to_id,
                memory_engine=mem,
            )
            return ToolExecutor(ctx)

        # Case A: explicit msg_id=401 (exact syntax shown in prompt!)
        out_a = await _make_exec().execute("recall", {"lane": "artifact_history", "msg_id": 401})
        assert '"target_msg_id": 401' in out_a
        assert '"msg_id": 401' in out_a and '"msg_id": 402' in out_a
        assert '"msg_id": 701' not in out_a and "паровоз" not in out_a.lower()

        # Case B: query="#401"
        out_b = await _make_exec().execute("recall", {"lane": "artifact_history", "query": "#401"})
        assert '"target_msg_id": 401' in out_b
        assert '"msg_id": 401' in out_b and '"msg_id": 402' in out_b
        assert '"msg_id": 701' not in out_b and "паровоз" not in out_b.lower()

        # Case C: no explicit msg_id/query -> reads ToolContext.reply_to_id=701 (NOT broken reply_to_msg_id!)
        out_c = await _make_exec(reply_to_id=701).execute("recall", {"lane": "artifact_history"})
        assert '"target_msg_id": 701' in out_c
        assert '"msg_id": 701' in out_c and "паровоз" in out_c.lower()
        assert '"msg_id": 401' not in out_c and "комикс" not in out_c.lower()

        # Case D: missing #777 -> explicit gap, ZERO unrelated drawings returned!
        out_d = await _make_exec().execute("recall", {"lane": "artifact_history", "msg_id": 777})
        assert '"target_msg_id": 777' in out_d and '"versions_count": 0' in out_d
        assert '"msg_id": 401' not in out_d and '"msg_id": 701' not in out_d
        assert "паровоз" not in out_d.lower() and "комикс" not in out_d.lower()
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P1-2: get_chat_digest honest coverage on 1,000 messages + accurate cursor
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_2_digest_honest_coverage_1000_msgs_and_first_uncovered_cursor(tmp_path: Path):
    db, settings, _ = await _make_env(tmp_path)
    cid = -100777111
    try:
        base_ts = time.time() - 7200
        # Exact Codex reproduction: 1,000 messages with unique IDs #1..#1000 (~180+ chars each so 6 chunks hold <1000)
        rows_1000 = [
            {
                "msg_id": i,
                "ts": base_ts + i,
                "date_local": f"2026-12-07 10:{(i // 60) % 60:02d}",
                "sender_id": 10 + (i % 5),
                "sender_name": f"Юзер{i % 5}",
                "is_bot": 0,
                "topic_id": 0,
                "topic_title": "",
                "text": f"Сообщение номер {i} с подробным обсуждением архитектуры и тестов Славика " + ("детали " * 24),
            }
            for i in range(1, 1001)
        ]

        seen_by_summarizer: set[int] = set()

        class _TrackingSummarizerLLM:
            async def chat_complete(self, messages, **kw):
                body = messages[0]["content"]
                ids = {int(x) for x in re.findall(r"\[#(\d+)\s", body)}
                seen_by_summarizer.update(ids)
                lo, hi = (min(ids), max(ids)) if ids else (0, 0)
                return {"content": f"Выжимка сообщений #{lo}..#{hi}."}

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=_TrackingSummarizerLLM(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=1001, sender_id=10, sender_name="Алиса",
        )
        ex = ToolExecutor(ctx)

        async def _fake_fetch(*a, **kw):
            return rows_1000, "последние 1000 сообщ."

        ex._fetch_tg_history = _fake_fetch  # type: ignore[method-assign]
        out = await run_chat_digest(ex, period="recent", limit=1000)

        processed_n = len(seen_by_summarizer)
        assert 0 < processed_n < 1000
        first_uncov = max(seen_by_summarizer) + 1
        assert first_uncov <= 1000

        # Must NEVER claim «Полная сводка»! Must report exact fetched vs processed counts!
        assert "полная сводка" not in out.lower()
        assert "частичная сводка" in out.lower()
        assert f"извлечено уникальных=1000" in out
        assert f"реально обработано суммаризатором={processed_n}" in out
        assert f"НЕ вошло в сводку={1000 - processed_n}" in out
        # Continuation cursor must start at first uncovered message (`after_id = first_uncov - 1`), NOT `before_id=1`!
        assert f"after_id={first_uncov - 1}" in out
        assert f"начинается с #{first_uncov}" in out
        assert "before_id=1" not in out
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P1-3: Promise lifecycle (survives failure) + negation-safe exhaustion check
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_3_promise_lifecycle_survives_failed_delivery_and_negation_keeps_topic_open(tmp_path: Path):
    # 1. Exact Codex negation cases MUST return False (topic STILL OPEN)
    assert _is_topic_already_exhausted([{"text": "Я ещё не разобрался с переводом"}], "обещал помочь с переводом") is False
    assert _is_topic_already_exhausted([{"text": "Я ещё не до конца разобрался с переводом"}], "обещал помочь с переводом") is False
    assert _is_topic_already_exhausted([{"text": "Вопрос с переводом пока не закрыт"}], "обещал помочь с переводом") is False
    assert _is_topic_already_exhausted([{"text": "Ты уже разобрался с переводом?"}], "обещал помочь с переводом") is False
    assert _is_topic_already_exhausted([{"text": "С ужином разобрался, пошёл гулять"}], "обещал помочь с переводом") is False
    # Contrastive genuine closure MUST still return True
    assert _is_topic_already_exhausted([{"text": "Сначала не выходило, но потом сам разобрался с переводом"}], "обещал помочь с переводом") is True
    assert _is_topic_already_exhausted([{"text": "Всё, с переводом вопрос закрыт, спасибо"}], "обещал помочь с переводом") is True

    db, settings, mem = await _make_env(tmp_path)
    cid = -100777111
    now = time.time()
    try:
        await db.save_message(cid, 10, 101, "Макс", "max", reply_to_msg_id=None, text="Поможешь с переводом комикса?", is_bot=False, ts=now - 5 * 3600)
        await db.save_message(cid, 11, 101, "Макс", "max", reply_to_msg_id=None, text="Я ещё не разобрался с переводом", is_bot=False, ts=now - 4 * 3600)
        ev = await mem.add_relationship_event(
            chat_id=cid, user_id=101, kind="promise", summary="Обещал помочь Максу с переводом комикса",
            msg_id=10, salience=9, created_at=now - 5 * 3600,
            slavik_action="обещал разобрать сложные реплики",
            human_reaction="ждал помощи",
            unresolved_note="обещал помочь с переводом комикса",
        )
        ev_id = int(ev["id"])

        captured_prompts: list[str] = []
        send_mode = {"fail": True, "empty": False}
        saved_bot_msgs: list[tuple[int, str]] = []

        class _FakeProactiveLLM:
            async def chat_complete(self, messages, **kw):
                captured_prompts.append(messages[-1]["content"])
                return {"content": "Макс, я доделал сложные реплики по переводу, лови разбор!"}

        class _FakeSender:
            async def send_burst(self, *a, **kw):
                if send_mode["fail"]:
                    raise RuntimeError("Telegram temporary disconnect")
                if send_mode["empty"]:
                    return []
                return [901]

        async def _save_bot_msg(chat_id, mid, txt, reply_to=None, thread_id=0):
            saved_bot_msgs.append((mid, txt))

        fake_bot = SimpleNamespace(
            client=None,
            db=db,
            llm=_FakeProactiveLLM(),
            memory=SimpleNamespace(),
            quotas=SimpleNamespace(),
            sender=_FakeSender(),
            art=SimpleNamespace(),
            fish=SimpleNamespace(),
            sandbox=SimpleNamespace(),
            settings=settings,
            media_gate=None,
            vec_mem=None,
            memory_engine=mem,
            ref_engine=None,
            games=None,
            skills_forge=None,
            sticker_pack=None,
            _last_proactive={},
            living=SimpleNamespace(get_cached_daily_life=lambda: {}),
            _send_owner_alert=None,
            _handle_chat_access_error=lambda *a, **kw: None,
            _spawn_bg=lambda coro: coro.close(),
            _clean_final_text=lambda s: s.strip(),
            _save_bot_message=_save_bot_msg,
        )
        fake_bot._run_proactive_agenda_turn = lambda chat, item, is_explicit: run_proactive_agenda_turn(
            fake_bot, chat, item, is_explicit=is_explicit
        )

        # Step A: Evaluate candidate despite "Я ещё не разобрался с переводом" -> MUST find the promise!
        chat = await db.get_chat(cid)
        cand = await evaluate_proactive_candidate(fake_bot, chat, now=now, allow_daily_spark=False)
        assert cand is not None and cand["kind"] == "promised_return" and cand["event_id"] == ev_id

        # Step B: Sweep schedules agenda item linked via source_event_id -> unresolved_note MUST STAY OPEN!
        sched = await run_proactive_sweep_once(fake_bot, now=now, bypass_time_gates=True, allow_daily_spark=False)
        assert len(sched) == 1 and sched[0]["source_event_id"] == ev_id
        assert len(await mem.list_unresolved_relationship_notes(cid)) == 1

        # Second sweep while item is still pending MUST NOT create duplicate agenda item!
        sched2 = await run_proactive_sweep_once(fake_bot, now=now + 10, bypass_time_gates=True, allow_daily_spark=False)
        assert sched2 == []

        # Step C: Delivery fails with exception -> unresolved_note MUST SURVIVE!
        due_items = await db.list_due_agenda(now + 120, limit=5)
        assert len(due_items) == 1 and int(due_items[0]["source_event_id"]) == ev_id
        res_fail = await deliver_due_agenda_item(fake_bot, due_items[0], now=now + 120, hour=14, bypass_time_gates=True)
        assert res_fail["ok"] is False and res_fail["status"] == "failed"
        assert len(await mem.list_unresolved_relationship_notes(cid)) == 1  # Promise NOT lost!

        # Verify model received full original episode, author, and subsequent replies!
        assert captured_prompts
        assert "ИСХОДНЫЙ ЭПИЗОД И АВТОР" in captured_prompts[-1]
        assert "обещал разобрать сложные реплики" in captured_prompts[-1]
        assert "Я ещё не разобрался с переводом" in captured_prompts[-1]

        # Step D: Delivery returns empty sent_ids (unconfirmed) -> MUST ALSO preserve unresolved_note!
        send_mode["fail"] = False
        send_mode["empty"] = True
        await db.mark_agenda_status(int(due_items[0]["id"]), "pending")
        res_empty = await deliver_due_agenda_item(fake_bot, due_items[0], now=now + 130, hour=14, bypass_time_gates=True)
        assert res_empty["ok"] is False and res_empty["status"] == "failed"
        assert len(await mem.list_unresolved_relationship_notes(cid)) == 1  # Still preserved!

        # Step E: Confirmed delivery (`sent_ids=[901]`) -> NOW closes unresolved_note cleanly!
        send_mode["empty"] = False
        await db.mark_agenda_status(int(due_items[0]["id"]), "pending")
        res_ok = await deliver_due_agenda_item(fake_bot, due_items[0], now=now + 140, hour=14, bypass_time_gates=True)
        assert res_ok["ok"] is True and res_ok["status"] == "sent" and res_ok["sent_ids"] == [901]
        assert await mem.list_unresolved_relationship_notes(cid) == []  # Closed ONLY after confirmed delivery!
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P1-4: Late art clarification executes real edit pass + fresh orders not hijacked
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p1_4_late_art_clarification_executes_real_edit_pass_and_no_fresh_order_hijack(tmp_path: Path):
    db, settings, _ = await _make_env(tmp_path)
    cid = -100777111
    try:
        await db.set_setting("visual_qa_enabled", "0")
        gen_calls: list[dict[str, Any]] = []
        sent_files: list[bytes] = []

        class _LateClarLLM:
            async def generate_image(self, prompt, ref_images=None, model="", **kw):
                call_idx = len(gen_calls) + 1
                gen_calls.append({"idx": call_idx, "prompt": prompt, "n_refs": len(ref_images or []), "ref0": (ref_images[0][0] if ref_images else None)})
                if call_idx == 1:
                    # Simulate user sending a LATE clarification right while render #1 is running!
                    res_att = pipe.attach_clarification_to_active_job(
                        cid, "И поменяй фон на ночной город с неоном", user_id=10, target_job_id=job.job_id
                    )
                    assert res_att is not None and res_att["queued_late_edit"] is True
                    return b"BASE_IMAGE_V1", "image/png"
                return b"EDITED_IMAGE_V2_NEON_NIGHT", "image/png"

        class _FakeArtSender:
            async def send_file_safe(self, client, chat_id, bio, **kw):
                sent_files.append(bio.getvalue() if hasattr(bio, "getvalue") else bytes(bio))
                return 808

        pipe = ArtPipeline(db=db, llm=_LateClarLLM(), sender=_FakeArtSender(), settings=settings)
        chat = await db.get_chat(cid)
        job = ArtJob(
            job_id="j_late_exec", chat_id=cid, user_id=10, user_name="Алиса",
            raw_request="Нарисуй рыжего кота в кафе", status="queued", reply_to_msg_id=50,
        )
        pipe.jobs.append(job)

        await pipe._run_job(
            job=job, client=None, chat=chat, reply_to_msg_id=50,
            direct_prompt="Ginger cat in cozy cafe", participant_names=[], include_sender_avatar=False,
            ref_msg_ids=[], ref_media_ids=[], ref_urls=[], extra_ref_paths=[],
            use_prompt_master=False, as_sticker=False, no_refs=True,
        )

        # Must have executed BOTH base render AND real clarification_edit pass using base image as ref #1!
        assert len(gen_calls) == 2
        assert "ночной город с неоном" in gen_calls[1]["prompt"].lower()
        assert gen_calls[1]["ref0"] == b"BASE_IMAGE_V1"
        assert job.late_edit_applied is True
        assert job.applied_clarifications_count == 1
        assert sent_files and sent_files[-1] == b"EDITED_IMAGE_V2_NEON_NIGHT"

        # Part B: Fresh standalone order containing words like «очках» & «фоне» MUST NOT be hijacked!
        active_cat = ArtJob(
            job_id="j_cat_run", chat_id=cid, user_id=10, user_name="Алиса",
            raw_request="Нарисуй рыжего кота в кафе", status="running",
            reply_to_msg_id=60, stage_generation_started=True,
        )
        pipe.jobs.append(active_cat)
        spawned_new: list[str] = []

        def _fake_submit(**kw):
            j_new = ArtJob(job_id="j_penguin_new", chat_id=cid, user_id=10, user_name="Алиса", raw_request=kw["raw_request"])
            spawned_new.append(kw["raw_request"])
            return j_new

        pipe.spawn_background_art = _fake_submit  # type: ignore[method-assign]

        class _FakeQuotas:
            async def check_and_consume(self, *a, **kw):
                return SimpleNamespace(allowed=True, reason="", wait_sec=0)

            async def consume_art(self, *a, **kw):
                return True, ""

        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=_FakeQuotas(), sender=SimpleNamespace(), art=pipe, fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=65, sender_id=10, sender_name="Алиса",
        )
        ex = ToolExecutor(ctx)
        res_fresh = await ex.execute("generate_art", {"prompt": "Нарисуй пингвина в очках на тёмном фоне"})
        assert len(spawned_new) == 1
        assert "пингвина" in spawned_new[0].lower()
        assert "автоматическую доправку" not in res_fresh.lower()
        assert active_cat.pending_clarifications == []
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P2-5: Association 3-tier usage match (single common word -> lexical_only, NO cooldown)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_5_association_usage_tiers_single_word_lexical_only_no_cooldown(tmp_path: Path):
    db, _, mem = await _make_env(tmp_path)
    cid = -100777111
    try:
        r = await mem.upsert_memory_item(
            chat_id=cid, family="atomic", kind="fact", subject_user_id=101,
            statement="Макс переводит комиксы в школе", associative_cues="макс комиксы перевод школа",
            provenance="observed", salience=8, source_msg_id=42,
        )
        mid = int(r["id"])
        assoc = AssociationEngine()
        res = await assoc.surface_associations(
            db, mem, cid, trigger_text="Кстати, какие комиксы почитать?", include_self_lore=False
        )
        assert f"mem:{mid}" in res.surfaced_keys

        # Exact Codex repro: single common 6+ char word «комиксы» -> strictly lexical_only, ZERO cooldown!
        out_lex = assoc.mark_used(cid, res, delivered_text="Друзья, какие комиксы почитать?")
        assert f"mem:{mid}" in out_lex["lexical_only"]
        assert f"mem:{mid}" not in out_lex["actually_used"]
        assert f"mem:{mid}" not in out_lex["cited"]
        assert f"mem:{mid}" not in out_lex["likely_used"]

        # Because it was lexical_only, it MUST NOT be on cooldown!
        res_again = await assoc.surface_associations(
            db, mem, cid, trigger_text="Кстати, какие комиксы почитать?", include_self_lore=False
        )
        assert f"mem:{mid}" in res_again.surfaced_keys

        # Now Slavik genuinely references the memory (>=2 stems: «Макс» + «перевод» + «комиксы») -> likely_used + cooldown!
        out_likely = assoc.mark_used(cid, res_again, delivered_text="Спроси у Макса, он же переводит комиксы")
        assert f"mem:{mid}" in out_likely["likely_used"]
        assert f"mem:{mid}" in out_likely["actually_used"]
        res_cooled = await assoc.surface_associations(
            db, mem, cid, trigger_text="Кстати, какие комиксы почитать?", include_self_lore=False
        )
        assert f"mem:{mid}" not in res_cooled.surfaced_keys

        # Explicit citation tier check (`cited`): M-<id> or opened + overlapping term
        assert AssociationEngine._classify_usage_match(
            "Макс переводит комиксы в школе", f"Помню про это (M-{mid})", key=f"mem:{mid}"
        ) == "cited"
        assert AssociationEngine._classify_usage_match(
            "Макс переводит комиксы в школе", "Какие комиксы?", key=f"mem:{mid}", opened=True
        ) == "cited"
        assert AssociationEngine._classify_usage_match(
            "Макс переводит комиксы в школе", "Какие комиксы?", key=f"mem:{mid}", opened=False
        ) == "lexical_only"
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P2-6: my_trace depth=400 & unconfirmed delivery status (never false «выполнено»)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_6_my_trace_depth_400_and_unconfirmed_delivery_status(tmp_path: Path):
    db, settings, mem = await _make_env(tmp_path)
    cid = -100777111
    try:
        # 1. Older trace (150 turns back) MUST be found inside the 400-trace window!
        await db.save_turn_trace(
            turn_id="t_old_150", chat_id=cid, trigger_msg_id=101,
            trigger_text="Старый вопрос про компилятор", user_id=10, model="gpt-test",
            steps=[{"tool": "chat_search", "ok": True}], prompt_tokens=100, cached_tokens=0,
            completion_tokens=20, total_ms=50, sent_msg_ids=[], error="", suppressed_reason="",
        )
        for i in range(150):
            await db.save_turn_trace(
                turn_id=f"t_fill_{i}", chat_id=cid, trigger_msg_id=200 + i,
                trigger_text=f"Обычный ход {i}", user_id=10, model="gpt-test",
                steps=[], prompt_tokens=50, cached_tokens=0, completion_tokens=10, total_ms=20,
                sent_msg_ids=[1200 + i], error="", suppressed_reason="",
            )
        # 2. Recent trace with empty sent_msg_ids & non-delivery tool -> MUST say «доставка не подтверждена»!
        await db.save_turn_trace(
            turn_id="t_unconf", chat_id=cid, trigger_msg_id=999,
            trigger_text="Проверь курс валют", user_id=10, model="gpt-test",
            steps=[{"tool": "web_search", "ok": True}], prompt_tokens=80, cached_tokens=0,
            completion_tokens=15, total_ms=40, sent_msg_ids=[], error="", suppressed_reason="",
        )

        chat = await db.get_chat(cid)
        ctx = ToolContext(
            client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(),
            quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
            sandbox=SimpleNamespace(), settings=settings, chat=chat, chat_id=cid,
            msg_id=1005, sender_id=10, sender_name="Алиса", memory_engine=mem,
        )
        ex = ToolExecutor(ctx)

        out_unconf = await ex.execute("recall", {"lane": "my_trace", "query": "#999"})
        assert "доставка не подтверждена" in out_unconf.lower()
        assert "итог: выполнено" not in out_unconf.lower()

        out_old = await ex.execute("recall", {"lane": "my_trace", "query": "#101"})
        assert "компилятор" in out_old.lower()
        assert "доставка не подтверждена" in out_old.lower()
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# P2-7: Cross-topic forum deep-links use target message's thread_id, never foreign
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_p2_7_cross_topic_forum_deep_links_use_target_thread_id_never_foreign():
    cid = -100999888
    # Slavik is replying inside forum topic #500, citing:
    # - #111 from ANOTHER topic #77
    # - #222 from root/General topic 0
    # - #333 with UNKNOWN topic (absent from msg_thread_map)
    # - #505 from the SAME topic #500
    tmap = {111: 77, 222: 0, 505: 500}
    html, pm = render_telegram_html(
        "Сравни [оригинал](#111), корень #222, неизвестный #333 и локальный #505",
        chat_id=cid,
        thread_id=500,
        msg_thread_map=tmap,
        allow_tg_links=True,
    )
    assert pm == "html"
    assert 'href="https://t.me/c/999888/77/111"' in html  # target topic #77, NOT #500!
    assert 'href="https://t.me/c/999888/222"' in html     # root message -> NO /500/!
    assert 'href="https://t.me/c/999888/333"' in html     # unknown topic -> omits topic, NEVER /500/!
    assert 'href="https://t.me/c/999888/500/505"' in html # same topic -> keeps /500/!
    assert "/500/111" not in html
    assert "/500/222" not in html
    assert "/500/333" not in html

    # Also verify AntiBanSender.send_burst forwards `msg_thread_map` into Telegram send!
    sent_payloads: list[str] = []

    class _FakeTG:
        async def send_message(self, chat_id, text, **kw):
            sent_payloads.append(text)
            return SimpleNamespace(id=9999)

    sender = AntiBanSender()
    ids = await sender.send_burst(
        _FakeTG(), cid, "Смотри #111 и #333",
        burst_enabled=False, thread_id=500, msg_thread_map={111: 77}, allow_tg_links=True,
    )
    assert ids == [9999]
    assert 'https://t.me/c/999888/77/111' in sent_payloads[0]
    assert 'https://t.me/c/999888/333' in sent_payloads[0]
    assert '/500/111' not in sent_payloads[0]
    assert '/500/333' not in sent_payloads[0]


def test_p2_8_overused_motif_detector_clusters_russian_fleeting_vowels():
    """Caught by live gauntlet E5: «сухпаёк» vs «сухпайком» must cluster into ONE overused motif."""
    from slavik_bot.style_coach import detect_overused_bot_motifs

    motifs = detect_overused_bot_motifs([
        "Ну с таким армейским сухпайком можно и месяц на даче пересидеть",
        "Даже сухпаёк в походе выглядит бодрее этого ужина",
    ])
    assert any("сухпа" in w and cnt == 2 for w, cnt in motifs)

