"""Regression tests for v37.4 P1 Speed, Tools, Dates (#1278472), S2 Quality & Addressee stability."""
from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import time
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from slavik_bot.art_pipeline import ArtPipeline
from slavik_bot.commands import COMMAND_REGISTRY, looks_like_commands_question, render_commands_for_agent
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory import MemoryManager, _is_wrong_actor_art_qa_lesson
from slavik_bot.memory_engine import AuthorityTier, MemoryEngine
from slavik_bot.memory_engine.engine import _similar_experience_statement
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.tool_domains.archive_games import DDL, query_games
from slavik_bot.tool_domains.chat_history_dispatch import dispatch_chat_history_tool
from slavik_bot.tool_domains.chat_info import exec_chat_info
from slavik_bot.tools import ToolContext, ToolExecutor


def _tiny_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (120, 40, 200)).save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Pure-agency #1278472: factual coverage & author activity on empty chat_read_history
# ---------------------------------------------------------------------------

def test_1278472_empty_history_returns_pure_facts_without_nudge(tmp_path):
    from datetime import datetime
    from slavik_bot.time_parser import TZ_LOCAL

    async def _run():
        db = Database(tmp_path / "dates.db")
        await db.connect()
        try:
            cid = -1002008269986
            uid = 6381212377
            await db.upsert_chat(cid, "База Бубра", "", "supergroup")
            # Seed cached chat messages (Dec 18..25) and Zaxar20 activity on Dec 25 at 03:30-03:45 and 20:10-20:20 UTC+5
            rows_seed = [
                (cid, 1267996, 111, "Other", "", None, "old", "", "", 0, datetime(2026, 12, 18, 17, 54, tzinfo=TZ_LOCAL).timestamp()),
                (cid, 1277072, uid, "Zaxar20", "", None, "m1", "", "", 0, datetime(2026, 12, 25, 3, 30, tzinfo=TZ_LOCAL).timestamp()),
                (cid, 1277099, uid, "Zaxar20", "", None, "m2", "", "", 0, datetime(2026, 12, 25, 3, 45, tzinfo=TZ_LOCAL).timestamp()),
                (cid, 1278400, uid, "Zaxar20", "", None, "m3", "", "", 0, datetime(2026, 12, 25, 20, 10, tzinfo=TZ_LOCAL).timestamp()),
            ]
            await db.conn.executemany(
                "INSERT INTO messages(chat_id, msg_id, sender_id, sender_name, sender_username, reply_to_msg_id, text, media_type, media_desc, is_bot, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                rows_seed,
            )
            await db.conn.commit()
            ctx = ToolContext(
                settings=Settings(db_path=tmp_path / "dates.db"),
                db=db,
                llm=SimpleNamespace(),
                memory=None,
                quotas=None,
                sender=None,
                art=None,
                fish=None,
                sandbox=None,
                client=None,
                chat_id=cid,
                chat={"chat_id": cid, "title": "База Бубра"},
                msg_id=1278462,
                sender_id=uid,
                sender_name="Zaxar20",
            )
            ex = ToolExecutor(ctx)

            async def fake_fetch(**kwargs: Any):
                return [], "с 2026-12-25 12:00 по 2026-12-25 14:00"

            async def fake_resolve(name: str):
                return uid, "Zaxar20", ""

            ex._fetch_tg_history = fake_fetch  # type: ignore[method-assign]
            ex._resolve_user = fake_resolve  # type: ignore[method-assign]
            out = await dispatch_chat_history_tool(
                ex,
                "chat_read_history",
                {
                    "mode": "range",
                    "date_from": "2026-12-25 12:00",
                    "date_to": "2026-12-25 14:00",
                    "sender": "Zaxar20",
                },
            )
            assert out is not None
            # Pure facts: cache bounds, author span, and actual active hours on queried day
            assert "Кэш чата: 4 сообщ., период 2026-12-18..2026-12-25 UTC+5" in out
            assert "Автор «Zaxar20» в кэше: 3 сообщ., даты 2026-12-25..2026-12-25 UTC+5" in out
            assert "За 2026-12-25 в кэше у автора: 3 сообщ. (окна активности: 03:30–03:45, 20:10 UTC+5)" in out
            # Zero hardcoded nudges or guesses about dates vs hours!
            assert "Подсказка" not in out
            assert "КАЛЕНДАРНЫЕ ДАТЫ" not in out
        finally:
            await db.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# r25_9: Single Command Registry & agent self-description (#7951)
# ---------------------------------------------------------------------------

def test_r25_9_command_registry_detects_natural_queries_and_scopes_permissions():
    assert looks_like_commands_question("Славик ало, какие команды у тебя")
    assert looks_like_commands_question("как проверить свой лимит?")
    assert not looks_like_commands_question("привет, как дела")

    # Verify /сллимит exists and /сл_лимит NEVER appears as a real command
    primaries = {c.primary for c in COMMAND_REGISTRY}
    assert "/сллимит" in primaries
    assert "/слгайд" in primaries
    assert "/сл_лимит" not in primaries

    user_txt = render_commands_for_agent({"allow_art": 1, "allow_voice": 0}, is_owner=False, is_dm=False)
    assert "/сллимит" in user_txt
    assert "/слвкл" not in user_txt  # owner-only hidden
    assert "/слскажи (выкл в этом чате)" in user_txt

    owner_txt = render_commands_for_agent({"allow_art": 1, "allow_voice": 1}, is_owner=True, is_dm=False)
    assert "/слвкл" in owner_txt
    assert "/сллимиты" in owner_txt

    # chat_info(action='commands') returns authoritative list
    ctx = ToolContext(
        settings=Settings(owner_id=1),
        db=SimpleNamespace(),
        llm=SimpleNamespace(),
        memory=None,
        quotas=None,
        sender=None,
        art=None,
        fish=None,
        sandbox=None,
        client=None,
        chat_id=-1001,
        chat={"chat_id": -1001, "title": "T", "allow_art": 1},
        msg_id=1,
        sender_id=99,
        sender_name="Psikom",
    )
    out_ci = asyncio.run(exec_chat_info(ToolExecutor(ctx), action="commands"))
    assert "/сллимит" in out_ci
    assert "/слвкл" not in out_ci


# ---------------------------------------------------------------------------
# r25_10: Semantic contract for archive_games.py (#7914)
# ---------------------------------------------------------------------------

def test_r25_10_archive_games_team_survived_and_prefilter_denominator(tmp_path):
    db_file = tmp_path / "toster.db"
    conn = sqlite3.connect(db_file)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        DDL
        + """
        CREATE TABLE videos(video_id TEXT PRIMARY KEY, title TEXT, upload_date TEXT, stage TEXT);
        INSERT INTO videos VALUES ('v1', 'Стрим 1', '20261201', 'done');
        INSERT INTO games(game_id, video_id, n, start, end, setting, winner, win_t, players_n, days_n, ties_n, check_note)
        VALUES
          (1, 'v1', 1, 10, 100, 'Город', 'мирные', 95, 6, 2, 0, ''),
          (2, 'v1', 2, 110, 200, 'Город', 'мирные', 195, 6, 2, 0, ''),
          (3, 'v1', 3, 210, 300, 'Город', 'мирные', 295, 6, 2, 0, ''),
          (4, 'v1', 4, 310, 400, 'Город', 'мафия', 395, 6, 2, 0, '');
        INSERT INTO game_players(game_id, video_id, player, role, side, won, basis, sure, start, quote, out_how, out_day, out_t)
        VALUES
          (1, 'v1', 'ЧатГПТ', 'мирный', 'город', 1, 'ведущий', 1, 15, 'мирный я', '', NULL, NULL),
          (2, 'v1', 'ЧатГПТ', 'шериф', 'город', 1, 'ночь', 1, 115, 'проверяю', '', NULL, NULL),
          (3, 'v1', 'ЧатГПТ', 'доктор', 'город', 1, 'ночь', 1, 215, 'лечу', 'убит мафией', 2, 260),
          (4, 'v1', 'ЧатГПТ', 'мирный', 'город', 0, 'ведущий', 1, 315, 'жаль', 'казнён', 1, 350);
        """
    )
    conn.commit()
    conn.close()

    class _StubArch:
        import threading
        _lock = threading.Lock()

        def _conn(self):
            c = sqlite3.connect(db_file)
            c.row_factory = sqlite3.Row
            return c

        def _videos(self, c):
            return {r["video_id"]: dict(r) for r in c.execute("SELECT * FROM videos")}

        def _filter_videos(self, vids, video, df, dt):
            return list(vids.keys())

        def _speaker_match(self, a, b):
            return a.lower() == b.lower()

    arch = _StubArch()

    # 1) Exact role="мирный" stays exact (games 1 and 4 only) AND emits role_hint!
    res_civ = query_games(arch, player="ЧатГПТ", role="мирный")
    assert res_civ["found"] == 2
    assert "role_hint" in res_civ

    # 2) team="город" + player_won=True + survived=True finds BOTH мирный (#1) AND шериф (#2), excludes killed доктор (#3) & lost мирный (#4)!
    res_town = query_games(arch, player="ЧатГПТ", team="город", player_won=True, survived=True)
    assert res_town["found"] == 2
    roles_found = {g["found"][0]["role"] for g in res_town["games"]}
    assert roles_found == {"мирный", "шериф"}
    assert "filter_warning" in res_town

    # 3) pre_filter_player_stats keeps the TRUE denominator (3 wins / 4 total town games = 75%), NOT tautological 2/2 = 100%!
    pf = res_town["pre_filter_player_stats"][0]
    assert pf["player"] == "ЧатГПТ"
    assert pf["games_total"] == 4
    assert pf["wins"] == 3
    assert pf["losses"] == 1
    assert pf["win_pct"] == 75


# ---------------------------------------------------------------------------
# r25_6: Batched & deduplicated ref bytes bundle reused by art_bg
# ---------------------------------------------------------------------------

def test_r25_6_ref_bytes_dedup_and_shared_cache(tmp_path, monkeypatch):
    png = _tiny_png_bytes()
    dl_calls = 0

    async def fake_dl(client: Any, msg: Any, max_bytes: int = 16_000_000):
        nonlocal dl_calls
        dl_calls += 1
        await asyncio.sleep(0.03)
        return png, "image/png"

    monkeypatch.setattr("slavik_bot.art_pipeline.download_best_visual", fake_dl)

    class _FakeClient:
        def __init__(self) -> None:
            self.get_calls = 0

        async def get_messages(self, chat_id: int, ids: Any = None):
            self.get_calls += 1
            if isinstance(ids, list):
                return [SimpleNamespace(id=i, media=object()) for i in ids]
            return SimpleNamespace(id=int(ids), media=object())

    async def _run():
        pipe = ArtPipeline(Settings(db_path=tmp_path / "x.db"), SimpleNamespace(), SimpleNamespace(), SimpleNamespace())
        cli = _FakeClient()
        # 3 concurrent fetches for the SAME (chat_id, msg_id) must trigger ONLY ONE Telegram download!
        r1, r2, r3 = await asyncio.gather(
            pipe._fetch_ref_bytes_dedup(cli, -1001, 555),
            pipe._fetch_ref_bytes_dedup(cli, -1001, 555),
            pipe._fetch_ref_bytes_dedup(cli, -1001, 555),
        )
        assert dl_calls == 1
        assert cli.get_calls == 1
        assert r1[0] == png and r2[0] == png and r3[0] == png
        # Subsequent art_bg lookup hits memory bundle cache with 0 network calls!
        cached = pipe._get_cached_ref_bytes(-1001, 555)
        assert cached is not None and cached[0] == png

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# r25_7: Wrong-actor art QA lesson guard + semantic paraphrase dedup
# ---------------------------------------------------------------------------

def test_r25_7_wrong_actor_guard_and_semantic_dedup(tmp_path):
    assert _is_wrong_actor_art_qa_lesson("Перед отправкой арта пересчитывай пальцы и лишние руки на картинке")
    assert not _is_wrong_actor_art_qa_lesson("Всегда проверяй реальные команды через реестр вместо поиска по чату")

    assert _similar_experience_statement(
        "Перед поиском старых сообщений проверяй календарные даты и часовой пояс",
        "Проверяй календарные даты и часовой пояс перед поиском старых сообщений",
    )
    # Polarity mismatch ("не") must NEVER be deduplicated as the same statement!
    assert not _similar_experience_statement(
        "Всегда добавляй ссылки на сообщения чата при разборе",
        "Никогда не добавляй ссылки на сообщения чата при разборе",
    )

    async def _run():
        db = Database(tmp_path / "sem_dedup.db")
        await db.connect()
        try:
            eng = MemoryEngine(db)
            await eng.ensure_schema()
            r1 = await eng.upsert_memory_item(
                chat_id=-1002,
                family="experience",
                kind="insight",
                statement="Перед поиском старых сообщений проверяй календарные даты и часовой пояс",
                provenance="inferred",
                authority_tier=int(AuthorityTier.PEER_ASSERTION),
                salience=6,
            )
            r2 = await eng.upsert_memory_item(
                chat_id=-1002,
                family="experience",
                kind="insight",
                statement="Проверяй календарные даты и часовой пояс перед поиском старых сообщений",
                provenance="inferred",
                authority_tier=int(AuthorityTier.PEER_ASSERTION),
                salience=7,
            )
            assert r2.get("deduped") is True
            assert int(r2["id"]) == int(r1["id"])
        finally:
            await db.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# r25_11: Stable addressee on queue wait + multi-GIF source identity
# ---------------------------------------------------------------------------

def test_r25_11_queue_wait_addressee_and_multi_gif_identity():
    now = time.time()
    recent = [
        {"msg_id": 100, "ts": now - 40, "sender_id": 1, "sender_name": "Миша", "text": "спорим про игру", "is_bot": 0},
        {"msg_id": 101, "ts": now - 30, "sender_id": 2, "sender_name": "Zaxar20", "text": "", "media_type": "gif", "media_desc": "кот танцует", "is_bot": 0},
        {"msg_id": 102, "ts": now - 20, "sender_id": 3, "sender_name": "Xz", "text": "", "media_type": "gif", "media_desc": "собака смеётся", "is_bot": 0},
        {"msg_id": 103, "ts": now - 12, "sender_id": 4, "sender_name": "StayWex", "text": "Как дела твои?", "is_bot": 0},
    ]
    assembled = assemble_chat_messages(
        static_sys="SYS",
        dyn_ctx="",
        recent_msgs=recent,
        sender_name="StayWex",
        msg_id=103,
        trigger_text="Как дела твои?",
        queue_wait_ms=12000,
    )
    joined = "\n".join(str(m.get("content") or "") for m in assembled.messages)
    assert "гифка #101 от Zaxar20" in joined
    assert "гифка #102 от Xz" in joined
    assert "ждал в очереди 12.0с" in joined
    assert "именно от StayWex" in joined
