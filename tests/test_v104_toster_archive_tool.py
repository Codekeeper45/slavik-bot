"""Toster show archive search (toster-archive service db, read-only): hybrid words + meaning, filters, chat gating."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from slavik_bot.tool_domains import toster_archive as ta
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS

TOSTER, SVETA, OTHER = -1001000001504, -1001000001410, -1001000001598


def _vec(i: int) -> bytes:
    v = np.zeros(8, dtype=np.float32)
    v[i] = 1.0
    return v.astype("<f2").tobytes()


def _make_db(path: Path) -> None:
    c = sqlite3.connect(path)
    c.executescript(
        """
        CREATE TABLE videos (video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, duration_sec REAL, stage TEXT,
            fmt TEXT, roster_json TEXT, n_utterances INTEGER);
        CREATE TABLE utterances (id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speaker TEXT,
            source TEXT, confidence REAL, text TEXT);
        CREATE VIRTUAL TABLE utterances_fts USING fts5(text, speaker UNINDEXED, video_id UNINDEXED, utt_id UNINDEXED);
        CREATE TABLE passages (id INTEGER PRIMARY KEY, video_id TEXT, start REAL, end REAL, speakers TEXT, text TEXT,
            vec BLOB, vec_model TEXT);
        """
    )
    c.executemany("INSERT INTO videos VALUES (?,?,?,?,?,?,?,?)", [
        ("AAAAAAAAAAA", "Нейромафия: Гемини против всех", "20260301", 3600, "done", "bubbles", '["Гемини","Клод"]', 3),
        ("BBBBBBBBBBB", "Таверна ТостерГПТ #2", "20261101", 1800, "done", "bubbles", '["Клод"]', 2),
        ("CCCCCCCCCCC", "Новое видео", "20261205", 1200, "new", "", "[]", 0),
    ])
    utts = [
        (1, "AAAAAAAAAAA", 10.0, 14.0, "Гемини", "bubble", 0.99, "Я мирный житель, клянусь своими весами"),
        (2, "AAAAAAAAAAA", 15.0, 18.0, "Тостер", "host_no_bubble", None, "Город засыпает, просыпается мафия"),
        (3, "AAAAAAAAAAA", 300.0, 305.0, "Клод", "bubble", 0.97, "Голосую против Гемини, она врёт"),
        (4, "BBBBBBBBBBB", 50.0, 55.0, "Клод", "bubble", 0.98, "В таверне сегодня подают мафиозный эль"),
        (5, "BBBBBBBBBBB", 60.0, 62.0, "Тостер", "host_no_bubble", None, "Следующий вопрос"),
    ]
    c.executemany("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", utts)
    c.executemany("INSERT INTO utterances_fts(text, speaker, video_id, utt_id) VALUES (?,?,?,?)",
                  [(u[7], u[4], u[1], u[0]) for u in utts])
    c.executemany("INSERT INTO passages VALUES (?,?,?,?,?,?,?,?)", [
        (1, "AAAAAAAAAAA", 10.0, 18.0, "Гемини,Тостер", "Гемини: Я мирный житель…\nТостер: Город засыпает…", _vec(0), "g"),
        (2, "AAAAAAAAAAA", 300.0, 305.0, "Клод", "Клод: Голосую против Гемини, она врёт", _vec(1), "g"),
        (3, "BBBBBBBBBBB", 50.0, 62.0, "Клод,Тостер", "Клод: В таверне сегодня подают мафиозный эль", _vec(2), "g"),
    ])
    c.commit()
    c.close()


def test_schema_is_extra_and_offered_only_in_two_chats(tmp_path):
    assert ta.TOOL_NAME not in [t["function"]["name"] for t in TOOL_SCHEMAS]   # global list (52, size budget) unchanged
    db = tmp_path / "toster.db"
    st = SimpleNamespace(toster_archive_db=str(db), toster_archive_chats="-1001000001504,-1001000001410")
    assert not ta.offered(st, TOSTER)          # no archive file yet
    _make_db(db)
    assert ta.offered(st, TOSTER) and ta.offered(st, SVETA) and not ta.offered(st, OTHER)


async def test_search_words_meaning_filters_and_order(tmp_path):
    db = tmp_path / "toster.db"
    _make_db(db)
    q_vec = [0.0, 1.0] + [0.0] * 6         # "meaning" of the query points at passage 2

    class _LLM:
        async def embed_texts(self, texts):
            return [q_vec]

    ctx = SimpleNamespace(settings=SimpleNamespace(toster_archive_db=str(db), toster_archive_chats=str(TOSTER)),
                          chat_id=TOSTER, llm=_LLM())
    r = await ta.exec_toster_archive(ctx, {"query": "мафией"})
    assert r["ok"] and set(r["matched_by"]) == {"words", "meaning"}
    vids = [x["video"] for x in r["results"]]
    assert "Таверна ТостерГПТ #2" in vids and "Нейромафия: Гемини против всех" in vids
    assert r["coverage"]["videos_in_archive"] == 2 and "note" in r["coverage"]
    # speaker filter + link to the exact line
    r = await ta.exec_toster_archive(ctx, {"query": "мирный житель", "speaker": "Гемини"})
    top = r["results"][0]
    assert top["line"].startswith("Гемини: Я мирный") and top["link"] == "https://youtu.be/AAAAAAAAAAA?t=8"
    # video title words + date range
    r = await ta.exec_toster_archive(ctx, {"query": "эль", "video": "таверна", "date_from": "2026-11"})
    assert [x["video"] for x in r["results"]] == ["Таверна ТостерГПТ #2"]
    r = await ta.exec_toster_archive(ctx, {"query": "эль", "date_to": "2026-06"})
    assert all(x["date"].endswith("2026") and x["video"].startswith("Нейромафия") for x in r["results"])
    # chronological: first time Клод appears
    r = await ta.exec_toster_archive(ctx, {"speaker": "Клод", "order": "oldest"})
    assert r["results"][0]["date"] == "01.03.2026" and r["results"][0]["line"].startswith("Клод: Голосую")


async def test_videos_read_and_gating(tmp_path):
    db = tmp_path / "toster.db"
    _make_db(db)
    st = SimpleNamespace(toster_archive_db=str(db), toster_archive_chats=f"{TOSTER},{SVETA}")
    ctx = SimpleNamespace(settings=st, chat_id=SVETA, llm=None)
    r = await ta.exec_toster_archive(ctx, {"action": "videos"})
    assert [v["id"] for v in r["videos"]] == ["CCCCCCCCCCC", "BBBBBBBBBBB", "AAAAAAAAAAA"]
    assert r["videos"][0]["in_archive"] is False
    r = await ta.exec_toster_archive(ctx, {"action": "read", "video": "нейромафия", "t": "0:12"})
    assert "[0:10 t=10] Гемини: Я мирный" in r["transcript"] and "[5:00" not in r["transcript"]
    r = await ta.exec_toster_archive(ctx, {"action": "read", "video": "https://youtu.be/AAAAAAAAAAA", "t": "4:58"})
    assert "[5:00 t=300] Клод: Голосую" in r["transcript"]
    r = await ta.exec_toster_archive(ctx, {"query": "мафия"})            # no llm: words only, says so
    assert r["ok"] and r["matched_by"] == ["words"]
    denied = await ta.exec_toster_archive(SimpleNamespace(settings=st, chat_id=OTHER, llm=None), {"query": "мафия"})
    assert denied["ok"] is False


async def test_schema_and_readonly_sql(tmp_path):
    """v11.3 (Owner 07.12): schema explains the base, sql runs one read-only SELECT; writes are refused by SQLite."""
    db = tmp_path / "toster.db"
    _make_db(db)
    ctx = SimpleNamespace(settings=SimpleNamespace(toster_archive_db=str(db), toster_archive_chats=str(TOSTER)),
                          chat_id=TOSTER, llm=None)
    r = await ta.exec_toster_archive(ctx, {"action": "schema"})
    assert r["ok"] and "utterances_fts" in r["guide"] and r["archive"]["videos"] == 2
    r = await ta.exec_toster_archive(ctx, {"action": "sql", "sql": (
        "SELECT speaker, COUNT(*) AS n FROM utterances WHERE speaker != 'Тостер' GROUP BY speaker ORDER BY n DESC")})
    assert r["ok"] and r["rows"][0] == {"speaker": "Клод", "n": 2} and r["columns"] == ["speaker", "n"]
    r = await ta.exec_toster_archive(ctx, {"action": "sql", "sql": (
        "SELECT u.speaker FROM utterances_fts f JOIN utterances u ON u.id = f.utt_id WHERE utterances_fts MATCH ?"),
        "params": ["эль"]})
    assert r["ok"] and r["rows"] == [{"speaker": "Клод"}]
    r = await ta.exec_toster_archive(ctx, {"action": "sql", "sql": "SELECT vec FROM passages LIMIT 1"})
    assert r["rows"][0]["vec"].startswith("<blob")
    for bad in ("DELETE FROM videos", "UPDATE videos SET title = 'x'", "ATTACH DATABASE ':memory:' AS x",
                "PRAGMA query_only = 0", "SELECT 1; DROP TABLE videos", "CREATE TEMP TABLE t(x)"):
        r = await ta.exec_toster_archive(ctx, {"action": "sql", "sql": bad})
        assert r["ok"] is False and r["error"], bad
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM videos").fetchone()[0] == 3
    r = await ta.exec_toster_archive(ctx, {"action": "sql", "sql": (
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c) SELECT COUNT(*) FROM c")})
    assert r["ok"] is False and "таймаут" in r["error"]


def test_archive_is_only_for_the_two_fandom_chats(tmp_path):
    db = tmp_path / "toster.db"
    _make_db(db)
    st = SimpleNamespace(toster_archive_db=str(db), toster_archive_chats=f"{TOSTER},{SVETA}", owner_id=12345)
    assert ta.offered(st, TOSTER) and ta.offered(st, SVETA)
    assert not ta.offered(st, 12345) and not ta.offered(st, OTHER)   # not even the owner's DM (Owner 07.12)


async def test_search_lists_every_speaker_with_all_query_words(tmp_path):
    """«Who said this phrase» needs every speaker, not only the top results (exam 07.12)."""
    db = tmp_path / "toster.db"
    _make_db(db)
    ctx = SimpleNamespace(settings=SimpleNamespace(toster_archive_db=str(db), toster_archive_chats=str(TOSTER)),
                          chat_id=TOSTER, llm=None)
    r = await ta.exec_toster_archive(ctx, {"query": "мирный житель", "limit": 1})
    assert r["all_words_by_speaker"] == [
        {"speaker": "Гемини", "lines": 1, "example": "https://youtu.be/AAAAAAAAAAA?t=8"}]
    r = await ta.exec_toster_archive(ctx, {"query": "голосую мирный"})      # no line has both words
    assert "all_words_by_speaker" not in r


def test_sql_like_and_lower_ignore_cyrillic_case(tmp_path):
    """07.12 «Лия Глянец»: SQLite's lower()/LIKE fold ASCII only, so a capitalised Cyrillic nick was counted as 0."""
    db = tmp_path / "t.db"
    _make_db(db)
    c = sqlite3.connect(db)
    c.executemany("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", [
        (6, "BBBBBBBBBBB", 70.0, 72.0, "Письмо доната", "host_no_bubble", None, "Донат-письмо от Лии Глянец на 500 руб"),
        (7, "BBBBBBBBBBB", 80.0, 82.0, "Гемини", "bubble", 0.99, "Хризоблеск и Лучник, спасибо"),
        (8, "BBBBBBBBBBB", 90.0, 92.0, "Гемма", "bubble", 0.99, "Ёлка ЗЕЛЁНАЯ"),
    ])
    c.commit()
    c.close()
    a = ta.TosterArchive(str(db))
    r = a.sql("SELECT id FROM utterances WHERE lower(text) LIKE '%лии глянец%' OR text LIKE '%хризоблеск%' ORDER BY id")
    assert [x["id"] for x in r["rows"]] == [6, 7]
    r = a.sql("SELECT lower('ХРИЗОБЛЕСК') AS l, upper('лия') AS u, "
              "(SELECT COUNT(*) FROM utterances WHERE text LIKE '%елка зеленая%') AS yo, "
              "'100%' LIKE '100!%' ESCAPE '!' AS esc, 'abc' LIKE 'a_c' AS one, NULL LIKE 'x' AS n")
    assert r["rows"][0] == {"l": "хризоблеск", "u": "ЛИЯ", "yo": 1, "esc": 1, "one": 1, "n": None}
    assert "НИКИ ЗРИТЕЛЕЙ" in ta.SCHEMA_GUIDE
