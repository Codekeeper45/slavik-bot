import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from slavik_bot.db import Database
from slavik_bot.tool_domains import toster_archive as ta
from slavik_bot.tool_domains.dispatch import ToolDispatchMixin
from tests.test_v30_archive_everything import _ctx, _index


async def test_comparison_keeps_outside_evidence_and_literal_identities(tmp_path):
    ctx = _ctx(tmp_path, None)
    _index(tmp_path)
    with sqlite3.connect(tmp_path / "toster_games.db") as conn:
        conn.execute("""INSERT INTO game_players(game_id,video_id,player,role,side,sure)
                       SELECT game_id,video_id,'Инимег','','',0 FROM games""")
    r = await ta.exec_toster_archive(ctx, dict(action="compare", players=["Гемини", "Клод Опус", "Клод"],
                                               query="летний турнир", video="AAAAAAAAAAA"))
    assert r["ok"] and r["ignored"] == ["query"]
    assert r["not_in_index"] == ["Клод Опус"]
    assert r["games_by_group_size"] == {2: 1}
    assert r["by_player"]["Клод"]["mafia_partners"] == {"Кими": 1}
    assert r["by_player"]["Кими"]["mafia_partners"] == {"Клод": 1}
    assert r["by_player"]["Гемини"]["first_lines"] == 1
    assert r["by_player"]["Инимег"]["roles"] == {"?": 1}
    assert r["by_player"]["Инимег"]["outcome_unknown"] == 1
    assert r["sources"][0]["first_line"]["link"].endswith("?t=10")
    assert r["sources"][0]["missing"] == ["Клод Опус"]
    assert "next_offset" not in r
    assert json.loads(json.dumps(r))["coverage"]["games"] == 1


async def test_scopes_and_pages_do_not_change_totals_or_leak_next_game(tmp_path):
    ctx = _ctx(tmp_path, None)
    _index(tmp_path)
    with sqlite3.connect(tmp_path / "toster_games.db") as conn:
        conn.execute("UPDATE games SET end=10")
        conn.execute("INSERT INTO games(video_id,n,start,end) VALUES ('AAAAAAAAAAA',2,10,14)")
        conn.execute("""INSERT INTO game_players(game_id,video_id,player,role,side,sure)
                        SELECT game_id,video_id,'Гемини','шериф','мирные',1 FROM games WHERE n=2""")
    pages = [await ta.exec_toster_archive(ctx, dict(action="compare", offset=i, limit=1)) for i in (0, 1)]
    a, b = pages
    assert a["by_player"] == b["by_player"] and a["by_player"]["Гемини"]["played"] == 2
    assert a["next_offset"] == 1 and "next_offset" not in b
    assert a["sources"][0]["first_line"] is None
    assert b["sources"][0]["first_line"]["player"] == "Гемини"
    assert a["coverage"]["no_first_line"] == 1
    empty = await ta.exec_toster_archive(ctx, dict(action="compare", date_to="2025"))
    assert empty["ok"] and not empty["sources"] and not empty["by_player"]
    for args in [dict(date_from="сезон"), dict(players="Кими"),dict(players=[1])]:
        assert not (await ta.exec_toster_archive(ctx, dict(action="compare", **args)))["ok"]
    ctx.chat_id = -123
    assert not (await ta.exec_toster_archive(ctx, dict(action="compare")))["ok"]


async def test_theory_is_optional_isolated_and_honors_settings(tmp_path):
    db = Database(tmp_path / "chat.db")
    await db.connect()
    try:
        await db.upsert_chat(-100, "Test", "test")
        await db.set_setting("style_coach_enabled", "0")
        llm = SimpleNamespace(chat_complete=AsyncMock(side_effect=[
            RuntimeError("provider busy"), {"model": "test-backup", "content": "Варианты"},
        ]))
        ex = SimpleNamespace(ctx=SimpleNamespace(llm=llm, db=db, chat_id=-100,
            chat={"style_coach_model_override": "test-primary"}, trigger_text="PRIVATE MESSAGE"))
        args = dict(mode="theory", goal="Причина пропажи?", facts="я" * 12001)
        call = ToolDispatchMixin._execute_inner
        await call(ex, "style_consult", args)
        llm.chat_complete.assert_not_called()
        await db.set_setting("style_coach_enabled", "1")
        await db.set_setting("style_coach_model", "test-backup")
        out = await call(ex, "style_consult", args)
        assert "test-backup" in out and "Варианты" in out and "facts" in out
        calls = [x.kwargs for x in llm.chat_complete.call_args_list]
        assert [x["model"] for x in calls] == ["test-primary", "test-backup"]
        assert all(not x["allow_fallback"] and x["tools"] is None for x in calls)
        assert "PRIVATE MESSAGE" not in str(calls)
        assert json.loads(calls[0]["messages"][1]["content"])["clipped"] == ["facts"]
    finally:
        await db.close()


async def test_unknown_outcome_returns_other_evidence_without_imputation(tmp_path):
    ctx = _ctx(tmp_path, None)
    _index(tmp_path)
    with sqlite3.connect(tmp_path / "toster_games.db") as conn:
        conn.execute("UPDATE game_players SET role='', side='', won=NULL, sure=0 WHERE player='Кими'")
    result = await ta.exec_toster_archive(ctx, dict(action="games", speaker="Кими"))
    game = result["games"][0]
    assert result["stats"][0]["outcome_unknown"] == 1
    assert result["stats"][0]["win_pct"] is None
    assert game["found"][0]["won"] is None and not game["found"][0]["role"]
    assert game["winner_link"].endswith("?t=303")
    assert any(r["player"] == "Клод" and r["basis"] == "ночь" and r["quote"]
               and r["link"].endswith("?t=298") for r in game["role_evidence"])
