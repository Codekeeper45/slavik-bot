"""Regression tests for v13.5 Living Personality & Scene Partner upgrade (Antigravity x Claude Opus 5.5)."""
from __future__ import annotations

from pathlib import Path

import pytest

from slavik_bot.db import Database
from slavik_bot.memory_engine.afterthought import verify_afterthought_output
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.persona import DEFAULT_PERSONAS, SLAVIK_DEEP_PROMPT, build_static_system_prompt
from slavik_bot.personality_facets import (
    AUTO_COACH_EXCLUDED_FACETS,
    SLAVIK_FACETS,
    build_facet_catalog_for_coach,
)
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.style_coach import (
    DEFAULT_STYLE_COACH_PROMPT,
    build_style_coach_context,
    format_motif_telemetry_line,
    format_style_coach_post_tool_echo,
    format_style_coach_tail_block,
)


def test_p0_style_coach_priority_budget_never_drops_stickers_or_relationships():
    """Real stickers, relationship brief, and memory MUST survive even with massive rolling_summary/lore."""
    huge_summary = {"rolling_summary": "Длинная сводка чата " * 250, "daily_pulse": "Пульс дня " * 120}
    huge_lore = [{"title": f"Лор {i}", "content": "Описание лора " * 60} for i in range(5)]
    stickers = [
        {"doc_id": 5213112951766038257, "alt_emoji": "🤨", "description": "кот-детектив щурится", "pack_short": "account_fav"},
        {"doc_id": 5215420981291560930, "alt_emoji": "😎", "description": "кот в очках с ухмылкой", "pack_short": "account_fav"},
    ]
    ctx = build_style_coach_context(
        relationship_brief="• Знакомство: близкий свой человек\n• Впечатление: Макс свой парень из Sharys Team",
        matched_stickers=stickers,
        recent_bot_replies=["Реплика 1", "Реплика 2"],
        recalled_memory="• Макса достали в соседнем чате по Uma Musume",
        summary_row=huge_summary,
        matched_lore=huge_lore,
        max_chars=2400,
    )
    assert len(ctx) <= 2400
    assert "ОТНОШЕНИЯ С СОБЕСЕДНИКОМ" in ctx
    assert "Макс свой парень" in ctx
    assert "5213112951766038257" in ctx
    assert "5215420981291560930" in ctx
    assert "ВСПОМНИЛОСЬ ИЗ ПАМЯТИ ЧАТА" in ctx


def test_p0_facets_auto_menu_removes_trickster_monopoly_and_keeps_manual_pin():
    """trickster & cool_cocky stay in SLAVIK_FACETS for manual UI pinning, but leave auto StyleCoach menu."""
    assert "trickster" in SLAVIK_FACETS and "cool_cocky" in SLAVIK_FACETS
    assert "trickster" in AUTO_COACH_EXCLUDED_FACETS and "cool_cocky" in AUTO_COACH_EXCLUDED_FACETS

    menu = build_facet_catalog_for_coach(allow_nsfw=True)
    assert "`trickster`" not in menu
    assert "`cool_cocky`" not in menu
    assert "`pissed`" in menu
    assert "`tsundere`" in menu
    assert "`flustered`" in menu
    assert "`crush`" in menu
    assert "по умолчанию ничего не пиши" in menu


def test_p0_motif_telemetry_is_neutral_and_tracks_human_uptake():
    """Objective motif count reports whether humans are playing along instead of banning live running gags."""
    bot_reps = [
        "Мне же он тушёнку выдавал",
        "Так, банку тушёнки отправим на экспертизу",
        "За тушёнку ещё отчитаешься",
    ]
    with_human = format_motif_telemetry_line(bot_reps, recent_human_texts=["Я тебе ещё тушёнки принесу!"])
    assert "от людей" in with_human
    assert "НЕ ПОВТОРЯЙ" not in with_human

    solo = format_motif_telemetry_line(bot_reps, recent_human_texts=["Совсем другая тема про код"])
    assert "только от Славика" in solo
    assert "НЕ ПОВТОРЯЙ" not in solo


def test_p1_prompt_assembler_gives_last_word_to_human_not_coach():
    """StyleCoach block must appear BEFORE the final human trigger line so GPT replies to the human."""
    assembled = assemble_chat_messages(
        static_sys="SYS",
        dyn_ctx="DYN",
        recent_msgs=[{"msg_id": 10, "sender_id": 5, "sender_name": "Макс", "text": "Меня реально достали", "is_bot": 0, "ts": 1700000000.0}],
        sender_name="Макс",
        msg_id=10,
        trigger_text="Меня реально достали",
        style_coach_block="### ЗАМЕТКА ПАРТНЁРА ПО СЦЕНЕ\nВстань рядом с Максом.",
    )
    last_content = str(assembled.messages[-1]["content"])
    idx_coach = last_content.find("ЗАМЕТКА ПАРТНЁРА ПО СЦЕНЕ")
    idx_human = last_content.find("Последнее сообщение #10 написал Макс")
    assert idx_coach >= 0 and idx_human >= 0
    assert idx_coach < idx_human


def test_p1_flexible_prosody_yes_and_budget_and_scene_partner_prompt():
    """Static prompt stays way under 18500 with flexible prosody, Yes-and, and own-voice help."""
    p = next(x for x in DEFAULT_PERSONAS if x["id"] == "slavik")
    stickers = [{"doc_id": i, "alt_emoji": "😎", "pack_short": f"p{i}", "pack_title": f"P{i}"} for i in range(1, 13)]
    nsfw_sys = build_static_system_prompt(p, {"allow_stickers": 1, "allow_nsfw": 1}, stickers)
    assert len(nsfw_sys) <= 16500
    assert "НОЛЬ `!`" not in SLAVIK_DEEP_PROMPT
    assert "контекст и живая эмоция решают больше" in SLAVIK_DEEP_PROMPT
    assert "Yes, and" in SLAVIK_DEEP_PROMPT
    assert "партнёр Славика по сцене" in DEFAULT_STYLE_COACH_PROMPT

    tail = format_style_coach_tail_block("Встань рядом с Максом", intensity="spicy")
    assert "[sticker: id]" in tail
    assert "||" in tail

    echo = format_style_coach_post_tool_echo(
        "Тон: серьёзно и по-свойски на стороне Макса.\n1. «Шутка до поиска фактов»\n2. «Вторая шутка»",
        intensity="spicy",
    )
    assert "на стороне Макса" in echo
    assert "Шутка до поиска" not in echo


@pytest.mark.asyncio
async def test_p1_afterthought_self_reflections_and_portrait_stage_persistence(tmp_path: Path):
    """Afterthought verifies `self_reflections`, and `upsert_portrait` persists non-empty `stage`."""
    parsed = {
        "episodes": [],
        "impressions": [],
        "open_loops": [],
        "visual_memories": [],
        "lessons": [],
        "self_reflections": [
            {
                "category": "taste",
                "topic": "Нейроарты и ремесло",
                "statement": "Меня реально задевает, когда мой цех списывают в утиль — хочется доказать делом.",
                "msg_id": 31183,
                "salience": 8,
            }
        ],
    }
    verified, stats = verify_afterthought_output(
        parsed,
        valid_msg_ids={31183},
        valid_user_ids={5194666323},
        valid_media_refs=set(),
        chat_id=-1002882360485,
    )
    assert stats["kept"] == 1
    assert len(verified["self_reflections"]) == 1
    assert verified["self_reflections"][0]["category"] == "taste"

    db = Database(tmp_path / "v135_stage.db")
    await db.connect()
    try:
        eng = MemoryEngine(db)
        await eng.ensure_schema()
        await db.upsert_chat(-100555, "Sharys", "", "supergroup")
        await eng.upsert_portrait(
            chat_id=-100555,
            user_id=42,
            display_name="Макс",
            portrait="Давний участник чата",
            respect=5,
            trust=5,
            friction=1,
            dynamic_note="Свой парень",
        )
        cur = await eng.ro_conn.execute("SELECT stage FROM portrait_details WHERE display_name = 'Макс' LIMIT 1")
        row = await cur.fetchone()
        assert row is not None and row["stage"] in ("close", "ally")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_v1352_no_spontaneous_hijack_when_context_ai_enabled_and_spontaneous_cooldown(tmp_path: Path):
    """Blind spontaneous coin-flip never bypasses context_ai, standalone spontaneous has cooldown, ScaleDown uses 0.62."""
    from types import SimpleNamespace
    from slavik_bot.config import Settings
    from slavik_bot.tg_client import SlavikUserbot

    db = Database(tmp_path / "v1352_trig.db")
    await db.connect()
    try:
        cid = -1002091083757
        await db.upsert_chat(cid, title="ForgetMe | Comms", username="forgetmeai_chat", chat_type="supergroup")

        class _FakeLLM:
            def __init__(self, score: float, model: str = "openrouter/scaledown/classify-1"):
                self.score = score
                self.model = model

            async def decision_evaluate(self, **kw):
                return {"answers": {"should_reply": {"noul": self.score}}, "model": self.model}

        settings = Settings(db_path=tmp_path / "v1352_trig.db", cache_dir=tmp_path / "cache")
        llm = _FakeLLM(score=0.587)
        bot = SlavikUserbot(settings=settings, db=db, llm=llm)
        bot.me = SimpleNamespace(id=6783932220, username="slavik_sweet")
        bot.client = SimpleNamespace()
        await bot.bootstrap_defaults()

        class _Ev:
            def __init__(self, mid: int, txt: str):
                self.chat_id = cid
                self.id = mid
                self.sender_id = 555
                self.is_reply = False
                self.raw_text = txt
                self.message = SimpleNamespace(id=mid, media=None, reply_to=None)

            async def get_sender(self):
                return SimpleNamespace(id=555, first_name="Yaroslav", last_name="", username="yaro", bot=False)

        # 1. Both allow_context_ai=1 AND allow_spontaneous=1 (chance=1.0): blind random MUST NOT bypass AI,
        # and ScaleDown noise score 0.587 MUST skip (eff_threshold=0.62 at threshold=0.68).
        chat_both = {
            "chat_id": cid, "title": "ForgetMe", "enabled": 1, "allow_mentions": 1,
            "allow_spontaneous": 1, "spontaneous_chance": 1.0,
            "allow_context_ai": 1, "context_reply_threshold": 0.68, "context_reply_cooldown_sec": 25,
            "active_hours": "",
        }
        res_noise = await bot._classify_trigger(_Ev(225179, "Петух он ебаный вообще"), "Петух он ебаный вообще", chat_both, False)
        assert res_noise is None

        # 2. ScaleDown genuinely strong moment (0.65 >= 0.62) DOES trigger context_ai (after clearing skip anti-burst)
        bot._last_ctx_decision_ts.clear()
        llm.score = 0.65
        res_good = await bot._classify_trigger(_Ev(225180, "Кто пробовал новый API и как вам?"), "Кто пробовал новый API и как вам?", chat_both, False)
        assert res_good == "context_ai"

        # 3. Standalone allow_spontaneous=1 (allow_context_ai=0): fires once, then enforces cooldown (no double-tap 14s later!)
        chat_spont_only = dict(chat_both, allow_context_ai=0)
        assert await bot._classify_trigger(_Ev(225190, "первая длинная фраза в чат"), "первая длинная фраза в чат", chat_spont_only, False) == "spontaneous"
        assert await bot._classify_trigger(_Ev(225191, "вторая длинная фраза через 5 сек"), "вторая длинная фраза через 5 сек", chat_spont_only, False) is None
        assert bot._trigger_meta.get((cid, 225191), {}).get("reason") == "spontaneous_skip:cooldown"

        # 4. Autonomous prompt cue encourages [SILENT] instead of canned bystander roasts
        p_ctx = assemble_chat_messages(
            static_sys="SYS",
            dyn_ctx="",
            recent_msgs=[{"msg_id": 225179, "ts": 1796910320.0, "sender_id": 555, "sender_name": "Yaroslav", "is_bot": 0, "text": "Петух он ебаный"}],
            sender_name="Yaroslav",
            msg_id=225179,
            trigger_text="Петух он ебаный",
            trigger_kind="context_ai",
        )
        tail = p_ctx.messages[-1]["content"]
        assert "Молчать (`[SILENT]`) здесь абсолютно нормально" in tail
        assert "дежурную подъёбку комментатора" in tail
    finally:
        await db.close()
