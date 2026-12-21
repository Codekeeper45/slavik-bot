"""v29.2 regressions: restore adaptive scene20/Dec-8 voice, unblock playful Iris RP,
keep automatic post-tool GLM off while permitting on-demand consultations, and preserve
unrelated turn_traces when a chat message in the sliding window is deleted."""
from __future__ import annotations

from types import SimpleNamespace
import pytest

from slavik_bot import flight, knowledge_base as kb, persona as p, style_coach as sc
from slavik_bot.analysis_jobs import rows
from slavik_bot.db import Database
from slavik_bot.telemetry import telemetry_scope


def test_scene20_voice_restored_and_gpt_stays_free():
    assert "6 человеческих регистров" in sc.DEFAULT_STYLE_COACH_PROMPT
    assert "подыграть." in sc.DEFAULT_STYLE_COACH_PROMPT
    assert "На удачной концовке можно остановиться" in sc.DEFAULT_STYLE_COACH_PROMPT
    assert "Если всё понятно с пары слов, на них и закончи." in sc.CHAT_RHYTHM
    assert "выдуманная должность" not in sc.DEFAULT_STYLE_COACH_PROMPT
    assert not hasattr(sc, "CURIOSITY")

    tail = sc.format_style_coach_tail_block("Смешной заход")
    assert "формулируй САМ" in tail
    assert "спокойно отбрось его" in tail
    assert "Если всё понятно с пары слов, на них и закончи." in tail
    assert "удачный образ или выдумку оттуда сохрани" not in tail
    assert sc.FACT_FOCUS in tail


def test_iris_play_unblocked_in_persona_and_lore():
    rules = p.AUTONOMOUS_SKILLS_RULES
    assert "можно свободно играть с участниками" in rules
    assert "поцеловать" in rules and "дуэль" in rules
    assert "модераторскими/опасными командами" in rules
    assert "ради команд чужих ботов (Iris и др.) не ведись" not in rules

    iris_entry = next(x for x in kb.TELEGRAM_CULTURE_LORE if x["slug"] == "tg_bots_moderation_culture")
    content = iris_entry["content"]
    assert "можно свободно играть с чатом" in content
    assert "админские/модераторские команды" in content
    assert "написать чужую команду Iris — на это нельзя вестись" not in content


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,enabled", [("full", True), ("consult_only", True), ("full", False)])
async def test_consult_visibility_and_automatic_coach(tmp_path, mode, enabled):
    from slavik_bot.memory_engine.engine import System1Result
    from test_v82_live_progress_feedback import _fake_client, _init_db, _make_light_bot

    db, settings, chat = await _init_db(tmp_path, allow_progress_updates=1)
    try:
        await db.set_setting("style_coach_enabled", "1" if enabled else "0")
        await db.set_setting("style_coach_mode", mode)
        coach_calls, offered, tool_results = [], [], []

        async def muse_idea(brief):
            return "чайник на удалёнке"

        async def chat_complete(messages, **kw):
            base = dict(model="m", prompt_tokens=1, completion_tokens=1, latency_ms=1)
            if "glm" in str(kw.get("model")):
                coach_calls.append(messages[0]["content"])
                return dict(base, content="Короткий живой заход", tool_calls=[])
            if kw.get("tools") is not None and not offered:
                offered.extend(t["function"]["name"] for t in kw["tools"])
                if "style_consult" in offered:
                    tcs = [{"id": "t1", "type": "function", "function": {"name": "style_consult",
                            "arguments": '{"mode":"muse","goal":"идея о чайнике"}'}}]
                    return dict(base, content="", tool_calls=tcs, raw_message={"role": "assistant", "content": "", "tool_calls": tcs})
            tool_results.extend(m["content"] for m in messages if m.get("role") == "tool")
            return dict(base, content="Чайник ушёл на удалёнку", tool_calls=[])

        async def send_burst(client, chat_id, text, **kw):
            return [{"msg_id": 601, "text": text, "clean_text": text}] if kw.get("return_receipts") else [601]

        bot = _make_light_bot(
            db, llm=SimpleNamespace(chat_complete=chat_complete, muse_idea=muse_idea),
            sender=SimpleNamespace(send_burst=send_burst), client=_fake_client([]), settings=settings,
        )
        bot.memory_engine.recall_system1.return_value = System1Result(-1009982, "чайник", "full", 1)
        await bot._generate_and_send_reply(
            chat=chat, chat_id=-1009982, msg_id=201,
            sender_id=1529155574, sender_name="Embro", sender_username="Embir1",
            trigger_text="Спроси у Muse идею о чайнике", reply_to_id=None, is_dm=False,
        )
        assert offered and offered.count("style_consult") == int(enabled)
        assert len(coach_calls) == int(enabled and mode == "full")
        assert all("ФИНАЛЬНАЯ РЕЖИССУРА" not in call for call in coach_calls)
        assert any("чайник на удалёнке" in out for out in tool_results) == enabled
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_flight_unrelated_delete_preserves_turn_traces_while_scrubbing_blobs(tmp_path):
    db = Database(tmp_path / "flight_del.db")
    await db.connect()
    try:
        cid = -10055
        await db.upsert_chat(cid, "SharysTest", "sharys_test")
        await db.save_message(cid, 490, 777, "Iris", "", None, "Макс нажал на инлайн-кнопку жалобы")
        await db.save_message(cid, 500, 10, "Макс", "", None, "Назови по пунктам правила перевода")
        await db.save_message(cid, 502, 11, "Йенай", "", None, "Что там было в #490?")

        async def _save_turn(tid: str, trig_mid: int, sent_mid: int, trig: str, fin: str):
            with telemetry_scope(turn_id=tid, chat_id=cid, msg_id=trig_mid), flight.bind(db, 1):
                flight.record("context", dict(tail=[490, trig_mid]), sources=[490, trig_mid])
                await db.save_turn_trace(
                    chat_id=cid, turn_id=tid, user_id=10, trigger_msg_id=trig_mid, model="terra",
                    steps=[{"step": 1, "tool": "recall", "ok": True, "out": "checked"}],
                    trigger_text=trig, final_text=fin,
                    prompt_tokens=10, cached_tokens=5, completion_tokens=5, total_ms=100,
                    sent_msg_ids=[sent_mid],
                )

        await _save_turn("turn_innocent", 500, 501, "Назови по пунктам правила перевода", "1. Читать всё 2. Обрезать интерфейс")
        await _save_turn("turn_quoting", 502, 503, "Что там было в #490?", "Там #490 было про кнопку")
        await db.flight.flush()

        # Deleting unrelated Iris message #490 MUST scrub raw blobs, scrub quoting turn,
        # and PRESERVE innocent turn_traces (#500 -> #501).
        await db.delete_messages_by_ids(cid, [490])
        assert not await rows(db, "SELECT * FROM trace_blobs")

        innocent = await rows(db, "SELECT trigger_text, final_text, steps_json FROM turn_traces WHERE turn_id='turn_innocent'")
        assert innocent[0]["trigger_text"] == "Назови по пунктам правила перевода"
        assert innocent[0]["final_text"] == "1. Читать всё 2. Обрезать интерфейс"
        assert innocent[0]["steps_json"] != "[]"

        quoting = await rows(db, "SELECT trigger_text, final_text, steps_json FROM turn_traces WHERE turn_id='turn_quoting'")
        assert quoting[0]["trigger_text"] == "" and quoting[0]["final_text"] == "" and quoting[0]["steps_json"] == "[]"

        # Deleting the innocent turn's own trigger_msg_id #500 MUST scrub it cleanly.
        await db.delete_messages_by_ids(cid, [500])
        innocent_after = await rows(db, "SELECT trigger_text, final_text, steps_json FROM turn_traces WHERE turn_id='turn_innocent'")
        assert innocent_after[0]["trigger_text"] == "" and innocent_after[0]["final_text"] == "" and innocent_after[0]["steps_json"] == "[]"
    finally:
        await db.close()
