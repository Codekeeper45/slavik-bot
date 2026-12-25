"""Comprehensive regression tests for v36.0 (AI Review #24 fixes r24_1..r24_9 + per-request quota accounting)."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.db import Database
from slavik_bot.emotion_engine import advance as advance_emotion
from slavik_bot.music_studio import MusicStudio
from slavik_bot.quotas import QuotaManager, today_str
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.chat_history_digest import run_chat_digest
from slavik_bot.tool_domains.sandbox_bridge import SandboxBridgeMixin
from slavik_bot.tools import ToolContext, ToolExecutor


@pytest.mark.asyncio
async def test_r24_1_per_request_quota_everywhere_and_eta_and_exhausted_check(tmp_path: Path):
    db = Database(tmp_path / "q.db")
    await db.connect()
    try:
        cid = -100999
        await db.upsert_chat(cid, "Тостер")
        await db.update_chat(
            cid,
            enabled=1,
            strict_hard_limits=1,
            daily_msg_limit=5,
            user_daily_msg_limit=3,
            daily_art_limit=2,
            user_daily_art_limit=2,
            art_cooldown_sec=0,
        )
        qm = QuotaManager(db, owner_id=9999)

        # 1. Per-request accounting: 1 user request = 1 unit even if record_extra_outgoing is called for split bubbles!
        d1 = await qm.check_and_consume(cid, 101, kind="msg", display_name="Иван")
        assert d1.allowed is True
        await qm.record_extra_outgoing(cid, delta_msg=3)
        cb = await db.get_chat_budget_daily(today_str(), cid)
        assert cb["msg_used"] == 1  # NOT 4!

        # 2. Exhaust user 101's 3-request limit and verify WHO + reset info + is_user_quota_exhausted
        assert (await qm.check_and_consume(cid, 101, kind="msg", display_name="Иван")).allowed is True
        assert (await qm.check_and_consume(cid, 101, kind="msg", display_name="Иван")).allowed is True
        d4 = await qm.check_and_consume(cid, 101, kind="msg", display_name="Иван")
        assert d4.allowed is False
        assert "Иван" in d4.warning_text
        assert "личный" in d4.warning_text.lower()
        assert "UTC+5" in d4.warning_text

        ex, rsn = await qm.is_user_quota_exhausted(cid, 101, is_dm=False)
        assert ex is True
        assert rsn in ("user_daily_msg_limit", "user_5h_msg_limit")

        # 3. Exhaust chat art limit and verify compact quota hint explicitly warns NOT to call generate_art
        assert (await qm.check_and_consume(cid, 102, kind="art")).allowed is True
        assert (await qm.check_and_consume(cid, 102, kind="art")).allowed is True
        hint = await qm.format_compact_quota_hint(cid, 103)
        assert "0/2" in hint
        assert "НЕ вызывай generate_art" in hint
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_r24_1_5h_quota_warning_includes_exact_eta_and_crisis_bypass(tmp_path: Path):
    db = Database(tmp_path / "q5h.db")
    await db.connect()
    try:
        cid = -100888
        await db.upsert_chat(cid, "База Бубра")
        await db.update_chat(cid, enabled=1, strict_hard_limits=0, user_daily_msg_limit=10, daily_msg_limit=0)
        qm = QuotaManager(db, owner_id=9999)
        # FREE default 5h cap on base=10 is 6 (60%)
        for _ in range(6):
            r = await qm.check_and_consume(cid, 201, kind="msg", display_name="Азотик")
            assert r.allowed is True
        r_block = await qm.check_and_consume(cid, 201, kind="msg", display_name="Азотик")
        assert r_block.allowed is False
        assert r_block.reason == "user_5h_msg_limit"
        assert "Азотик" in r_block.warning_text
        assert "UTC+5" in r_block.warning_text
        assert "личный 5-часовой лимит запросов" in r_block.warning_text

        # Semantic crisis bypass via Decision model + owner alert
        alerts = []
        bot = SlavikUserbot.__new__(SlavikUserbot)
        bot.db = db
        bot.settings = SimpleNamespace(owner_id=9999)
        bot.llm = SimpleNamespace(
            decision_evaluate=AsyncMock(return_value={"answers": [{"noul": 0.91}]})
        )
        bot._send_owner_alert = AsyncMock(side_effect=lambda msg: alerts.append(msg))
        await db.save_message(cid, 10, 201, "Азотик", "", None, "3 года хочу покончить с собой")
        bypass = await bot._is_crisis_quota_bypass(cid, "База Бубра", 0, 201, "Азотик", "зачем ты мне это пишешь")
        assert bypass is True
        assert len(alerts) == 1
        assert "Кризисный разговор" in alerts[0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_r24_2_digest_uses_2200_tokens_and_falls_back_on_empty_body():
    calls = []

    async def fake_chat_complete(messages, **kw):
        calls.append((kw.get("model"), kw.get("max_tokens"), kw.get("timeout")))
        if kw.get("model") == "custom/deepseek-v4.1-flash-1017":
            # Simulate empty-body HTTP 200 stall from ikhdev deepseek
            return {"content": "", "finish_reason": "stop"}
        return {"content": "Событие дня: обсуждали постер #1001 и шаурму #1002", "finish_reason": "stop"}

    rows = [
        {"msg_id": 101, "ts": time.time() - 60, "sender_id": 1, "sender_name": "Аня", "text": "сделай постер"},
        {"msg_id": 102, "ts": time.time() - 30, "sender_id": 2, "sender_name": "Боб", "text": "шаурма топ"},
    ]
    fake_db = SimpleNamespace(get_setting=AsyncMock(return_value="custom/deepseek-v4.1-flash-1017"))
    fake_exec = SimpleNamespace(
        ctx=SimpleNamespace(
            chat={"chat_id": -1001},
            chat_id=-1001,
            turn_id="t-dig",
            db=fake_db,
            llm=SimpleNamespace(chat_complete=fake_chat_complete),
            settings=SimpleNamespace(default_aux_model="gpt-6-luna"),
        ),
        _resolve_time_bounds=lambda **kw: (None, None, "24 декабря"),
        _resolve_topic_ids=AsyncMock(return_value=(None, {})),
        _fetch_tg_history=AsyncMock(return_value=(rows, "24 декабря")),
    )
    out = await run_chat_digest(fake_exec, period="today", limit=500, focus="")
    # Force chunked path? 2 short rows fit direct format; let's verify direct format works and chunked path below
    assert "#101" in out

    # Now create enough rows to exceed 14000 chars and enter the chunk summarizer path
    big_rows = [
        {"msg_id": 1000 + i, "ts": time.time() - 300 + i, "sender_id": 1, "sender_name": "Юзер", "text": f"длинное сообщение номер {i} " + ("текст " * 35)}
        for i in range(80)
    ]
    fake_exec._fetch_tg_history = AsyncMock(return_value=(big_rows, "24 декабря"))
    calls.clear()
    out_big = await run_chat_digest(fake_exec, period="today", limit=500, focus="")
    assert any(m == "custom/deepseek-v4.1-flash-1017" and mt == 2400 for m, mt, _ in calls)
    assert any(m == "gpt-6-luna" and mt == 2400 for m, mt, _ in calls)
    assert "реально обработано=80" in out_big
    assert "реально обработано суммаризатором=0" not in out_big


@pytest.mark.asyncio
async def test_r24_3_reminder_deduplication_and_explicit_art_tool_access(tmp_path: Path):
    db = Database(tmp_path / "rem.db")
    await db.connect()
    try:
        cid = -100555
        await db.upsert_chat(cid, "Тостер")
        await db.update_chat(cid, enabled=1, allow_art=1)
        tctx = ToolContext(
            client=None, db=db, llm=None, memory=None, quotas=None, sender=None, art=None,
            fish=None, sandbox=None, settings=SimpleNamespace(db_path=tmp_path / "rem.db"),
            chat={"chat_id": cid, "allow_art": 1}, chat_id=cid, msg_id=10,
            sender_id=42, sender_name="Embro", sender_username="embro", is_dm=False,
        )
        ex = ToolExecutor(tctx)
        r1 = await ex._do_schedule_followup(about="нарисовать Нявку на ферме по рефу #815063", delay_minutes=30, target_user="anderkf")
        r2 = await ex._do_schedule_followup(about="нарисовать Нявку на ферме после сброса лимита #815063", delay_minutes=31, target_user="anderkf")
        assert r2["replaced_id"] == r1["id"]
        pending = await db.list_chat_agenda(cid, status="pending", limit=10)
        assert len(pending) == 1
        assert pending[0]["id"] == r2["id"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_r24_5_local_download_media_separate_from_web_cap_and_music_get_track_sends(tmp_path: Path):
    # 1. Local telegram/vault download_media uses local_media budget (24) not web (8)
    budgets = []

    class DummyBridge(SandboxBridgeMixin):
        def _consume_rpc_budget(self, kind: str, *, non_owner_max: int = 8, owner_max: int = 20):
            budgets.append((kind, non_owner_max, owner_max))

        async def _get_visible_media(self, vid: int):
            return None

    b = DummyBridge()
    b.ctx = SimpleNamespace(sandbox=SimpleNamespace(), chat_id=-1001, is_owner=False)
    res_local = await b._sandbox_rpc("download_media", {"source": "vault:999"})
    assert res_local["ok"] is False
    assert budgets[-1] == ("local_media", 24, 40)

    # 2. generate_music(get_track, send_to_chat=True) sends MP3 and does NOT leak host audio_path
    mp3 = tmp_path / "song.mp3"
    mp3.write_bytes(b"ID3" + b"\x00" * 512)
    sent_calls = []
    studio = MusicStudio.__new__(MusicStudio)
    studio._resolve_target_track = AsyncMock(return_value={
        "id": 1, "msg_id": 38397, "parent_track_id": None, "turn_number": 1,
        "title": "Sharys Team", "mode": "generate", "duration_sec": 45.0,
        "mime_type": "audio/mpeg", "audio_path": str(mp3),
        "ref_summary": "", "prompt": "pop punk", "song_plan": "lyrics",
    })
    fake_sender = SimpleNamespace(send_file_safe=AsyncMock(side_effect=lambda *a, **kw: (sent_calls.append(kw), 99001)[1]))
    fake_ctx = SimpleNamespace(
        client=object(), sender=fake_sender, sandbox=None,
        chat_id=-1002882360485, reply_to_id=44097, thread_id=1, sent_media_in_turn=False,
    )
    fake_ex = SimpleNamespace(ctx=fake_ctx)
    raw = await studio.execute_tool(fake_ex, {"action": "get_track", "track_id": 1, "send_to_chat": True})
    parsed = json.loads(raw)
    assert parsed["ok"] is True
    assert parsed["sent_ids"] == [99001]
    assert parsed["has_audio_file"] is True
    assert "audio_path" not in parsed  # never leak host path into Docker!
    assert fake_ctx.sent_media_in_turn is True


@pytest.mark.asyncio
async def test_r24_7_and_r24_9_placeholders_antiloop_forward_namesake_and_literal_newlines(tmp_path: Path):
    db = Database(tmp_path / "tg.db")
    await db.connect()
    try:
        cid = -100777
        await db.upsert_chat(cid, "База Бубра")
        await db.update_chat(cid, enabled=1, allow_mentions=1, allow_context_ai=0)

        bot = SlavikUserbot.__new__(SlavikUserbot)
        bot.db = db
        bot.me = SimpleNamespace(id=6783932220, username="slavik_sweet")
        bot.settings = SimpleNamespace(owner_id=9999, default_aliases=["славик", "слава"])
        bot.games = None
        bot._blocked_for_turn = AsyncMock(return_value=False)

        # 1. Ephemeral «думаю…» placeholder must NOT trigger
        ev_think = SimpleNamespace(
            chat_id=cid, id=100, sender_id=501, sender=SimpleNamespace(username="Nyawka_HD"),
            message=SimpleNamespace(media=None, fwd_from=None, reply_to=None),
        )
        assert await bot._classify_trigger(ev_think, "думаю…", await db.get_chat(cid), is_dm=False) is None

        # 2. Forwarded news mentioning Buster «Славик/Слава» must NOT trigger direct alias
        ev_fwd = SimpleNamespace(
            chat_id=cid, id=101, sender_id=502, sender=SimpleNamespace(username="user"),
            message=SimpleNamespace(media=None, fwd_from=object(), reply_to=None),
        )
        assert await bot._classify_trigger(ev_fwd, "Бустер Славик снова ушёл с твича", await db.get_chat(cid), is_dm=False) is None

        # 3. Direct non-forwarded message mentioning Славик DOES still trigger
        ev_dir = SimpleNamespace(
            chat_id=cid, id=102, sender_id=502, sender=SimpleNamespace(username="user"),
            message=SimpleNamespace(media=None, fwd_from=None, reply_to=None),
        )
        assert await bot._classify_trigger(ev_dir, "Славик, привет!", await db.get_chat(cid), is_dm=False) == "direct"

        # 4. Anti-loop throttles hyperactive rapid-fire userbot (8 rapid turns)
        now = time.time()
        bot._sender_turn_pace = {(cid, 777): [now - 10 * (8 - i) for i in range(8)]}
        assert bot._is_bot_loop_throttled(cid, 777, kind="context_ai") is True
        assert bot._is_bot_loop_throttled(cid, 777, kind="direct") is True
        assert bot._is_bot_loop_throttled(cid, 9999, kind="direct") is False  # owner never throttled

        # 5. Literal escaped \n\n unescaped outside code blocks (#7676), preserved inside code blocks
        cleaned = SlavikUserbot._clean_final_text(
            "Код открытый: «Попросить денег у Флоппы»\\n\\nОн же миллиардер.\\nИ вот код: `print(\"a\\nb\")`"
        )
        assert "Флоппы»\n\nОн же миллиардер.\nИ вот код:" in cleaned
        assert '`print("a\\nb")`' in cleaned
    finally:
        await db.close()


def test_r24_9_emotion_engine_releases_sticky_joy_on_warm_disappointment():
    st = {
        "e": {"joy": 0.56},
        "active": {"joy": 2},
        "r": 0.0,
        "cooldown": [],
    }
    # User says "Я разочарована" -> warm/hold should release sticky joy cleanly
    st2 = advance_emotion(st, ("warm", "hold", 0.50, False, False, 0.58, 0.0))
    assert "warm" in st2["active"]
    assert "joy" not in st2["active"]
