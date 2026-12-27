"""Tests for v37.12 factual context fidelity fixes (from 260-turn context audit):
1. Vision missing-media/refusal boilerplate is rejected (`is_usable_vision_desc`) and NEVER saved as `media_desc` or `gif_gallery`.
2. `get_chat_digest` + `_fetch_tg_history` preserve audio/document filenames and `->#reply_id` anchors.
3. `Embro (с аккаунта Славика)` keeps exact contract substring AND clarifies `[в чате видно от имени Славика]`.
4. `StyleCoach` `_compact_recent_dialogue` keeps `mdesc[:260]` and resolves `reply_to_msg_id` target snippets across gaps/extra_reply_targets.
"""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.llm import LLMClient, is_usable_vision_desc
from slavik_bot.memory import format_history_lines
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.style_coach import _compact_recent_dialogue
from slavik_bot.tool_domains.chat_history_digest import run_chat_digest
from slavik_bot.config import Settings


def test_is_usable_vision_desc_blocks_real_toster_823128_boilerplate():
    # Real failure captured in Toster #823128
    assert is_usable_vision_desc(
        "Гифка в сообщении отсутствует, поэтому её сюжет, действия и текст в кадре я увидеть не могу. "
        "Прикрепите файл ещё раз — и я кратко опишу его динамику и суть."
    ) is False
    assert is_usable_vision_desc("Изображение не было приложено к запросу, не могу его описать.") is False
    assert is_usable_vision_desc("No image was provided in the message.") is False
    assert is_usable_vision_desc("") is False

    # Valid descriptions MUST pass (including "Текст на картинке/изображении/фото/стикере отсутствует")
    assert is_usable_vision_desc("Маленький рыжий котёнок сладко зевает на руках, реакция умиления.") is True
    assert is_usable_vision_desc("Нацуки сердится, текст отсутствует, подходит для выражения недовольства и раздражения.") is True
    assert is_usable_vision_desc("На фото изображён зимний пейзаж. Текст на изображении отсутствует.") is True
    assert is_usable_vision_desc("Аниме-девушка с косичками. Текст на картинке отсутствует.") is True
    assert is_usable_vision_desc("Мужчина в чёрном худи. Текст на стикере отсутствует.") is True
    assert is_usable_vision_desc("Скриншот демо-магазина: корзина пуста 0 ₽, внизу зелёный баннер заказа на 12 857 ₽.") is True


@pytest.mark.asyncio
async def test_vision_describe_falls_over_on_missing_media_boilerplate(tmp_path: Path):
    st = Settings(
        db_path=tmp_path / "vis.db",
        owner_id=1,
        google_genai_api_keys=("AIzaFake1",),
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="ck",
    )
    llm = LLMClient(st)
    try:
        calls: list[str] = []

        async def _fake_cc(messages, **kw):
            calls.append(kw["model"])
            if len(calls) == 1:
                return {"content": "Гифка в сообщении отсутствует, поэтому её сюжет я увидеть не могу.", "model": kw["model"]}
            return {"content": "Кот машет лапой и смеётся.", "model": kw["model"]}

        llm.chat_complete = _fake_cc
        out = await llm.vision_describe(b"\xff\xd8\xff\xe0" + b"0" * 128, model="gemini-3.5-flash-lite", fallback_models=["custom/muse-ember-1.1"])
        assert out == "Кот машет лапой и смеётся."
        assert len(calls) == 2
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_chat_digest_keeps_audio_filename_and_reply_anchor():
    # Reproduces Sharys #46332 -> #46285 audio resolution previously lost as bare [аудио]
    rows = [
        {
            "msg_id": 46285,
            "ts": 1700000000.0,
            "date_local": "2026-12-27 01:21",
            "sender_id": 100,
            "sender_name": "Алексей",
            "text": "Сделай песню про Добрую Миту",
            "reply_to_msg_id": None,
            "media_kind": "",
            "media_desc": "",
            "is_bot": False,
        },
        {
            "msg_id": 46332,
            "ts": 1700003600.0,
            "date_local": "2026-12-27 11:54",
            "sender_id": 1,
            "sender_name": "Embro",
            "text": "",
            "reply_to_msg_id": 46285,
            "media_kind": "audio",
            "media_desc": "",
            "file_name": "Ты — мой тихий свет.mp3",
            "is_bot": False,
        },
    ]
    fake_exec = SimpleNamespace(
        ctx=SimpleNamespace(thread_id=0, chat_id=-1001, turn_id="t1", db=None, chat={}, settings=None, llm=None),
        _resolve_time_bounds=lambda **kw: (None, None, "recent"),
        _resolve_topic_ids=AsyncMock(return_value=(None, {})),
        _fetch_tg_history=AsyncMock(return_value=(rows, "последние 3 дня")),
    )
    out = await run_chat_digest(fake_exec, period="last_3d", limit=100)
    assert "#46332 ->#46285" in out
    assert "Ты — мой тихий свет.mp3" in out


def test_owner_via_account_label_clarification_and_style_coach_reply_and_mdesc():
    owner = 1529155574
    owner_msg = {
        "msg_id": 1280856,
        "ts": time.time() - 60,
        "sender_id": owner,
        "sender_name": "Embro (с аккаунта Славика)",
        "sender_username": "",
        "reply_to_msg_id": None,
        "text": "А вот наш семейный портрет с Нявкой, моей женой",
        "media_type": "фото",
        "media_desc": "",
        "is_bot": 0,
    }
    assembled = assemble_chat_messages(
        static_sys="sys", dyn_ctx="tail", recent_msgs=[owner_msg],
        sender_name="Майкл", msg_id=1280861, trigger_text="почему ты девочка", owner_id=owner,
    )
    joined_asm = "\n".join(str(m.get("content") or "") for m in assembled.messages)
    assert "Embro (с аккаунта Славика) [в чате видно от имени Славика]" in joined_asm
    assert any("Embro (с аккаунта Славика) [в чате видно от имени Славика]" in ln for ln in format_history_lines([owner_msg], owner_id=owner))

    # StyleCoach context: long mdesc (up to 260 chars, fixing Socrate #41840) + reply target snippet (fixing Toster #821450)
    long_desc = (
        "Скриншот демо-магазина электроники: сверху написано корзина пока пуста 0 рублей, "
        "товары добавляются кнопкой в корзину, но прямо внизу страницы отображается зелёный баннер — "
        "оформлен демонстрационный заказ на сумму 12 857 демо-рублей с подтверждением оплаты."
    )
    assert len(long_desc) > 200
    msgs = [
        {"msg_id": 100, "ts": time.time() - 90, "sender_id": 10, "sender_name": "ШЛЯПА", "text": "Славик нарисуй мою аватарку в виде колобка", "is_bot": 0},
        {"msg_id": 101, "ts": time.time() - 80, "sender_id": 11, "sender_name": "Кто-то", "text": "шумная реплика 1", "is_bot": 0},
        {"msg_id": 102, "ts": time.time() - 70, "sender_id": 12, "sender_name": "Valeim", "text": "переводи мне зп", "media_type": "фото", "media_desc": long_desc, "is_bot": 0},
        {"msg_id": 103, "ts": time.time() - 60, "sender_id": 13, "sender_name": "Лур", "reply_to_msg_id": 100, "text": "Славик нарисуй, пожалуйста", "is_bot": 0},
        {"msg_id": 104, "ts": time.time() - 50, "sender_id": 14, "sender_name": "Аня", "reply_to_msg_id": 50, "text": "вот про эту схему", "is_bot": 0},
    ]
    extra = {50: {"msg_id": 50, "sender_name": "Костя", "text": "Схема рероута Neon через прокси", "is_bot": 0}}
    sc_txt = _compact_recent_dialogue(msgs, max_items=16, owner_id=owner, extra_reply_targets=extra)
    # 1) Full 12 857 amount beyond char 140 survives!
    assert "12 857" in sc_txt
    # 2) Reply across gap >= 2 includes target sender & text snippet!
    assert "->#100 от ШЛЯПА: «Славик нарисуй мою аватарку в виде колобка»" in sc_txt
    # 3) Out-of-window reply via extra_reply_targets includes target sender & text snippet!
    assert "->#50 от Костя: «Схема рероута Neon через прокси»" in sc_txt
