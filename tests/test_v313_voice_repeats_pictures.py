"""v31.3 voice (20.12.2026, behind the blind exam): the director names played-out figures and images, pictures get a move, not a retelling."""
from __future__ import annotations

from slavik_bot import style_coach as sc


def test_repeats_of_figures_and_two_word_images_are_caught():
    replies = ["Взнос до 29-го, иначе фонд текстолита растёт на 10005%", "Ипотека от 101 рубля, видимо до 29-го",
               "Фонд текстолита уже 10005%, от 101 и выше"]
    got = dict(sc.detect_overused_bot_motifs(replies))
    assert {"29-го", "10005%", "101", "фонд текстолита"} <= set(got) and "текстолит" not in got
    assert sc.detect_overused_bot_motifs(["У меня 2 варианта", "Вот 2 картинки"]) == []


def test_director_names_played_out_images_and_does_not_retell_pictures():
    assert "уже было" in sc.DEFAULT_STYLE_COACH_PROMPT
    assert "не пересказывай, что на них" in sc.CHAT_RHYTHM and sc.CHAT_RHYTHM in sc.DEFAULT_STYLE_COACH_PROMPT
