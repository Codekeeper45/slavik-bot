"""v14.0: the 7-8 December voice is back, code gives facts and the AI decides.

Every test runs on a real `Database`; nothing here touches Telegram or a model provider.
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.art_pipeline import ArtJob, ArtPipeline
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.diagnostics import DiagnosticsMonitor
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory import MemoryManager
from slavik_bot.persona import DEFAULT_PERSONAS, SLAVIK_DEEP_PROMPT, build_dynamic_context_block, build_static_system_prompt
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.style_coach import DEFAULT_STYLE_COACH_PROMPT, build_style_coach_context
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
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
        assert tool in build_static_system_prompt(DEFAULT_PERSONAS[0], {}, []), tool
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


# ---------------------------------------------------------------- art: the code reports, Slavik decides
CID_ART = -100142
REFS = "🎨 Без референсов (с нуля)"   # the factual line about references under every picture


class _Painter:
    """Image model, self-check and Slavik in one fake: `checks` are self-check verdicts, `calls` are Slavik's answers."""

    def __init__(self, checks: list, calls: list):
        self.checks, self.calls = list(checks), list(calls)
        self.drawn: list[str] = []
        self.asked: list[str] = []

    async def generate_image(self, prompt, ref_images=None, model="", **kw):
        self.drawn.append(prompt)
        return f"PICTURE-{len(self.drawn)}".encode(), "image/png"

    async def chat_complete(self, messages, **kw):
        if kw.get("session_key") == "vision_art_qa":
            problem = self.checks.pop(0) if self.checks else ""
            return {"content": json.dumps({"ok": not problem, "severity": "critical" if problem else "none",
                                           "problems": [problem] if problem else [], "repair_hint": "redraw the hand"})}
        self.asked.append(messages[-1]["content"][0]["text"])
        ans = self.calls.pop(0) if self.calls else ""
        if isinstance(ans, Exception):
            raise ans
        return {"content": ans if isinstance(ans, str) else json.dumps(ans, ensure_ascii=False)}


async def _draw(tmp_path: Path, painter: _Painter, *, as_sticker: bool = False):
    db = Database(tmp_path / "art.db")
    await db.connect()
    sent: list[tuple[bytes, str]] = []

    async def _send(client, chat_id, bio, caption="", **kw):
        sent.append((bio.getvalue(), caption))
        return 808

    async def _me():
        return SimpleNamespace(id=999, username="slavik_userbot")

    try:
        await db.upsert_chat(CID_ART, "Чат")
        await db.save_message(CID_ART, 50, 10, "Алиса", "alice", None, "Славик, нарисуй кота с гитарой")
        pipe = ArtPipeline(Settings(db_path=tmp_path / "art.db"), db, painter, SimpleNamespace(send_file_safe=_send))
        job = ArtJob(job_id="j1", chat_id=CID_ART, user_id=10, user_name="Алиса", raw_request="Кот с гитарой", reply_to_msg_id=50)
        await pipe._run_job(
            job=job, client=SimpleNamespace(get_me=_me), chat=await db.get_chat(CID_ART), reply_to_msg_id=50, direct_prompt="",
            participant_names=[], include_sender_avatar=False, ref_msg_ids=[], ref_media_ids=[], ref_urls=[],
            extra_ref_paths=[], use_prompt_master=False, no_refs=True,
        )
        return job, sent, await db.get_message_by_id(CID_ART, 808)
    finally:
        await db.close()


async def test_slavik_sends_a_flawed_picture_with_his_own_words(tmp_path: Path):
    painter = _Painter(["у кота шесть пальцев"], [{"do": "send", "say": "лишние пальцы для лишних аккордов [react: 🔥]"}])
    job, sent, row = await _draw(tmp_path, painter)
    assert len(painter.drawn) == 1, "the code does not redraw on its own"
    assert sent == [(b"PICTURE-1", "лишние пальцы для лишних аккордов\n\n" + REFS)]
    assert row["text"] == "лишние пальцы для лишних аккордов", "he remembers what he wrote"
    assert "шесть пальцев" in painter.asked[0] and "Кот с гитарой" in painter.asked[0] and "redo" in painter.asked[0]
    assert job.status == "done" and job.qa_verdict.startswith("НАЙДЕНО")


async def test_slavik_redraws_once_by_his_own_note(tmp_path: Path):
    painter = _Painter(["у кота шесть пальцев", ""], [{"do": "redo", "fix": "пять пальцев на левой лапе"}])
    job, sent, _ = await _draw(tmp_path, painter)
    assert len(painter.drawn) == 2 and "пять пальцев на левой лапе" in painter.drawn[1]
    assert sent == [(b"PICTURE-2", REFS)] and len(painter.asked) == 1
    assert job.qa_verdict.startswith("ПЕРЕДЕЛАНО, теперь OK")


async def test_second_defect_is_only_for_sending(tmp_path: Path):
    painter = _Painter(["шесть пальцев", "теперь семь"], [{"do": "redo", "fix": "пять"}, {"do": "redo", "say": "", "fix": "ещё раз"}])
    job, sent, _ = await _draw(tmp_path, painter)
    assert len(painter.drawn) == 2, "one redraw at most"
    assert "уже переделывал" in painter.asked[1] and "redo" not in painter.asked[1]
    assert sent == [(b"PICTURE-2", REFS)] and "осталось: теперь семь" in job.qa_verdict


@pytest.mark.parametrize("answer", ["не JSON", RuntimeError("model is down")])
async def test_picture_goes_out_when_slavik_could_not_answer(tmp_path: Path, answer):
    painter = _Painter(["шесть пальцев"], [answer])
    _, sent, _ = await _draw(tmp_path, painter)
    assert sent == [(b"PICTURE-1", REFS)] and len(painter.drawn) == 1


async def test_clean_picture_goes_out_at_once(tmp_path: Path):
    painter = _Painter([""], [])
    _, sent, _ = await _draw(tmp_path, painter)
    assert sent == [(b"PICTURE-1", REFS)] and painter.asked == []


async def test_sandbox_picture_reports_the_remark_instead_of_redrawing(tmp_path: Path):
    db = Database(tmp_path / "sync.db")
    await db.connect()
    try:
        await db.upsert_chat(CID_ART, "Чат")
        painter = _Painter(["шесть пальцев"], [])
        pipe = ArtPipeline(Settings(db_path=tmp_path / "sync.db"), db, painter, SimpleNamespace())
        report: dict = {}
        raw, _ = await pipe.generate_sync(client=None, chat=await db.get_chat(CID_ART), user_id=10, user_name="Алиса",
                                          raw_request="кот", use_prompt_master=False, report=report)
        assert raw == b"PICTURE-1" and len(painter.drawn) == 1 and "шесть пальцев" in report["self_check"]
    finally:
        await db.close()


async def _order(tmp_path: Path, *, trigger: str, sender_id: int = 10, jobs: tuple = ()):
    """Real `generate_art` on a real database and pipeline; the drawing itself is stubbed."""
    db = Database(tmp_path / "order.db")
    await db.connect()
    settings = Settings(db_path=tmp_path / "order.db", owner_id=1000000001)
    await db.upsert_chat(CID_ART, "Чат")
    pipe = ArtPipeline(settings, db, SimpleNamespace(), SimpleNamespace())
    pipe.jobs.extend(jobs)
    spawned: list[dict] = []

    def _spawn(**kw):
        spawned.append(kw)
        return ArtJob(job_id=f"new{len(spawned)}", chat_id=CID_ART, user_id=sender_id, user_name="", raw_request=kw["raw_request"])

    async def _resolve(client, chat_id, name):
        return (77, name, name.lower())

    pipe.spawn_background_art = _spawn
    pipe.resolve_participant_in_chat = _resolve
    spent: list[str] = []

    async def _quota(chat_id, user_id, kind="msg", **kw):
        spent.append(kind)
        return SimpleNamespace(allowed=True, reason="", warning_text="")

    ctx = ToolContext(
        client=None, db=db, llm=SimpleNamespace(), memory=SimpleNamespace(), quotas=SimpleNamespace(check_and_consume=_quota),
        sender=SimpleNamespace(), art=pipe, fish=SimpleNamespace(), sandbox=SimpleNamespace(), settings=settings,
        chat=await db.get_chat(CID_ART), chat_id=CID_ART, msg_id=60, sender_id=sender_id, sender_name="Алиса", trigger_text=trigger,
    )
    return db, pipe, ToolExecutor(ctx), spawned, spent


def _running(job_id: str, text: str, *, user_id: int = 10, **kw) -> ArtJob:
    return ArtJob(job_id=job_id, chat_id=CID_ART, user_id=user_id, user_name="Макс", raw_request=text, status="running", **kw)


async def test_only_people_named_by_slavik_get_into_the_picture(tmp_path: Path):
    db, _, ex, spawned, spent = await _order(tmp_path, trigger="Славик, нарисуй Макса, Кофе и Мурку за столом")
    try:
        await db.save_message(CID_ART, 1, 301, "Кофе", "coffee", None, "привет")
        out = await ex.execute("generate_art", {"prompt": "Двое за столом", "participant_names": ["Макс"]})
        assert spawned[0]["participant_names"] == ["Макс"] and "Рефы (только эти" in out and spent == ["art"]
    finally:
        await db.close()


async def test_character_without_references_is_drawn_without_a_gate(tmp_path: Path):
    db, _, ex, spawned, _ = await _order(tmp_path, trigger="нарисуй Миту из MiSide")
    try:
        out = await ex.execute("generate_art", {"prompt": "Мита из MiSide на заводе"})
        assert len(spawned) == 1 and "СТОП" not in out
    finally:
        await db.close()


async def test_similar_order_is_a_new_picture_unless_slavik_amends(tmp_path: Path):
    mine, other = _running("mine1", "Рыжий кот в кафе"), _running("other1", "Рыжий кот в кафе у окна", user_id=20)
    db, _, ex, spawned, spent = await _order(tmp_path, trigger="сделай его фон потемнее", jobs=(mine, other))
    try:
        await ex.execute("generate_art", {"prompt": "Рыжий кот в кафе ночью"})
        assert len(spawned) == 1 and spent == ["art"], "similar words do not glue orders together"
        out = await ex.execute("generate_art", {"prompt": "фон потемнее", "amend_job_id": "#mine1", "ref_msg_ids": [5]})
        assert "Правка принята в заказ #mine1" in out and "Новые рефы" in out and spent == ["art"] and len(spawned) == 1
        assert mine.pending_clarifications == ["фон потемнее"] and other.pending_clarifications == []
        mine.status = "delivering"
        out2 = await ex.execute("generate_art", {"prompt": "добавь снег", "amend_job_id": "mine1"})
        assert out2.startswith("Ошибка") and "edit_mode=true" in out2
        assert other.pending_clarifications == [], "somebody else's order is never amended instead"
    finally:
        await db.close()


async def test_word_for_word_repeat_is_not_drawn_twice(tmp_path: Path):
    db, pipe, ex, spawned, spent = await _order(tmp_path, trigger="нарисуй кота")
    try:
        job = _running("twin1", "Рыжий кот в кафе")
        pipe._task_specs["task"] = (job, {"kind": "art", "chat_id": CID_ART, "user_id": 10, "raw_request": "рыжий кот  в кафе",
                                          "participant_names": [], "ref_msg_ids": [], "ref_media_ids": [], "ref_urls": []})
        out = await ex.execute("generate_art", {"prompt": "Рыжий кот в кафе"})
        assert "Точно такой же заказ #twin1" in out and spawned == [] and spent == []
        await ex.execute("generate_art", {"prompt": "Рыжий кот в кафе", "ref_msg_ids": [7]})
        assert len(spawned) == 1, "the same words with another reference are another picture"
    finally:
        await db.close()


def test_running_orders_are_shown_as_facts():
    dyn = build_dynamic_context_block(
        chat={"chat_id": CID_ART, "title": "Чат", "chat_type": "group"}, owner_id=1, owner_username="e", sender_id=2,
        sender_name="Алиса", sender_username="alice", summary_row={}, matched_lore=[],
        active_art_jobs=[dict(_running("mine1", "Рыжий кот").to_dict(), age_sec=40)],
    )
    assert "Заказ #mine1 от Макс: «Рыжий кот»" in dyn and "amend_job_id" in dyn and "НЕ запускай" not in dyn


def test_art_tool_explains_names_and_amending():
    f = next(t["function"] for t in TOOL_SCHEMAS if t["function"]["name"] == "generate_art")
    props = f["parameters"]["properties"]
    assert "КАЖДОГО" in props["participant_names"]["description"] and "amend_job_id" in props
    assert len(TOOL_SCHEMAS) == 54 and len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31100


# ---------------------------------------------------------------- a series of messages gets one answer
CID_S = -1009982


async def _save(db, mid: int, uid: int, text: str, *, reply_to=None, media_type: str = "", media_desc: str = "", dt: float = 0.0):
    await db.save_message(CID_S, mid, uid, {777: "Макс", 888: "Аня"}.get(uid, "Кто-то"), "", reply_to, text,
                          media_type=media_type, media_desc=media_desc, ts=1_800_000_000.0 + dt)


async def test_series_is_what_the_same_person_wrote_next(tmp_path: Path):
    db, settings, _ = await _init_db(tmp_path)
    try:
        bot = _make_light_bot(db, llm=SimpleNamespace(), sender=SimpleNamespace(), client=_fake_client(), settings=settings)
        await _save(db, 303, 777, "Славик, нарисуй кота")
        await _save(db, 304, 888, "опять он")
        await _save(db, 305, 777, "с гитарой", dt=5)
        await _save(db, 306, 777, "/слстатус", dt=6)
        await _save(db, 307, 777, "", media_type="фото", media_desc="рыжий кот на диване", dt=8)
        await _save(db, 308, 777, "вот этого", dt=9)
        assert [r["msg_id"] for r in await bot._series_followups(CID_S, 777, 303)] == [305, 307, 308]
        await _save(db, 309, 777, "Аня, ты чего", reply_to=304, dt=12)
        await _save(db, 310, 777, "и в шляпе", dt=13)
        assert [r["msg_id"] for r in await bot._series_followups(CID_S, 777, 303)] == [305, 307, 308], "turned to Аня: over"
    finally:
        await db.close()


async def test_series_stops_at_a_picture_nobody_has_seen(tmp_path: Path):
    db, settings, _ = await _init_db(tmp_path)
    try:
        bot = _make_light_bot(db, llm=SimpleNamespace(), sender=SimpleNamespace(), client=_fake_client(), settings=settings)
        await _save(db, 303, 777, "Славик, глянь")
        await _save(db, 304, 777, "", media_type="фото", dt=2)
        await _save(db, 305, 777, "ну как?", dt=3)
        assert await bot._series_followups(CID_S, 777, 303) == []
        await _save(db, 306, 777, "через час", dt=1200)
        await db.save_message(CID_S, 304, 777, "Макс", "", None, "", media_type="фото", media_desc="скриншот игры", ts=1_800_000_002.0)
        assert [r["msg_id"] for r in await bot._series_followups(CID_S, 777, 303)] == [304, 305]
    finally:
        await db.close()


async def _series_turn(tmp_path: Path, replies: list):
    db, settings, chat = await _init_db(tmp_path)
    prompts: list[list[dict]] = []
    sent: list[tuple[str, int]] = []
    try:
        await _save(db, 303, 777, "Славик, посоветуй игру")
        await _save(db, 304, 888, "мне тоже")
        await _save(db, 305, 777, "только не шутер", dt=4)
        await _save(db, 306, 777, "и чтоб на двоих", dt=6)

        async def _chat_complete(messages, **kw):
            prompts.append([dict(m) for m in messages])
            return _llm_result(replies[min(len(prompts), len(replies)) - 1], settings)

        async def _send_burst(client, chat_id, txt, **kw):
            sent.append((txt, kw.get("reply_to")))
            return [{"msg_id": 900 + len(sent), "text": txt, "clean_text": txt}]

        bot = _make_light_bot(db, llm=SimpleNamespace(chat_complete=_chat_complete),
                              sender=SimpleNamespace(send_burst=_send_burst), client=_fake_client(), settings=settings)
        await bot._generate_and_send_reply(
            chat=chat, chat_id=CID_S, msg_id=303, sender_id=777, sender_name="Макс", sender_username="",
            trigger_text="Славик, посоветуй игру", reply_to_id=None, is_dm=False, trigger_kind="direct",
        )
        return bot, sent, prompts
    finally:
        await db.close()


async def test_one_answer_for_the_whole_series(tmp_path: Path):
    bot, sent, prompts = await _series_turn(tmp_path, ["It Takes Two, без вариантов"])
    tail = prompts[0][-1]["content"]
    assert "#305 «только не шутер»" in tail and "#306 «и чтоб на двоих»" in tail and "одна серия" in tail
    assert "#304" not in tail.split("[Следом от")[-1], "other people's messages are not part of his series"
    assert sent == [("It Takes Two, без вариантов", 306)], "the answer goes to the newest message"
    assert bot._series_answered(CID_S, 305) and bot._series_answered(CID_S, 306) and not bot._series_answered(CID_S, 304)
    assert bot._live_inflight(CID_S, {"ids": {305, 306, 400}}) == 1, "covered messages hold no slot"


async def test_silence_also_answers_the_series(tmp_path: Path):
    bot, sent, _ = await _series_turn(tmp_path, ["[SILENT]"])
    assert sent == [] and bot._series_answered(CID_S, 306)


async def test_failed_turn_leaves_the_series_to_its_own_turns(tmp_path: Path):
    bot, sent, prompts = await _series_turn(tmp_path, ["", ""])
    assert sent == [] and len(prompts) == 2
    assert not bot._series_answered(CID_S, 305) and bot._series_map() == {}


async def test_queued_turn_of_an_answered_message_does_not_run(tmp_path: Path):
    db, settings, chat = await _init_db(tmp_path)
    try:
        bot = SlavikUserbot(settings=settings, db=db, llm=None)
        bot.me = SimpleNamespace(id=7000000001, username="slavik_userbot")
        bot.vec_mem = SimpleNamespace(index_single_message=AsyncMock())
        bot.enrichment.schedule_user_enrichment = lambda *a, **kw: None
        spent: list[int] = []
        turns: list[int] = []

        async def _quota(chat_id, uid, **kw):
            spent.append(uid)
            return SimpleNamespace(allowed=True, reason="", tier="free", should_warn=False, warning_text="")

        async def _turn(**kw):
            turns.append(kw["msg_id"])

        async def _direct(*a, **kw):
            return "direct"

        bot.quotas = SimpleNamespace(check_and_consume=_quota)
        bot._generate_and_send_reply = _turn
        bot._classify_trigger = _direct
        bot._cover_series(CID_S, [7002], "t1")
        bot._close_series(CID_S, [7002], True)

        def _event(mid: int, text: str):
            msg = SimpleNamespace(id=mid, from_id=None, post_author=None, reply_to=None, fwd_from=None, media=None,
                                  entities=None, reactions=None, grouped_id=None, date=None)

            class _Ev:
                chat_id = CID_S
                id = mid
                is_private = False
                is_channel = False
                is_group = True
                raw_text = text
                media = None
                reply_to = None
                message = msg
                sender_id = 777

                async def get_chat(self):
                    return SimpleNamespace(title="Test Chat", username="")

                async def get_sender(self):
                    return SimpleNamespace(id=777, first_name="Макс", last_name="", username="max", bot=False)

            return _Ev()

        await bot._handle_incoming(_event(7002, "и чтоб на двоих"))
        assert turns == [] and spent == [], "already answered in the series: no turn, no quota"
        await bot._handle_incoming(_event(7003, "Славик, а ещё?"))
        assert turns == [7003] and spent == [777]
        for t in list(bot._bg_tasks):
            t.cancel()
    finally:
        await db.close()


# ---------------------------------------------------------------- the mashup is for everyone, the sandbox stays Owner's
async def test_only_our_mashup_code_runs_where_the_sandbox_is_owners(tmp_path: Path, monkeypatch):
    from slavik_bot.tool_domains import archive_mashup
    from slavik_bot.tool_domains import toster_archive as ta

    monkeypatch.setattr(ta, "chat_allowed", lambda *a, **kw: True)
    monkeypatch.setattr(ta.TosterArchive, "get", staticmethod(lambda path: SimpleNamespace(available=lambda: True)))
    ran: list[str] = []

    async def _execute(chat_id, code, **kw):
        ran.append(code)
        return {"ok": True, "stdout": archive_mashup.MARK + json.dumps({"built": True, "sent": False}), "stderr": "", "files": []}

    ctx = ToolContext(
        client=SimpleNamespace(), db=SimpleNamespace(log_audit=AsyncMock()), llm=SimpleNamespace(), memory=SimpleNamespace(),
        quotas=SimpleNamespace(), sender=SimpleNamespace(), art=SimpleNamespace(), fish=SimpleNamespace(),
        sandbox=SimpleNamespace(execute=_execute), settings=Settings(db_path=tmp_path / "m.db", owner_id=1000000001),
        chat={"chat_id": -1001000001504, "enabled": 1, "allow_sandbox": 1, "sandbox_owner_only": 1},
        chat_id=-1001000001504, msg_id=5, sender_id=777, sender_name="Макс", is_owner_verified=False,
    )
    ex = ToolExecutor(ctx)
    assert "только владельцу" in await ex.execute("python_repl", {"code": "print(1)"}) and ran == []
    rep = await archive_mashup.exec_archive_mashup(ex, {"lines": [{"speaker": "Тостер", "text": "привет"}]})
    assert len(ran) == 1 and rep["ok"] is True, "the model never wrote this code: it runs"
    assert ctx.own_repl_code == "" and "только у Owner" in rep["edit_hint"]
    assert "только владельцу" in await ex.execute("python_repl", {"code": ran[0]}), "the same code sent by the model is refused"


def test_mp3_is_something_he_can_send():
    s = build_static_system_prompt(DEFAULT_PERSONAS[0], {"allow_stickers": 1}, [])
    assert "download_audio(" in s and "convert_media(" in s and "send_file(" in s
