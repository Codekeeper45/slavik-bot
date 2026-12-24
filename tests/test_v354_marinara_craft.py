"""Comprehensive tests for Marinara-Engine v35.4 features + SVG-render fix."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from slavik_bot import marinara_craft as mc
from slavik_bot import persona, style_coach
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine


def test_svg_render_fix_and_spaghetti_anti_echo_rules_within_budget():
    assert "SVG/HTML-картинка" in persona.AUTONOMOUS_SKILLS_RULES
    assert "send_photo" in persona.AUTONOMOUS_SKILLS_RULES
    assert "голый `<svg>`" in persona.AUTONOMOUS_SKILLS_RULES

    cp = style_coach.COACH_PRINCIPLES
    assert "SVG" in cp and "send_photo" in cp
    assert "Выборочная реакция" in cp
    assert "параллелизм" in cp
    assert "не X, а Y" in cp

    p = persona.DEFAULT_PERSONAS[0]
    nsfw_len = len(persona.build_static_system_prompt(persona=p, chat={"allow_nsfw": 1, "allow_stickers": 1}, stickers=[]))
    assert nsfw_len < 15600, f"NSFW static prompt exceeded budget: {nsfw_len}"


def test_logical_day_4am_rollover():
    # 02:30 UTC+5 on 2026-12-24 -> still logical day 2026-12-23
    ts_night = datetime(2026, 12, 24, 2, 30, tzinfo=mc.TZ_LOCAL).timestamp()
    ts_morning = datetime(2026, 12, 24, 4, 5, tzinfo=mc.TZ_LOCAL).timestamp()
    assert mc.logical_day_key(ts_night, rollover_hour=4) == "2026-12-23"
    assert mc.logical_day_key(ts_morning, rollover_hour=4) == "2026-12-24"
    assert mc.logical_week_key("2026-12-24") == "2026-12-21"


@pytest.mark.asyncio
async def test_two_layer_day_week_arcs_drop_resolved_and_render(tmp_path: Path):
    db = Database(tmp_path / "dw.db")
    await db.connect()
    try:
        cid = -100555
        await db.upsert_chat(cid, "Test Arc Chat")
        # Messages on previous week (Mon Dec 14 & Tue Dec 15) + current week (Tue Dec 22)
        day_specs = [
            (datetime(2026, 12, 14, 21, 0, tzinfo=mc.TZ_LOCAL).timestamp(), 1),
            (datetime(2026, 12, 15, 22, 0, tzinfo=mc.TZ_LOCAL).timestamp(), 10),
            (datetime(2026, 12, 22, 20, 0, tzinfo=mc.TZ_LOCAL).timestamp(), 20),
        ]
        for base_ts, base_mid in day_specs:
            for j in range(5):
                await db.save_message(
                    cid, base_mid + j, 101 + (j % 2), "Макс", "max", None,
                    f"Сообщение {base_mid + j} про проект и обещание", ts=base_ts + j * 60,
                )

        calls: list[str] = []

        async def _fake_chat(messages, **kw):
            sys_m = messages[0]["content"]
            calls.append(sys_m[:30])
            if "недельной консолидации" in sys_m:
                return {
                    "content": json.dumps({
                        "key_details": ["Остался незакрытый вопрос про релиз в пятницу"],
                        "summary": "Поздние вечерние созвоны, к концу недели тон стал заметно теплее.",
                    }, ensure_ascii=False)
                }
            return {
                "content": json.dumps({
                    "key_details": ["Макс обещал прислать сборку", "Остался незакрытый вопрос про релиз в пятницу"],
                    "summary": "Спокойный вечерний разговор с лёгким стёбом.",
                }, ensure_ascii=False)
            }

        llm = AsyncMock()
        llm.chat_complete.side_effect = _fake_chat
        now_ts = datetime(2026, 12, 24, 15, 0, tzinfo=mc.TZ_LOCAL).timestamp()
        res = await mc.update_chat_day_week_arcs(db, llm, cid, aux_model="mock/aux", now=now_ts, max_days_back=12)
        assert res["new_days"] == 3
        assert res["new_weeks"] == 1

        blk = await mc.format_day_week_memory_block(db, cid, now=now_ts)
        assert "ДУГА ДНЕЙ И НЕДЕЛИ" in blk
        assert "2026-12-14" in blk
        assert "незакрытый вопрос про релиз" in blk
    finally:
        await db.close()


def test_proactive_intents_backoff_and_lone_reaction_gate():
    plan = {
        "blocks": [
            {"from_hour": 0, "to_hour": 8, "status": "offline", "activity": "сплю"},
            {"from_hour": 8, "to_hour": 10, "status": "idle", "activity": "кофе и завтрак"},
            {"from_hour": 10, "to_hour": 16, "status": "dnd", "activity": "учёба и заказы"},
            {"from_hour": 16, "to_hour": 22, "status": "online", "activity": "свободный вечер"},
            {"from_hour": 22, "to_hour": 24, "status": "online", "activity": "кино перед сном"},
        ]
    }
    assert mc.resolve_proactive_intent(plan, hour=9, quiet_sec=20 * 3600) == "long_absence_check_in"
    assert mc.resolve_proactive_intent(plan, hour=9, quiet_sec=3600, had_unanswered_user_msg=True) == "came_back_online"
    assert mc.resolve_proactive_intent(plan, hour=9, quiet_sec=3600, had_unanswered_user_msg=False) == "good_morning"
    assert mc.resolve_proactive_intent(plan, hour=17, quiet_sec=3600) == "after_busy"
    assert mc.resolve_proactive_intent(plan, hour=23, quiet_sec=3600) == "good_night"

    tracker = mc.ProactivePacingTracker()
    cid = -100777
    t0 = 1_000_000.0
    tracker.record_user_message(cid, t0)

    # Offline never fires; DND requires 3x base (3 * 3600 = 10800s)
    assert tracker.evaluate_gate(cid, block_status="offline", base_quiet_sec=3600, last_msg_ts=t0, now=t0 + 99999)[0] is False
    assert tracker.evaluate_gate(cid, block_status="dnd", base_quiet_sec=3600, last_msg_ts=t0, now=t0 + 7000)[0] is False
    assert tracker.evaluate_gate(cid, block_status="dnd", base_quiet_sec=3600, last_msg_ts=t0, now=t0 + 11000)[0] is True

    # Lone reaction opens 0.34x gate (~1224s) for FIRST ping
    tracker.record_user_reaction(cid, t0 + 100)
    assert tracker.evaluate_gate(cid, block_status="online", base_quiet_sec=3600, last_msg_ts=t0, now=t0 + 500)[0] is False
    ok_r, rsn_r = tracker.evaluate_gate(cid, block_status="online", base_quiet_sec=3600, last_msg_ts=t0, now=t0 + 1400)
    assert ok_r and rsn_r == "user_reaction"

    # Follow-up 1 needs 2x (7200s); lone reaction MUST NOT accelerate follow-ups!
    tracker.record_proactive_sent(cid, "after_busy", t0 + 1400)
    assert tracker.is_intent_on_cooldown(cid, "after_busy", now=t0 + 2000) is True
    tracker.record_user_reaction(cid, t0 + 2000)
    assert tracker.evaluate_gate(cid, block_status="online", base_quiet_sec=3600, last_msg_ts=t0, now=t0 + 6000)[0] is False
    assert tracker.evaluate_gate(cid, block_status="online", base_quiet_sec=3600, last_msg_ts=t0, now=t0 + 1400 + 7300)[0] is True

    # Follow-up 2 needs 4x; after 3 ignored follow-ups -> hard cap!
    tracker.record_proactive_sent(cid, "check_in", t0 + 9000)
    tracker.record_proactive_sent(cid, "check_in", t0 + 25000)
    assert tracker.evaluate_gate(cid, block_status="online", base_quiet_sec=3600, last_msg_ts=t0, now=t0 + 999999)[0] is False

    # User message resets streak cleanly
    tracker.record_user_message(cid, t0 + 1_000_000)
    assert tracker.evaluate_gate(cid, block_status="online", base_quiet_sec=3600, last_msg_ts=t0 + 1_000_000, now=t0 + 1_004_000)[0] is True


def test_lore_sticky_and_cooldown_prevents_broken_record():
    tr = mc.LoreTimingTracker(sticky_turns=2, cooldown_turns=3)
    cid = -100888
    card = {"slug": "self_music", "title": "Музыка", "aliases": "молчат дома, цой", "content": "Слушает Молчат Дома"}

    # Turn 1: fresh hit activates sticky=2
    h1 = tr.apply(cid, [card], trigger_text="что слушаешь?")
    assert [r["slug"] for r in h1] == ["self_music"]

    # Turn 2 & 3: NOT in fresh hits, stays sticky (2 turns)
    h2 = tr.apply(cid, [], trigger_text="круто а еще?")
    assert [r["slug"] for r in h2] == ["self_music"] and h2[0].get("_sticky") is True
    h3 = tr.apply(cid, [], trigger_text="понял")
    assert [r["slug"] for r in h3] == ["self_music"]

    # Turn 4: sticky expired -> cooldown suppresses non-explicit re-hit!
    h4 = tr.apply(cid, [card], trigger_text="как дела вообще")
    assert h4 == []

    # Turn 5: explicit mention breaks cooldown immediately!
    h5 = tr.apply(cid, [card], trigger_text="помнишь Молчат Дома?")
    assert [r["slug"] for r in h5] == ["self_music"]


@pytest.mark.asyncio
async def test_temporal_cross_chat_awareness_strict_privacy(tmp_path: Path):
    db = Database(tmp_path / "aw.db")
    await db.connect()
    try:
        owner_dm = 11111
        private_other_dm = 22222
        group_cid = -100999
        await db.upsert_chat(owner_dm, "Embro DM")
        await db.update_chat(owner_dm, enabled=1)
        await db.upsert_chat(private_other_dm, "Secret Friend DM")
        await db.update_chat(private_other_dm, enabled=1)
        await db.upsert_chat(group_cid, "Тостер Скрипт")
        await db.update_chat(group_cid, enabled=1)

        now_ts = datetime(2026, 12, 24, 17, 0, tzinfo=mc.TZ_LOCAL).timestamp()
        yest_ts = datetime(2026, 12, 23, 21, 0, tzinfo=mc.TZ_LOCAL).timestamp()
        await db.save_message(private_other_dm, 1, 22222, "Friend", "fr", None, "СЕКРЕТ ИЗ ЧУЖОЙ ЛИЧКИ", ts=yest_ts)
        await db.save_message(group_cid, 1, 33333, "Костя", "k", None, "Вчера обсуждали новый выпуск Тостера", ts=yest_ts)

        # Group chats and non-owner DMs NEVER get cross-chat awareness!
        assert await mc.build_safe_cross_chat_awareness(db, group_cid, "что было вчера в чатах?", is_owner_dm=False, now=now_ts) == ""
        assert await mc.build_safe_cross_chat_awareness(db, private_other_dm, "что было вчера в чатах?", is_owner_dm=False, now=now_ts) == ""

        # Owner DM gets group chat burst, NEVER private_other_dm!
        blk = await mc.build_safe_cross_chat_awareness(db, owner_dm, "что вчера было в тостере?", is_owner_dm=True, now=now_ts)
        assert "Тостер Скрипт" in blk
        assert "новый выпуск Тостера" in blk
        assert "СЕКРЕТ ИЗ ЧУЖОЙ ЛИЧКИ" not in blk
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_knowledge_router_and_card_evolution_auditor(tmp_path: Path):
    entries = [
        {"slug": "toster_lore", "title": "ТостерСкрипт", "aliases": "тостер, нейромафия", "content": "Шоу про ИИ-персонажей."},
        {"slug": "bubr_lore", "title": "Бубр", "aliases": "бубр, база", "content": "Ютубер и его чат."},
    ]
    xml = mc.build_lore_catalog_xml(entries)
    assert '<entry id="toster_lore"' in xml
    assert mc.parse_router_slug_ids('```json\n{"entry_ids": ["toster_lore", "hallucinated_slug"]}\n```', {"toster_lore", "bubr_lore"}) == ["toster_lore"]

    llm = AsyncMock()
    llm.chat_complete.return_value = {"content": '{"entry_ids": ["bubr_lore"]}'}
    routed = await mc.route_lore_catalog(llm, entries, query="кто такой бубр?", aux_model="mock/aux")
    assert [r["slug"] for r in routed] == ["bubr_lore"]

    # Card Evolution Auditor: queues pending proposals, NEVER mutates canon until approved!
    db = Database(tmp_path / "ev.db")
    await db.connect()
    try:
        await db.conn.execute(
            """CREATE TABLE IF NOT EXISTS slavik_self_evolution (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scope_chat_id INTEGER DEFAULT 0,
                category TEXT, topic TEXT, statement TEXT,
                evidence_ref TEXT, salience INTEGER DEFAULT 5,
                status TEXT DEFAULT 'active', updated_at REAL DEFAULT 0
            )"""
        )
        await db.conn.execute(
            "INSERT INTO slavik_self_evolution(scope_chat_id, category, topic, statement, evidence_ref, salience, updated_at) "
            "VALUES(0, 'taste', 'ночной кофе', 'Перестал пить растворимый кофе по ночам, заваривает в турке', '#42', 8, ?)",
            (time.time(),),
        )
        await db.conn.commit()

        llm_ev = AsyncMock()
        llm_ev.chat_complete.return_value = {
            "content": json.dumps({
                "proposals": [{
                    "slug": "self_night_coffee",
                    "title": "Ночной кофе",
                    "aliases": "кофе, турка, ночь",
                    "content": "Ночью перестал пить растворимый — заваривает нормальный кофе в турке.",
                    "reason": "Из свежего опыта #42",
                }]
            }, ensure_ascii=False)
        }
        res_scan = await mc.run_card_evolution_auditor(db, llm_ev, aux_model="mock/aux")
        assert res_scan["ok"] and res_scan["added"] == 1
        # Must NOT have written to lore yet!
        assert await db.get_lore("self_night_coffee", raw=True) is None

        pend = await mc.list_evolution_proposals(db, status="pending")
        assert len(pend) == 1
        pid = pend[0]["id"]

        # Approve -> writes to lore with scope='self'!
        res_ok = await mc.resolve_evolution_proposal(db, pid, approve=True)
        assert res_ok["ok"]
        saved = await db.get_lore("self_night_coffee", raw=True)
        assert saved is not None and saved["scope"] == "self"
        assert "турке" in saved["content"]
    finally:
        await db.close()


def test_living_engine_v2_block_status_inference():
    day = LivingEngine._validate_day(
        {
            "vibe": "спокойный ритм",
            "sleep": "лёг в час",
            "wants": ["добить скрипт"],
            "blocks": [
                {"from_hour": 0, "to_hour": 8, "activity": "сплю", "mood": "тихо"},
                {"from_hour": 8, "to_hour": 15, "activity": "учёба и заказы", "mood": "собран"},
                {"from_hour": 15, "to_hour": 24, "activity": "вечерний отдых и игры", "mood": "ровно"},
            ],
            "events": [{"hour": 11, "detail": "пролил кофе на тетрадь"}],
            "arc": {"goal": "собрать мелкий бот", "days": 3, "hour": 14, "step": "пишу парсер", "status": "active"},
        },
        "2026-12-24",
        {},
    )
    assert [b["status"] for b in day["blocks"]] == ["offline", "dnd", "online"]
