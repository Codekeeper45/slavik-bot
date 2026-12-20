"""v31.3 (20.12.2026): archive search judges every candidate until nothing new turns up; find shows exact hits first."""
from __future__ import annotations

import sqlite3

from slavik_bot.tool_domains import toster_archive as ta
from tests.test_v104_toster_archive_tool import _vec
from tests.test_v30_archive_everything import _LLM, _ctx


async def test_search_collects_every_moment_the_judge_accepts(tmp_path):
    llm = _LLM(decide=lambda p: 0.9 if ("эль" in p or "Голосую" in p) else 0.0)
    r = await ta.exec_toster_archive(_ctx(tmp_path, llm), {"action": "search", "query": "кто против кого"})
    assert r["ok"] and r["found_total"] == 2 and r["videos_total"] == 2
    assert sorted(len(v["moments"]) for v in r["results"]) == [1, 1]
    assert r["checked"]["judged"] == r["checked"]["candidates"] and r["checked"]["stopped"] == "кандидаты кончились"
    assert all(m["link"].startswith("https://youtu.be/") for v in r["results"] for m in v["moments"])


async def test_a_passage_that_only_touches_the_question_is_a_maybe(tmp_path):
    class Judge(_LLM):
        async def decision_evaluate(self, state, questions, **_):
            parts = state.split("=== P")[1:]
            out = {}
            for k in questions:
                p = parts[int(k[1:])]
                direct = "эль" in p
                touches = direct or "Голосую" in p
                out[k] = {"noul": 0.9 if (direct if k[0] == "d" else touches) else 0.0}
            return {"answers": out}

    r = await ta.exec_toster_archive(_ctx(tmp_path, Judge()), {"action": "search", "query": "эль в таверне"})
    assert r["found_total"] == 1 and "эль" in r["results"][0]["moments"][0]["text"]
    assert r["partial_total"] == 1 and r["partial"][0]["moments"][0]["link"].startswith("https://youtu.be/AAAAAAAAAAA")


async def test_judge_reads_the_whole_passage_and_its_failure_is_said(tmp_path):
    ctx = _ctx(tmp_path, _LLM(decide=lambda p: 0.9 if "хвост-в-конце" in p else 0.0))
    db = sqlite3.connect(ctx.settings.toster_archive_db)
    db.execute("UPDATE passages SET text = ? WHERE id = 3", ("Клод: " + "бла " * 200 + "мафиозный эль хвост-в-конце",))
    db.commit()
    db.close()
    r = await ta.exec_toster_archive(ctx, {"action": "search", "query": "эль"})
    assert r["found_total"] == 1                       # the words past the 650 shown still reach the judge
    r = await ta.exec_toster_archive(_ctx(tmp_path, _LLM()), {"action": "search", "query": "эль"})
    assert "НЕ полный список" in r["note"] and "found_total" not in r


async def test_find_with_several_words_puts_a_table_of_exact_hits_first(tmp_path):
    r = await ta.exec_toster_archive(_ctx(tmp_path, _LLM()), {"action": "find", "queries": ["эль", "мирный", "дракон"],
                                                              "meaning": False})
    assert list(r)[:2] == ["ok", "totals"]
    t = {x["query"]: x for x in r["totals"]}
    assert t["эль"]["exact"] == 1 and t["мирный"]["exact"] == 1 and t["дракон"]["lines"] == 0


async def test_a_big_answer_fits_under_the_archive_ceiling(tmp_path):
    from slavik_bot.tool_domains._shared import MAX_ARCHIVE_OUTPUT_CHARS
    ctx = _ctx(tmp_path, _LLM(decide=lambda p: 0.9))
    db = sqlite3.connect(ctx.settings.toster_archive_db)
    db.executemany("INSERT INTO passages VALUES (?,?,?,?,?,?,?,?)", [
        (10 + i, "AAAAAAAAAAA", 1000.0 + 100 * i, 1030.0 + 100 * i, "Гемини", "Гемини: мафиозный эль " + "слово " * 120,
         _vec(0), "g") for i in range(300)])
    db.commit()
    db.close()
    import json
    r = await ta.exec_toster_archive(ctx, {"action": "search", "query": "мафиозный эль"})
    assert r["found_total"] >= 300 and len(json.dumps(r, ensure_ascii=False)) < MAX_ARCHIVE_OUTPUT_CHARS
