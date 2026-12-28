"""Personality modes pinned by Embro (`/слрежим`, `/слграни`, web panel) and the `slavik_*` personas.

Since v14 nothing chooses an emotion for Slavik: the automatic coach palette, parsing and momentum are gone.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.personality_facets import (
    MAX_ACTIVE_FACETS,
    SLAVIK_FACETS,
    format_pinned_facets_block,
    list_facets_meta,
    normalize_facet_list,
)
from slavik_bot.style_coach import (
    DEFAULT_STYLE_COACH_MODE,
    format_style_coach_post_tool_echo,
    format_style_coach_tail_block,
    generate_style_coach_hint,
)


def test_facet_normalization_aliases_and_cap_3():
    assert normalize_facet_list("цундере + смущённый + флирт") == ["tsundere", "flustered", "flirty"]
    assert normalize_facet_list("cool, expert, trickster, pissed, paranoid") == [
        "cool_cocky",
        "geek_expert",
        "trickster",
    ]
    assert len(normalize_facet_list("a, b, flirty, crush, rival, pissed")) == MAX_ACTIVE_FACETS
    assert normalize_facet_list("авто") == []
    assert normalize_facet_list("base") == []
    assert normalize_facet_list(["влюблённый", "цундере", "влюблённый"]) == ["crush", "tsundere"]


def test_non_contradictory_slavik_personas_inherit_core_and_stay_in_budget():
    by_id = {p["id"]: p for p in DEFAULT_PERSONAS}
    for pid in (
        "slavik_tsundere",
        "slavik_flirty",
        "slavik_geek",
        "slavik_cocky",
        "slavik_trickster",
        "slavik_paranoid",
    ):
        assert pid in by_id, f"Missing persona {pid}"
        sys_p = build_static_system_prompt(by_id[pid], {"allow_stickers": 1}, [])
        # Inherits full core DNA instead of wiping Slavik's brain!
        assert "Ты — Славик (иногда тебя называют Слава" in sys_p
        assert "ПОСТОЯННАЯ СТОРОНА ЛИЧНОСТИ" in sys_p

    # Base slavik prompt still strictly within 18500 budget with 12 stickers
    max_stickers = [{"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "pk", "description": "x" * 90} for i in range(12)]
    assert len(build_static_system_prompt(by_id["slavik"], {"allow_stickers": 1}, max_stickers)) <= 18500


def test_pinned_modes_are_the_only_modes():
    blk = format_pinned_facets_block(["tsundere", "flustered", "flirty"], allow_nsfw=True)
    assert "3 в 1" in blk
    assert "Цундере [закреплено в чате]" in blk and "Смущённый" in blk
    assert "18+" in blk  # the 18+ side of a pinned mode shows only in an 18+ chat
    assert "18+" not in format_pinned_facets_block(["flirty"], allow_nsfw=False)
    assert format_pinned_facets_block([]) == ""

    # A pinned mode reaches the model even when the director gave no note
    tail = format_style_coach_tail_block("", pinned_facets=["geek_expert", "cool_cocky"])
    assert "КОМБИНАЦИЯ ГРАНЕЙ ХАРАКТЕРА" in tail
    assert "Эксперт-гик" in tail and "Крутой" in tail
    # ...and with no pinned mode the code proposes none
    assert "ГРАН" not in format_style_coach_tail_block("Подколи за опоздание")


@pytest.mark.asyncio
async def test_db_persona_facets_persistence_and_catalog(tmp_path: Path):
    db = Database(tmp_path / "v132.db")
    await db.connect()
    try:
        cid = -1009911
        await db.upsert_chat(cid, "Facets Chat", "", "supergroup")
        ch = await db.update_chat(cid, persona_facets="цундере + смущённый + флирт + злой")
        assert ch["persona_facets"] == "tsundere,flustered,flirty"

        ch_auto = await db.update_chat(cid, persona_facets="авто")
        assert ch_auto["persona_facets"] == ""

        meta = list_facets_meta()
        assert len(meta) == len(SLAVIK_FACETS) == 15
        assert len(list_facets_meta(include_nsfw=False)) == 14
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_style_coach_is_the_8_december_director():
    assert DEFAULT_STYLE_COACH_MODE == "full"
    captured: dict = {}

    class _CapLLM:
        async def chat_complete(self, messages, **kwargs):
            captured["messages"] = messages
            captured.update(kwargs)
            return {"content": "Дерзкий заход напрямую.\n1) Это ты сейчас на комплимент напрашиваешься", "model": "opencode-go/glm-5.3-flash"}

    out = await generate_style_coach_hint(
        _CapLLM(),
        chat_id=-1001, chat_title="Test", sender_name="Макс", trigger_text="Ну удиви меня", recent_msgs=[],
        extra_context="x" * 5000,
    )
    assert out["ok"] is True
    assert captured["temperature"] == 0.95 and captured["max_tokens"] == 700
    assert captured["messages"][1]["content"].count("x") >= 4200  # context budget of 8 December
    assert "ПАЛИТРА" not in captured["messages"][0]["content"] and "ГРАНИ" not in captured["messages"][0]["content"]

    tail = format_style_coach_tail_block(out["hint"], intensity="sharp")
    assert out["hint"] in tail
    echo = format_style_coach_post_tool_echo(out["hint"], intensity="sharp")
    assert "Дерзкий заход" in echo
