"""toster_archive(action="find"): every place a word or phrase was said, subtitle errors included (v11.9)."""
from __future__ import annotations

import sqlite3
from collections import Counter
from pathlib import Path

from slavik_bot.tool_domains.archive_find import _match_positions, _Vocab, find, phon
from slavik_bot.tool_domains.toster_archive import TOOL_SCHEMA, TosterArchive, _clock, _link


def _arch(path: Path) -> TosterArchive:
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE videos(video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT,
            fmt TEXT, roster_json TEXT, n_utterances INT);
        CREATE TABLE utterances(id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT, source TEXT,
            confidence REAL, text TEXT);
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker UNINDEXED, video_id UNINDEXED, utt_id UNINDEXED);
        CREATE TABLE words(video_id TEXT, idx INT, start REAL, end REAL, text TEXT, PRIMARY KEY(video_id, idx));
    """)
    c.execute("INSERT INTO videos VALUES ('AAAAAAAAAAA','Мафия 1','20260101',9000,'done','bubbles','[]',0)")
    lines = [
        ("Гемма", "Привет всем, я Гемма и я за мирных."),
        ("Гемма", "Меня зовут Гема, я архитектор."),                 # subtitle typo
        ("Гемма", "Геммаквен, вы оба под подозрением."),             # glued
        ("Гемма", "Мистраль, ты прав, Гемму не трогай."),            # form
        ("Тостер", "Гемини и Гемени и Эмини снова спорят."),         # three spellings of Gemini
        ("Мистраль", "Китай, фабричный Китай, вот что я скажу."),
        ("Мистраль", "Китай фабричный, а не Китай."),
        ("Тостер", "Это мини-игра."),                                 # «мини» is not «Гемини»
    ]
    widx = 0
    for i, (spk, tx) in enumerate(lines, start=1):
        t = 10.0 * i
        c.execute("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", (i, "AAAAAAAAAAA", t, t + 3, spk, "bubble", 0.9, tx))
        c.execute("INSERT INTO utterances_fts VALUES (?,?,?,?)", (tx, spk, "AAAAAAAAAAA", i))
        for k, w in enumerate(tx.split()):
            c.execute("INSERT INTO words VALUES (?,?,?,?,?)", ("AAAAAAAAAAA", widx, t + 0.3 * k, t + 0.3 * k + 0.25, w))
            widx += 1
    c.commit()
    c.close()
    return TosterArchive(str(path))


def test_find_counts_every_spelling_of_a_name(tmp_path):
    a = _arch(tmp_path / "t.db")
    r = find(a, "Гемма", speaker="Гемма", link_fn=_link, clock_fn=_clock)
    assert r["total_lines"] == 4
    kinds = {f["form"]: f["kind"] for f in r["forms_found"]}
    assert kinds["гемма"] == "exact" and kinds["гема"] == "typo" and kinds["гемму"] == "form"
    assert kinds["геммаквен"] == "glued" and "check_forms" in r
    row = r["rows"][1]
    assert row["said_as"] == ["гема"] and "youtu.be/AAAAAAAAAAA?t=" in row["link"]


def test_find_gemini_spellings_but_not_mini(tmp_path):
    a = _arch(tmp_path / "t.db")
    r = find(a, "Гемини")
    forms = {f["form"] for f in r["forms_found"]}
    assert {"гемини", "гемени", "эмини"} <= forms and "мини" not in forms
    assert r["total_lines"] == 1 and r["total_occurrences"] == 3


def test_find_a_phrase_in_order_with_a_gap(tmp_path):
    a = _arch(tmp_path / "t.db")
    r = find(a, "Китай фабричный Китай", speaker="Мистраль")
    assert r["total_lines"] == 2
    assert sum(1 for x in r["rows"] if x.get("partial")) == 0
    assert r["by_speaker"][0] == {"speaker": "Мистраль", "lines": 2, "occurrences": 2}


def test_find_pages_and_exact_only(tmp_path):
    a = _arch(tmp_path / "t.db")
    r = find(a, "Гемма", speaker="Гемма", show=2)
    assert len(r["rows"]) == 2 and r["next"] == "следующие строки: offset=2"
    assert find(a, "Гемма", speaker="Гемма", exact_only=True)["total_lines"] == 1


def test_variants_rules():
    v = _Vocab(Counter({"гемма": 5, "гемини": 9, "гемени": 4, "мини": 7, "плот": 3, "блядь": 1, "таун": 1,
                        "даун": 1, "даунтаун": 1}))
    gem = {x["form"] for x in v.variants("гемма")}
    assert "гемини" not in gem and "гемени" not in gem           # a stem keeps at least four letters
    assert "плот" not in {x["form"] for x in v.variants("блядь")}  # no sound key for short words
    assert "таун" not in {x["form"] for x in v.variants("даун")}
    assert phon("Гемини") == phon("гемени")


def test_match_positions_partial_phrase():
    toks = "я думаю гемма мафия".split()
    pos, partial = _match_positions(toks, [{"я"}, {"думаю"}, {"что"}, {"гемма"}])
    assert pos and partial


def test_schema_offers_find():
    f = TOOL_SCHEMA["function"]
    assert "find" in f["parameters"]["properties"]["action"]["enum"] and "find:" in f["description"]
