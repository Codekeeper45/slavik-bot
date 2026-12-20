"""v31.3 (20.12.2026): a long list goes out whole, in several messages, and a fold survives the cut."""
from __future__ import annotations

from slavik_bot.burst_sender import render_telegram_html, split_into_burst
from slavik_bot.persona import QUOTE_STYLE_RULES


def test_a_folded_list_cut_in_two_messages_stays_folded_in_both():
    body = "\n".join(f"• Название игры номер {i}" for i in range(220))
    parts = split_into_burst("Держи все названия\n\n[expand]\n" + body + "\n[/expand]")
    assert len(parts) >= 2
    joined = ""
    for p in parts:
        html = render_telegram_html(p)
        html = html[0] if isinstance(html, tuple) else html
        assert html.count("<blockquote expandable") == 1 and html.count("</blockquote>") == 1
        assert "[expand]" not in html and "[/expand]" not in html
        joined += html
    assert all(f"номер {i}<" in joined or f"номер {i}\n" in joined for i in (0, 110, 219))


def test_slavik_knows_a_long_answer_is_split_for_him():
    assert "сам делит на сообщения" in QUOTE_STYLE_RULES and "не режь из-за длины" in QUOTE_STYLE_RULES
