"""v13.2 regression & unit tests:
- Anti-paraphrase & natural 1st/2nd vs 3rd-person frequency cues (NO hard bans!)
- Composable 1-3 personality facets (auto AI-driven + per-(chat, user) momentum + pinned combos)
- Non-contradictory `slavik_*` personas inheriting `SLAVIK_DEEP_PROMPT`
- DB `persona_facets` persistence & `/api/personas` facets catalog
"""
from __future__ import annotations

from pathlib import Path

import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import DEFAULT_PERSONAS, SLAVIK_DEEP_PROMPT, build_static_system_prompt
from slavik_bot.personality_facets import (
    MAX_ACTIVE_FACETS,
    SLAVIK_FACETS,
    FacetStateTracker,
    format_active_facets_block,
    list_facets_meta,
    normalize_facet_list,
    parse_style_coach_facets,
    resolve_active_facets,
)
from slavik_bot.style_coach import (
    DEFAULT_STYLE_COACH_MODE,
    detect_speech_cliche_repetition,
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


def test_parse_style_coach_facets_and_clean_hint():
    f2, b2, h2 = parse_style_coach_facets("ГРАНИ: tsundere + flustered\nОтреагируй коротко, колюче и без пересказа.")
    assert f2 == ["tsundere", "flustered"]
    assert b2 is False
    assert "ГРАНИ" not in h2 and "колюче" in h2

    f3, b3, h3 = parse_style_coach_facets("**ГРАНИ**: крутой + флирт + трикстер\nДерзкий заход напрямую на «ты».")
    assert f3 == ["cool_cocky", "flirty", "trickster"]
    assert b3 is False
    assert h3 == "Дерзкий заход напрямую на «ты»."

    fb, eb, hb = parse_style_coach_facets("ГРАНИ: base\nСпокойно помоги по делу.")
    assert fb == []
    assert eb is True
    assert hb == "Спокойно помоги по делу."

    fn, en, hn = parse_style_coach_facets("Обычная заметка без строки граней")
    assert fn == [] and en is False and hn == "Обычная заметка без строки граней"


def test_resolve_active_facets_auto_pinned_and_combo_cap():
    # Auto mode: AI chooses 2 facets
    assert resolve_active_facets(ai_facets=["crush", "tsundere"]) == ["crush", "tsundere"]
    # Auto mode: explicit base clears momentum
    assert resolve_active_facets(ai_explicit_base=True, momentum_facets=["pissed"]) == []
    # Auto mode: when AI skipped, momentum carries over
    assert resolve_active_facets(momentum_facets=["paranoid", "trickster"]) == ["paranoid", "trickster"]
    # Pinned 1 facet + AI adds 2 -> 3 total
    assert resolve_active_facets(pinned_facets=["tsundere"], ai_facets=["flustered", "crush", "rival"]) == [
        "tsundere",
        "flustered",
        "crush",
    ]
    # Pinned 3 facets caps cleanly at 3
    assert resolve_active_facets(
        pinned_facets=["cool_cocky", "flirty", "trickster"],
        ai_facets=["pissed"],
    ) == ["cool_cocky", "flirty", "trickster"]


def test_facet_state_tracker_per_user_isolation_and_decay():
    tr = FacetStateTracker(ttl_sec=600.0, default_turns=2)
    t0 = 1_000_000.0
    tr.record(-1001, 10, ["crush", "tsundere"], now=t0)
    tr.record(-1001, 20, ["cool_cocky", "geek_expert"], now=t0)

    # Isolated per participant in the same chat!
    assert tr.get(-1001, 10, now=t0 + 10) == ["crush", "tsundere"]
    assert tr.get(-1001, 20, now=t0 + 10) == ["cool_cocky", "geek_expert"]

    # Momentum consumes naturally after turns_left runs out
    assert tr.record(-1001, 10, (), consume_only=True, now=t0 + 20) == ["crush", "tsundere"]
    assert tr.record(-1001, 10, (), consume_only=True, now=t0 + 30) == []
    assert tr.get(-1001, 10, now=t0 + 35) == []

    # TTL expiration clears stale momentum
    assert tr.get(-1001, 20, now=t0 + 700) == []


def test_anti_paraphrase_and_third_person_frequency_nudge_no_hard_ban():
    # Single 3rd-person witty remark -> ZERO warnings (Slavik freely chooses!)
    w_one = detect_speech_cliche_repetition(
        ["Owner устроил совещание с самим собой", "Нормальный ответ напрямую на ты"],
        participant_names=["Owner", "Michael Alt-elf"],
    )
    assert not any("3-м лице" in w for w in w_one)

    # Repeated 3rd-person commentator streak (2+ in last 6) -> gentle freshness nudge
    w_streak = detect_speech_cliche_repetition(
        [
            "Owner устроил совещание с самим собой",
            "У Майкла даже для таких споров канал имеется",
            "Майкл уже проверяет праздничный контент по подпискам",
        ],
        participant_names=["Owner", "Майкл", "Rather"],
    )
    assert any("3-м лице" in w for w in w_streak)

    # Repeated paraphrase-to-evaluate ('звучит как / тянет на') -> nudge
    w_para = detect_speech_cliche_repetition(
        [
            "Ага, звучит как имя персонажа из филлера",
            "Ну это тянет на премию года",
        ]
    )
    assert any("звучит как" in w for w in w_para)

    # Prompt wording stays free (no hard ban on 3rd person, anti-paraphrase preserved)
    assert "звучит как" in SLAVIK_DEEP_PROMPT
    assert "только в 2-м лице" not in SLAVIK_DEEP_PROMPT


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


def test_format_active_facets_block_and_tail_without_prose():
    blk = format_active_facets_block(["tsundere", "flustered", "flirty"], allow_nsfw=True, pinned_facets=["tsundere"])
    assert "3 в 1" in blk
    assert "Цундере [закреплено в чате]" in blk
    assert "Смущённый" in blk and "Флиртовщик" in blk
    assert "18+" in blk  # nsfw_extra active on flirty!

    # Tail block renders cleanly even when prose hint is empty (e.g. StyleCoach skipped on pinned chat!)
    tail_only_facets = format_style_coach_tail_block("", active_facets=["geek_expert", "cool_cocky"])
    assert "КОМБИНАЦИЯ ГРАНЕЙ ХАРАКТЕРА" in tail_only_facets
    assert "Эксперт-гик" in tail_only_facets and "Крутой" in tail_only_facets


@pytest.mark.asyncio
async def test_style_coach_returns_parsed_combo_facets():
    class _FakeLLM:
        def __init__(self):
            self.seen_messages = None

        async def chat_complete(self, messages, **kwargs):
            self.seen_messages = messages
            return {
                "content": "ГРАНИ: tsundere + flustered\nПоймали на комплименте — слегка смутись и отбейся колючим ворчанием, без пересказа.",
                "model": "opencode-go/glm-5.3-flash",
            }

    fake = _FakeLLM()
    res = await generate_style_coach_hint(
        fake,
        chat_id=-1001,
        chat_title="Test",
        sender_name="Алиса",
        trigger_text="Славик, ты вообще лучший тут, спасибо тебе!",
        recent_msgs=[],
        intensity="sharp",
        mode="editor",
        allow_nsfw=False,
        prev_facets=["cool_cocky"],
    )
    assert res["ok"] is True
    assert res["facets"] == ["tsundere", "flustered"]
    assert res["explicit_base"] is False
    assert "ГРАНИ:" not in res["hint"]
    assert "колючим" in res["hint"]
    # Palette was handed to GLM
    assert "ПАЛИТРА ЖИВЫХ ГРАНЕЙ" in fake.seen_messages[0]["content"]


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
        assert len(meta) == len(SLAVIK_FACETS) == 11
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_hybrid_full_style_coach_default_and_post_tool_echo():
    assert DEFAULT_STYLE_COACH_MODE == "full"
    captured: dict = {}

    class _CapLLM:
        async def chat_complete(self, messages, **kwargs):
            captured["messages"] = messages
            captured.update(kwargs)
            return {
                "content": (
                    "ГРАНИ: cool_cocky + flirty\n"
                    "Дерзкий заход напрямую без пересказа.\n"
                    "1) Это ты сейчас на комплимент напрашиваешься или проверяешь, не сломался ли я\n"
                    "2) Смело, но пока не убедил"
                ),
                "model": "opencode-go/glm-5.3-flash",
            }

    out = await generate_style_coach_hint(
        _CapLLM(),
        chat_id=-1001,
        chat_title="Test",
        sender_name="Макс",
        trigger_text="Ну удиви меня",
        recent_msgs=[],
        prev_facets=["cool_cocky", "trickster"],
    )
    assert out["ok"] is True
    assert out["mode"] == "full"
    assert captured["temperature"] == 0.95
    assert captured["max_tokens"] == 700
    # v13.5: prev_facets nag removed; base is natural default and auto-menu omits trickster/cool_cocky
    assert "НЕ копируй их по инерции" not in captured["messages"][1]["content"]
    assert out["facets"] == ["cool_cocky", "flirty"]

    tail = format_style_coach_tail_block(out["hint"], intensity="sharp", active_facets=out["facets"])
    assert "ТОН, РИТМ, ИНТОНАЦИЮ" in tail
    assert "[sticker: id]" in tail

    # v13.5: post-tool echo keeps tone/direction line and omits pre-tool example jokes (`1) ...`)
    echo = format_style_coach_post_tool_echo(out["hint"], intensity="sharp")
    assert "Дерзкий заход" in echo
    assert "на комплимент напрашиваешься" not in echo
    assert "ГРАНИ" not in echo

