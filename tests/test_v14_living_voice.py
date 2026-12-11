"""v14.0: the 7-8 December voice is back, code gives facts and the AI decides.

Every test runs on a real `Database`; nothing here touches Telegram or a model provider.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from slavik_bot.db import Database
from slavik_bot.diagnostics import DiagnosticsMonitor
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory import MemoryManager
from slavik_bot.persona import DEFAULT_PERSONAS, SLAVIK_DEEP_PROMPT, build_static_system_prompt
from slavik_bot.style_coach import DEFAULT_STYLE_COACH_PROMPT, build_style_coach_context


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
