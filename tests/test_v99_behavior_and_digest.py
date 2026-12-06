"""Review 06.12 behaviour fixes: promises are kept in the same turn, blame is checked before it is accepted,
StyleCoach does not push an attack on a fair complaint, and chat digests carry who really wrote each cited message."""
from __future__ import annotations

from slavik_bot.persona import DEFAULT_PERSONAS
from slavik_bot.style_coach import DEFAULT_STYLE_COACH_PROMPT
from slavik_bot.tg_client import build_static_system_prompt
from slavik_bot.tool_domains.chat_history_digest import _cited_authors_footer


def _slavik_prompt() -> str:
    return next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")["system_prompt"]


def test_persona_promise_and_blame_rules_fit_budget():
    sp = _slavik_prompt()
    assert "Обещал — делаешь сейчас" in sp and "задачи на все сразу" in sp
    assert "Упрёк сверь с историей" in sp
    stickers = [{"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "pk", "description": f"d{i}"} for i in range(35)]
    p = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    assert len(build_static_system_prompt(p, {"allow_stickers": 1}, stickers)) <= 18500


def test_style_coach_does_not_turn_fair_complaint_into_attack():
    assert "недоволен результатом Славика" in DEFAULT_STYLE_COACH_PROMPT


def test_digest_footer_names_real_authors_of_cited_messages():
    rows = [
        {"msg_id": 26263, "sender_name": "Макс ВамНезнать", "media_type": "фото", "is_bot": 0},
        {"msg_id": 26304, "sender_name": "Макс ВамНезнать", "media_type": "", "is_bot": 0},
        {"msg_id": 26262, "sender_name": "Славик", "media_type": "photo", "is_bot": 1},
        {"msg_id": 26240, "sender_name": "spino", "media_type": "", "is_bot": 0},
    ]
    summary = "Лифт выпустил пассажира, spino завалил чат фотками #26263 #26304, конь-психолог #26262, выдумка #99999"
    footer = _cited_authors_footer(summary, rows)
    assert "#26263 Макс ВамНезнать [фото]" in footer
    assert "#26304 Макс ВамНезнать" in footer
    assert "#26262 Славик (ты)" in footer
    assert "#99999" not in footer and "#26240" not in footer, "only ids that the summary cites and the log has"
    assert _cited_authors_footer("без ссылок", rows) == ""


def test_art_skill_text_limit_applies_to_new_scenes_not_translations():
    from pathlib import Path

    skill = (Path(__file__).resolve().parent.parent / "skills" / "art_and_references.md").read_text(encoding="utf-8")
    assert "максимум ОДНА короткая (1–4 слова)" not in skill
    assert "Длиннее — добавь потом через Pillow" not in skill
    assert skill.count("в новой сцене") >= 2 and "ничего не склеивая" in skill
