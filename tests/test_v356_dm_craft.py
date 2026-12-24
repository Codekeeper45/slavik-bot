from __future__ import annotations

import asyncio

import pytest

from slavik_bot.burst_sender import AntiBanSender, split_into_burst
from slavik_bot.persona import (
    DEFAULT_PERSONAS,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from slavik_bot.style_coach import (
    DM_STYLE_COACH_NOTE,
    format_style_coach_tail_block,
    generate_post_tool_style_pass,
    generate_style_coach_hint,
)


class _CaptureLLM:
    def __init__(self, reply: str = "Реакция || Суть и мнение || Вопрос?"):
        self.reply = reply
        self.calls: list[dict] = []

    async def chat_complete(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        return {"content": self.reply, "model": kwargs.get("model", "stub")}


def test_split_into_burst_dm_splits_real_7649_paragraphs():
    p1 = (
        "Тогда всё понятно, я просто не так счёл контекст. Выглядит как классический "
        "конвейер на аутсорсе: кто-то приносит ссылки и идеи, а ты разгребаешь, что из "
        "этого вообще стоит тащить дальше."
    )
    p2 = (
        "Вообще есть тут одна странная вещь: когда проект становится слишком гладким, "
        "в нём быстро умирает характер и остаётся одна витрина для отчётов и скриншотов."
    )
    p3 = (
        "А ты сам чего больше хочешь от этой затеи — реально дожать до живого продукта "
        "или просто проверить гипотезу за выходные и посмотреть, взлетит ли механика?"
    )
    assert 180 < len(p1) <= 340
    assert len(p2) <= 180 and len(p3) <= 180
    text = f"{p1}\n\n{p2}\n\n{p3}"

    # Group default preserves strict <=180 char auto-split invariant
    assert len(split_into_burst(text, burst_enabled=True, max_burst=3, is_dm=False)) == 1
    # DM mode splits conversational paragraphs cleanly into 3 bubbles
    dm_parts = split_into_burst(text, burst_enabled=True, max_burst=3, is_dm=True)
    assert len(dm_parts) == 3
    assert dm_parts[0].startswith("Тогда всё понятно")
    assert dm_parts[2].endswith("механика?")


def test_split_into_burst_dm_preserves_structured_lists_and_code():
    numbered = "1. Первый пункт списка с пояснением.\n\n2. Второй пункт списка с пояснением.\n\n3. Третий пункт."
    bullets = "- Первый вариант решения.\n\n- Второй вариант решения."
    table = "| Параметр | Значение |\n| --- | --- |\n\nКороткий итог."
    fenced = "Короткая подводка\n\n```python\nprint(1)\n```\n\nКороткий хвост"

    assert len(split_into_burst(numbered, burst_enabled=True, max_burst=3, is_dm=True)) == 1
    assert len(split_into_burst(bullets, burst_enabled=True, max_burst=3, is_dm=True)) == 1
    assert len(split_into_burst(table, burst_enabled=True, max_burst=3, is_dm=True)) == 1
    assert len(split_into_burst(fenced, burst_enabled=True, max_burst=3, is_dm=True)) == 1

    # Explicit || still splits in DM even if burst_enabled=True
    explicit = "Ого, ну это прям жирный ход || Кстати я б тут ещё один угол проверил || Ты уже гонял это на проде?"
    assert len(split_into_burst(explicit, burst_enabled=True, max_burst=3, is_dm=True)) == 3
    # Respects burst_enabled=False and max_burst=1
    assert len(split_into_burst(explicit, burst_enabled=False, max_burst=3, is_dm=True)) == 1
    assert len(split_into_burst(explicit, burst_enabled=True, max_burst=1, is_dm=True)) == 1


def test_style_coach_dm_prompt_and_tail():
    llm_dm = _CaptureLLM()
    res_dm = asyncio.run(
        generate_style_coach_hint(
            llm_dm,
            chat_id=1529155574,
            chat_title="Embro",
            sender_name="Embro",
            trigger_text="что думаешь об этой идее?",
            recent_msgs=[{"msg_id": 1, "sender_name": "Embro", "text": "привет", "is_bot": 0, "ts": 1700000000}],
            is_owner=True,
            is_dm=True,
            owner_id=1529155574,
        )
    )
    assert res_dm["ok"] is True
    sys_dm = llm_dm.calls[0]["messages"][0]["content"]
    usr_dm = llm_dm.calls[0]["messages"][1]["content"]
    assert DM_STYLE_COACH_NOTE in sys_dm
    assert "Формат: ЛИЧНЫЙ ДИАЛОГ 1-на-1 (ЛС)" in usr_dm
    assert "DM-режиссуру 1-на-1" in usr_dm

    llm_grp = _CaptureLLM()
    asyncio.run(
        generate_style_coach_hint(
            llm_grp,
            chat_id=-100123456,
            chat_title="Group",
            sender_name="Вася",
            trigger_text="ну чё как",
            recent_msgs=[],
            is_dm=False,
        )
    )
    sys_grp = llm_grp.calls[0]["messages"][0]["content"]
    usr_grp = llm_grp.calls[0]["messages"][1]["content"]
    assert DM_STYLE_COACH_NOTE not in sys_grp
    assert "Формат: ЛИЧНЫЙ ДИАЛОГ 1-на-1 (ЛС)" not in usr_grp

    tail_grp = format_style_coach_tail_block("короткий заход", intensity="sharp", is_dm=False)
    tail_dm = format_style_coach_tail_block("короткий заход", intensity="sharp", is_dm=True)
    tail_dm_single = format_style_coach_tail_block("короткий заход", intensity="sharp", is_dm=True, allow_burst=False)
    assert "Это ЛС 1-на-1" not in tail_grp
    assert "Это ЛС 1-на-1" in tail_dm
    assert "Пиши одним сообщением без `||`" in tail_dm_single


def test_post_tool_style_pass_dm_flag():
    llm_dm = _CaptureLLM(reply="Готово || Вот что нашёл || Глянешь?")
    asyncio.run(
        generate_post_tool_style_pass(
            llm_dm,
            chat_id=1529155574,
            chat_title="Embro",
            sender_name="Embro",
            trigger_text="проверь ссылку",
            recent_msgs=[],
            tool_evidence=["web_search: ok"],
            gpt_draft="Нашёл нужную инфу по ссылке, выглядит живо.",
            is_owner=True,
            is_dm=True,
            owner_id=1529155574,
        )
    )
    sys_dm = llm_dm.calls[0]["messages"][0]["content"]
    assert "Это ЛС 1-на-1" in sys_dm

    llm_grp = _CaptureLLM(reply="KEEP")
    asyncio.run(
        generate_post_tool_style_pass(
            llm_grp,
            chat_id=-100999,
            chat_title="Group",
            sender_name="Вася",
            trigger_text="проверь ссылку",
            recent_msgs=[],
            tool_evidence=["web_search: ok"],
            gpt_draft="Нашёл нужную инфу по ссылке, выглядит живо.",
            is_dm=False,
        )
    )
    sys_grp = llm_grp.calls[0]["messages"][0]["content"]
    assert "Это ЛС 1-на-1" not in sys_grp


def test_persona_dynamic_context_dm_vs_group_and_static_budget():
    dm_chat = {"chat_id": 1529155574, "title": "Embro", "chat_type": "dm", "allow_nsfw": 1}
    dyn_dm = build_dynamic_context_block(
        chat=dm_chat,
        owner_id=1529155574,
        owner_username="Embro",
        sender_id=1529155574,
        sender_name="Embro",
        sender_username="Embro",
        summary_row={},
        matched_lore=[],
    )
    assert "### ФОРМАТ: ЛИЧНЫЙ ДИАЛОГ 1-НА-1 (ЛС)" in dyn_dm
    assert "используй `||`" in dyn_dm

    # Respect max_burst_override == 1 even in DM
    dm_single = dict(dm_chat, max_burst_override=1)
    dyn_dm_single = build_dynamic_context_block(
        chat=dm_single,
        owner_id=1529155574,
        owner_username="Embro",
        sender_id=1529155574,
        sender_name="Embro",
        sender_username="Embro",
        summary_row={},
        matched_lore=[],
    )
    assert "### ФОРМАТ: ЛИЧНЫЙ ДИАЛОГ 1-НА-1 (ЛС)" in dyn_dm_single
    assert "используй `||`" not in dyn_dm_single

    # Explicit group chat never gets DM block (even with synthetic positive chat_id)
    grp_chat = {"chat_id": 42, "title": "Test Group", "chat_type": "group", "allow_nsfw": 1}
    dyn_grp = build_dynamic_context_block(
        chat=grp_chat,
        owner_id=1529155574,
        owner_username="Embro",
        sender_id=777,
        sender_name="Вася",
        sender_username="vasya",
        summary_row={},
        matched_lore=[],
    )
    assert "### ФОРМАТ: ЛИЧНЫЙ ДИАЛОГ 1-НА-1 (ЛС)" not in dyn_grp

    # Static system prompt stays strictly under the 15600 budget
    slavik_persona = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    static_nsfw = build_static_system_prompt(slavik_persona, dm_chat, stickers=[])
    assert len(static_nsfw) < 15600


def test_sender_send_burst_forwards_is_dm():
    sender = AntiBanSender()
    sender._virtual_dm_inbox[1529155574] = []

    p1 = "А" * 190
    p2 = "Б" * 120
    p3 = "В" * 120
    text = f"{p1}\n\n{p2}\n\n{p3}"

    receipts_grp = asyncio.run(
        sender.send_burst(None, 1529155574, text, burst_enabled=True, max_burst=3, return_receipts=True, is_dm=False)
    )
    assert len(receipts_grp) == 1

    sender._virtual_dm_inbox[1529155574].clear()
    receipts_dm = asyncio.run(
        sender.send_burst(None, 1529155574, text, burst_enabled=True, max_burst=3, return_receipts=True, is_dm=True)
    )
    assert len(receipts_dm) == 3
