"""Strict unit & live integration tests for date-range search, exact/regex match,
Cyrillic<->Latin avatar resolution, and Gemini Decision 1 Scout."""
from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

from slavik_bot.config import Settings
from slavik_bot.llm import LLMClient
from slavik_bot.memory import name_match_score, ru_to_lat
from slavik_bot.tools import ToolExecutor, TZ_LOCAL


def test_name_matching() -> None:
    # Positive matches: Cyrillic <-> Latin + Russian case declensions
    cases_pos = [
        ("Авеле", "Avele", "AVELESUN", 0.85),
        ("авелю", "Avele", "AVELESUN", 0.82),
        ("Авеля", "Avele", "AVELESUN", 0.82),
        ("Авелем", "Avele", "AVELESUN", 0.82),
        ("@AVELESUN", "Avele", "AVELESUN", 0.98),
        ("Эмбро", "Embro", "Embir1", 0.85),
        ("эмбро", "Embro", "Embir1", 0.85),
        ("Эмира", "Embro", "Embir1", 0.72),
        ("Стрелока", "Strelok", "strelok_x", 0.82),
        ("Стрелку", "Strelok", "strelok_x", 0.72),
        ("Тибо", "Tibo", "tibo_bot", 0.85),
        ("Светы", "Света", "sveta_mafia", 0.82),
    ]
    for q, dn, un, thr in cases_pos:
        sc = name_match_score(q, dn, un)
        assert sc >= thr, f"FAIL pos match: {q!r} vs ({dn!r}, {un!r}) -> {sc} < {thr}"

    # Negative matches: zero false positives!
    cases_neg = [
        ("Авеле", "Strelok", "strelok99"),
        ("Эмбро", "Avele", "AVELESUN"),
        ("Стрелок", "Embro", "Embir1"),
        ("Антон", "Avele", "AVELESUN"),
    ]
    for q, dn, un in cases_neg:
        sc = name_match_score(q, dn, un)
        assert sc < 0.65, f"FAIL neg match: {q!r} vs ({dn!r}, {un!r}) -> {sc} >= 0.65"
    print(f"[PASS] name_match_score ({len(cases_pos)} pos + {len(cases_neg)} neg Cyrillic<->Latin & declension cases)")


def test_time_bounds() -> None:
    s1, e1, l1 = ToolExecutor._resolve_time_bounds(date_from="2026-11-27", date_to="2026-11-28")
    assert s1 == datetime(2026, 11, 27, 0, 0, tzinfo=TZ_LOCAL)
    assert e1 == datetime(2026, 11, 29, 0, 0, tzinfo=TZ_LOCAL), f"Inclusive end-of-day failed: {e1}"

    s2, e2, _ = ToolExecutor._resolve_time_bounds(date_from="2026-11-28 14:30", date_to="2026-11-28 18:45")
    assert s2 == datetime(2026, 11, 28, 14, 30, tzinfo=TZ_LOCAL)
    assert e2 == datetime(2026, 11, 28, 18, 46, tzinfo=TZ_LOCAL)

    s3, e3, _ = ToolExecutor._resolve_time_bounds(date_from="28.11.2026", date_to="28.11.2026")
    assert s3 == datetime(2026, 11, 28, 0, 0, tzinfo=TZ_LOCAL)
    assert e3 == datetime(2026, 11, 29, 0, 0, tzinfo=TZ_LOCAL)

    # Reversed auto-swap
    s4, e4, _ = ToolExecutor._resolve_time_bounds(date_from="2026-11-29", date_to="2026-11-27")
    assert s4 is not None and e4 is not None and s4 < e4

    # Inline range
    s5, e5, _ = ToolExecutor._resolve_time_bounds(period="2026-11-25..2026-11-28")
    assert s5 == datetime(2026, 11, 25, 0, 0, tzinfo=TZ_LOCAL)
    assert e5 == datetime(2026, 11, 29, 0, 0, tzinfo=TZ_LOCAL)

    # Relative presets
    for p in ("today", "yesterday", "day_before_yesterday", "last_6h", "last_24h", "last_7d"):
        sp, ep, _ = ToolExecutor._resolve_time_bounds(period=p)
        assert sp is not None and ep is not None and sp < ep, f"Preset {p} failed: {sp}..{ep}"

    print("[PASS] _resolve_time_bounds (inclusive date ranges, HH:MM, DD.MM.YYYY, reversed swap, inline range, presets)")


def test_exact_and_regex() -> None:
    txt = "Вчера в 07:55 Embro сказал: Квантовый Мандарин 77!"
    assert ToolExecutor._text_matches(txt, "Квантовый Мандарин 77", exact=True)
    assert ToolExecutor._text_matches(txt, "квантовый мандарин 77", exact=True, case_sensitive=False)
    assert not ToolExecutor._text_matches(txt, "квантовый мандарин 77", exact=True, case_sensitive=True)
    assert ToolExecutor._text_matches(txt, "Квантовый Мандарин 77", exact=True, case_sensitive=True)
    assert not ToolExecutor._text_matches(txt, "Квантовый 77", exact=True)  # strict contiguous substring!
    assert ToolExecutor._text_matches(txt, "Квантовый 77", exact=False)     # flexible token match!
    assert ToolExecutor._text_matches(txt, r"\b07:55\b.*Мандарин\s+\d+", regex=True)
    assert not ToolExecutor._text_matches(txt, r"\b08:55\b", regex=True)
    # Invalid regex must not crash
    assert not ToolExecutor._text_matches(txt, r"[invalid(regex", regex=True)
    print("[PASS] _text_matches (exact, case_sensitive, flexible, regex, invalid-regex safety)")


async def test_live_gemini_decision_scout() -> None:
    from pathlib import Path
    import pytest

    s = Settings()
    db_file = Path("data/slavik.db")
    if not db_file.is_file() or db_file.stat().st_size == 0 or not (s.opencode_go_api_key or s.cliproxy_api_key):
        pytest.skip("live DB data/slavik.db or API keys unavailable in local checkout")
    llm = LLMClient(s)
    try:
        # Load ALL real backfilled messages from чат Мафия от Светы (-1001953788663)
        conn = sqlite3.connect("data/slavik.db")
        try:
            rows = conn.execute(
                "SELECT msg_id, ts, sender_name, text, media_type, media_desc FROM messages WHERE chat_id=-1001953788663 ORDER BY msg_id ASC"
            ).fetchall()
        except sqlite3.OperationalError:
            pytest.skip("data/slavik.db has no messages table in local checkout")
        finally:
            conn.close()
        assert len(rows) >= 200, f"Expected >=200 backfilled msgs in mafia chat, got {len(rows)}"

        formatted = []
        for mid, ts, sname, txt, mtype, mdesc in rows:
            t_clean = (txt or "").replace("\n", " ").strip()
            md_clean = (mdesc or "").replace("\n", " ").strip()
            if not t_clean and not md_clean:
                continue
            tm = datetime.fromtimestamp(float(ts or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
            m_tag = f" [{mtype or 'медиа'}: {md_clean[:220]}]" if md_clean else ""
            formatted.append(f"[#{mid} {tm}] {sname}:{m_tag} {t_clean[:240]}".strip())

        chunks = []
        for i in range(0, len(formatted), 22):
            seg = formatted[i : i + 25]
            if seg:
                chunks.append("\n".join(seg))
            if i + 25 >= len(formatted):
                break
        print(f"Loaded {len(formatted)} real mafia chat messages across {len(chunks)} chunks")

        # 1. Positive real-world needle-in-haystack query (poker + tibo)
        scored_pos, meta_pos = await llm.score_chat_chunks(
            chunks, "кто предлагал сыграть в покер с нейросетями и упоминал тибо", model="gemini-decision-1"
        )
        top_idx, top_p = scored_pos[0]
        print(f"  Scout POS: model={meta_pos['model']} chunks={len(chunks)} ms={meta_pos['latency_ms']} top_chunk={top_idx} p={top_p:.4f}")
        assert "gemini-decision-1" in meta_pos["model"], f"Unexpected model: {meta_pos['model']}"
        assert top_p >= 0.70, f"Expected top_p >= 0.70 for poker/tibo, got {top_p}"
        assert ("покер" in chunks[top_idx].lower() or "тибо" in chunks[top_idx].lower()), f"Top chunk missed poker/tibo!"

        # 2. Second positive query (Avele meme / отдушка / крышка)
        scored_av, meta_av = await llm.score_chat_chunks(
            chunks, "фраза Авеле про ворам отдушка легавым крышка", model="gemini-decision-1"
        )
        av_idx, av_p = scored_av[0]
        print(f"  Scout AVELE: ms={meta_av['latency_ms']} top_chunk={av_idx} p={av_p:.4f}")
        assert av_p >= 0.70, f"Expected av_p >= 0.70, got {av_p}"
        assert ("ворам" in chunks[av_idx].lower() or "авеле" in chunks[av_idx].lower() or "avele" in chunks[av_idx].lower())

        # 3. Hard negative anti-hallucination query (topic completely absent!)
        scored_neg, meta_neg = await llm.score_chat_chunks(
            chunks, "посадка марсохода Perseverance на спутник Юпитера Европу и добыча гелия-3", model="gemini-decision-1"
        )
        neg_p = scored_neg[0][1]
        print(f"  Scout NEG: ms={meta_neg['latency_ms']} max_p={neg_p:.4f}")
        assert neg_p < 0.30, f"False positive on absent topic! max_p={neg_p}"

        print("[PASS] LIVE Gemini Decision 1 Scout over real 300+ msg Telegram history (pos x2 + neg x1)")
    finally:
        await llm.close()


def main() -> None:
    test_name_matching()
    test_time_bounds()
    test_exact_and_regex()
    asyncio.run(test_live_gemini_decision_scout())
    print("ALL STRICT SEARCH, DECISION SCOUT & AVATAR RESOLUTION TESTS PASSED!")


if __name__ == "__main__":
    main()
