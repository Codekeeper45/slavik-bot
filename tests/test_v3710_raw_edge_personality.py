"""Tests for v37.10: slavik_raw persona, raw_edge facet, and emotion_v35 spine calibration."""
from __future__ import annotations

import pytest

from slavik_bot import emotion_engine as em, persona, personality_facets as pf, style_coach


def test_slavik_raw_persona_inherits_core_without_changing_canon():
    by_id = {p["id"]: p for p in persona.DEFAULT_PERSONAS}
    assert "slavik_raw" in by_id
    raw_p = by_id["slavik_raw"]
    sys_p = persona.build_static_system_prompt(raw_p, {"allow_stickers": 1, "allow_nsfw": 1}, [])
    assert "Ты — Славик (иногда тебя называют Слава" in sys_p
    assert "ПОСТОЯННАЯ СТОРОНА ЛИЧНОСТИ В ЭТОМ ЧАТЕ" in sys_p
    assert "Дерзкий 8 декабря" in sys_p
    assert "ноль терпильства" in sys_p.lower()
    assert "обесценивай наезд" in sys_p.lower()


def test_raw_edge_facet_aliases_pairs_and_validation():
    assert "raw_edge" in pf.SLAVIK_FACETS
    assert "raw_edge" in pf.FACETS
    for alias in ("борзый", "грубый", "дерзкий8", "матерный", "raw", "brash", "raw_edge"):
        assert pf.normalize_facet_list(alias) == ["raw_edge"]
    assert "raw_edge" in pf.PAIRS["pissed"]
    assert "cool_cocky" in pf.PAIRS["pissed"]
    assert "raw_edge" in pf.PAIRS["joy"]
    assert pf.validate_v35_pins("pissed+raw_edge", -100) == ["pissed", "raw_edge"]
    assert pf.validate_v35_pins("pissed+cool_cocky", -100) == ["pissed", "cool_cocky"]
    # Invalid combinations remain rejected
    with pytest.raises(ValueError):
        pf.validate_v35_pins("pissed+flirty", -100)


def test_pissed_parity_threshold_and_spine_survival():
    # Moderate insult (u=0.52, p_a=0.55) now enters pissed instead of getting swallowed by 0.45 threshold!
    st = em.advance(em.decay({}, 0), ("pissed", "raw_edge", 0.52, False, False, 0.55, 0.60))
    assert "pissed" in st["active"]
    assert "raw_edge" in st["active"]
    snap = em.freeze(st, "hybrid", 10)
    card_ids = {k for k, _ in snap.levels}
    assert card_ids == {"pissed", "raw_edge"}

    # Even under strong residue (r=0.70), cool_cocky/raw_edge survive alongside pissed (no mute sulking).
    st_hard = em.advance(em.decay({}, 0), ("pissed", "raw_edge", 0.78, False, False, 0.85, 0.80))
    assert st_hard["r"] == pytest.approx(0.70)
    snap_hard = em.freeze(st_hard, "hybrid", 11)
    assert any(k == "raw_edge" for k, _ in snap_hard.levels)

    # Real crisis/boundary stop STILL clears raw_edge & pissed immediately!
    st_stop = em.advance(st_hard, ("hold", "base", 0.70, True, False, 0.2, 0.2))
    assert "raw_edge" not in st_stop["e"]
    assert "pissed" not in st_stop["active"]
    assert em.freeze(st_stop, "hybrid", 12, stop=True).stop is True


def test_style_coach_sharp_cards_include_raw_edge():
    assert "raw_edge" in style_coach._HELIUM_SHARP_CARDS
    assert "мат" in style_coach.INTENSITY_DESCRIPTIONS["spicy"].lower()


def test_dynamic_modular_spicy_only_when_raw_edge_active():
    fn = style_coach.resolve_turn_style_intensity
    # Normal base slavik on calm/joy/warm turns stays strictly untouched (`sharp`)
    assert fn("sharp", persona_id="slavik", affect_levels=()) == "sharp"
    assert fn("sharp", persona_id="slavik", affect_levels=(("joy", 2), ("trickster", 1))) == "sharp"
    assert fn("sharp", persona_id="slavik", affect_levels=(("warm", 2),)) == "sharp"
    # Dynamically elevates to `spicy` ONLY when emotion_v35 activates `raw_edge` for this user
    assert fn("sharp", persona_id="slavik", affect_levels=(("pissed", 2), ("raw_edge", 2))) == "spicy"
    # Crisis/restraint immediately suppresses elevation
    assert fn("sharp", persona_id="slavik", affect_levels=(("raw_edge", 2),), affect_stop=True) == "sharp"
    # Explicit chat override still wins
    assert fn("sharp", chat_override="soft", persona_id="slavik", affect_levels=(("raw_edge", 2),)) == "soft"


def test_glued_bpe_cjk_armenian_tail_stripped_while_legit_languages_kept():
    from slavik_bot.tg_client import SlavikUserbot

    assert SlavikUserbot._clean_final_text("Начало многообещающее, генерал彩票大发快三") == "Начало многообещающее, генерал"
    assert SlavikUserbot._clean_final_text("Нет, но интерес исследовательскийուգ") == "Нет, но интерес исследовательский"
    # Legitimate foreign translations (separated by space/punctuation) stay 100% intact!
    assert SlavikUserbot._clean_final_text("Спасибо по-японски будет ありがとう", trigger_text="как спасибо по-японски") == "Спасибо по-японски будет ありがとう"
    assert SlavikUserbot._clean_final_text("По-армянски привет — բարև", trigger_text="как привет по-армянски") == "По-армянски привет — բարև"
