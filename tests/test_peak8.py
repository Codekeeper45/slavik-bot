"""Pin the archived voice independently of newer tool protocols and style profiles."""

import hashlib
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

from scripts.replay_history import restore_reactions
from slavik_bot import memory_sources as v
from slavik_bot import persona as p
from slavik_bot import style_coach as sc
from slavik_bot.db import Database
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.tool_domains.dispatch import ToolDispatchMixin
from slavik_bot.turn_context import recall_brief


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def test_peak8_archive_and_persona_scope():
    # Keep the original fingerprint for everything outside the one revised paragraph.
    original = (
        '   - **Догадки по контексту — норма:** '
        'нет прямой цитаты — не пиши «источник прямо не говорит / выдал догадку за факт». '
        'Сделай живой вывод («походу / скорее всего / 1 из 2») или спроси `style_consult` (GLM 5.4).'
    )
    revised, = (line for line in p.SLAVIK_DEEP_PROMPT.splitlines() if "Догадки по контексту" in line)
    assert digest(revised) == "083a4078e2771f893bcdccbb86cc7c1825bdebb0f5dc4c9805385fd9f6070c15"
    assert (
        digest(p.SLAVIK_DEEP_PROMPT.replace(revised, original))
        == "22397f0d4ab793a92e6a9431294215027a3dbe1fca73f558ecd23e54274dcb4f"
    )
    assert (
        digest(p.SLAVIK_SELF_CORE)
        == "1003b45ba60a04cd9012a942a4676a1bfd7c0b9bf89c1129aa7ffbe281016b7d"
    )
    assert "прямо из роли" in sc.format_style_coach_tail_block("идея")
    assert "ЗАПРЕТИ старый гэг" not in sc.DEFAULT_STYLE_COACH_PROMPT
    assert (
        digest(sc.format_style_coach_post_tool_echo("идея"))
        == "8eb01933d8fdf3b1957042c3563c76b9a673d5d377a45ac16f306cefabff102b"
    )
    for nsfw in (0, 1):
        chat = {"chat_id": -10, "allow_nsfw": nsfw}
        sys = p.build_static_system_prompt(p.DEFAULT_PERSONAS[0], chat, [])
        assert sys.startswith(p.SLAVIK_DEEP_PROMPT.strip())
        assert p.AUTONOMOUS_SKILLS_RULES.rstrip() in sys
        assert "### ЖИВАЯ РЕЧЬ" not in sys
        assert ("РЕЖИМ 18+" in sys) == bool(nsfw)
        assert p.build_static_system_prompt(
            {"id": "slavik", "system_prompt": "свой текст"}, chat, []
        ).startswith("свой текст")


def scene():
    return {
        "chat_custom_note": "чаты",
        "self_core": p.SLAVIK_SELF_CORE,
        "self_profile": {"avatar_desc": "аватар"},
        "self_lore": [{"title": "один", "content": "два"}],
        "daily_vibe": "настрой",
        "relationship_brief": "товарищ",
        "golden_replies": [{"text": "помню", "likes": 4}],
        "recent_bot_replies": [
            "процессор и гигабайты",
            "гигабайты исчезли",
            "паёк",
            "паёк",
            "паёк",
        ],
        "summary_row": {"rolling_summary": "сводка", "daily_pulse": "вчера"},
        "matched_lore": [{"title": "игра", "content": "кубики"}],
        "recent_reactions": [
            {
                "msg_id": 45,
                "is_bot": True,
                "text": "встреча",
                "reactions": {"counts": {"😂": 2}},
            }
        ],
        "meme_hits": [{"id": 5, "title": "кот"}],
        "recalled_memory": "вчера",
        "associations_text": "связь",
        "matched_stickers": [{"doc_id": 5, "alt_emoji": "🎯", "description": "цель"}],
        "capabilities_hint": "полёт",
    }


def test_peak8_context_keeps_archive_order_and_reports_repetitions():
    context = sc.build_style_coach_context(**scene())
    assert "Повторяющиеся слова" in context
    assert "НЕ ПОВТОРЯЙ" not in context
    assert context.index("### ЧТО ЗАШЛО") < context.index("### НЕДАВНИЕ РЕПЛИКИ")
    assert context.index("### НЕДАВНИЕ РЕПЛИКИ") < context.index("### ВСПОМНИЛОСЬ")
    assert sc.peak8_recent_replies(
        [{"text": "вне окна"}],
        [
            {"text": "чужая реплика"},
            {"is_bot": True, "text": "моя"},
            {"is_bot": True, "text": "вне окна"},
            {"is_bot": True, "text": "лимит", "media_type": "system_quota_notice"},
        ],
    ) == ["моя", "вне окна"]


async def test_peak8_wire():
    mock = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "идея"}))
    for consult in ("", "вопрос"):
        await sc.generate_style_coach_hint(
            mock,
            chat_id=-10,
            chat_title="Тест",
            sender_name="Саша",
            trigger_text="Привет",
            recent_msgs=[],
            consult_request=consult,
            reply_preview="к" * 440 + "финиш",
            allow_nsfw=True,
        )
        kw = mock.chat_complete.call_args.kwargs
        system, user = [x["content"] for x in kw["messages"]]
        assert system.startswith(sc.DEFAULT_STYLE_COACH_PROMPT)
        assert "продолжение игры" in system and "Встречный вопрос" not in system
        assert "финиш" in user
        assert kw["model"] == "opencode-go/glm-5.3-flash" and kw["max_tokens"] == 700
        assert kw["reasoning_effort"] == "none" and not kw["allow_fallback"]


def test_short_chat_guidance_reaches_both_models_without_editing_content():
    hint = " ".join(["Собеседник объясняет разницу между X и Y."] * 5)
    tail = sc.format_style_coach_tail_block(hint)
    assert hint in tail
    for prompt in (sc.DEFAULT_STYLE_COACH_PROMPT, tail):
        assert sc.CHAT_RHYTHM in prompt
        assert "это не просто X" in prompt and "ты не X" in prompt
        assert "по существу и полностью" in prompt
    assert sc.CHAT_RHYTHM not in sc.format_style_coach_post_tool_echo(hint)
    assert sc.format_style_coach_tail_block("") == ""


def test_historical_reactions_are_scoped_and_before_trigger():
    with sqlite3.connect(":memory:") as d:
        d.execute("create table messages(chat_id,msg_id,reactions_json)")
        d.execute("create table message_reactions(chat_id,msg_id,emoji,ts,is_bot_self)")
        d.executemany("insert into messages values (?,1,'')", [(-5,), (-6,)])
        d.executemany(
            "insert into message_reactions values (?,?,?,?,?)",
            [
                (-5, 1, "a", 9, 0),
                (-5, 1, "b", 10, 0),
                (-5, 1, "a", 8, 1),
                (-6, 1, "a", 8, 0),
            ],
        )
        restore_reactions(d, -5, 10)
        assert d.execute(
            "select reactions_json from messages order by chat_id desc"
        ).fetchall() == [('{"counts": {"a": 1}}',), ("",)]


async def test_scope_time_and_speaker(tmp_path):
    db = Database(tmp_path / "local.db")
    await db.connect()
    try:
        await db.upsert_chat(-55, "Test", "test")
        engine = MemoryEngine(db)
        await engine.ensure_schema()
        await db.save_message(-55, 45, 31, "Вася", "", None, "Ира обещала шахматы")
        await engine.upsert_memory_item(
            chat_id=-55,
            statement="Ира обещала шахматы",
            family="atomic",
            subject_user_id=24,
            speaker_user_id=31,
            source_msg_id=45,
        )
        row = dict(
            await (
                await db.conn.execute(
                    "select * from memory_items where subject_user_id=24"
                )
            ).fetchone()
        )
        result = SimpleNamespace(
            shown_refs=["M-" + str(row["id"])], facts_situations=[row], open_loops=[]
        )
        now = time.time() + 1
        note, ids = await v.origins(db, result, -55, 48, now)
        assert ids == [45] and "автор 31" in note and "о ком 24" in note
        assert "0 д. назад" in recall_brief(result, now=now)
        for cid, mid, ts in [
            (-77, 48, now),
            (-55, 45, now),
            (-55, 48, now - 900),
            (11, 48, now),
        ]:
            assert await v.origins(db, result, cid, mid, ts) == ("", [])
        row["is_federated"] = True
        assert await v.origins(db, result, -55, 48, now) == ("", [])
        row["is_federated"] = False
        result.shown_refs = []
        assert await v.origins(db, result, -55, 48, now) == ("", [])
    finally:
        await db.close()


async def test_consult_keeps_route_and_chat_scope(tmp_path):
    db = Database(tmp_path / "voice.db")
    await db.connect()
    try:
        await db.upsert_chat(-11, "Test", "test")
        await db.set_setting("style_coach_enabled", "1")

        async def complete(**kwargs):
            return {"model": kwargs["model"], "content": "идея"}

        ctx = SimpleNamespace(
            db=db,
            chat_id=-11,
            chat={},
            sender_name="Юра",
            trigger_text="Привет",
            thread_id=0,
            trigger_kind="direct",
            llm=SimpleNamespace(chat_complete=AsyncMock(side_effect=complete)),
            is_owner_verified=False,
            settings=SimpleNamespace(owner_id=1),
        )
        for flag in (1, 0):
            ctx.chat["allow_nsfw"] = flag
            await ToolDispatchMixin._execute_inner(
                SimpleNamespace(ctx=ctx), "style_consult", {"goal": "тон"}
            )
            req = ctx.llm.chat_complete.call_args.kwargs
            assert req["model"] == sc.DEFAULT_STYLE_CONSULT_MODEL
            assert ("18+ / свободный чат" in req["messages"][1]["content"]) == bool(
                flag
            )
    finally:
        await db.close()


def test_interleaved_call_is_distinct_from_current_reply():
    from slavik_bot.turn_context import speaker_context

    recent = [dict(msg_id=mid, sender_id=sid, thread_id=tid)
              for mid, sid, tid in [(18, 1, 5), (19, 2, 5), (20, 3, 5), (21, 3, 9)]]
    text = speaker_context(recent, 2, 22, 5, reply_to_id=18)
    assert "#22 отвечает на #18" in text and "от других участников: #20" in text
    assert "#21" not in text and "тот же автор в этой теме: #19" in text
    assert "#20" not in speaker_context(recent, 2, 22, 5)


def test_fact_focus_survives_a_numbered_director_hint():
    hint = "**Заход 1 (коротко):**\nВниз.\n**Заход 2:**\nВниз, проверяли."
    assert sc.FACT_FOCUS in sc.DEFAULT_STYLE_COACH_PROMPT
    assert sc.FACT_FOCUS in sc.format_style_coach_tail_block(hint)
    echo = sc.format_style_coach_post_tool_echo(hint)
    assert "Вниз." in echo and "Заход 1" not in echo
