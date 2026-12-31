"""Review 06.12 (v10.5): Slavik decides vague requests himself, group portraits keep every avatar (cast sheet past the
image slots, per-person check), the move-to-topic tool says what it does, and a repeated request carries a factual note."""
from __future__ import annotations

import io
import types
from collections import OrderedDict
from pathlib import Path

import pytest
from PIL import Image

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import SLAVIK_DEEP_PROMPT
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.batch_helpers import (
    MAX_ART_PARTICIPANTS,
    REF_IMAGE_SLOTS,
    layout_ref_slots,
    make_avatar_cast_sheet,
)
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS

CHAT, EMBRO, BOT = -1002882360485, 1529155574, 777


def test_prompt_tells_him_to_decide_not_to_ask():
    assert "Переспрашивай **ТОЛЬКО после реального поиска**" not in SLAVIK_DEEP_PROMPT
    assert "без уточнений" in SLAVIK_DEEP_PROMPT and "сам выбери трактовку" in SLAVIK_DEEP_PROMPT
    assert "напиши ещё раз, когда" in SLAVIK_DEEP_PROMPT      # named as the thing not to do


def test_move_tool_description_says_it_moves_pictures():
    d = next(t for t in TOOL_SCHEMAS if t["function"]["name"] == "delete_my_message")["function"]["description"]
    assert "move_to_topic" in d and "альбом" in d and "раздел" in d


def test_ref_layout_keeps_everyone():
    # family portrait 06.12 #756911: 2 vault refs + 6 people -> 3 avatars alone, 3 on one sheet, nobody lost
    ex, single, sheet, dropped = layout_ref_slots(["сейф#1", "сейф#2"], ["A", "B", "C", "D", "E", "F"])
    assert ex == ["сейф#1", "сейф#2"] and single == ["A", "B", "C"] and sheet == ["D", "E", "F"] and dropped == []
    assert len(ex) + len(single) + (1 if sheet else 0) == REF_IMAGE_SLOTS
    # everything fits -> no sheet
    assert layout_ref_slots(["фото #5"], ["A", "B"]) == (["фото #5"], ["A", "B"], [], [])
    # whole chat: 14 people, no other refs -> 5 alone + 9 on the sheet
    people = [f"P{i}" for i in range(14)]
    ex, single, sheet, dropped = layout_ref_slots([], people)
    assert len(single) == 5 and len(sheet) == 9 and dropped == []
    # explicit refs fill every slot -> avatars are reported as not fitting, never silently gone
    ex, single, sheet, dropped = layout_ref_slots([f"фото #{i}" for i in range(7)], ["A"])
    assert len(ex) == 6 and dropped == ["фото #6", "A"]
    assert MAX_ART_PARTICIPANTS >= 12


def _png(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (300, 300), color).save(buf, format="PNG")
    return buf.getvalue()


def test_cast_sheet_is_one_captioned_image():
    raw, mime = make_avatar_cast_sheet([("Konorij", _png("red"), "image/png"), ("Мужичок", _png("blue"), "image/png"),
                                        ("Nds", _png("green"), "image/png")])
    im = Image.open(io.BytesIO(raw))
    assert mime == "image/jpeg" and im.width >= 2 * 256
    px = im.convert("RGB")
    assert px.getpixel((128, 34 + 128))[0] > 200            # tile 1 red
    assert px.getpixel((256 + 128, 34 + 128))[2] > 200      # tile 2 blue


@pytest.mark.asyncio
async def test_repeat_note_reports_what_the_earlier_turn_sent(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "rep.db", owner_id=EMBRO)
    db = Database(settings.db_path)
    await db.connect()
    try:
        bot = object.__new__(SlavikUserbot)
        bot.db, bot.settings = db, settings
        bot._recent_trigger_texts = {}
        bot._recent_bot_turns = OrderedDict()
        ask = "Славик найди новые куча антов по этой теме и накидай сюдды"
        assert await bot._repeat_request_note(CHAT, EMBRO, 26829, ask) == ""          # first time: nothing
        await db.save_message(chat_id=CHAT, msg_id=26850, sender_id=BOT, sender_name="Славик", sender_username="",
                              reply_to_msg_id=26829, text="Мита от SketchyTodd", media_type="фото",
                              media_desc="арт", is_bot=True)
        bot._recent_bot_turns[(CHAT, 26850)] = {"trigger_msg_id": 26829, "bot_msg_id": 26850}
        note = await bot._repeat_request_note(CHAT, EMBRO, 26830, ask + "  ")
        assert "#26830" in note and "#26829" in note and "#26850" in note and "Мита" in note
        assert "сам реши" in note
        # someone else saying the same, or a different text: no note
        assert await bot._repeat_request_note(CHAT, 42, 26831, ask) == ""
        assert await bot._repeat_request_note(CHAT, EMBRO, 26834, "Найди что то похлеще") == ""
        # short replies like «ок» are never treated as repeats
        assert await bot._repeat_request_note(CHAT, EMBRO, 26835, "ок") == ""
        assert await bot._repeat_request_note(CHAT, EMBRO, 26836, "ок") == ""
    finally:
        await db.close()


def test_repeat_note_reaches_the_turn_prompt():
    from tests._source_sets import read_source_set
    src = read_source_set("tg_client")
    assert "### ПОВТОР ПРОСЬБЫ" in src and "repeat_note=repeat_note" in src
    assert types  # keep import used
