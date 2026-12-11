"""v14.0: the 7-8 December voice is back, code gives facts and the AI decides.

Every test runs on a real `Database`; nothing here touches Telegram or a model provider.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.diagnostics import DiagnosticsMonitor
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory import MemoryManager
from slavik_bot.persona import DEFAULT_PERSONAS, SLAVIK_DEEP_PROMPT, build_static_system_prompt
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.style_coach import DEFAULT_STYLE_COACH_PROMPT, build_style_coach_context
from slavik_bot.tg_client import SlavikUserbot
from tests.test_v82_live_progress_feedback import _fake_client, _init_db, _make_light_bot


# ---------------------------------------------------------------- voice of 7-8 December
def test_character_is_the_8_december_text():
    for line in (
        "обычный участник Telegram-чатов",
        "свой парень, а не сухой комментатор последних двух реплик",
        "ЖЁСТКИЙ ЗАПРЕТ на книжные AI-афоризмы",
        "**НОЛЬ эмодзи** в обычном тексте",
        "Приноси новое, не будь зеркалом",
    ):
        assert line in SLAVIK_DEEP_PROMPT, line
    # what v13.5.0 had added on 10 December is gone, the newer tools stay known
    for gone in ("Yes, and", "Острый живой флирт", "пикантн", "Ориентиры твоего живого голоса"):
        assert gone not in SLAVIK_DEEP_PROMPT and gone not in DEFAULT_STYLE_COACH_PROMPT, gone
    for tool in ("[gif: id/запрос]", "click_bot_button", "toster_archive(action='mashup')", "video_director"):
        assert tool in SLAVIK_DEEP_PROMPT, tool
    p = next(x for x in DEFAULT_PERSONAS if x["id"] == "slavik")
    stickers = [{"doc_id": i, "alt_emoji": "🔥", "pack_short": f"p{i}", "description": "x" * 90} for i in range(1, 13)]
    for nsfw in (0, 1):
        assert len(build_static_system_prompt(p, {"allow_stickers": 1, "allow_nsfw": nsfw}, stickers)) <= 18500


def test_director_context_keeps_memory_and_cuts_background_first():
    ctx = build_style_coach_context(
        relationship_brief="близкий свой человек",
        recent_bot_replies=["Реплика раз", "Реплика два"],
        recalled_memory="• Макс обещал поднять сервер",
        associations_text="• (мем) Морской бриз",
        matched_stickers=[{"doc_id": 777, "alt_emoji": "🤡", "description": "клоун"}],
        summary_row={"rolling_summary": "сводка " * 400, "daily_pulse": "пульс " * 200},
        matched_lore=[{"title": f"Лор {i}", "content": "текст " * 100} for i in range(5)],
        max_chars=1200,
    )
    assert len(ctx) <= 1200
    for kept in ("близкий свой человек", "Реплика два", "поднять сервер", "Морской бриз", "id=777"):
        assert kept in ctx, kept


# ---------------------------------------------------------------- memory of people
def test_people_are_remembered_at_the_8_december_pace(tmp_path: Path):
    mm = MemoryManager(Database(tmp_path / "m.db"), llm=None)
    assert mm._fact_cadence == 15 and mm._portrait_cadence == 14
    # the caller in tg_client uses the same numbers
    src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "tg_client.py").read_text(encoding="utf-8")
    assert "msg_cnt >= 15" in src and "p_cnt >= 14" in src


# ---------------------------------------------------------------- mood of the day
@pytest.mark.asyncio
async def test_mood_of_the_day_is_written_by_ai(tmp_path: Path):
    db = Database(tmp_path / "day.db")
    await db.connect()
    try:
        seen: list[str] = []

        class _LLM:
            async def chat_complete(self, messages, **kw):
                seen.append(messages[0]["content"])
                return {"content": '{"vibe":"игривый цинизм","blocks":[{"from_hour":9,"to_hour":24,"activity":"мемы","mood":"бодрый"}],"topics":[],"events":[],"creative_itch":"","wants":[]}'}

        eng = LivingEngine(db, _LLM(), data_dir=tmp_path, aux_model_default="aux")

        async def _no_news(_day: str) -> list[str]:
            return []

        eng._fetch_daily_real_topics = _no_news
        day = await eng.get_or_generate_daily_life()
        assert day["vibe"] == "игривый цинизм"
        assert "игривый цинизм" in seen[0] and "спокойный и тёплый день" not in seen[0]
    finally:
        await db.close()


# ---------------------------------------------------------------- a substitute model is never silent
@pytest.mark.asyncio
async def test_owner_learns_once_that_a_substitute_writes_and_once_that_it_is_over(tmp_path: Path):
    db = Database(tmp_path / "diag.db")
    await db.connect()
    sent: list[str] = []

    async def alert(text: str) -> None:
        sent.append(text)

    try:
        diag = DiagnosticsMonitor(db, owner_id=1)
        terra, luna = "gpt-6.1-terra", "gpt-6-luna"
        await diag.note_chat_model(wanted=terra, used=terra, alert_fn=alert)
        # one failed request is not an outage
        await diag.note_chat_model(wanted=terra, used=luna, alert_fn=alert)
        await diag.note_chat_model(wanted=terra, used=terra, alert_fn=alert)
        assert sent == []

        await diag.note_chat_model(wanted=terra, used=luna, alert_fn=alert)
        for _ in range(5):
            await diag.note_chat_model(wanted=terra, used=luna, alert_fn=alert)
        assert len(sent) == 1 and terra in sent[0] and luna in sent[0]

        # a restart in the middle of the outage neither repeats nor forgets the alert
        diag = DiagnosticsMonitor(db, owner_id=1)
        for _ in range(3):
            await diag.note_chat_model(wanted=terra, used=luna, alert_fn=alert)
        assert len(sent) == 1
        await diag.note_chat_model(wanted=terra, used=terra, alert_fn=alert)
        await diag.note_chat_model(wanted=terra, used=terra, alert_fn=alert)
        assert len(sent) == 2 and "снова" in sent[1]
    finally:
        await db.close()


# ---------------------------------------------------------------- silence, reactions and stickers are answers
def _llm_result(content: str, settings: Settings) -> dict:
    return {"content": content, "model": settings.default_chat_model, "prompt_tokens": 50, "completion_tokens": 2,
            "latency_ms": 10, "tool_calls": []}


async def _one_turn(tmp_path: Path, replies: list, *, trigger_kind: str = "direct", text: str = "Славик, ты тут?"):
    """Run one real turn; `replies` are the model's answers in order (an Exception is raised instead)."""
    db, settings, chat = await _init_db(tmp_path)
    prompts: list[list[dict]] = []
    sent: list[str] = []
    try:
        async def _chat_complete(messages, **kw):
            prompts.append([dict(m) for m in messages])
            item = replies[min(len(prompts), len(replies)) - 1]
            if isinstance(item, Exception):
                raise item
            return _llm_result(item, settings)

        async def _send_burst(client, chat_id, txt, **kw):
            sent.append(txt)
            return [{"msg_id": 900 + len(sent), "text": txt, "clean_text": txt}]

        bot = _make_light_bot(db, llm=SimpleNamespace(chat_complete=_chat_complete),
                              sender=SimpleNamespace(send_burst=_send_burst), client=_fake_client(), settings=settings)
        await bot._generate_and_send_reply(
            chat=chat, chat_id=-1009982, msg_id=303, sender_id=777, sender_name="Макс", sender_username="max",
            trigger_text=text, reply_to_id=None, is_dm=False, trigger_kind=trigger_kind,
        )
        return sent, prompts
    finally:
        await db.close()


@pytest.mark.parametrize("trigger_kind", ["direct", "context_ai", "bot_callback_prompt"])
async def test_silence_is_an_answer(tmp_path: Path, trigger_kind: str):
    sent, prompts = await _one_turn(tmp_path, ["[SILENT]"], trigger_kind=trigger_kind)
    assert sent == [] and len(prompts) == 1


async def test_empty_reply_gets_one_more_try_in_his_own_words(tmp_path: Path):
    sent, prompts = await _one_turn(tmp_path, ["", "Тут, куда я денусь"])
    assert sent == ["Тут, куда я денусь"] and len(prompts) == 2
    note = prompts[1][-1]["content"]
    assert "пришёл пустым" in note and "[SILENT]" in note


async def test_twice_empty_reply_sends_no_canned_phrase(tmp_path: Path):
    sent, prompts = await _one_turn(tmp_path, ["", ""])
    assert sent == [] and len(prompts) == 2


async def test_crashed_turn_is_explained_by_slavik_not_by_the_code(tmp_path: Path):
    sent, prompts = await _one_turn(tmp_path, [RuntimeError("upstream 502"), "Связь моргнула, повтори вопрос"])
    assert sent == ["Связь моргнула, повтори вопрос"]
    assert "технической ошибки" in prompts[1][-1]["content"]


async def test_unasked_empty_reply_is_just_silence(tmp_path: Path):
    sent, prompts = await _one_turn(tmp_path, ["", "лишнее"], trigger_kind="context_ai")
    assert sent == [] and len(prompts) == 1


def test_no_canned_lines_and_no_regex_judges_left():
    src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "tg_client.py").read_text(encoding="utf-8")
    for gone in ("тупанул", "скорострел", "Не нашёл подходящий", "_detect_ungrounded_claim", "_context_ai_check_missing",
                 "_should_suppress_post_reply", "_minimal_filler"):
        assert gone not in src, gone


def test_only_a_word_for_word_repeat_is_held_back():
    dup = SlavikUserbot._is_duplicate_of_sent
    assert dup("Готово || держи файл.", ["готово держи файл"])
    for other in ("(готово)", "Я не удалил файл", "Вышло 42 рубля", "Готово, держи файл, второй в лимит не влез"):
        assert not dup(other, ["готово держи файл", "Я удалил файл", "Вышло 12 рублей"]), other
    assert not dup("", ["что угодно"])


# ---------------------------------------------------------------- Decision-1 instead of dice
class _Judge:
    """Stands in for Decision-1: one score for every question, remembers what it was shown."""

    def __init__(self, score: float = 0.9, model: str = "gemini-decision-1", **per_question: float):
        self.score, self.model, self.per_question = score, model, per_question
        self.states: list[str] = []
        self.lines: list[str] = []
        self.fail = False

    async def decision_evaluate(self, state, questions, **kw):
        self.states.append(state)
        if self.fail:
            raise TimeoutError("provider is down")
        return {"answers": {k: {"noul": self.per_question.get(k, self.score)} for k in questions}, "model": self.model}

    async def chat_complete(self, messages, **kw):
        return {"content": self.lines.pop(0) if self.lines else "[SILENT]", "model": "aux"}


def test_no_dice_left_in_the_client():
    root = Path(__file__).resolve().parent.parent / "slavik_bot"
    src = (root / "tg_client.py").read_text(encoding="utf-8")
    assert "import random" not in src and "random.random" not in src
    ui = (root / "web_ui.html").read_text(encoding="utf-8")
    assert "Случайный %" not in ui and "csppct_" not in ui and "cspon_" not in ui


@pytest.mark.parametrize("model,score,expected", [
    ("gemini-decision-1", 0.70, None), ("gemini-decision-1", 0.75, "context_ai"),
    ("openrouter/scaledown/classify-1", 0.60, None), ("openrouter/scaledown/classify-1", 0.64, "context_ai"),
])
async def test_guess_that_the_line_was_for_slavik_must_be_a_sure_one(tmp_path: Path, model: str, score: float, expected):
    db = Database(tmp_path / "addr.db")
    await db.connect()
    try:
        cid = -100140
        await db.upsert_chat(cid, "Чат")
        await db.update_chat(cid, enabled=1, allow_mentions=1, allow_context_ai=1, context_reply_threshold=0.9)
        bot = _make_light_bot(db, llm=_Judge(should_reply=0.1, addressed_to_slavik=score, model=model),
                              sender=SimpleNamespace(), client=_fake_client(), settings=Settings())
        bot._trigger_meta = {}
        bot._write_blocked_until = {}
        bot.games = None

        async def _sender():
            return SimpleNamespace(id=777, first_name="Макс", last_name="", username="max", bot=False)

        ev = SimpleNamespace(chat_id=cid, id=50, sender_id=777, is_reply=False, sender=None, reply_to=None,
                             message=SimpleNamespace(media=None, reply_to=None, reply_to_msg_id=None), get_sender=_sender)
        kind = await bot._classify_trigger(ev, "а можно ещё вариант с котом?", await db.get_chat(cid), False)
        assert kind == expected
    finally:
        await db.close()


def test_slavik_is_told_that_the_line_may_be_meant_for_him():
    def tail(reason: str) -> str:
        return assemble_chat_messages(
            static_sys="SYS", dyn_ctx="", recent_msgs=[], sender_name="Макс", msg_id=50,
            trigger_text="а можно ещё вариант с котом?", trigger_kind="context_ai", trigger_reason=reason,
        ).messages[-1]["content"]

    guessed = tail("context_ai:addressed(0.800>=0.72)")
    assert "похоже, что она адресована тебе" in guessed and "[SILENT]" in guessed and "не обращались" not in guessed
    assert "напрямую к тебе не обращались" in tail("context_ai(0.800>=0.68)")


async def _deletion_bot(tmp_path: Path, judge: _Judge):
    db = Database(tmp_path / "del.db")
    await db.connect()
    cid = -100141
    await db.upsert_chat(cid, "Чат")
    await db.update_chat(cid, enabled=1, allow_deletion_react=1, active_hours="")
    sent: list[str] = []

    async def _send_burst(client, chat_id, text, **kw):
        sent.append(text)
        return [{"msg_id": 900 + len(sent), "text": text, "reply_to": None}]

    bot = _make_light_bot(db, llm=judge, sender=SimpleNamespace(send_burst=_send_burst), client=_fake_client(), settings=Settings())
    bot._write_blocked_until = {}
    living = LivingEngine.__new__(LivingEngine)
    living._last_delete_react = {}
    living._today_local = lambda: ("2026-12-11", 15, "пятница")
    bot.living = living

    async def delete(mid: int, text: str):
        import time as _t
        await db.save_message(cid, mid, 777, "Макс", "max", None, text, ts=_t.time() - 5)
        await bot._handle_deleted(SimpleNamespace(chat_id=cid, deleted_ids=[mid]))

    return db, bot, sent, delete, cid


async def test_jab_about_a_deleted_message_is_decided_by_the_judge_without_seeing_it(tmp_path: Path):
    judge = _Judge(0.9)
    judge.lines = ["следы замёл, молодец"]
    db, bot, sent, delete, cid = await _deletion_bot(tmp_path, judge)
    try:
        await delete(10, "мой секретный пароль от дневника")
        assert sent == ["следы замёл, молодец"]
        assert "Макс удаляет своё сообщение" in judge.states[0] and "секретный" not in judge.states[0]
        cur = await db.conn.execute("SELECT decision FROM decision_log WHERE subsystem='deletion_react'")
        assert [r[0] for r in await cur.fetchall()] == ["reply"]
    finally:
        await db.close()


@pytest.mark.parametrize("case", ["no", "down", "silent"])
async def test_no_jab_when_the_judge_or_slavik_is_against(tmp_path: Path, case: str):
    judge = _Judge(0.2 if case == "no" else 0.9)
    judge.fail = case == "down"
    db, bot, sent, delete, cid = await _deletion_bot(tmp_path, judge)
    try:
        await delete(10, "обычная длинная реплика")
        assert sent == []
        await delete(11, "вторая длинная реплика")
        assert len(judge.states) == 1, "a clean-up is one question"
    finally:
        await db.close()
