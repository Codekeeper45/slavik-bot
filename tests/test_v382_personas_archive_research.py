"""v38.2 tests: Persona calibration (16x2 budget <= 18500 & KV stability), worker core parity,
SubQ 1.5 + archive_scan fail-fast & truthful status, reply-graph anchors & Appraisal theory mode,
Auto-Advisor monotonic deadline & no all-cooled retry, shift_state CAS ordering & pins/stop/advisor_mode,
and deliver_nsfw_spark_voice factual guard."""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import background_tasks as bt
from slavik_bot import emotion_engine as em
from slavik_bot import persona
from slavik_bot import personality_facets as pf
from slavik_bot import pricing
from slavik_bot import style_coach as sc
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LONG_READ_MODEL, LLMClient, LongReadError
from slavik_bot.tool_domains import archive_scan
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, _failed_envelope


def _worst_stickers(mood_suffix: str = "v1") -> list[dict]:
    return [
        {
            "doc_id": 2000000 + i,
            "emoji": "🔥",
            "description": "Славик сидит с ухмылкой, подмигивает и держит кружку кофе на тёмном фоне",
            "mood_tags": f"весёлый, бодрый, сарказм, мем, тусовка, {mood_suffix}",
            "pack_short": f"slavik_pack_{i % 3}",
            "alt_emoji": "😏",
        }
        for i in range(12)
    ]


def test_all_16_personas_x_2_modes_budget_kv_stability_and_family_catalog():
    assert len(persona.DEFAULT_PERSONAS) == 16
    assert len(persona.STOCK_SLAVIK_PERSONA_IDS) == 16
    assert {"noir_detective", "tech_lead", "radio_host"}.issubset(persona.STOCK_SLAVIK_PERSONA_IDS)

    assert len(TOOL_SCHEMAS) == 56
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 32_500

    st_v1 = _worst_stickers("v1")
    st_v2 = _worst_stickers("vision_updated_different_mood_tags_12345")

    for p in persona.DEFAULT_PERSONAS:
        assert persona.is_slavik_family_persona(p) is True
        for nsfw in (False, True):
            chat = {"chat_id": -1001, "allow_nsfw": int(nsfw), "allow_stickers": 1}
            s1 = persona.build_static_system_prompt(p, chat, st_v1)
            s2 = persona.build_static_system_prompt(p, chat, st_v2)
            assert len(s1) <= 18_500, f"{p['id']} nsfw={nsfw} exceeded 18500: {len(s1)}"
            # KV-cache stability: mutating sticker mood_tags never mutates messages[0]
            assert s1 == s2, f"KV drift on mood_tags for {p['id']}"
            assert persona.SLAVIK_DEEP_PROMPT[:200] in s1
            if nsfw:
                assert "СНЯТО" in s1
                assert "Шлёпнуть ||" in s1

    # Base slavik 18+ without stickers stays below legacy 15600 budget
    base_nsfw = persona.build_static_system_prompt(
        persona.DEFAULT_PERSONAS[0], {"chat_id": 1, "allow_nsfw": 1, "allow_stickers": 1}, []
    )
    assert len(base_nsfw) < 15_600

    # Custom user-authored panel persona stays standalone (never inherits SLAVIK_DEEP_PROMPT)
    custom_p = {"id": "custom_pirate", "name": "Капитан", "system_prompt": "Ты — капитан пиратов."}
    assert persona.is_slavik_family_persona(custom_p) is False
    assert persona.compose_persona_core(custom_p, worker_mode=True) == "Ты — капитан пиратов."


@pytest.mark.asyncio
async def test_bootstrap_defaults_syncs_all_16_stock_and_preserves_custom_edits(tmp_path: Path):
    from slavik_bot.tg_client import SlavikUserbot

    db = Database(tmp_path / "sync_v382.db")
    await db.connect()
    try:
        # Seed legacy stock hashes (like live Kubik DB before v38.2) + 1 manually edited persona
        legacy_noir_prompt = (
            "Ты — Славик в режиме «Нуар-детектив».\n"
            "Тот же острый ироничный характер, но подача в стиле мрачного детектива: лаконичные атмосферные реплики, "
            "метафоры про ночной неон, дымный кофе, допросы, улики и мотивы. При этом отвечаешь по делу и честно помогаешь — "
            "без воды и без штампов ассистента.\n"
        )
        assert hashlib.sha256(legacy_noir_prompt.encode()).hexdigest()[:16] in persona.LEGACY_STOCK_PERSONA_HASHES["noir_detective"]

        await db.upsert_persona("noir_detective", "Нуар", "desc", legacy_noir_prompt, 0, 1, 0.9, 0, voice_id="custom_v1", tts_provider="fish")
        await db.upsert_persona("slavik_raw", "Свой Raw", "desc", "МОЯ РУЧНАЯ ПРАВКА ЭМБРО", 1, 3, 0.9, 0, voice_id="custom_v2", tts_provider="fish")

        bot_stub = SimpleNamespace(db=db, settings=Settings(), quotas=SimpleNamespace(load_tier_specs=AsyncMock()))
        await SlavikUserbot.bootstrap_defaults(bot_stub)

        noir_after = await db.get_persona("noir_detective")
        expected_noir = next(p for p in persona.DEFAULT_PERSONAS if p["id"] == "noir_detective")
        assert noir_after["system_prompt"] == expected_noir["system_prompt"]
        assert noir_after["voice_id"] == "custom_v1"

        raw_after = await db.get_persona("slavik_raw")
        assert raw_after["system_prompt"] == "МОЯ РУЧНАЯ ПРАВКА ЭМБРО"
        assert raw_after["voice_id"] == "custom_v2"
    finally:
        await db.close()


def test_worker_core_parity_across_all_16_personas_and_riddle_rules():
    for p in persona.DEFAULT_PERSONAS:
        wp = bt._build_worker_system_prompt(p, focus="auto", allow_nsfw=False, custom_note="Чат Тостера")
        assert persona.SLAVIK_DEEP_PROMPT[:200] in wp, f"Worker missing Slavik core for {p['id']}"
        assert "матрицу" in wp and "контрпримеры" in wp
        assert "Чат Тостера" in wp
        if p["id"] != "slavik":
            # Roleplay overlay is applied in finalize_completed_work, NOT worker execution
            assert "РОЛЕВОЙ СЛОЙ" not in wp

    # Custom panel persona keeps its own prompt in worker mode too
    custom_wp = bt._build_worker_system_prompt({"id": "my_custom", "system_prompt": "CUSTOM_WORKER_PROMPT"}, focus="auto")
    assert "CUSTOM_WORKER_PROMPT" in custom_wp
    assert persona.SLAVIK_DEEP_PROMPT[:120] not in custom_wp


@pytest.mark.asyncio
async def test_shift_state_cas_ordering_pins_stop_advisor_and_spark_sync(tmp_path: Path):
    # 1. freeze(): pinned polar_night overrides horny_spark -> spark_live MUST be False!
    st_hot = {
        "e": {"horny_spark": 0.72},
        "active": {"horny_spark": 1},
        "r": 0.0,
        "cooldown": [],
    }
    snap_pinned = em.freeze(st_hot, "hybrid", 10, pins=("polar_night",), adult=True, live_spark=True)
    assert dict(snap_pinned.levels) == {"polar_night": 2}
    assert snap_pinned.spark_live is False

    # 2. All 15 stock scene personas fit untruncated in format_scene_persona_tail()
    for p in persona.DEFAULT_PERSONAS:
        if p["id"] == "slavik":
            continue
        tail = em.format_scene_persona_tail(p["id"])
        assert not tail.endswith("…"), f"scene_persona truncated for {p['id']}: {len(tail)} chars"

    # 3. CAS race & state preservation in apply_self_state_shift()
    db = Database(tmp_path / "shift_cas.db")
    await db.connect()
    try:
        db.v35_mode = "hybrid"
        await db.upsert_chat(-100777, "Test18")
        await db.update_chat(-100777, allow_nsfw=1)

        # Turn #22 sets warm + polar_night + scene_persona
        res22 = await em.apply_self_state_shift(
            db, (-100777, 42), mid=22, thread=0,
            action="shift", emotion="warm", scene_persona="slavik_zato",
            adult=True, pins=("polar_night",), appraisal_stop=False, advisor_mode="theory",
        )
        assert res22["ok"] is True and res22["persisted"] is True
        aff22 = res22["affect"]
        assert aff22.advisor_mode == "theory"
        assert "polar_night" in dict(aff22.levels)
        assert "warm" in dict(aff22.levels)

        # Late turn #9 MUST be rejected by CAS without touching DB or RAM scene_personas!
        res9 = await em.apply_self_state_shift(
            db, (-100777, 42), mid=9, thread=0,
            action="shift", emotion="pissed", scene_persona="slavik_raw",
            adult=True,
        )
        assert res9["ok"] is False and res9["error"] == "stale_msg_id"
        sp_now = em.get_active_scene_persona(db, (-100777, 42), 0, adult=True)
        assert sp_now is not None and sp_now["persona_id"] == "slavik_zato"

        # appraisal_stop=True stays enforced on returned TurnAffect
        res23 = await em.apply_self_state_shift(
            db, (-100777, 42), mid=23, thread=0,
            action="shift", emotion="warm", adult=True, appraisal_stop=True,
        )
        assert res23["ok"] is True and res23["affect"].stop is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_subq_savant_15_pricing_and_archive_scan_cold_410_fail_fast(tmp_path: Path, monkeypatch):
    import numpy as np

    assert LONG_READ_MODEL == "subq-savant-1.5"
    assert pricing.DEFAULT_MODEL_PRICING["opencode-go/subq-savant-1.5"]["in"] == 0.10
    assert pricing.DEFAULT_MODEL_PRICING["opencode-go/subq-savant-1.5"]["out"] == 0.50
    assert pricing.infer_subsystem_from_session("advisor_theory_123") == "advisor_theory"

    fake_data = {
        "vids": {f"vid_{i:02d}": {"title": f"Стрим {i}", "date": "20260101"} for i in range(8)},
        "lines": {f"vid_{i:02d}": [(10.0, "Гемини", "Гемини и Дипсик играют в мафию")] for i in range(8)},
        "games": {},
        "coverage": {"videos_total": 8, "videos_done": 8},
    }
    monkeypatch.setattr(archive_scan, "_load", lambda arch, video, date_from, date_to: fake_data)
    fake_arch = SimpleNamespace(_p_meta=[], _p_mat=np.zeros((0, 0), dtype=np.float32))

    calls = 0

    class _Deprecated410LLM:
        async def embed_texts(self, texts):
            return []

        async def long_read(self, system, user, **kw):
            nonlocal calls
            calls += 1
            raise LongReadError(
                "HTTP 410 ModelDeprecated",
                http_status=410,
                provider_code="ModelDeprecated",
                model="subq-savant-1.4-free",
                retryable=False,
                scope="model",
            )

    archive_scan._verified_long_read_model = ""
    archive_scan._running.clear()
    out = await archive_scan.scan(
        fake_arch,
        _Deprecated410LLM(),
        "test query 410",
        queries=[],
        checkpoint=tmp_path / "cp.jsonl",
    )
    assert calls == 1, f"Expected fail-fast after 1 cold probe request, got {calls}"
    assert out["ok"] is False
    assert out["state"] == "failed"
    assert out["coverage"]["videos_read_whole"] == 0
    assert out["coverage"]["videos_failed"] == 1
    assert out["coverage"]["videos_not_started"] == 7
    assert out["error"]["http_status"] == 410
    assert "hint" not in out and "note" not in out
    assert _failed_envelope(json.dumps(out, ensure_ascii=False)) is True


@pytest.mark.asyncio
async def test_reply_graph_anchors_surfaces_riddle_831580_without_direct_reply(tmp_path: Path):
    db = Database(tmp_path / "anchors.db")
    await db.connect()
    try:
        cid = -100999
        await db.upsert_chat(cid, "TosterChat")
        await db.save_message(
            cid, 831580, 111, "Nds", "nds", None,
            "Угадайте что объединяет всех их и только их: Гемини, Дипсик, Грок, Мистраль, Перплексити, Фэйбл",
            media_type="photo",
            media_desc="6 карточек персонажей ИИ на белом фоне",
            ts=time.time() - 300,
        )
        recent = []
        # 18 follow-up messages; several reply to #831580, last one (#831602) has NO direct reply!
        for k in range(1, 19):
            mid = 831580 + k
            rid = 831580 if k in (3, 7, 11) else None
            txt = "может цвета?" if rid else "хз сложно"
            await db.save_message(cid, mid, 200 + k, f"User{k}", f"u{k}", rid, txt, ts=time.time() - 250 + k)
        await db.save_message(cid, 831602, 777, "Embro", "embro", None, "славик давай угадай", ts=time.time())
        recent = await db.get_recent_messages(cid, limit=16)
        # Note: #831580 is OUTSIDE recent[-16:] — must be fetched from SQLite via reply-graph!
        assert all(int(m["msg_id"]) != 831580 for m in recent)
        anchors = await em.resolve_reply_graph_anchors(db, cid, recent, reply_to_id=None)
        assert any(int(a["msg_id"]) == 831580 for a in anchors)
        snip = em.format_anchor_snippet(anchors[0])
        assert "Гемини, Дипсик, Грок, Мистраль, Перплексити, Фэйбл" in snip
        assert "6 карточек персонажей ИИ" in snip

        # Criteria separation: solving a riddle -> theory; inventing -> creative
        adv_crit = em.questions(False)["advisor_mode"]["criteria"]
        assert "угадайка, которую надо решить" in adv_crit["theory"]
        assert "угадайка для других" in adv_crit["creative"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_auto_advisor_no_all_cooled_retry_monotonic_deadline_and_clean_tool_boundary():
    llm = LLMClient(Settings(
        cliproxy_api_key="cp-key",
        google_genai_api_keys=("g-key",),
        custom_llm_base_url="https://custom.test/v1",
        custom_llm_api_key="c-key",
    ))
    try:
        # Cool every single candidate in the advisor chain -> MUST return [] (no silent retry!)
        chain = sc._build_advisor_candidate_chain(
            llm, primary_model="gemini-4-helium", fallback_model="custom/kimi-k3.1-pro", allow_nsfw=False, mode="theory"
        )
        assert len(chain) >= 2
        for m in chain:
            sc._mark_style_model_cooled(llm, m, sec=120.0)
        cooled_chain = sc._build_advisor_candidate_chain(
            llm, primary_model="gemini-4-helium", fallback_model="custom/kimi-k3.1-pro", allow_nsfw=False, mode="theory"
        )
        assert cooled_chain == []

        # Clear cooldowns and verify absolute monotonic deadline across slow failing candidates
        for m in chain:
            sc._clear_style_model_cooled(llm, m)
        seen_timeouts: list[float] = []

        async def _slow_fail(messages, **kw):
            seen_timeouts.append(float(kw.get("timeout") or 0.0))
            await asyncio.sleep(0.18)
            raise RuntimeError("transient_fail")

        llm.chat_complete = _slow_fail
        t0 = time.monotonic()
        res = await sc.generate_multimodal_advisor_advice(
            llm,
            mode="theory",
            chat_id=-1001,
            chat_title="Toster",
            goal="Угадай что объединяет 6 персонажей",
            model="gemini-4-helium",
            fallback_model="custom/kimi-k3.1-pro",
            allow_nsfw=False,
            timeout=0.45,
        )
        elapsed = time.monotonic() - t0
        assert res["ok"] is False
        assert elapsed < 1.2, f"Deadline blew up across candidates: {elapsed:.2f}s"
        assert len(seen_timeouts) >= 2 and seen_timeouts[1] < seen_timeouts[0]
    finally:
        await llm.close()

    # Verify tg_client.py never appends late advisor or style_coach_echo into role="tool"
    tg_src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "tg_client.py").read_text(encoding="utf-8")
    assert 'messages[tool_idxs[-1]]["content"] += _h_late_blk' not in tg_src
    assert 'messages[tool_idxs[-1]]["content"] += style_coach_echo' not in tg_src
    assert "not tctx.advisor_handed_off" in tg_src
    assert '_eff_turn_adv_mode not in ("theory", "world")' in tg_src
    assert "не крути похожие запросы по кругу" not in tg_src
    assert "Факты из выдачи дай коротко и по сути" not in tg_src


def test_emotion_cards_have_work_first_protection_and_synced_catalog():
    assert pf.EMOTIONS["tired_sad"].levels[2] == "Тихо, без маски"
    for cid in ("pissed", "tired_sad", "melancholy", "horny_spark", "raw_edge", "trickster", "philosophical", "polar_night"):
        card = (pf.EMOTIONS | pf.FACETS)[cid]
        cat_key = "tired_real" if cid == "tired_sad" else cid
        assert pf.SLAVIK_FACETS[cat_key]["guide"] == card.guide
        # Work-preserving sentence stands within the first 120 chars (never clipped by freeze's 520 cap)
        head = card.guide[:120].lower()
        assert any(w in head for w in ("факт", "провер", "вопрос", "дело", "доводи", "поиск", "честно")), (
            f"Card {cid} missing work-preserving opening: {card.guide}"
        )
    assert "просят решить" in sc.CONSULT_ONLY_VOICE_ANCHOR


def test_ikhdev_usage_probes_auto_reroute_down_and_degraded_and_art_timeouts():
    from slavik_bot.llm import _parse_ikhdev_usage_probes

    now = time.time()
    sample_usage = {
        "updated": now - 15,
        "probes": {
            "deepseek-v4.1-flash-1017": {"ts": now - 20, "state": "err", "inst_state": "err", "code": 503, "ms": 95},
            "deepseek-v4.1-flash-1214": {"ts": now - 20, "state": "ok", "inst_state": "ok", "code": 200, "ms": 4692},
            "glm-5.3-abliterated": {"ts": now - 20, "state": "warn", "inst_state": "warn", "code": 200, "ms": 36141},
            "gemini-4-helium": {"ts": now - 20, "state": "ok", "inst_state": "ok", "code": 200, "ms": 210},
            "old-stale-model": {"ts": now - 7200, "state": "warn", "inst_state": "warn", "code": 0, "ms": 90000},
            "rate-limited-4x": {
                "ts": now - 20, "state": "warn", "inst_state": "warn", "code": 429, "ms": 300,
                "history": [{"code": 429}, {"code": 429}, {"code": 429}, {"code": 429}],
            },
        },
        "status_group_probes": {
            "paid": {
                "glm-5.4": {"ts": now - 20, "state": "warn", "inst_state": "warn", "code": 0, "ms": 60000, "reason": "probe_deadline"},
            }
        },
    }
    down, deg = _parse_ikhdev_usage_probes(sample_usage, now)
    assert "deepseek-v4.1-flash-1017" in down
    assert "rate-limited-4x" in down
    assert "glm-5.3-abliterated" in deg and "glm-5.4" in deg
    assert "old-stale-model" not in down and "old-stale-model" not in deg
    assert "deepseek-v4.1-flash-1214" not in down and "deepseek-v4.1-flash-1214" not in deg

    llm = LLMClient(Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="test-key",
    ))
    llm._custom_probe_down_models = down
    llm._custom_degraded_models = deg
    llm._custom_probe_updated_mono = time.monotonic()

    # Down model gets >= 90s cooldown; degraded model is pushed behind healthy models automatically
    assert llm._cooldown_remaining("custom/deepseek-v4.1-flash-1017") >= 90.0
    assert llm.is_custom_model_degraded("custom/glm-5.4") is True
    assert llm.is_custom_model_degraded("custom/deepseek-v4.1-flash-1214") is False

    ordered = llm._order_candidates_by_cooldown([
        "custom/deepseek-v4.1-flash-1017",
        "custom/glm-5.4",
        "custom/deepseek-v4.1-flash-1214",
    ])
    assert ordered == ["custom/deepseek-v4.1-flash-1214", "custom/glm-5.4"]

    # Verify art_pipeline Prompt Master and Visual QA both pass explicit timeout caps
    art_src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "art_pipeline.py").read_text(encoding="utf-8")
    assert "pm_timeout = 75.0 if idx_cm < len(cands) - 1 else 105.0" in art_src
    assert "qa_timeout = 65.0 if idx_qm < len(qa_models) - 1 else 90.0" in art_src

