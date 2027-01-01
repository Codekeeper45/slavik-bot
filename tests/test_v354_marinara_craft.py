"""Comprehensive tests for Marinara-Engine v35.4 features + SVG-render fix."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import marinara_craft as mc
from slavik_bot import persona, style_coach
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.memory_engine.evolution import upsert_evolution_entry
from slavik_bot.proactive_scheduler import deliver_due_agenda_item, evaluate_proactive_candidate, run_proactive_sweep_once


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
    assert nsfw_len < 15700, f"NSFW static prompt exceeded budget: {nsfw_len}"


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

    llm = AsyncMock()
    llm.decision_evaluate.return_value = {"answers": {"note_0": {"noul": 0.1}, "note_1": {"noul": 0.97}}}
    routed = await mc.route_lore_catalog(llm, entries, query="кто такой бубр?")
    assert [r["slug"] for r in routed] == ["bubr_lore"]

    # Card Evolution Auditor: queues pending proposals, NEVER mutates canon until approved!
    db = Database(tmp_path / "ev.db")
    await db.connect()
    try:
        # The real store: experience goes through `upsert_evolution_entry` into `memory_items(family='self')`.
        await MemoryEngine(db).ensure_schema()
        assert (await upsert_evolution_entry(
            db, scope_chat_id=0, category="taste", topic="ночной кофе",
            statement="Перестал пить растворимый кофе по ночам, заваривает в турке", evidence_ref="#42", salience=8,
        ))["ok"]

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

        # Approve -> the card is written, indexed and Slavik really finds it in his own lore
        vec = SimpleNamespace(index_items=AsyncMock(return_value=1))
        res_ok = await mc.resolve_evolution_proposal(db, pid, approve=True, vec_mem=vec)
        assert res_ok["ok"] and res_ok["indexed"] == 1
        assert vec.index_items.await_args.args[0][0]["author"] == "self_night_coffee"
        found = await db.search_lore("завари кофе", chat_id=-100, kind="self")
        assert [r["slug"] for r in found] == ["self_night_coffee"] and "турке" in found[0]["content"]
        assert (await mc.resolve_evolution_proposal(db, pid, approve=False))["error"] == "already_approved"
        # The same card is not offered again the next night
        assert (await mc.run_card_evolution_auditor(db, llm_ev, aux_model="mock/aux"))["added"] == 0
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


# --------------------------------------------------------------------------- regressions found in the v35.0-v35.4 review


@pytest.fixture
async def db(tmp_path: Path):
    d = Database(tmp_path / "r.db")
    await d.connect()
    yield d
    await d.close()


def _ts(day: int, hour: int, minute: int = 0) -> float:
    return datetime(2026, 12, day, hour, minute, tzinfo=mc.TZ_LOCAL).timestamp()


def _llm(payload) -> SimpleNamespace:
    return SimpleNamespace(chat_complete=AsyncMock(return_value={"content": json.dumps(payload, ensure_ascii=False)}))


_ARC = {"key_details": ["Макс обещал сборку"], "summary": "Тихий вечер."}


async def test_day_arc_reads_yesterday_even_in_a_busy_chat(db):
    cid = -1001
    await db.conn.executemany(
        "INSERT INTO messages(chat_id, msg_id, sender_id, sender_name, text, ts) VALUES(?,?,?,?,?,?)",
        [(cid, i, 7, "Макс", f"старое {i}", _ts(20, 10) + i) for i in range(1300)]
        + [(cid, 5000 + i, 7, "Макс", f"вчерашнее {i}", _ts(23, 20) + i) for i in range(300)],
    )
    await db.conn.commit()
    llm = _llm(_ARC)
    await mc.update_chat_day_week_arcs(db, llm, cid, aux_model="m", now=_ts(24, 12))
    days, _ = await mc.load_chat_day_week_arcs(db, cid)
    assert days["2026-12-23"]["msg_count"] == 300
    prompt = llm.chat_complete.await_args.args[0][1]["content"]
    assert "вчерашнее 299" in prompt and prompt.index("вчерашнее 298") < prompt.index("вчерашнее 299")


async def test_day_arc_failure_does_not_close_the_week_and_old_weeks_are_not_refolded(db):
    cid = -1002
    for d in (18, 19, 20):
        for i in range(5):
            await db.save_message(cid, d * 10 + i, 7, "Макс", "m", None, f"текст {i}", ts=_ts(d, 20, i))
    old = {k: {"date": k, "summary": "x", "key_details": []} for k in ("2026-10-05", "2026-10-06", "2026-12-18", "2026-12-19")}
    await db.set_setting(f"chat_day_arcs_{cid}", json.dumps(old))
    broken = SimpleNamespace(chat_complete=AsyncMock(side_effect=TimeoutError()))
    res = await mc.update_chat_day_week_arcs(db, broken, cid, aux_model="m", now=_ts(21, 12))
    assert (res["new_days"], res["new_weeks"]) == (0, 0) and broken.chat_complete.await_count == 1  # Sunday only
    llm = _llm(_ARC)
    await mc.update_chat_day_week_arcs(db, llm, cid, aux_model="m", now=_ts(22, 12))
    _, weeks = await mc.load_chat_day_week_arcs(db, cid)
    assert list(weeks) == ["2026-12-14"] and weeks["2026-12-14"]["days"] == 3


async def test_day_week_block_keeps_promises_and_last_week_on_monday(db):
    cid = -1003
    long_kd = [f"Обещание номер {i} " + "я" * 60 for i in range(6)]
    await db.set_setting(f"chat_week_arcs_{cid}", json.dumps({"2026-12-07": {"week": "2026-12-07", "summary": "н" * 300, "key_details": []}}))
    await db.set_setting(f"chat_day_arcs_{cid}", json.dumps({
        "2026-12-20": {"date": "2026-12-20", "summary": "д" * 300, "key_details": long_kd},
    }))
    blk = await mc.format_day_week_memory_block(db, cid, now=_ts(21, 9), max_chars=680)
    assert "Обещание номер 0" in blk and "2026-12-20" in blk
    assert len(blk) < 760


async def test_arcs_are_forgotten_with_the_person_and_with_the_chat(db):
    cid, uid = -1004, 777
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    await db.upsert_chat(cid, "Чат")
    for i in range(6):
        await db.save_message(cid, i + 1, uid if i % 2 else 5, "Лена" if i % 2 else "Макс", "", None, f"фраза {i}", ts=time.time() - 86400 + i)
    for key in ("chat_day_arcs", "chat_week_arcs", "day_week_done"):
        await db.set_setting(f"{key}_{cid}", json.dumps({"2026-12-20": {"summary": "Лена переезжает"}}))
    await eng.forget_user(chat_id=cid, user_id=uid)
    assert await mc.load_chat_day_week_arcs(db, cid) == ({}, {})
    assert await db.get_setting(f"day_week_done_{cid}", "") == ""
    llm = _llm(_ARC)
    await mc.update_chat_day_week_arcs(db, llm, cid, aux_model="m", min_messages_per_day=1)
    assert llm.chat_complete.await_count and all("Лена" not in str(c) for c in llm.chat_complete.await_args_list)
    await db.clear_chat_context(cid)
    assert await mc.load_chat_day_week_arcs(db, cid) == ({}, {})


@pytest.mark.parametrize("activity,mood,status", [
    ("катка, победа и беседа с друзьями", "", "online"),
    ("гуляю в парке", "", "online"),
    ("раскачиваюсь, кофе", "сонно", "idle"),
    ("случайный сериал", "", "online"),
    ("сон", "", "offline"),
    ("две пары и лекция", "", "dnd"),
])
def test_block_status_reads_words_not_substrings(activity, mood, status):
    assert mc.infer_block_status({"from_hour": 10, "to_hour": 14, "activity": activity, "mood": mood}) == status


def _pro_bot(db, **kw):
    return SimpleNamespace(
        db=db, memory_engine=kw.pop("memory_engine", None), _last_proactive={}, proactive_pacing=mc.ProactivePacingTracker(),
        living=kw.pop("living", SimpleNamespace(get_cached_daily_life=lambda: {"topics": ["тема дня"]})), **kw,
    )


async def _pro_chat(db, cid):
    await db.upsert_chat(cid, "Инициатива", "", "supergroup")
    await db.update_chat(cid, enabled=1, allow_context_ai=1, allow_proactive=1)
    return await db.get_chat(cid)


async def test_intent_reaches_delivery_and_backoff_survives_restart(db):
    cid, now = -1005, time.time()
    chat = await _pro_chat(db, cid)
    await db.save_message(cid, 1, 7, "Макс", "", None, "ладно, до завтра", ts=now - 20 * 3600)
    await db.save_message(cid, 2, 1, "Славик", "", None, "давай", is_bot=True, ts=now - 19 * 3600)
    bot = _pro_bot(db)
    bot.memory_engine = SimpleNamespace(archive_slot=AsyncMock(), list_ripe_open_loops=AsyncMock(return_value=[]))
    bot._run_proactive_agenda_turn = AsyncMock(return_value=("живая мысль", False))
    bot.sender = SimpleNamespace(send_burst=AsyncMock(return_value=[55]))
    bot.client, bot._save_bot_message = None, AsyncMock()
    sched = await run_proactive_sweep_once(bot, now=now, bypass_time_gates=True)
    assert sched[0]["intent"] == "long_absence_check_in"
    item = (await db.list_due_agenda(now + 120))[0]
    assert item["intent"] == "long_absence_check_in"
    assert (await deliver_due_agenda_item(bot, item, now=now + 120, hour=14, bypass_time_gates=True))["status"] == "sent"

    reborn = _pro_bot(db)  # a new process: nothing in memory
    assert await evaluate_proactive_candidate(reborn, chat, now=now + 5 * 3600) is None
    st = reborn.proactive_pacing._state(cid)
    assert st.proactive_streak == 1 and reborn.proactive_pacing.is_intent_on_cooldown(cid, "long_absence_check_in")
    # People talked without calling Slavik: that ends the ignored streak, but the chat must be quiet again
    await db.save_message(cid, 60, 7, "Макс", "", None, "о, привет", ts=now + 5 * 3600)
    assert await evaluate_proactive_candidate(reborn, chat, now=now + 7 * 3600) is None
    assert st.proactive_streak == 0
    assert await evaluate_proactive_candidate(reborn, chat, now=now + 8.5 * 3600) is not None


async def test_open_loop_reaches_the_proactive_prompt(db):
    """The source query asked for columns `memory_items` never had, and the error was swallowed."""
    cid = -1006
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    await eng.upsert_memory_item(
        chat_id=cid, family="situation", kind="open_loop", subject_user_id=7, statement="У Макса завтра защита диплома",
        provenance="observed", salience=8, source_msg_id=20, authored_at=time.time() - 86400,
    )
    loop = (await eng.list_ripe_open_loops(cid, min_age_sec=0, max_age_sec=9e6, limit=1))[0]
    import inspect
    from slavik_bot import proactive_scheduler as ps
    src = inspect.getsource(ps.run_proactive_agenda_turn)
    sql = src.split('ro_conn.execute(')[1].split('"""')[1]
    row = dict(await (await db.ro_conn.execute(sql, (cid, loop["id"]))).fetchone())
    assert row["statement"].startswith("У Макса") and row["source_msg_id"] == 20 and row["subject_user_id"] == 7


async def test_v35_day_marks_fallback_generates_and_feeds_the_spark(db, tmp_path):
    cid, now = -1007, time.time()
    chat = await _pro_chat(db, cid)
    await db.save_message(cid, 1, 7, "Макс", "", None, "спать пошёл", ts=now - 5 * 3600)
    await db.upsert_chat(555, "Личка")
    await db.update_chat(555, enabled=1, cross_chat_visible=1)
    await db.upsert_chat(-2000, "Закрытая группа")
    await db.update_chat(-2000, enabled=1, cross_chat_visible=0)
    await db.upsert_chat(-2001, "Открытая группа")
    await db.update_chat(-2001, enabled=1, cross_chat_visible=1)
    for c, text in ((555, "СЕКРЕТ_ЛИЧКИ"), (-2000, "СЕКРЕТ_ГРУППЫ"), (-2001, "открытый фон")):
        await db.set_setting(f"chat_week_arcs_{c}", json.dumps({"2026-12-14": {"week": "2026-12-14", "summary": text}}))
    await db.set_setting("slavik_v35_mode", "coach")
    llm = _llm({
        "vibe": "тихо", "sleep": "ок", "wants": "дорисовать кота",
        "blocks": [{"from_hour": 0, "to_hour": 9, "status": "online", "activity": "а"},
                   {"from_hour": 9, "to_hour": 18, "status": "online", "activity": "б"},
                   {"from_hour": 18, "to_hour": 24, "status": "online", "activity": "в"}],
        "events": [{"hour": 0, "detail": "чайник свистел"}],
        "arc": {"goal": "комикс", "step": "ладонь", "days": 3, "hour": 0, "status": "active"},
    })
    living = LivingEngine(db, llm, tmp_path, "aux")
    living._fetch_daily_real_topics = AsyncMock(return_value=[])
    assert living.get_cached_daily_life()["_is_fallback"] is True
    assert await living.get_spark_seeds() == []  # nothing is made up from the stub day
    day = await living.get_or_generate_daily_life()
    assert "_is_fallback" not in day and day["wants"] == ["дорисовать кота"]
    prompt = str(llm.chat_complete.await_args)
    assert "открытый фон" in prompt and "СЕКРЕТ" not in prompt
    cand = await evaluate_proactive_candidate(_pro_bot(db, living=living), chat, now=now, bypass_pacing=True)
    assert cand["kind"] == "daily_spark" and cand["source_text"] in ("чайник свистел", "комикс: ладонь", "дорисовать кота")
    assert living._fetch_daily_real_topics.await_count == 1
    await db.set_setting("slavik_v35_mode", "off")
    assert living.get_current_block_status(hour=12) == ("online", {})


def test_reference_lore_stays_available_and_idle_or_other_topic_starts_clean():
    card = {"slug": "toster", "title": "Тостер", "aliases": "кот", "content": "шоу"}
    ref = mc.LoreTimingTracker(sticky_turns=2, cooldown_turns=0)
    assert all(ref.apply(-1, [card], trigger_text="а кто там озвучивал?") for _ in range(8))

    tr = mc.LoreTimingTracker(sticky_turns=2, cooldown_turns=5)
    assert tr.apply(-1, [card], now=1000.0) and tr.apply(-1, [], now=1010.0)
    assert tr.apply(-1, [], thread_id=9, now=1011.0) == []       # another forum topic
    assert tr.apply(-1, [], now=1010.0 + 7200) == []             # two hours later
    assert not tr._explicitly_named(card, "человек, который пришёл")
    assert tr._explicitly_named(card, "спроси Тостера")


async def test_yesterday_is_not_crowded_out_by_today(db):
    dm, gid = 11, -1008
    await db.upsert_chat(gid, "Бубр")
    await db.update_chat(gid, enabled=1)
    await db.save_message(gid, 1, 7, "Костя", "", None, "вчерашний спор про монтаж", ts=_ts(23, 21))
    for i in range(40):
        await db.save_message(gid, 100 + i, 7, "Костя", "", None, f"сегодняшнее {i}", ts=_ts(24, 16, i))
    ask = lambda q: mc.build_safe_cross_chat_awareness(db, dm, q, is_owner_dm=True, now=_ts(24, 17))  # noqa: E731
    blk = await ask("что вчера было в чатах?")
    assert "вчерашний спор" in blk and "сегодняшнее" not in blk
    assert "сегодняшнее 39" in await ask("что там в чате?")


async def test_router_skips_bare_calls_and_pauses_after_a_failure():
    entries = [{"slug": f"g{i}", "title": f"g{i}", "content": "x", "scope": "global", "updated_at": i} for i in range(70)]
    entries.append({"slug": "local", "title": "Свой лор", "content": "y", "scope": "chat_-5", "updated_at": 0})
    asked = []

    async def decide(state, questions, **_kw):
        asked.append((state, questions))
        return {"answers": {k: {"noul": 0.9 if any(f'"{s}"' in q["instructions"] for s in ("local", "g0")) else 0.2}
                            for k, q in questions.items()}}

    llm = SimpleNamespace(decision_evaluate=decide)
    assert await mc.route_lore_catalog(llm, entries, query=" ответь") == [] and not asked
    # the note of this chat is inside the catalog, the oldest of 71 notes is not
    assert [e["slug"] for e in await mc.route_lore_catalog(llm, entries, query="кто такой этот")] == ["local"]
    assert len(asked) == 3 and sum(len(q) for _, q in asked) == 60
    bad = SimpleNamespace(decision_evaluate=AsyncMock(side_effect=TimeoutError()))
    for _ in range(3):
        assert await mc.route_lore_catalog(bad, entries, query="кто такой этот") == []
    assert bad.decision_evaluate.await_count == 3, "three parts of one catalog, then a pause"


async def test_auditor_skips_private_experience_and_rejected_cards_and_keeps_embro_decision(db):
    await MemoryEngine(db).ensure_schema()
    for c, title in ((-1009, "Группа"), (4242, "Личка")):
        await db.upsert_chat(c, title)
        await db.update_chat(c, enabled=1)
    await upsert_evolution_entry(db, scope_chat_id=4242, topic="секрет", statement="ЛИЧНОЕ из переписки один на один")
    llm = _llm({"proposals": [{"slug": "tea", "title": "Чай", "aliases": ["чай", "заварка"], "content": "Полюбил крепкий чёрный чай без сахара."}]})
    assert (await mc.run_card_evolution_auditor(db, llm, aux_model="m"))["skipped"] == "no_evolution_rows"
    await upsert_evolution_entry(db, scope_chat_id=-1009, topic="чай", statement="В чате его приучили к чёрному чаю")

    await mc._save_evolution_proposals(db, [{"id": "old", "status": "pending", "slug": "self_x", "title": "X", "content": "старое предложение"}])
    answer = llm.chat_complete.return_value

    async def decide_meanwhile(*a, **k):
        assert "ЛИЧНОЕ" not in str(a) and "приучили" in str(a)
        await mc.resolve_evolution_proposal(db, "old", approve=False)
        return answer

    llm.chat_complete.side_effect = decide_meanwhile
    assert (await mc.run_card_evolution_auditor(db, llm, aux_model="m"))["added"] == 1
    items = {p["slug"]: p for p in await mc.list_evolution_proposals(db)}
    assert items["self_x"]["status"] == "rejected" and items["self_tea"]["aliases"] == "чай, заварка"
    await mc.resolve_evolution_proposal(db, items["self_tea"]["id"], approve=False)
    llm.chat_complete.side_effect = None
    assert (await mc.run_card_evolution_auditor(db, llm, aux_model="m"))["added"] == 0
