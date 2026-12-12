"""v14.1 (stage B of review #13): the new voice behind `voice_profile`, on a real Database.

The December voice stays the default; drafts never reach the chat; wins from 18+ chats never reach other chats;
the nightly review only runs when Owner switched it on and keeps no names.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import voice_lab as vl
from slavik_bot.db import Database
from slavik_bot.persona import DEFAULT_PERSONAS, SLAVIK_DEEP_PROMPT, build_static_system_prompt

NSFW_CHAT = -100555
SFW_CHAT = -100777


async def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "voice.db")
    await db.connect()
    await db.upsert_chat(NSFW_CHAT, title="Свои 18+", chat_type="supergroup")
    await db.update_chat(NSFW_CHAT, enabled=1, allow_nsfw=1)
    await db.upsert_chat(SFW_CHAT, title="Обычный", chat_type="supergroup")
    await db.update_chat(SFW_CHAT, enabled=1, allow_nsfw=0)
    return db


def _persona() -> dict:
    return dict(next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik"))


# ---------------------------------------------------------------- switch and prompt
@pytest.mark.asyncio
async def test_owner_command_switches_speech_and_does_not_collide_with_tts_voice(tmp_path):
    """12.12: the switch first sat on /слголос, which the TTS voice handler answers earlier, so it was unreachable."""
    from slavik_bot.commands import CommandHandler

    db = await _db(tmp_path)
    try:
        sent: list[str] = []

        async def _burst(client, chat_id, text, **kw):
            sent.append(text)
            return [{"msg_id": 900 + len(sent), "text": text}]

        fish = SimpleNamespace(available=False, search=AsyncMock(return_value=[]), resolve=AsyncMock(return_value=None))
        ch = CommandHandler(db=db, llm=None, memory=None, quotas=None, sender=SimpleNamespace(send_burst=_burst),
                            art=None, fish=fish, settings=SimpleNamespace(owner_id=1, bot_name="Славик", max_stored_msgs_per_chat=500),
                            started_at=0.0)
        cl = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(id=7, username="slavik")))

        def ev(i: int, text: str) -> SimpleNamespace:
            return SimpleNamespace(id=i, chat_id=SFW_CHAT, raw_text=text, is_reply=False, reply_to=None, message=None, media=None)

        assert await ch.try_handle(cl, ev(1, "/слречь новый здесь"), "/слречь новый здесь", 1, "Owner", False, is_owner=True)
        assert await vl.voice_profile(db, SFW_CHAT) == "new"
        assert await vl.voice_profile(db, NSFW_CHAT) == "dec8"
        assert await ch.try_handle(cl, ev(2, "/слречь сброс здесь"), "/слречь сброс здесь", 1, "Owner", False, is_owner=True)
        assert await vl.voice_profile(db, SFW_CHAT) == "dec8"
        # someone else cannot switch it
        assert await ch.try_handle(cl, ev(3, "/слречь новый"), "/слречь новый", 2, "Вася", False, is_owner=False)
        assert await vl.voice_profile(db, SFW_CHAT) == "dec8"
        # the TTS voice command keeps its meaning and never touches the speech switch
        await ch.try_handle(cl, ev(4, "/слголос новый"), "/слголос новый", 1, "Owner", False, is_owner=True)
        assert str(await db.get_setting("voice_profile", "") or "") == ""
        assert any("Манера речи" in t for t in sent)
        # the nightly experience is switched by the same owner command
        assert await ch.try_handle(cl, ev(5, "/слречь опыт вкл"), "/слречь опыт вкл", 1, "Owner", False, is_owner=True)
        assert str(await db.get_setting("voice_wins_enabled", "0")) == "1"
        assert await ch.try_handle(cl, ev(6, "/слречь опыт выкл"), "/слречь опыт выкл", 1, "Owner", False, is_owner=True)
        assert str(await db.get_setting("voice_wins_enabled", "0")) == "0"
        assert await vl.voice_profile(db, SFW_CHAT) == "dec8"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_december_voice_is_the_default_and_the_switch_is_per_chat(tmp_path):
    db = await _db(tmp_path)
    assert await vl.voice_profile(db, SFW_CHAT) == "dec8"
    await db.set_setting(f"voice_profile_{SFW_CHAT}", "new")
    assert await vl.voice_profile(db, SFW_CHAT) == "new"
    assert await vl.voice_profile(db, NSFW_CHAT) == "dec8"
    await db.set_setting("voice_profile", "new")
    await db.set_setting(f"voice_profile_{NSFW_CHAT}", "dec8")
    assert await vl.voice_profile(db, NSFW_CHAT) == "dec8"
    await db.set_setting("voice_profile", "что-то странное")
    await db.set_setting(f"voice_profile_{NSFW_CHAT}", "")
    assert await vl.voice_profile(db, NSFW_CHAT) == "dec8"
    await db.close()


def test_default_prompt_is_byte_for_byte_the_december_one():
    chat = {"allow_nsfw": 0, "allow_stickers": 1}
    assert build_static_system_prompt(_persona(), chat, []) == build_static_system_prompt(_persona(), chat, [], voice_profile="dec8")
    assert SLAVIK_DEEP_PROMPT.strip() in build_static_system_prompt(_persona(), chat, [])


def test_new_voice_keeps_the_working_rules_and_the_teen_line():
    p = vl.new_voice_prompt()
    for must in ("ТЫ ВНУТРИ РАЗГОВОРА", "Вася, у тебя три дня", "ЭПИСТЕМИЧЕСКОЕ ЯДРО", "Хребет без самооговора",
                 "История чата", "Обещал — делаешь", "ОТНОШЕНИЕ К OWNER", "С подростками и при них без секса и флирта"):
        assert must in p, must
    assert "пошло" not in p.lower()
    built = build_static_system_prompt(_persona(), {"allow_nsfw": 1, "allow_stickers": 1}, [], voice_profile="new")
    assert built.startswith(vl.NEW_VOICE_CORE.strip()[:60])
    assert "РЕЧЕВАЯ ДНК" not in built
    assert len(built) <= 18_500


def test_a_persona_text_owner_wrote_himself_is_never_swapped():
    own = {"id": "slavik", "system_prompt": "Ты Славик, но такой, как написал Owner."}
    built = build_static_system_prompt(own, {"allow_nsfw": 0}, [], voice_profile="new")
    assert built.startswith("Ты Славик, но такой, как написал Owner.")
    assert vl.NEW_VOICE_CORE.strip()[:60] not in built
    mode = {"id": "slavik_critic", "system_prompt": "Ты строгий критик."}
    built_mode = build_static_system_prompt(mode, {"allow_nsfw": 0}, [], voice_profile="new")
    assert "### ПОСТОЯННАЯ СТОРОНА ЛИЧНОСТИ В ЭТОМ ЧАТЕ\nТы строгий критик." in built_mode
    assert built_mode.startswith(vl.NEW_VOICE_CORE.strip()[:60])


# ---------------------------------------------------------------- drafts never leak
@pytest.mark.parametrize(
    "raw, sent",
    [
        ('<черновики>1. Шутка раз\n2. Шутка два</черновики>\n<в чат тон="сухо">Вася, у тебя три дня</в чат>', "Вася, у тебя три дня"),
        ("<черновики>1. Шутка раз\n2. Шутка два</черновики>\nВася, у тебя три дня", "Вася, у тебя три дня"),
        ("<черновики>1. Шутка раз\n2. Шутка два", ""),
        ("<черновики>1. Шутка раз</черновики>", ""),
        ('<в чат тон="игриво">Ну давай, удиви', "Ну давай, удиви"),
        ("Обычный ответ без разметки", "Обычный ответ без разметки"),
        ('<черновики>а</черновики><в чат>[react: 🔥]</в чат>', "[react: 🔥]"),
    ],
)
def test_drafts_never_reach_the_chat(raw, sent):
    out, _tone, _had = vl.split_drafts(raw)
    assert out == sent
    assert "Шутка раз" not in out and "черновики" not in out and "в чат" not in out


def test_the_pick_carries_its_tone():
    assert vl.split_drafts('<черновики>x</черновики><в чат тон="по-доброму">Горжусь</в чат>')[1] == "по-доброму"


def test_thinking_depth_comes_from_the_moment_and_owners_setting_wins():
    assert vl.effort_for_scene("дело", None) == "medium"
    assert vl.effort_for_scene("трёп", None) == "low"
    assert vl.effort_for_scene("", None) == "low"
    assert vl.effort_for_scene("трёп", "high") == "high"
    assert vl.effort_for_scene("трёп", None, step=2, tool_names=["python_repl"]) == "medium"


# ---------------------------------------------------------------- Decision-1 and director
@pytest.mark.asyncio
async def test_scene_question_has_an_option_per_kind_and_failure_is_no_answer():
    crit = vl.SCENE_QUESTION["scene"]["criteria"]
    assert set(crit) == set(vl.SCENES)
    llm = SimpleNamespace(decision_evaluate=AsyncMock(return_value={"answers": {"scene": {"choice": "подкол", "confidence": 0.91}}}))
    assert await vl.classify_scene(llm, "Вася: Славик, ты тупой") == ("подкол", 0.91)
    llm.decision_evaluate = AsyncMock(side_effect=RuntimeError("400"))
    assert await vl.classify_scene(llm, "x") == ("", 0.0)
    llm.decision_evaluate = AsyncMock(return_value={"answers": {"scene": {"choice": "непонятно"}}})
    assert await vl.classify_scene(llm, "x") == ("", 0.0)


@pytest.mark.asyncio
async def test_director_sees_recent_tones_and_returns_only_his_four_lines():
    seen = {}

    async def chat_complete(messages, **kw):
        seen["user"] = messages[-1]["content"]
        seen["model"] = kw.get("model")
        return {"content": "Вот:\nМОМЕНТ: хвастается\nТОН: сухо, про себя\nДЕТАЛЬ: тапки\nМИМО: «X уже Y»\nлишнее"}

    llm = SimpleNamespace(chat_complete=chat_complete)
    res = await vl.director_note(llm, chat_title="Чат", nsfw=False, history_lines=["А: привет"], trigger_line="Б: смотри",
                                 recent_tones=["с сарказмом", "игриво"])
    assert res["ok"] and res["note"].splitlines()[0] == "МОМЕНТ: хвастается" and len(res["note"].splitlines()) == 4
    assert "с сарказмом, игриво" in seen["user"] and "подростки" in seen["user"]
    assert seen["model"] == vl.DIRECTOR_MODEL
    block = vl.format_director_block(res["note"], "трёп", drafts=True)
    assert "РЕЖИССУРА МОМЕНТА" in block and "<в чат" in block


@pytest.mark.asyncio
async def test_tones_are_remembered_per_chat(tmp_path):
    db = await _db(tmp_path)
    for i, tone in enumerate(["сухо", "игриво", "", "по-доброму"]):
        await vl.record_voice_turn(db, chat_id=SFW_CHAT, turn_id=f"t{i}", profile="new", scene="трёп", tone=tone, reply="x")
    await vl.record_voice_turn(db, chat_id=NSFW_CHAT, turn_id="o", profile="new", scene="трёп", tone="зло", reply="y")
    assert await vl.recent_tones(db, SFW_CHAT) == ["сухо", "игриво", "по-доброму"]
    await db.close()


# ---------------------------------------------------------------- experience
class _EmbLLM:
    """Embeddings by keyword, so «similar scene» is checkable without a network."""

    def __init__(self, verdicts=None):
        self.verdicts = verdicts or []

    async def embed_texts(self, texts, dimensions=768):
        out = []
        for t in texts:
            t = t.lower()
            out.append([1.0 if "хвал" in t else 0.0, 1.0 if "сломал" in t else 0.0, 0.1])
        return out

    async def chat_complete(self, messages, **kw):
        if messages[0]["content"] == vl.VET_PROMPT:
            # the vetting look: a work report («… N сообщений …») is not an example of the voice
            items = messages[1]["content"].split("\n\n")
            return {"content": json.dumps([{"n": i + 1, "годится": "сообщ" not in it} for i, it in enumerate(items)],
                                          ensure_ascii=False)}
        return {"content": json.dumps(self.verdicts, ensure_ascii=False)}


async def _win(db, *, turn, nsfw, scene, reply, tone):
    await vl.store_wins(db, _EmbLLM(), [{"turn_id": turn, "nsfw": nsfw, "verdict": "зашло", "scene": scene, "strength": 2,
                                         "clean_reply": reply, "tone": tone, "why": "смеялись", "history": []}])


@pytest.mark.asyncio
async def test_wins_from_18_plus_chats_never_reach_ordinary_chats(tmp_path):
    db = await _db(tmp_path)
    await _win(db, turn="a", nsfw=1, scene="человек хвалится тачкой", reply="взрослая шутка", tone="зло")
    await _win(db, turn="b", nsfw=0, scene="человек хвалится тачкой", reply="Скромно, на три кредита", tone="сухо")
    await _win(db, turn="c", nsfw=0, scene="человек сломал роутер", reply="Наконец-то тишина", tone="с сарказмом")
    sfw = await vl.find_voice_examples(db, _EmbLLM(), "Вася хвалится новой машиной, хвал", nsfw=False)
    assert [e["reply"] for e in sfw] == ["Скромно, на три кредита"]
    adult = await vl.find_voice_examples(db, _EmbLLM(), "хвал", nsfw=True)
    assert {e["reply"] for e in adult} == {"взрослая шутка", "Скромно, на три кредита"}
    assert "ЗАХОДИЛО" in vl.format_examples_block(sfw)
    await db.close()


@pytest.mark.asyncio
async def test_a_win_with_a_persons_name_or_a_weak_one_is_not_kept(tmp_path):
    db = await _db(tmp_path)
    try:
        n = await vl.store_wins(db, _EmbLLM(), [
            {"turn_id": "x1", "nsfw": 0, "verdict": "зашло", "strength": 3, "scene": "Марат хвастается", "clean_reply": "Ну ты даёшь",
             "tone": "сухо", "why": "", "history": ["Марат: смотрите"]},
            {"turn_id": "x2", "nsfw": 0, "verdict": "зашло", "strength": 2, "scene": "человек хвастается", "clean_reply": "Ну ты даёшь",
             "tone": "сухо", "why": "", "history": ["Марат: смотрите"]},
            {"turn_id": "x3", "nsfw": 0, "verdict": "мимо", "strength": 3, "scene": "человек хвастается", "clean_reply": "Пересказ",
             "tone": "сухо", "why": "", "history": []},
            # 12.12 trial: a display name with an emoji let «Dzięki, Mirs» through
            {"turn_id": "x4", "nsfw": 0, "verdict": "зашло", "strength": 3, "scene": "человек уходит учиться",
             "clean_reply": "Dzięki, Mirs", "tone": "по-доброму", "why": "", "history": ["Mirs ✨: всё, я учиться"]},
            # landed, but the reviewer called it weak
            {"turn_id": "x5", "nsfw": 0, "verdict": "зашло", "strength": 1, "scene": "человек скинул мем", "clean_reply": "Жиза",
             "tone": "просто", "why": "", "history": []},
            # the second look turns a work report down
            {"turn_id": "x6", "nsfw": 0, "verdict": "зашло", "strength": 3, "scene": "бот подводит итоги дня",
             "clean_reply": "С утра в чате 63 сообщения, почти ноль по делу", "tone": "сухо", "why": "", "history": []},
            # the same line sent twice is one example
            {"turn_id": "x7", "nsfw": 0, "verdict": "зашло", "strength": 2, "scene": "человек опять хвастается",
             "clean_reply": "Ну ты даёшь", "tone": "сухо", "why": "", "history": []},
        ])
        assert n == 1
        cur = await db.conn.execute("SELECT turn_id FROM voice_wins")
        assert [r[0] for r in await cur.fetchall()] == ["x2"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_nightly_review_is_off_until_owner_turns_it_on_and_runs_once_a_day(tmp_path):
    db = await _db(tmp_path)
    llm = _EmbLLM(verdicts=[{"n": 1, "итог": "зашло", "сцена": "человек хвалит работу бота", "реплика": "Я старался, честно",
                             "тон": "про себя", "почему": "засмеялись", "сила": 2}])
    assert (await vl.nightly_voice_review(db, llm))["skipped"] == "off"
    await db.save_message(SFW_CHAT, 10, 5, "Оля", "", None, "Славик, красиво нарисовал")
    await db.save_message(SFW_CHAT, 11, 0, "Славик", "", 10, "Я старался, честно", is_bot=True)
    await db.save_turn_trace(chat_id=SFW_CHAT, user_id=5, trigger_msg_id=10, model="gpt-6.1-terra", steps=[],
                             prompt_tokens=0, cached_tokens=0, completion_tokens=0, total_ms=0, turn_id="tt1",
                             trigger_kind="direct", final_text="Я старался, честно")
    await db.log_chat_feedback(chat_id=SFW_CHAT, feedback_kind="reaction", turn_id="tt1", sentiment="funny", emoji="😂")
    await db.set_setting("voice_wins_enabled", "1")
    res = await vl.nightly_voice_review(db, llm)
    assert res == {"ok": True, "turns": 1, "reviewed": 1, "added": 1}
    assert (await vl.nightly_voice_review(db, llm))["skipped"] == "done_today"
    batch = await vl.collect_review_batch(db, since_ts=0, until_ts=9e12)
    assert batch[0]["after"].startswith("реакция 😂") and batch[0]["history"][-1] == "Оля: Славик, красиво нарисовал"
    await db.close()
