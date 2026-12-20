"""Archive search v29 (15.12.2026): several wordings, reranking, the index of games and reading every stream whole."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace

from slavik_bot.tool_domains import archive_games as ag
from slavik_bot.tool_domains import archive_scan as sc
from slavik_bot.tool_domains import toster_archive as ta
from tests.test_v104_toster_archive_tool import TOSTER, _make_db


class _LLM:
    """Vectors by the first word, decisions by a table, whole-stream reading by a table."""

    def __init__(self, reads=None, decide=None, vectors=True):
        self.reads, self.decide, self.vectors, self.bodies = reads or {}, decide, vectors, []

    async def embed_texts(self, texts):
        if not self.vectors:
            raise RuntimeError("429")
        return [[1.0] + [0.0] * 7 for _ in texts]

    async def decision_evaluate(self, state, questions, **_):
        if self.decide is None:
            raise RuntimeError("429")
        parts = state.split("=== P")[1:]
        return {"answers": {k: {"noul": self.decide(parts[int(k[1:])])} for k in questions}}

    async def long_read(self, system, body, **_):
        self.bodies.append(body)
        for k, v in self.reads.items():
            if k in body:
                if isinstance(v, Exception):
                    raise v
                return json.dumps({"hits": v, "also": [12, 300] if v else []}, ensure_ascii=False)
        return '{"hits":[]}'


def _ctx(tmp_path, llm):
    db = tmp_path / "toster.db"
    if not db.exists():
        _make_db(db)
    return SimpleNamespace(chat_id=TOSTER, llm=llm, settings=SimpleNamespace(
        toster_archive_db=str(db), toster_archive_chats=str(TOSTER), cache_dir=str(tmp_path / "cache")))


def _index(tmp_path):
    p = tmp_path / ag.GAMES_DB
    db = sqlite3.connect(p)
    db.executescript(ag.DDL)
    lines = [(10.0, "Гемини", "Я мирный житель, клянусь своими весами"), (15.0, "Тостер", "Город засыпает, просыпается мафия"),
             (300.0, "Клод", "Голосую против Гемини, она врёт")]
    read = {"players": ["Гемини", "Клод", "Кими"], "winner": "мафия", "win_t": 305, "agreed": {"Клод"}, "check": [],
            "roles": [{"player": "Клод", "role": "дон", "t": 300, "quote": "Голосую против Гемини", "basis": "ночь"},
                      {"player": "Кими", "role": "мафия", "t": 20, "quote": "такого в субтитрах нет совсем", "basis": "вывод"},
                      {"player": "Гемини", "role": "мирный", "t": 10, "quote": "Я мирный житель, клянусь", "basis": "ведущий"}],
            "days": [{"n": 1, "t": 290, "nominated": ["Гемини", "Клод"], "out": ["Гемини"], "tie": True}], "nights": [], "notes": []}
    ag.store(db, "AAAAAAAAAAA", "мафия", [{"start": 0.0, "end": 305.0, "setting": "таверна", "read": read}], lines, "t")
    db.close()


async def test_queries_alone_are_searched_and_an_empty_search_is_an_error(tmp_path):
    ctx = _ctx(tmp_path, _LLM())
    r = await ta.exec_toster_archive(ctx, {"action": "search", "queries": ["мафиозный эль", "голосую против"]})
    texts = " ".join(x["text"] for x in r["results"])
    assert r["ok"] and "эль" in texts and "Голосую" in texts and all("id" not in x for x in r["results"])
    r = await ta.exec_toster_archive(ctx, {"action": "search"})
    assert not r["ok"] and "query" in r["error"]
    r = await ta.exec_toster_archive(ctx, {"action": "find", "queries": ["эль", "мирный"]})
    assert [x["query"] for x in r["by_query"]] == ["эль", "мирный"] and all(x["total_lines"] == 1 for x in r["by_query"])


async def test_decision_model_reorders_and_its_failure_changes_nothing(tmp_path):
    args = {"action": "search", "query": "мирный житель", "limit": 1}
    plain = await ta.exec_toster_archive(_ctx(tmp_path, _LLM()), args)
    assert plain["ok"] and "мирный" in plain["results"][0]["text"] and "reranked" not in plain["matched_by"]
    best = await ta.exec_toster_archive(_ctx(tmp_path, _LLM(decide=lambda p: 0.9 if "эль" in p else 0.1)), args)
    assert "эль" in best["results"][0]["moments"][0]["text"] and "judged" in best["matched_by"] and best["found_total"] == 1


async def test_games_index_answers_roles_and_statistics(tmp_path):
    ctx = _ctx(tmp_path, None)
    r = await ta.exec_toster_archive(ctx, {"action": "games", "role": "дон"})
    assert not r["ok"] and "scan" in r["error"]                       # no index yet: says where to go
    _index(tmp_path)
    r = await ta.exec_toster_archive(ctx, {"action": "games", "speaker": "Клод", "role": "дон"})
    g = r["games"][0]
    assert r["found"] == 1 and g["found"][0]["sure"] and g["found"][0]["link"].endswith("?t=298") and "дон Клод" in g["cast"]
    assert r["stats"][0]["wins"] == 1 and r["coverage"]["not_indexed"] == ["Таверна ТостерГПТ #2"]
    r = await ta.exec_toster_archive(ctx, {"action": "games", "speaker": "Кими"})
    who = r["games"][0]["found"][0]
    assert who["role"] == "мафия" and not who["sure"] and who["quote"] == ""     # an invented quote is not shown
    assert (await ta.exec_toster_archive(ctx, {"action": "games", "speaker": "Гемини", "role": "дон"}))["found"] == 0
    r = await ta.exec_toster_archive(ctx, {"action": "games", "tie": True, "nominated_min": 2})
    assert r["games"][0]["days"][0]["nominated"] == "Гемини, Клод" and "scan" in r["note"]
    assert (await ta.exec_toster_archive(ctx, {"action": "games", "nominated_min": 3}))["found"] == 0
    q = await ta.exec_toster_archive(ctx, {"action": "sql", "sql": "SELECT v.title, d.nominated_n, d.tie FROM game_days d JOIN videos v USING(video_id)"})
    assert q["rows"] == [{"title": "Нейромафия: Гемини против всех", "nominated_n": 2, "tie": 1}]
    q = await ta.exec_toster_archive(ctx, {"action": "sql", "sql": "DELETE FROM games"})
    assert not q["ok"]


async def test_scan_reads_every_stream_keeps_real_quotes_and_names_the_unread(tmp_path, monkeypatch):
    async def _now(_s):
        return None
    monkeypatch.setattr(ag.asyncio, "sleep", _now)
    _ctx(tmp_path, None)
    _index(tmp_path)
    hit = {"t": 299, "speaker": "Клод", "quote": "Голосую против Гемини", "kind": "прямо", "fact": "Клод голосует"}
    llm = _LLM(reads={"Нейромафия": [hit, {**hit, "quote": "этого никто не говорил"}], "Таверна": RuntimeError("503")}, vectors=False)
    args = {"action": "scan", "query": "кто голосовал против Гемини", "queries": ["против Гемини"]}
    r = await ta.exec_toster_archive(_ctx(tmp_path, llm), args)
    assert r["ok"] and r["found"]["places"] == 2 and r["results"][0]["hits"][0]["link"] == "https://youtu.be/AAAAAAAAAAA?t=298"
    assert r["coverage"]["videos_read_whole"] == 1 and r["coverage"]["not_read"][0]["title"].startswith("Таверна")
    assert "партия 1" in r["results"][0]["game"]
    assert r["results"][0]["hits"][1]["quote"].startswith("Я мирный")     # a bare second gets its line; 300 is already told
    body = next(b for b in llm.bodies if "Нейромафия" in b)
    assert "Город засыпает" in body and "дон Клод" in body and "проверь их, но читай всё: 300" in body     # whole text, cast, hint
    assert not list((tmp_path / "cache").glob("archive_scans/*"))     # an incomplete reading is not kept as the answer
    llm.reads["Таверна"] = []
    r = await ta.exec_toster_archive(_ctx(tmp_path, llm), args)
    assert r["coverage"]["videos_read_whole"] == 2 and "not_read" not in r["coverage"]
    n = len(llm.bodies)
    await ta.exec_toster_archive(_ctx(tmp_path, llm), args)
    assert len(llm.bodies) == n                                       # the finished one is served from disk


async def test_long_scan_reports_progress_and_the_same_call_picks_it_up(tmp_path, monkeypatch):
    gate = asyncio.Event()

    class _Slow(_LLM):
        async def long_read(self, system, body, **_):
            await gate.wait()
            return await super().long_read(system, body)

    monkeypatch.setattr(sc, "WAIT_SEC", 0.2)
    llm = _Slow()
    args = {"action": "scan", "query": "где таверна"}
    r = await ta.exec_toster_archive(_ctx(tmp_path, llm), args)
    assert "НЕ полный" in r["status"] and "ещё раз" in r["hint"] and r["coverage"]["videos_read_whole"] == 0
    gate.set()
    monkeypatch.setattr(sc, "WAIT_SEC", 5)
    r = await ta.exec_toster_archive(_ctx(tmp_path, llm), args)
    assert r["found"]["places"] == 0 and r["coverage"]["videos_read_whole"] == 2 and len(llm.bodies) == 2


def test_rules_of_the_game_catch_a_wrong_reading():
    ok = {"roles": [{"player": "А", "role": "дон"}, {"player": "Б", "role": "мафия"}, {"player": "В", "role": "шериф"}],
          "winner": "мирные", "days": [{"out": ["А"]}, {"out": ["Б"]}], "nights": [{"killed": ["В"]}]}
    assert ag.check(ok) == []
    assert any("донов 0" in x for x in ag.check({**ok, "roles": ok["roles"][1:]}))
    assert any("своего" in x for x in ag.check({**ok, "nights": [{"killed": ["Б"]}]}))
    assert any("не выбыли: Б" in x for x in ag.check({**ok, "days": [{"out": ["А"]}]}))


async def test_the_whole_phrase_comes_before_older_lines_that_miss_a_word(tmp_path):
    db = tmp_path / "toster.db"
    _make_db(db)
    c = sqlite3.connect(db)
    for i, v, t in ((11, "AAAAAAAAAAA", "Я его не знаю"), (12, "BBBBBBBBBBB", "Да я его едва знаю")):
        c.execute("INSERT INTO utterances VALUES (?,?,?,?,?,?,?,?)", (i, v, 70.0 + i, 75.0 + i, "Клод", "bubble", 0.9, t))
        c.execute("INSERT INTO utterances_fts(text, speaker, video_id, utt_id) VALUES (?,?,?,?)", (t, "Клод", v, i))
    c.commit()
    c.close()
    r = await ta.exec_toster_archive(_ctx(tmp_path, None), {"action": "find", "query": "я его едва знаю"})
    assert [(x["text"], x.get("partial", False)) for x in r["rows"]] == [("Да я его едва знаю", False), ("Я его не знаю", True)]


def test_index_reads_again_a_video_whose_speakers_were_renamed(tmp_path, monkeypatch):
    # 15.12: the archive names speakers anew; the number of lines stays, the don may be another character
    ctx, read = _ctx(tmp_path, _LLM()), []

    async def find_games(llm, model, names, title, lines):
        read.append(title)
        return "другое", []
    monkeypatch.setattr(ag, "find_games", find_games)
    out, arch = str(tmp_path / "g.db"), ctx.settings.toster_archive_db
    with sqlite3.connect(arch) as db:
        db.execute("CREATE TABLE IF NOT EXISTS characters(name TEXT, bubbles INTEGER)")
    go = lambda: asyncio.run(ag.build(ctx.llm, arch, out, log=lambda s: None))["read"]
    first = go()
    assert first > 0 and go() == 0
    with sqlite3.connect(out) as db:   # an index made before the fingerprint existed is adopted, not read again
        db.execute("ALTER TABLE games_read DROP COLUMN sig")
    assert go() == 0
    with sqlite3.connect(arch) as db:
        vid = db.execute("SELECT u.video_id FROM utterances u JOIN videos v USING(video_id) WHERE v.stage='done' LIMIT 1").fetchone()[0]
        db.execute("UPDATE utterances SET speaker='Долк' WHERE id=(SELECT min(id) FROM utterances WHERE video_id=?)", (vid,))
    assert go() == 1 and len(read) == first + 1
