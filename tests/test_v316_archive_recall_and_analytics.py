"""v316 archive recall, analytics, speaker symmetry, and mashup word coverage tests."""
from __future__ import annotations

import sqlite3
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from slavik_bot.tool_domains import archive_games as ag
from slavik_bot.tool_domains import toster_archive as ta
from slavik_bot.tool_domains.archive_find import _Vocab, find
from slavik_bot.word_splice import plans as splice_plans
from tests.test_v104_toster_archive_tool import TOSTER, _make_db, _vec
from tests.test_v30_archive_everything import _LLM, _ctx


def test_speaker_symmetry_and_reverse_twin_isolation(tmp_path: Path):
    db = tmp_path / "t.db"
    _make_db(db)
    c = sqlite3.connect(db)
    extra = [
        (10, "AAAAAAAAAAA", 40.0, 44.0, "Клод Опус", "bubble", 0.99, "Реплика Опуса"),
        (11, "AAAAAAAAAAA", 50.0, 54.0, "Флэш", "bubble", 0.99, "Реплика Флэша"),
        (12, "AAAAAAAAAAA", 60.0, 64.0, "Гемини Флэш", "bubble", 0.99, "Реплика Гемини Флэша"),
        (13, "AAAAAAAAAAA", 70.0, 74.0, "Долк", "bubble", 0.99, "Реплика Долка"),
        (14, "AAAAAAAAAAA", 80.0, 84.0, "Инимег", "bubble", 0.99, "Реплика Инимега"),
    ]
    c.executemany("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", extra)
    c.executemany("INSERT INTO utterances_fts VALUES (?,?,?,?)", [(u[7], u[4], u[1], u[0]) for u in extra])
    c.commit()
    c.close()

    arch = ta.TosterArchive(str(db))
    assert arch._speaker_match("Клод", "Клод Опус")
    assert arch._speaker_match("Клод Опус", "Клод")
    assert arch._speaker_match("Флэш", "Гемини Флэш")
    assert arch._speaker_match("Гемини Флэш", "Флэш")
    assert not arch._speaker_match("Гемини", "Гемини Флэш")
    assert not arch._speaker_match("Гемма", "Гемини")
    assert not arch._speaker_match("Тостер", "ТостерГПТ")
    # Every reverse-name twin stays strictly isolated from its original
    for orig, twin in [
        ("Гемини", "Инимег"), ("Клод", "Долк"), ("Клод Опус", "Долк"), ("Грок", "Корг"),
        ("Квен", "Невк"), ("Мистраль", "Ьлартсим"), ("Девстраль", "Ьлартсведа"),
        ("Чат Твича", "Тач Ачивта"), ("Перплексити", "Итискелпреп"), ("Гигачат", "ТачаГиг"),
        ("ЯндексГПТ", "ТпгскеДНЯ"), ("ЧатГПТ", "ТпгТАЧ"), ("Гемма", "Глэм"), ("Анон", "Нона"),
    ]:
        assert not arch._speaker_match(orig, twin), (orig, twin)
        assert not arch._speaker_match(twin, orig), (twin, orig)

    with arch._conn() as conn:
        assert set(arch._speaker_names(conn, "Клод")) == {"Клод", "Клод Опус"}
        assert set(arch._speaker_names(conn, "Клод Опус")) == {"Клод", "Клод Опус"}
        assert set(arch._speaker_names(conn, "Флэш")) == {"Флэш", "Гемини Флэш"}
        assert arch._speaker_names(conn, "Долк") == ["Долк"]
        assert arch._speaker_names(conn, "Инимег") == ["Инимег"]


def test_find_double_consonant_asr_drops_and_speaker_dict(tmp_path: Path):
    v = _Vocab(Counter({
        "гемма": 28, "гема": 15, "гему": 4, "геми": 4, "гемы": 1, "геме": 1,
        "джема": 2, "жема": 1, "хемма": 1, "гематогемочка": 1, "хемайя": 1,
        "гемини": 90, "гемени": 50, "мини": 10, "блядь": 1, "плот": 3, "даун": 1, "таун": 1,
    }))
    gem = {x["form"] for x in v.variants("гемма")}
    assert {"гемма", "гема", "гему", "геми", "гемы", "геме", "хемма"} <= gem
    assert "гемини" not in gem and "гемени" not in gem
    assert "плот" not in {x["form"] for x in v.variants("блядь")}
    assert "таун" not in {x["form"] for x in v.variants("даун")}

    # Full find() surfaces speaker_dictionary leads without inflating exact_occurrences
    db = tmp_path / "f.db"
    _make_db(db)
    c = sqlite3.connect(db)
    rows = [
        (20, "AAAAAAAAAAA", 100.0, 104.0, "Гемма", "bubble", 0.99, "Я Гемма, а не гематогемочка"),
        (21, "AAAAAAAAAAA", 110.0, 114.0, "Гемма", "bubble", 0.99, "Ждут обновленную гему и Джема"),
    ]
    c.executemany("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", rows)
    c.executemany("INSERT INTO utterances_fts VALUES (?,?,?,?)", [(u[7], u[4], u[1], u[0]) for u in rows])
    c.commit()
    c.close()
    r = find(ta.TosterArchive(str(db)), "Гемма", speaker="Гемма")
    assert r["exact_occurrences"] == 1
    found_forms = {f["form"] for f in r["forms_found"]}
    assert {"гемма", "гему"} <= found_forms
    sdict = r.get("speaker_dictionary") or {}
    assert "гематогемочка" in sdict and "джема" in sdict


def test_search_and_events_handle_yo_on_unnormalized_fts_and_scope_prefilter(tmp_path: Path):
    db = tmp_path / "yo.db"
    _make_db(db)
    c = sqlite3.connect(db)
    c.execute("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)",
              (20, "BBBBBBBBBBB", 90.0, 95.0, "Клод Опус", "bubble", 0.99, "Чёрный счёт и жёлтый полёт"))
    # Deliberately raw ё in FTS5 (unnormalized DB)
    c.execute("INSERT INTO utterances_fts VALUES (?,?,?,?)",
              ("Чёрный счёт и жёлтый полёт", "Клод Опус", "BBBBBBBBBBB", 20))
    c.execute("INSERT INTO passages VALUES (?,?,?,?,?,?,?,?)",
              (20, "BBBBBBBBBBB", 90.0, 95.0, "Клод Опус", "Клод Опус: Чёрный счёт и жёлтый полёт", _vec(3), "g"))
    c.commit()
    c.close()

    arch = ta.TosterArchive(str(db))
    s = arch.search("черный счет", None, speaker="Клод")
    assert any("Чёрный счёт" in r["text"] for r in s["results"])
    ev = arch.events(["черный"], speaker="Клод", video="BBBBBBBBBBB")
    assert ev["candidates"] == 1 and ev["events"][0]["video"] == "BBBBBBBBBBB"


def test_words_includes_same_sound_asr_homophones_for_mashups(tmp_path: Path):
    db = tmp_path / "w.db"
    _make_db(db)
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE words(video_id TEXT, idx INT, start REAL, end REAL, text TEXT, PRIMARY KEY(video_id, idx))")
    c.execute("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)",
              (30, "AAAAAAAAAAA", 120.0, 124.0, "Кими", "bubble", 0.99, "Привет Гимини и Гемени"))
    c.execute("INSERT INTO utterances_fts VALUES (?,?,?,?)", ("Привет Гимини и Гемени", "Кими", "AAAAAAAAAAA", 30))
    for idx, w in enumerate(["Привет", "Гимини", "и", "Гемени"]):
        c.execute("INSERT INTO words VALUES (?,?,?,?,?)", ("AAAAAAAAAAA", idx, 120.0 + idx * 0.5, 120.4 + idx * 0.5, w))
    c.commit()
    c.close()

    res = ta.TosterArchive(str(db)).words("Гемини", speaker="Кими", limit=5)
    assert res["found_words"] == 1
    cands = res["words"]["гемини"]
    assert len(cands) == 2 and all(cd.get("asr_variant") is True for cd in cands)


def test_word_splice_plans_keeps_continuant_invariant():
    own = Counter({"мужчины": 1, "она": 8, "на": 12, "кот": 3, "мотик": 1})
    p_m = splice_plans("мужчина", own)
    assert p_m and p_m[0][0] == "мужчины" and p_m[0][2] == "на"
    assert splice_plans("котик", own) == []


async def test_collect_tail_stop_and_full_text_gap_retry_and_fallback(tmp_path: Path):
    db = tmp_path / "toster.db"
    _make_db(db)
    c = sqlite3.connect(db)
    # 700 passages: only the first 5 match; bands 2..4 are 0+0 so tail-stop should halt at 400 (not 700)
    rows = [
        (100 + i, "AAAAAAAAAAA", 1000.0 + 50 * i, 1030.0 + 50 * i, "Гемини",
         ("Гемини: мафиозный маркер " if i < 5 else "Гемини: обычный разговор ") + "текст " * 30,
         _vec(0 if i < 5 else 1), "g")
        for i in range(700)
    ]
    c.executemany("INSERT INTO passages VALUES (?,?,?,?,?,?,?,?)", rows)
    c.commit()
    c.close()

    fallback_flags: list[bool] = []
    retry_seen_long: list[bool] = []
    dropped_once = {"done": False}

    class _Judge(_LLM):
        async def decision_evaluate(self, state, questions, **kw):
            fallback_flags.append(bool(kw.get("allow_fallback")))
            parts = state.split("=== P")[1:]
            out = {}
            for k in questions:
                idx = int(k[1:])
                p = parts[idx]
                if not dropped_once["done"] and idx == 0 and "маркер" in p:
                    continue
                if "маркер" in p and len(p) > 700:
                    retry_seen_long.append(True)
                out[k] = {"noul": 0.9 if "маркер" in p else 0.0}
            if not dropped_once["done"] and any("маркер" in p for p in parts):
                dropped_once["done"] = True
            return {"answers": out}

    # Add a >700 char tail marker on the very first passage to verify gap retry passes full 1500-char text
    c = sqlite3.connect(db)
    c.execute("UPDATE passages SET text = ? WHERE id = 100",
              ("Гемини: " + "разговор " * 90 + "мафиозный маркер-в-хвосте",))
    c.commit()
    c.close()

    r = await ta.exec_toster_archive(_ctx(tmp_path, _Judge()), {"action": "search", "query": "мафиозный маркер"})
    assert r["ok"] and all(fallback_flags)
    assert r["checked"]["judged"] < 700 and "пустых сотен подряд" in r["checked"]["stopped"]
    assert retry_seen_long


def test_games_check_allows_one_mafia_in_mini_games():
    mini = {
        "players": ["А", "Б", "В", "Г"],
        "roles": [{"player": "А", "role": "дон"}, {"player": "Б", "role": "мирный"},
                  {"player": "В", "role": "мирный"}, {"player": "Г", "role": "мирный"}],
        "winner": "мафия",
        "days": [{"out": ["Б"]}],
        "nights": [{"killed": ["В"]}],
    }
    assert ag.check(mini) == []


async def test_collect_orders_by_score_and_includes_candidates_note(tmp_path: Path):
    from slavik_bot.tool_domains._shared import MAX_ARCHIVE_OUTPUT_CHARS, MAX_TOOL_OUTPUT_CHARS
    from slavik_bot.tool_domains.archive_scan import PAGE_CHARS

    assert MAX_ARCHIVE_OUTPUT_CHARS >= 140000
    assert MAX_TOOL_OUTPUT_CHARS >= 32000
    assert ta.COLLECT_ANSWER_CHARS >= 115000
    assert PAGE_CHARS >= 110000
    assert ta.SEARCH_SHOW >= 40

    db = tmp_path / "toster.db"
    _make_db(db)
    # Newer video (BBBBBBBBBBB, 20261101) scores 0.95; older video (AAAAAAAAAAA, 20260301) scores 0.60
    llm = _LLM(decide=lambda p: 0.95 if "эль" in p else (0.60 if "Голосую" in p else 0.0))
    r = await ta.exec_toster_archive(_ctx(tmp_path, llm), {"action": "search", "query": "спор"})
    assert r["ok"] and r["found_total"] == 2
    assert r["results"][0]["video"] == "Таверна ТостерГПТ #2"
    assert r["results"][0]["moments"][0]["score"] == 0.95
    assert r["results"][1]["moments"][0]["score"] == 0.6
    assert "ВСЕ реально подходящие" in (r.get("candidates_note") or "")


async def test_query_games_includes_game_notes_for_filtered_selections(tmp_path: Path):
    from tests.test_v30_archive_everything import _index

    ctx = _ctx(tmp_path, None)
    _index(tmp_path)
    with sqlite3.connect(tmp_path / ag.GAMES_DB) as conn:
        conn.execute("INSERT INTO game_notes VALUES (1, 'AAAAAAAAAAA', 295.0, 'Клод ловко подставил Гемини на дневном голосовании')")
        conn.commit()
    r = await ta.exec_toster_archive(ctx, {"action": "games", "speaker": "Клод", "role": "мафия", "winner": "мафия"})
    assert r["ok"] and r["found"] == 1
    notes = r["games"][0].get("notes") or []
    assert len(notes) == 1 and "подставил Гемини" in notes[0]["what"] and notes[0]["link"].endswith("?t=293")


