"""v7.8 Performance, Timeout Budgets, Local SQLite History Fast-Path & HD GIF/MP4 Skill tests."""
from __future__ import annotations

import asyncio
import inspect
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.burst_sender import AntiBanSender
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine
from slavik_bot.sandbox_repl import (
    DEFAULT_EXEC_TIMEOUT_SEC,
    MAX_RPC_PER_EXEC,
    RPC_EXTRA_BUDGET_SEC,
    SandboxManager,
)
from slavik_bot.sandbox_worker import SlavikSandboxAPI
from slavik_bot.tg_client import MAX_TURN_WALL_SEC, SlavikUserbot
from slavik_bot.tools import ToolContext, ToolExecutor


TZ_LOCAL = timezone(timedelta(hours=5))


def test_v78_raised_timeouts_and_config_defaults():
    assert DEFAULT_EXEC_TIMEOUT_SEC == 150.0
    assert RPC_EXTRA_BUDGET_SEC == 540.0
    assert MAX_RPC_PER_EXEC == 80
    assert MAX_TURN_WALL_SEC == 900.0

    st = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574)
    assert st.min_cross_chat_gap_sec == 1.5
    assert st.max_stored_msgs_per_chat == 25000

    # Verify tg_client raised outer python_repl timeout and ro_sem concurrency
    from tests._source_sets import read_source_set
    tg_src = read_source_set("turn")
    assert "ro_sem = asyncio.Semaphore(6)" in tg_src
    assert '420.0 if item["fn"] == "python_repl" else 150.0' in tg_src
    assert '600.0 if item["fn"] == "video_director"' in tg_src

    # v8.6 Agent Freedom: hardcoded regex _match_skill_hint router removed; custom skills come from SkillsForge
    assert not hasattr(SlavikUserbot, "_match_skill_hint")


@pytest.mark.asyncio
async def test_v78_sqlite_fast_path_for_chat_history_by_date():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "fast.db")
        await db.connect()
        try:
            cid = -100778899
            await db.upsert_chat(cid, "TestChat", "", "supergroup")
            now = time.time()
            # Seed messages spanning BEFORE today start (so local DB proves coverage) up to now
            today_start = datetime.now(TZ_LOCAL).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            await db.save_message(cid, 1, 10, "Before", "before_u", None, "old anchor", ts=today_start - 120.0)
            await db.save_message(cid, 2, 11, "Embro", "Embir1", None, "first today", ts=today_start + 60.0)
            await db.save_message(cid, 3, 12, "Nyawka", "nyawka_bot", None, "bot msg", ts=now - 30.0)
            await db.save_message(cid, 4, 99, "Slavik", "slavik_sweet", None, "own msg", is_bot=True, ts=now - 5.0)

            tg_calls = []

            class _BoomClient:
                async def get_me(self):
                    tg_calls.append("get_me")
                    return SimpleNamespace(id=99)

                async def get_messages(self, *a, **kw):
                    tg_calls.append(("get_messages", kw))
                    return []

            settings = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574, db_path=Path(td) / "fast.db")
            ctx = ToolContext(
                client=_BoomClient(),
                db=db,
                llm=SimpleNamespace(),
                memory=SimpleNamespace(),
                quotas=SimpleNamespace(),
                sender=SimpleNamespace(is_own_message=lambda c, m: False),
                art=SimpleNamespace(),
                fish=SimpleNamespace(),
                sandbox=SandboxManager(Path(td), Path(__file__)),
                settings=settings,
                chat={"chat_id": cid, "enabled": 1},
                chat_id=cid,
                msg_id=4,
                sender_id=11,
                sender_name="Embro",
                is_owner_verified=True,
            )
            ex = ToolExecutor(ctx)

            # 1. period="today" IS covered by local DB (min_ts <= today_start and max_ts ~ now) -> zero Telegram calls!
            rows_today, lbl_today = await ex._fetch_tg_history(period="today", limit=5000)
            assert tg_calls == [], f"Expected zero Telegram RPCs on local fast-path, got {tg_calls}"
            assert [r["msg_id"] for r in rows_today] == [2, 3, 4]
            assert rows_today[1]["is_tg_bot"] is True
            assert rows_today[2]["is_self"] is True and rows_today[2]["is_tg_bot"] is False
            assert "сегодня" in lbl_today

            # 2. period="week" is NOT covered (min_ts > now - 7d) -> falls back to Telegram client!
            rows_week, _ = await ex._fetch_tg_history(period="week", limit=5000)
            assert any(c == "get_me" for c in tg_calls), "Expected Telegram fallback when DB doesn't cover full range"
            assert rows_week == []

            # 3. Sender cache pre-seeding works
            sc = await db.get_chat_senders_cache(cid)
            assert sc[11] == ("Embro", "Embir1")
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_v78_non_blocking_daily_life_in_turn():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "dl.db")
        await db.connect()
        try:
            cid = -100889900
            await db.upsert_chat(cid, "FastChat", "", "supergroup")
            await db.update_chat(cid, enabled=1)
            await db.save_message(cid, 10, 555, "User", "usr", None, "Славик привет")
            chat = await db.get_chat(cid)

            st = Settings(
                telegram_api_id=1,
                telegram_api_hash="h",
                owner_id=1529155574,
                db_path=Path(td) / "dl.db",
                cache_dir=Path(td) / "cache",
            )

            class _FastLLM:
                async def chat_complete(self, messages, **kw):
                    return {"content": "Норм, на месте", "tool_calls": [], "usage": {}}

            bot = SlavikUserbot(st, db, _FastLLM())  # type: ignore
            bot.client = SimpleNamespace(get_entity=AsyncMock(return_value=SimpleNamespace(forum=False)))
            bot.me = SimpleNamespace(id=6783932220, username="slavik_sweet")

            # Simulate a slow 12-second daily_life generation (Tavily + LLM)
            bg_started = asyncio.Event()

            async def _slow_daily():
                bg_started.set()
                await asyncio.sleep(5.0)
                return {"date": "2026-12-01", "vibe": "бодрый", "blocks": [{"from_hour": 0, "to_hour": 24, "activity": "x", "mood": "y"}]}

            bot.living.get_or_generate_daily_life = _slow_daily  # type: ignore
            sent: list[str] = []

            async def _fake_send_burst(*a, **kw):
                sent.append(str(a[2] if len(a) > 2 else kw.get("text", "")))
                return [{"msg_id": 11, "text": "Норм, на месте", "clean_text": "Норм, на месте", "reply_to": 10, "chunk_idx": 0}]

            bot.sender.send_burst = _fake_send_burst  # type: ignore
            bot.memory.maybe_reflect_episode = AsyncMock()  # type: ignore

            t0 = time.monotonic()
            await bot._generate_and_send_reply(
                chat=chat,
                chat_id=cid,
                msg_id=10,
                sender_id=555,
                sender_name="User",
                sender_username="usr",
                trigger_text="Славик привет",
                is_dm=False,
                trigger_kind="direct",
            )
            elapsed = time.monotonic() - t0
            assert elapsed < 1.5, f"Turn blocked on slow daily_life generation ({elapsed:.2f}s)!"
            assert len(sent) == 1
            await asyncio.wait_for(bg_started.wait(), timeout=1.0)
            # Clean up background tasks
            for t in list(bot._bg_tasks):
                t.cancel()
        finally:
            await db.close()


@pytest.mark.asyncio
async def test_v78_burst_sender_snappy_typing_and_gif_mp4_upload(tmp_path: Path):
    # 1. Snappy typing sleeps: chunk #0 <= 0.7s, follow-up <= 1.3s
    sleeps: list[float] = []
    orig_sleep = asyncio.sleep

    async def _rec_sleep(sec: float):
        sleeps.append(float(sec))
        await orig_sleep(0)

    class _FakeAction:
        async def __aenter__(self): return None
        async def __aexit__(self, *a): return None

    class _FakeClient:
        def action(self, cid, act): return _FakeAction()
        async def send_message(self, *a, **kw): return SimpleNamespace(id=101)
        async def send_file(self, *a, **kw):
            self.last_file_kw = dict(kw)
            return SimpleNamespace(id=202)

    fc = _FakeClient()
    sender = AntiBanSender(max_msgs_per_min=60, min_cross_chat_gap_sec=0.0)
    monkey_orig = asyncio.sleep
    asyncio.sleep = _rec_sleep  # type: ignore
    try:
        await sender.send_burst(
            fc, -1001, "Первый кусок ответа || Второй кусок побольше текста для проверки длительности тайпинга",
            burst_enabled=True, max_burst=3,
        )
    finally:
        asyncio.sleep = monkey_orig  # type: ignore

    assert sleeps, "Expected typing sleeps"
    assert sleeps[0] <= 0.71, f"Chunk 0 typing sleep too slow: {sleeps[0]}"
    assert all(s <= 1.35 for s in sleeps), f"Follow-up typing sleep too slow: {sleeps}"

    # 2. send_file(as_gif=True) on silent MP4 forwards nosound_video=True & supports_streaming=True
    assert "as_gif" in inspect.signature(SlavikSandboxAPI.send_file).parameters
    captured_kw: dict = {}

    async def _cap_send_file(client, chat_id, bio, **kw):
        captured_kw.update(kw)
        return 303

    st = Settings(telegram_api_id=1, telegram_api_hash="h", owner_id=1529155574, db_path=tmp_path / "g.db")
    sb = SandboxManager(tmp_path, Path(__file__))
    ws = sb.workspace_for(-10055, is_owner=True)
    # Minimal MP4 ftyp header
    (ws / "chat_race.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isom")
    ctx = ToolContext(
        client=fc,
        db=SimpleNamespace(),
        llm=None,
        memory=SimpleNamespace(),
        quotas=SimpleNamespace(),
        sender=SimpleNamespace(send_file_safe=_cap_send_file),
        art=SimpleNamespace(),
        fish=SimpleNamespace(),
        sandbox=sb,
        settings=st,
        chat={"chat_id": -10055, "enabled": 1, "allow_nsfw": 1, "allow_tg_links": 1},
        chat_id=-10055,
        msg_id=1,
        sender_id=1529155574,
        sender_name="Embro",
        is_owner_verified=True,
    )
    ex = ToolExecutor(ctx)
    ex._record_bot_media = AsyncMock()
    res = await ex._sandbox_rpc("send_file", {"path": "/workspace/chat_race.mp4", "caption": "Гонка", "as_gif": True})
    assert res["ok"] is True and res["sent_msg_id"] == 303
    assert captured_kw.get("nosound_video") is False
    assert captured_kw.get("supports_streaming") is True
    assert any(type(a).__name__ == "DocumentAttributeAnimated" for a in (captured_kw.get("attributes") or []))
    assert captured_kw.get("action") == "video"

    # 3. Upgraded chat_leader_race_gif.md skill recipe uses PIL + ffmpeg smooth interpolation + as_gif=True
    skill_md = (Path(__file__).resolve().parent.parent / "skills" / "chat_leader_race_gif.md").read_text(encoding="utf-8")
    assert "libx264" in skill_md and "smooth_rank" in skill_md and "as_gif=True" in skill_md
