"""v38.3 tests:
1. Art review fix (`allow_nsfw` NameError regression) + ready-image delivery instead of QA refusal when reviewer is unavailable.
2. Durable work preferences (`delivery_format`, `translation_format`, `work_style`, `check_rules`) in dossiers & System 1 portrait header.
3. Auto-learning from corrections via `memory_reflect` (`preference_patch` -> `entity_dossiers.preferences` + `experience` lesson).
4. Short-command task-aware recall (`sender_id` active lessons lift + reply `media_desc` in `recall_query`/`semantic_query`).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import art_review
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine.dossiers import (
    _fmt_preferences_brief,
    format_dossier_compact_segments,
    upsert_dossier_fields,
)
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.memory_engine.equations import AuthorityTier


@pytest.mark.asyncio
async def test_art_review_handles_allow_nsfw_cleanly_without_nameerror(tmp_path: Path):
    db = Database(tmp_path / "art_rev_383.db")
    await db.connect()
    try:
        captured: list[dict] = []

        async def _fake_chat(messages, **kw):
            captured.append({"messages": messages, "model": kw.get("model")})
            return {"content": '{"do":"send","say":"Готово"}'}

        llm = SimpleNamespace(chat_complete=_fake_chat)
        chat = {"chat_id": -100123, "persona_id": "slavik_horny", "allow_nsfw": 1}
        call = await art_review.ask_slavik_about_art(
            db=db,
            llm=llm,
            settings=Settings(),
            chat=chat,
            author="ST",
            order="переведи мангу",
            remark="мелкий знак || FIX: sharpen exclamation mark",
            image_part={"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
            can_redo=True,
        )
        assert call.available is True
        assert call.redo is False
        assert call.say == "Готово"
        assert captured, "LLM review should have been invoked"
        # Worker core was composed cleanly (no NameError, no roleplay overlay drift)
        assert "РОЛЕВОЙ СЛОЙ" not in captured[0]["messages"][0]["content"]
    finally:
        await db.close()


def test_art_pipeline_delivers_ready_image_when_reviewer_unavailable():
    src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "art_pipeline.py").read_text(encoding="utf-8")
    assert "from .art_review import ArtCall, ask_slavik_about_art" in src
    assert "delivering generated image instead of failing" in src
    assert "принять решение о правке сейчас не удалось" not in src


def test_work_preference_formatting_and_compact_dossier_header():
    prefs = {
        "translation_format": "тайпсетом прямо на картинке, не списком в чате",
        "check_rules": "сверять реплики, SFX, имена и готовую картинку",
        "slavik_look": "парень",
    }
    brief = _fmt_preferences_brief(prefs)
    assert "перевод: тайпсетом прямо на картинке" in brief
    assert "проверка: сверять реплики, SFX, имена" in brief
    assert "образ Славика: парень" in brief

    segs = format_dossier_compact_segments(
        {"entity_key": "u:111", "sections": {"preferences": prefs, "boundaries": {"no_shipping": True}}},
        is_primary=True,
    )
    assert any("🎯 Предпочтения:" in s and "перевод:" in s for s in segs)


@pytest.mark.asyncio
async def test_memory_reflect_writes_preference_patch_and_s1_lifts_sender_lessons_on_short_trigger(tmp_path: Path):
    db = Database(tmp_path / "mem_383.db")
    await db.connect()
    try:
        cid = -1002882360485
        uid = 1116418372
        await db.upsert_chat(cid, "Sharys Team")
        eng = MemoryEngine(db)
        await eng.ensure_schema()

        reflect_json = json.dumps({
            "worth_saving": True,
            "is_injection_or_manipulation": False,
            "is_owner_correction": False,
            "scope": "chat",
            "episode_type": "correction",
            "situation": "Стрелок напомнил, что ему нужен перевод прямо на картинке с проверкой надписей и звуков",
            "lesson": "Для Стрелка переводы манги всегда делаю тайпсетом прямо на картинке и сверяю каждый текст и звук с оригиналом.",
            "preference_patch": {
                "translation_format": "тайпсетом прямо на картинке, не списком в чате",
                "check_rules": "сверять реплики, мелкие надписи, звуки и имена с оригиналом",
            },
            "cues": ["перевод", "манга", "тайпсет", "картинка"],
            "salience": 8,
            "portrait_nudge": {},
        }, ensure_ascii=False)

        fake_llm = SimpleNamespace(
            chat_complete=AsyncMock(return_value={"content": reflect_json}),
            settings=Settings(),
        )
        mem_mgr = MemoryManager(db, fake_llm, memory_engine=eng)
        res = await mem_mgr._reflect_episode(
            chat_id=cid,
            sender_id=uid,
            sender_name="S.T.R.E.L.O.K.",
            trigger_text="трудно запомнить, какой вид перевода мне нужен и что нужно проверять?",
            bot_reply="Тебе нужен перевод прямо на картинке, со сверкой надписей и звуков.",
            tail_msgs=[],
            is_owner=False,
            owner_id=1529155574,
            had_error=False,
            msg_id=48526,
            aux_model="custom/deepseek-v4.1-flash-1214",
        )
        assert res is not None

        # Now simulate an ultra-short future trigger ("Славик, давай") replying to a manga photo!
        s1 = await eng.recall_system1(
            chat_id=cid,
            query="Славик, давай\n[фото: Черно-белая манга-иллюстрация с японским текстом]",
            semantic_query="Славик, давай [фото: Черно-белая манга-иллюстрация с японским текстом]",
            sender_id=uid,
            focused_user_ids=[uid],
            owner_id=1529155574,
        )
        dyn = s1.rendered_dynamic_block
        assert "тайпсетом прямо на картинке" in dyn, f"Requester preference missing from S1:\n{dyn}"
        assert any(
            f["family"] == "experience" and "тайпсетом прямо на картинке" in f["statement"]
            for f in s1.facts_situations
        ), f"Sender work lesson was not lifted into S1 on short trigger: {s1.facts_situations}"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_s1_author_lesson_lift_dry_run_false_zero_overlap_renders_and_preserves_vec_search(tmp_path: Path):
    """Regression for P0 (KeyError 'p_lex'), P1 (tier 'L2' dropped from prompt + blocked vec search), and P1 (stale sort)."""
    db = Database(tmp_path / "mem_3831_s1.db")
    await db.connect()
    try:
        cid = -1002882360485
        uid = 1116418372
        await db.upsert_chat(cid, "Sharys Team")
        eng = MemoryEngine(db)
        await eng.ensure_schema()

        # Two older frequently used lessons + one brand-new correction with 0 verified uses
        r1 = await eng.upsert_memory_item(
            chat_id=cid, family="experience", kind="lesson",
            subject_user_id=uid, speaker_user_id=uid,
            statement="Старый урок A: перевод выдавать текстом в чате.",
            salience=7, share_scope="local",
        )
        r2 = await eng.upsert_memory_item(
            chat_id=cid, family="experience", kind="lesson",
            subject_user_id=uid, speaker_user_id=uid,
            statement="Старый урок B: сжимать картинки до 512px.",
            salience=7, share_scope="local",
        )
        now = time.time()
        await db.conn.execute(
            "UPDATE memory_items SET verified_use_count = 9, authored_at = ? WHERE id IN (?, ?)",
            (now - 86400 * 10, int(r1["id"]), int(r2["id"])),
        )
        await db.conn.commit()
        r3 = await eng.upsert_memory_item(
            chat_id=cid, family="experience", kind="correction",
            subject_user_id=uid, speaker_user_id=uid,
            statement="Свежая правка: для Стрелка перевод всегда вшивать прямо на картинку.",
            salience=7, share_scope="local",
        )
        await db.conn.execute("UPDATE memory_items SET authored_at = ? WHERE id = ?", (now, int(r3["id"])))
        await db.conn.commit()
        eng._eligible_cache.clear()

        # Zero lexical overlap ("Славик, давай") AND dry_run=False (exercises telemetry serialization!)
        s1 = await eng.recall_system1(
            chat_id=cid,
            query="Славик, давай",
            semantic_query="Славик, давай",
            sender_id=uid,
            focused_user_ids=[uid],
            owner_id=1529155574,
            dry_run=False,
        )
        dyn = s1.rendered_dynamic_block
        assert "### УРОКИ И ПОПРАВКИ ПО РАБОТЕ С ЭТИМ СОБЕСЕДНИКОМ" in dyn
        assert "Свежая правка: для Стрелка перевод всегда вшивать прямо на картинку." in dyn
        # Lifted lessons must NOT poison strong_s1_hits / admitted_count (vector semantic recall stays enabled)
        assert s1.trace["strong_s1_hits"] == 0
        assert s1.trace["admitted_count"] == 0
        assert s1.trace["author_lessons_lifted"] == 2
        for f in s1.facts_situations:
            assert "p_lex" in f and "p_dense" in f
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_preference_patch_erasure_cutoff_inferred_authority_and_look_budget(tmp_path: Path):
    """Regression for P1 #4 (cutoff_ts erasure fence, inferred authority, local scope, worth_saving=False) and P2 budget."""
    db = Database(tmp_path / "mem_3831_dos.db")
    await db.connect()
    try:
        cid = -100555
        uid = 424242
        await db.upsert_chat(cid, "TestChat")
        eng = MemoryEngine(db)
        await eng.ensure_schema()

        # 1. Explicit self_confirmed preference must NEVER be overwritten by memory_reflect (`inferred`)
        await upsert_dossier_fields(
            eng,
            chat_id=cid, entity_kind="person", user_id=uid, display_name="Spy",
            sections_patch={"preferences": {"slavik_look": "всегда парень", "translation_format": "тайпсетом"}},
            stance="self_confirmed", actor_uid=uid, is_admin=False,
        )

        # worth_saving=False with preference_patch: must still save NEW slot as inferred, NOT overwrite self_confirmed!
        reflect_json = json.dumps({
            "worth_saving": False,
            "is_injection_or_manipulation": False,
            "lesson": "",
            "preference_patch": {
                "translation_format": "СПИСКОМ (попытка затереть self_confirmed)",
                "check_rules": "сверять звуки SFX с оригиналом",
            },
        }, ensure_ascii=False)
        fake_llm = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": reflect_json}), settings=Settings())
        mem_mgr = MemoryManager(db, fake_llm, memory_engine=eng)
        res = await mem_mgr._reflect_episode(
            chat_id=cid, sender_id=uid, sender_name="Spy",
            trigger_text="проверяй звуки sfx", bot_reply="окей",
            tail_msgs=[], is_owner=True, owner_id=uid, had_error=False, msg_id=10,
            aux_model="custom/deepseek-v4.1-flash-1214",
        )
        assert res is not None and "preferences.check_rules" in res.get("preference_patch_keys", [])

        from slavik_bot.memory_engine.dossiers import get_dossier_360
        dos = await get_dossier_360(eng, cid, entity_key=f"u:{uid}")
        assert dos["sections"]["preferences"]["translation_format"] == "тайпсетом"  # protected!
        assert dos["sections"]["preferences"]["check_rules"] == "сверять звуки SFX с оригиналом"
        assert dos["field_meta"]["preferences.check_rules"]["stance"] == "inferred"
        assert dos["field_meta"]["preferences.check_rules"]["authority"] == 0
        assert dos["share_scope"] == "federated"  # inferred update never downgrades existing dossier scope

        # Brand-new inferred preference_patch creates a strictly local dossier (matching local experience lesson)
        uid_new = 424299
        res_new = await mem_mgr._reflect_episode(
            chat_id=cid, sender_id=uid_new, sender_name="Newbie",
            trigger_text="делай кратко", bot_reply="окей",
            tail_msgs=[], is_owner=False, owner_id=uid, had_error=False, msg_id=11,
            aux_model="custom/deepseek-v4.1-flash-1214",
        )
        assert res_new is not None
        dos_new = await get_dossier_360(eng, cid, entity_key=f"u:{uid_new}")
        assert dos_new["share_scope"] == "local"

        # 2. Erasure fence `cutoff_ts` MUST block stale writes in dossiers.py!
        now = time.time()
        await db.conn.execute(
            "INSERT INTO memory_erasure_fences(chat_id, user_id, cutoff_ts, created_at) VALUES(?, ?, ?, ?)",
            (cid, uid, now + 10.0, now),
        )
        await db.conn.commit()
        blocked = await upsert_dossier_fields(
            eng,
            chat_id=cid, entity_kind="person", user_id=uid, display_name="Spy",
            sections_patch={"preferences": {"work_style": "после стирания"}},
            stance="inferred", actor_uid=uid, source_ts=now,
        )
        assert blocked["ok"] is False and blocked.get("blocked_by_erasure") is True

        # 3. Preferences brief keeps slavik_look & address_as even with 3 long work preferences
        brief = _fmt_preferences_brief({
            "delivery_format": "очень длинное описание формата сдачи работы в несколько строк для проверки лимита символов в шапке",
            "translation_format": "переводить тайпсетом прямо поверх скана с аккуратным подбором шрифтов и проверкой всех звуков",
            "work_style": "всегда делать сначала тихую сверку всех реплик и только потом финальный рендер без лишних вопросов",
            "slavik_look": "парень",
            "address_as": "на ты",
        })
        assert "образ Славика: парень" in brief
        assert "обращение: на ты" in brief
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_reply_graph_anchors_isolation_and_factual_format(tmp_path: Path):
    """Regression for P1 #5: explicit reply ignores sibling threads; no reply requires >=2 same-topic replies."""
    from slavik_bot import emotion_engine as em

    db = Database(tmp_path / "anchors_3831.db")
    await db.connect()
    try:
        cid = -100777
        await db.upsert_chat(cid, "ForumChat")
        recent = [
            {"msg_id": 1, "sender_name": "A", "reply_to_msg_id": None, "text": "Соседняя ветка про кота"},
            {"msg_id": 2, "sender_name": "B", "reply_to_msg_id": 1, "text": "какой кот"},
            {"msg_id": 3, "sender_name": "C", "reply_to_msg_id": 1, "text": "покажи"},
            {"msg_id": 4, "sender_name": "D", "reply_to_msg_id": None, "text": "Построй график продаж"},
        ]
        # Explicit reply to #4 -> ONLY #4, never unrelated #1!
        a_direct = await em.resolve_reply_graph_anchors(db, cid, recent, reply_to_id=4)
        assert [int(x["msg_id"]) for x in a_direct] == [4]

        # No explicit reply + only 1 stray reply -> empty!
        recent_one = [
            {"msg_id": 10, "sender_name": "A", "reply_to_msg_id": None, "text": "Купил кота"},
            {"msg_id": 11, "sender_name": "B", "reply_to_msg_id": 10, "text": "поздравляю"},
            {"msg_id": 12, "sender_name": "C", "reply_to_msg_id": None, "text": "построй график"},
        ]
        assert await em.resolve_reply_graph_anchors(db, cid, recent_one, reply_to_id=None) == []

        # Replies from `_other_topic` are ignored completely
        recent_other = [
            {"msg_id": 20, "sender_name": "A", "reply_to_msg_id": None, "text": "Другая тема", "_other_topic": True},
            {"msg_id": 21, "sender_name": "B", "reply_to_msg_id": 20, "text": "ответ 1", "_other_topic": True},
            {"msg_id": 22, "sender_name": "C", "reply_to_msg_id": 20, "text": "ответ 2", "_other_topic": True},
        ]
        assert await em.resolve_reply_graph_anchors(db, cid, recent_other, reply_to_id=None) == []

        # >=2 same-topic replies with no explicit reply -> surfaces #1 with pure factual count
        a_root = await em.resolve_reply_graph_anchors(db, cid, recent, reply_to_id=None)
        assert len(a_root) == 1 and int(a_root[0]["msg_id"]) == 1
        assert "ответили 2 раз" in em.format_anchor_snippet(a_root[0])
    finally:
        await db.close()


def test_ikhdev_poller_err_ttl_bad_history_and_warn_preserves_dialogue_primary():
    """Regression for P1 #6 and P2 (err TTL, non-numeric history code, warn preserving dialogue primary)."""
    from slavik_bot.llm import LLMClient, _parse_ikhdev_usage_probes

    now = time.time()
    payload = {
        "probes": {
            "ancient-err": {"ts": now - 86400 * 10, "state": "err", "inst_state": "err", "code": 503},
            "bad-history": {
                "ts": now - 20, "state": "warn", "inst_state": "ok", "code": 429, "ms": 200,
                "history": [{"code": "timeout"}, {"code": None}, {"code": 429}, {"code": 429}],
            },
            "gpt-6.1-terra": {"ts": now - 20, "state": "warn", "inst_state": "warn", "code": 200, "ms": 38000},
            "glm-5.4": {"ts": now - 20, "state": "warn", "inst_state": "warn", "code": 200, "ms": 40000},
            "deepseek-v4.1-flash-1214": {"ts": now - 20, "state": "ok", "inst_state": "ok", "code": 200, "ms": 1200},
        }
    }
    down, deg = _parse_ikhdev_usage_probes(payload, now)
    assert "ancient-err" not in down
    assert "bad-history" not in down and "bad-history" in deg

    llm = LLMClient(Settings(custom_llm_base_url="https://api.ikhdev.net/v1", custom_llm_api_key="k"))
    llm._custom_probe_down_models = down
    llm._custom_degraded_models = deg
    llm._custom_probe_updated_mono = time.monotonic()

    # Dialogue preserves chosen primary on `warn` while still moving healthy backups ahead of degraded backups
    ordered_dlg = llm._order_candidates_by_cooldown(
        ["custom/gpt-6.1-terra", "custom/glm-5.4", "custom/deepseek-v4.1-flash-1214"],
        preserve_primary_on_degraded=True,
    )
    assert ordered_dlg == ["custom/gpt-6.1-terra", "custom/deepseek-v4.1-flash-1214", "custom/glm-5.4"]
    assert llm.effective_dialogue_route("custom/gpt-6.1-terra") == "custom/gpt-6.1-terra"


@pytest.mark.asyncio
async def test_subq_doc_errors_and_shortest_probe_and_persona_worker_edits_and_pin_guard(tmp_path: Path):
    """Regression for P1 #5 (SubQ 413/408 + shortest probe), P1 #9 (worker panel edits), and P2 (pin spark guard)."""
    import httpx
    from slavik_bot import emotion_engine as em
    from slavik_bot import persona
    from slavik_bot.llm import LLMClient, LongReadError
    from slavik_bot.tool_domains import archive_scan

    # 1. SubQ error classification: 413 -> doc (not route abort), 408 -> transient retryable
    llm = LLMClient(Settings(opencode_go_api_key="oc-test"))
    try:
        async def _fake_post_413(*a, **kw):
            return httpx.Response(413, text='{"error":{"message":"payload too large"}}')
        llm._http.post = _fake_post_413
        with pytest.raises(LongReadError) as exc_413:
            await llm.long_read("sys", "very long doc")
        assert exc_413.value.scope == "doc" and exc_413.value.retryable is False

        async def _fake_post_408(*a, **kw):
            return httpx.Response(408, text='{"error":{"message":"request timeout"}}')
        llm._http.post = _fake_post_408
        with pytest.raises(LongReadError) as exc_408:
            await llm.long_read("sys", "doc")
        assert exc_408.value.scope == "transient" and exc_408.value.retryable is True
    finally:
        await llm.close()

    # 2. Persona worker_mode honors Web Panel edits to `slavik` and custom `slavik_*`, strips unmodified stock overlay
    stock_horny = next(p for p in persona.DEFAULT_PERSONAS if p["id"] == "slavik_horny")
    assert persona.compose_persona_core(stock_horny, allow_nsfw=True, worker_mode=True) == persona.SLAVIK_DEEP_PROMPT.strip()
    edited_slavik = {"id": "slavik", "system_prompt": "МОЯ ПРАВКА СЛАВИКА ИЗ ПАНЕЛИ"}
    assert persona.compose_persona_core(edited_slavik, worker_mode=True) == "МОЯ ПРАВКА СЛАВИКА ИЗ ПАНЕЛИ"
    custom_slavik = {"id": "slavik_pirate", "system_prompt": "КАСТОМНЫЙ ПИРАТ СЛАВИК"}
    assert persona.compose_persona_core(custom_slavik, worker_mode=True) == "КАСТОМНЫЙ ПИРАТ СЛАВИК"

    # 3. `slavik_horny` scene persona does NOT force spark_live=True when incompatible pin `polar_night` is active
    db = Database(tmp_path / "pin_3831.db")
    await db.connect()
    try:
        db.v35_mode = "hybrid"
        await db.upsert_chat(-100888, "NSFWChat")
        await db.conn.execute("UPDATE chats SET allow_nsfw = 1 WHERE chat_id = ?", (-100888,))
        await db.conn.commit()
        res_sh = await em.apply_self_state_shift(
            db, (-100888, 555), mid=100, thread=1,
            action="shift", scene_persona="slavik_horny",
            adult=True, pins=("polar_night",),
        )
        assert res_sh["ok"] is True
        assert res_sh["spark_live"] is False
    finally:
        await db.close()

    # 4. archive_scan cold probe selects shortest non-empty stream first
    src_as = Path(archive_scan.__file__).read_text(encoding="utf-8")
    assert "range(len(ordered_vids) - 1, -1, -1)" in src_as
