"""Comprehensive real-contract regression tests for the Dec 6, 2026 review hardening (v10.3):
covers all 10 Critical + key Warning fixes on real Database / real ToolExecutor / real ArtPipeline / real ShadowClient."""
from __future__ import annotations

import asyncio
import io
import json
import os
import stat
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from slavik_bot import album_batch
from slavik_bot.art_pipeline import ArtPipeline, _extract_json_obj
from slavik_bot.burst_sender import AntiBanSender
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.history_sync import ensure_history_coverage, sync_history_range
from slavik_bot.memory import format_history_lines
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.quotas import QuotaManager
from slavik_bot.shadow_bench.mocks import ShadowTelegramClient
from slavik_bot.stream_moments import StreamMoments, _with_timecode, _ytdlp_base_opts
from slavik_bot.style_coach import _compact_recent_dialogue
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.batch_helpers import format_art_generation_meta
from slavik_bot.tool_domains.schemas import TOOL_SCHEMAS
from slavik_bot.tools import ToolContext, ToolExecutor

OWNER = 1529155574
CID_A = -1009911
CID_B = -1009922


def _png_bytes(color=(40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_stream_moments_ssrf_and_cross_chat_isolation(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "sm.db", owner_id=OWNER)
    db = Database(settings.db_path)
    await db.connect()
    try:
        sm = StreamMoments(settings, db, llm=types.SimpleNamespace(), cache_dir=tmp_path / "cache")
        for bad in (
            "http://127.0.0.1:8790/api/status",
            "http://127.0.0.1:8317/v1/models",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.85.202.124:8790/",
            "file:///etc/passwd",
        ):
            r = await sm.start_index(bad, chat_id=CID_A)
            assert r["ok"] is False and "SSRF" in r["error"], f"SSRF not blocked for {bad}: {r}"

        # Seed a done source belonging strictly to CID_A
        await sm._ensure_schema()
        async with db._write_lock:
            await db.conn.execute(
                "INSERT INTO media_sources(source_key, url, title, duration, chat_id, status) VALUES (?,?,?,?,?,'done')",
                ("priv_k1", "#55", "Секретное видео", 120.0, CID_A),
            )
            await db.conn.execute(
                "INSERT INTO media_transcripts VALUES (?,?,?,?,?)", ("priv_k1", 0, 0.0, 120.0, "секретный текст")
            )
            await db.conn.commit()

        # Cross-chat access from CID_B MUST be rejected in status, find, and clip!
        assert (await sm.status("priv_k1", chat_id=CID_A))["ok"] is True
        assert (await sm.status("priv_k1", chat_id=CID_B))["ok"] is False
        assert (await sm.find("priv_k1", "секрет", chat_id=CID_B))["ok"] is False
        assert (await sm.clip("priv_k1", 0, 10, tmp_path / "x.mp4", chat_id=CID_B))["ok"] is False

        # Verify yt-dlp opts restrict extractors & set timeouts, and _with_timecode preserves fragments/replaces t=
        opts = _ytdlp_base_opts()
        assert opts.get("socket_timeout") == 20 and opts.get("max_downloads") == 1
        assert opts.get("allowed_extractors") and "generic" not in opts["allowed_extractors"][0]
        assert _with_timecode("https://youtu.be/abc?t=10#frag", 95) == "https://youtu.be/abc?t=95#frag"
        assert "t=1h2m3s" in _with_timecode("https://www.twitch.tv/videos/123?t=0h00m01s", 3723)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_history_sync_preserves_old_rows_and_honors_end_ts_and_tail_gap(tmp_path: Path):
    db = Database(tmp_path / "hs.db")
    await db.connect()
    try:
        now = time.time()
        # 500 messages spanning 10 days (ids 1..500)
        msgs = [
            types.SimpleNamespace(
                id=i,
                date=datetime.fromtimestamp(now - (500 - i) * 1800, timezone.utc),
                raw_text=f"m{i}",
                media=None,
                action=None,
                sender_id=42,
                sender=types.SimpleNamespace(first_name="Петя", last_name="", username="petya"),
                reply_to=None,
                fwd_from=None,
            )
            for i in range(1, 501)
        ]

        seen_offsets: list[float] = []

        class _Client:
            async def iter_messages(self, chat_id, limit=None, offset_date=None, wait_time=None, **kw):
                if offset_date is not None:
                    seen_offsets.append(offset_date.timestamp())
                for m in reversed(msgs):
                    if offset_date is not None and m.date >= offset_date:
                        continue
                    yield m

        # Seed middle window only (ids 200..350) with low max_keep=100 to verify historical sync NEVER prunes!
        for m in msgs[199:350]:
            await db.save_message(CID_A, m.id, 42, "Петя", "petya", None, m.raw_text, ts=m.date.timestamp(), max_keep=1000)

        # 1. Older window [day -9 .. day -7] must use end_ts (NOT min_ts of middle window!) and must NOT prune!
        older_start = msgs[10].date.timestamp()
        older_end = msgs[60].date.timestamp()
        cov_old = await ensure_history_coverage(
            _Client(), db, CID_A, start_ts=older_start, end_ts=older_end, max_keep=100
        )
        assert cov_old["complete"] is True and cov_old["fetched_from_telegram"] >= 45
        assert seen_offsets and abs(seen_offsets[0] - older_end) < 2.0, "must start scan at end_ts, not newer min_ts"
        # Old backfilled rows survived even though total count > max_keep=100
        row_20 = await db.get_message_by_id(CID_A, 20)
        assert row_20 is not None and row_20["text"] == "m20"

        # 2. Tail/downtime gap: cache ends at msg 350, query through now -> must heal 351..500!
        cov_tail = await ensure_history_coverage(
            _Client(), db, CID_A, start_ts=msgs[300].date.timestamp(), end_ts=now, max_keep=1000
        )
        assert cov_tail["complete"] is True and cov_tail["fetched_from_telegram"] >= 140
        assert await db.get_message_by_id(CID_A, 500) is not None
    finally:
        await db.close()


def test_owner_via_account_label_survives_all_formatters():
    label = SlavikUserbot.OWNER_VIA_ACCOUNT_NAME
    msg = {
        "msg_id": 10,
        "ts": time.time() - 30,
        "sender_id": OWNER,
        "sender_name": label,
        "sender_username": "",
        "reply_to_msg_id": None,
        "text": "пишу руками с аккаунта Славика",
        "media_type": "",
        "media_desc": "",
        "is_bot": 0,
    }
    assembled = assemble_chat_messages(
        static_sys="sys",
        dyn_ctx="tail",
        recent_msgs=[msg],
        sender_name="Вася",
        msg_id=11,
        trigger_text="привет",
        owner_id=OWNER,
    )
    all_content = "\n".join(str(m.get("content") or "") for m in assembled.messages)
    assert label in all_content, "PromptAssembler must preserve Embro-via-account label"
    hist_lines = format_history_lines([msg], owner_id=OWNER)
    assert any(label in ln for ln in hist_lines), "memory.format_history_lines must preserve Embro-via-account label"
    sc_hist = _compact_recent_dialogue([msg], owner_id=OWNER)
    assert label in sc_hist, "StyleCoach history must preserve Embro-via-account label"


@pytest.mark.asyncio
async def test_ignore_list_blocks_dm_and_uncached_reply_to_message(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "ign.db", owner_id=OWNER)
    db = Database(settings.db_path)
    await db.connect()
    try:
        await db.add_ignored_user(user_id=888, username="nyavka", reason="test", added_by=OWNER)

        # 1. Enabled DM from ignored user MUST NOT trigger!
        bot = object.__new__(SlavikUserbot)
        bot.db = db
        bot.settings = settings
        bot._write_blocked_until = {}
        bot._kick_alerted = set()
        bot._trigger_meta = {}
        ev_dm = types.SimpleNamespace(sender_id=888, id=12, chat_id=888, sender=types.SimpleNamespace(username="nyavka"))
        assert await bot._classify_trigger(ev_dm, "славик ответь", {"chat_id": 888, "enabled": 1}, is_dm=True) is None
        assert bot._trigger_meta[(888, 12)]["reason"] == "ignored_sender"

        # 2. Uncached target_id in reply_to_message MUST fetch author from Telegram and refuse!
        live_msg = types.SimpleNamespace(id=500, sender_id=888, sender=types.SimpleNamespace(username="nyavka"))
        client = types.SimpleNamespace(get_messages=AsyncMock(return_value=live_msg))
        tctx = ToolContext(
            client=client, db=db, llm=None, memory=None, quotas=None, sender=None, art=None, fish=None, sandbox=None,
            settings=settings, chat={"chat_id": CID_A}, chat_id=CID_A, msg_id=501, sender_id=777, sender_name="Вася",
            is_owner_verified=False,
        )
        res = await ToolExecutor(tctx)._do_reply_to_message(message_id=500, text="привет")
        assert res["ok"] is False and "игнор-списка" in res["error"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_batch_arts_bypass_cooldown_within_turn_and_turn_album_no_double_send(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "q.db", owner_id=OWNER)
    db = Database(settings.db_path)
    await db.connect()
    try:
        await db.upsert_chat(CID_A, "Group", "group")
        await db.update_chat(CID_A, enabled=1, daily_art_limit=20, user_daily_art_limit=4, art_cooldown_sec=60)
        qm = QuotaManager(db, owner_id=OWNER)

        # Within the same turn (skip_cooldown=True for #2, #3), non-owner gets all 3 comic pages!
        q1 = await qm.check_and_consume(CID_A, 777, kind="art", skip_cooldown=False)
        q2 = await qm.check_and_consume(CID_A, 777, kind="art", skip_cooldown=True)
        q3 = await qm.check_and_consume(CID_A, 777, kind="art", skip_cooldown=True)
        assert q1.allowed and q2.allowed and q3.allowed
        # Next turn (skip_cooldown=False) STILL hits chat_art_cooldown!
        q_next = await qm.check_and_consume(CID_A, 777, kind="art", skip_cooldown=False)
        assert not q_next.allowed and q_next.reason == "chat_art_cooldown"
        # Daily user limit is STILL enforced inside a batch!
        q4 = await qm.check_and_consume(CID_A, 777, kind="art", skip_cooldown=True)
        q5 = await qm.check_and_consume(CID_A, 777, kind="art", skip_cooldown=True)
        assert q4.allowed and not q5.allowed and q5.reason == "user_daily_art_limit"
    finally:
        await db.close()

    # TurnAlbum: straggler timer + concurrent fulfil must NEVER double-send the same slot
    sent_calls: list[list[str]] = []

    async def _send_file_safe(client, chat_id, bio, **kw):
        sent_calls.append([bio.name])
        return 900 + len(sent_calls)

    async def _send_album_safe(client, chat_id, files, **kw):
        sent_calls.append([f.name for f in files])
        return [950 + i for i in range(len(files))]

    sender = types.SimpleNamespace(send_file_safe=_send_file_safe, send_album_safe=_send_album_safe)
    alb = album_batch.TurnAlbum(sender=sender, client=None, chat_id=CID_A, reply_to=1)
    s0 = alb.reserve("art", "a0")
    s1 = alb.reserve("art", "a1")
    await alb.seal()
    t0 = asyncio.create_task(alb.fulfil(s0, _png_bytes(), name="a0.png"))
    t1 = asyncio.create_task(alb.fulfil(s1, _png_bytes((200, 40, 40)), name="a1.png"))
    r0, r1 = await asyncio.gather(t0, t1)
    assert r0[0] > 0 and r1[0] > 0
    assert len(sent_calls) == 1 and len(sent_calls[0]) == 2, f"Expected single 2-item album, got {sent_calls}"


@pytest.mark.asyncio
async def test_no_refs_and_style_consult_gating_and_honest_reactions(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "d.db", owner_id=OWNER)
    db = Database(settings.db_path)
    await db.connect()
    try:
        await db.upsert_chat(CID_A, "T", "group")
        await db.update_chat(CID_A, enabled=1, allow_art=1, allow_reactions=1)

        # 1. style_consult MUST be refused when style_coach_enabled == "0", and cap intensity when enabled!
        seen_intensities: list[str] = []

        async def _llm_sc(*, messages, model, **kw):
            seen_intensities.append(messages[0]["content"])
            return {"content": "1) хлёсткий вариант", "model": model}

        art_spawned: list[dict] = []
        fake_art = types.SimpleNamespace(
            get_active_jobs=lambda cid: [],
            extract_requested_participants=AsyncMock(return_value=[(99, "Кофе", "coffee")]),
            resolve_participant_in_chat=AsyncMock(return_value=None),
            spawn_background_art=lambda **kw: (art_spawned.append(kw), types.SimpleNamespace(job_id="j1"))[1],
        )
        fake_qm = types.SimpleNamespace(check_and_consume=AsyncMock(return_value=types.SimpleNamespace(allowed=True, warning_text="")))
        tctx = ToolContext(
            client=types.SimpleNamespace(get_me=AsyncMock(return_value=types.SimpleNamespace(id=5000))),
            db=db, llm=types.SimpleNamespace(chat_complete=_llm_sc), memory=None, quotas=fake_qm,
            sender=types.SimpleNamespace(run_action_safe=AsyncMock()), art=fake_art, fish=None, sandbox=None,
            settings=settings, chat={"chat_id": CID_A, "title": "T", "allow_art": 1, "allow_reactions": 1},
            chat_id=CID_A, msg_id=10, sender_id=777, sender_name="Вася", trigger_text="нарисуй аниме кофе без аватарок",
            is_owner_verified=False,
        )
        ex = ToolExecutor(tctx)

        # style_consult disabled by default
        out_off = await ex.execute("style_consult", {"facts": "факт"})
        assert "ОТКАЗ" in out_off and not seen_intensities

        # style_consult enabled at "soft" caps requested "spicy" -> "soft"
        await db.set_setting("style_coach_enabled", "1")
        await db.set_setting("style_coach_intensity", "soft")
        out_on = await ex.execute("style_consult", {"facts": "факт", "intensity": "spicy"})
        assert "градус soft" in out_on

        # 2. generate_art(no_refs=True) skips extract_requested_participants, skips pre_art_research, reports no_refs
        out_art = await ex.execute("generate_art", {"prompt": "anime coffee mug", "no_refs": True, "participant_names": ["Кофе"]})
        assert "Без единого референса (no_refs)" in out_art
        assert fake_art.extract_requested_participants.call_count == 0
        assert art_spawned and art_spawned[0]["no_refs"] is True and art_spawned[0]["participant_names"] == []

        # 3. Honest reaction normalizes VS16 (❤️ == ❤) and does NOT lie when Telegram drops it
        rx_msg = types.SimpleNamespace(
            reactions=types.SimpleNamespace(
                results=[types.SimpleNamespace(chosen_order=0, reaction=types.SimpleNamespace(emoticon="❤"))]
            )
        )
        tctx.client.get_messages = AsyncMock(return_value=rx_msg)
        ok_rx = await ex._do_react(msg_id=10, emoji="❤️")
        assert "поставлена" in ok_rx and "Ошибка" not in ok_rx

        tctx.client.get_messages = AsyncMock(return_value=types.SimpleNamespace(reactions=types.SimpleNamespace(results=[])))
        bad_rx = await ex._do_react(msg_id=10, emoji="🔥")
        assert bad_rx.startswith("Ошибка:")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_art_qa_art6_no_nsfw_and_honest_qa_skipped_and_json_extract(tmp_path: Path):
    # _extract_json_obj ignores stray braces in surrounding prose
    assert _extract_json_obj('Note {meta} here: {"ok": true, "problems": []} trailing {x}') == {"ok": True, "problems": []}

    settings = Settings(db_path=tmp_path / "ap.db", owner_id=OWNER)
    db = Database(settings.db_path)
    await db.connect()
    try:
        seen_qa_prompts: list[str] = []

        async def _chat_complete(messages, **kw):
            if kw.get("session_key") == "vision_art_qa":
                seen_qa_prompts.append(messages[0]["content"][0]["text"])
                raise RuntimeError("vision timeout")
            return {"content": '{"prompt": "clean scene", "checklist": ["item 1"]}'}

        llm = types.SimpleNamespace(
            settings=settings,
            chat_complete=_chat_complete,
            generate_image=AsyncMock(return_value=(_png_bytes(), "image/png")),
        )
        art = ArtPipeline(settings=settings, db=db, llm=llm, sender=types.SimpleNamespace(send_file_safe=AsyncMock(return_value=7001)))
        art._get_chat_roster = AsyncMock(return_value=[])
        art._archive_generated_to_chat_gallery = AsyncMock()
        await db.upsert_chat(CID_A, "SFW", "group")
        await db.update_chat(CID_A, enabled=1, allow_nsfw=0)
        await db.set_setting("visual_qa_enabled", "1")
        chat = await db.get_chat(CID_A)

        job = art.spawn_background_art(
            client=types.SimpleNamespace(get_me=AsyncMock(return_value=types.SimpleNamespace(id=5000, username="slavik"))),
            chat=chat, chat_id=CID_A, reply_to_msg_id=1, user_id=777, user_name="Вася",
            raw_request="простой кот", no_refs=True,
        )
        await asyncio.gather(*list(art._tasks), return_exceptions=True)

        assert seen_qa_prompts and "NSFW или сексуализированный контент" not in seen_qa_prompts[0], "Art. 6 forbids local visual NSFW filter in QA"
        assert job.qa_verdict != "OK" and "пропущена" in job.qa_verdict
        saved_msg = await db.get_message_by_id(CID_A, 7001)
        assert saved_msg and "[самопроверка:" in saved_msg["media_desc"][:260], "QA verdict must sit near front before [:650] slice"
        gen = await db.get_art_generation(CID_A, 7001)
        assert gen and "самопроверка:" in format_art_generation_meta(gen)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_misc_hardening_invariants(tmp_path: Path):
    # 1. TOOL_SCHEMAS has safe headroom (>=400 chars under 31500)
    raw_len = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert raw_len < 31100, f"TOOL_SCHEMAS too close to 31500 cliff: {raw_len}"

    # 2. art_and_references.md snippet actually matches JSON after space stripping
    skill_txt = (Path(__file__).resolve().parent.parent / "skills" / "art_and_references.md").read_text(encoding="utf-8")
    assert '\'"ok":true\'' in skill_txt and '\'"ok": true\' in verdict.replace(" ", "")' not in skill_txt

    # 3. _text_integrity_issue permits intentional Japanese/Kazakh translations while still catching glitches
    assert SlavikUserbot._text_integrity_issue("Спасибо по-японски — ありがとう", trigger_text="как будет спасибо по-японски?") == ""
    assert SlavikUserbot._text_integrity_issue("На казахском это бүгін", trigger_text="как по-казахски сегодня?") == ""
    assert SlavikUserbot._text_integrity_issue("Он хүртит туда", trigger_text="что он делает") != ""

    # 4. export_chat_context creates private 0600 backup file off the event loop
    db = Database(tmp_path / "bk.db")
    await db.connect()
    try:
        await db.upsert_chat(CID_A, "T", "group")
        await db.save_message(CID_A, 1, 7, "Ася", "asya", None, "секрет")
        out = await db.export_chat_context(CID_A)
        assert out is not None and out.is_file()
        assert (stat.S_IMODE(os.stat(out).st_mode) & 0o077) == 0, "backup must be owner-only (0600)"
    finally:
        await db.close()

    # 5. ShadowTelegramClient filters Russian media labels ('фото', 'голосовое', 'файл:...')
    db_s = Database(tmp_path / "sh.db")
    await db_s.connect()
    try:
        await db_s.upsert_chat(CID_A, "S", "group")
        await db_s.save_message(CID_A, 10, 7, "A", "a", None, "pic", media_type="фото")
        await db_s.save_message(CID_A, 11, 7, "A", "a", None, "doc", media_type="файл:application/pdf")
    finally:
        await db_s.close()
    sc = ShadowTelegramClient(db_path=tmp_path / "sh.db", outbox={})
    photos = await sc.get_messages(CID_A, filter=type("InputMessagesFilterPhotos", (), {})())
    docs = await sc.get_messages(CID_A, filter=type("InputMessagesFilterDocument", (), {})())
    assert [p.id for p in photos] == [10]
    assert [d.id for d in docs] == [11]

    # 6. send_album_safe keeps HTML-expanded captions within Telegram's 1024-char limit
    captured_caps: list = []

    class _FakeTG:
        def action(self, cid, act):
            class _CM:
                async def __aenter__(self): return None
                async def __aexit__(self, *a): return None
            return _CM()

        async def send_file(self, cid, files, caption=None, **kw):
            captured_caps.append(caption)
            return [types.SimpleNamespace(id=101), types.SimpleNamespace(id=102)]

    sender = AntiBanSender()
    long_html_trigger = ("<b>" + "<>&" * 200)
    await sender.send_album_safe(
        _FakeTG(), CID_A, [io.BytesIO(b"a"), io.BytesIO(b"b")],
        captions=[long_html_trigger, "ok"],
    )
    assert captured_caps and len(captured_caps[0][0]) <= 1024


@pytest.mark.asyncio
async def test_chat_info_members_groups_privacy_and_tg_user_mentions(tmp_path: Path):
    """Incident sharysteam18/1/26955: direct zero-Docker chat_info + [Имя](tg://user?id=ID) mentions."""
    from slavik_bot.burst_sender import render_telegram_html

    # 1. render_telegram_html converts [Имя](tg://user?id=ID) to real clickable mention even when allow_tg_links=False!
    html_out, pmode = render_telegram_html(
        "Эй, [Дмитрий](tg://user?id=123456789) и @vasya, гляньте [ссылку](https://t.me/secret)!",
        allow_tg_links=False,
    )
    assert pmode == "html"
    assert '<a href="tg://user?id=123456789">Дмитрий</a>' in html_out
    assert "t.me/secret" not in html_out

    # 2. Real DB + mock Telegram dialogs/participants for chat_info (members, admins, info, my_chats, privacy gate)
    settings = Settings(db_path=tmp_path / "ci.db", owner_id=OWNER)
    db = Database(settings.db_path)
    await db.connect()
    try:
        await db.upsert_chat(CID_A, "Шаристые ребята", "sharysteam18", "forum")
        await db.update_chat(CID_A, enabled=1)
        await db.upsert_chat(CID_B, "Тостер Скрипт", "TosterScriptChat", "supergroup")
        await db.update_chat(CID_B, enabled=1)
        await db.upsert_chat(555000, "Личка с Машей", "masha_dm", "dm")
        await db.update_chat(555000, enabled=0)
        await db.save_message(CID_A, 1, 701, "Дмитрий", "", None, "я без юзернейма")
        await db.save_message(CID_A, 2, 702, "Алина", "alina_k", None, "привет")

        u_dim = types.SimpleNamespace(
            id=701, first_name="Дмитрий", last_name="", username=None, bot=False, premium=False,
            participant=types.SimpleNamespace(), status=None,
        )
        u_ali = types.SimpleNamespace(
            id=702, first_name="Алина", last_name="", username="alina_k", bot=False, premium=True,
            participant=types.SimpleNamespace(rank="Модератор"), status=None,
        )

        class _FakeClient:
            def __init__(self, restrict_members: bool = False):
                self.restrict_members = restrict_members

            async def iter_dialogs(self, limit=150):
                dialogs = [
                    types.SimpleNamespace(
                        id=CID_A, name="Шаристые ребята", is_user=False, is_group=True, is_channel=True,
                        entity=types.SimpleNamespace(title="Шаристые ребята", username="sharysteam18", megagroup=True, forum=True, participants_count=25),
                    ),
                    types.SimpleNamespace(
                        id=CID_B, name="Тостер Скрипт", is_user=False, is_group=True, is_channel=True,
                        entity=types.SimpleNamespace(title="Тостер Скрипт", username="TosterScriptChat", megagroup=True, forum=False, participants_count=120),
                    ),
                    types.SimpleNamespace(
                        id=555000, name="Маша", is_user=True, is_group=False, is_channel=False,
                        entity=types.SimpleNamespace(first_name="Маша", username="masha_dm"),
                    ),
                ]
                for d in dialogs[:limit]:
                    yield d

            async def get_entity(self, target_cid):
                if target_cid == CID_A:
                    return types.SimpleNamespace(title="Шаристые ребята", username="sharysteam18", megagroup=True, forum=True, participants_count=25)
                if target_cid == CID_B:
                    return types.SimpleNamespace(title="Тостер Скрипт", username="TosterScriptChat", megagroup=True, forum=False, participants_count=120)
                return types.SimpleNamespace(first_name="Маша", username="masha_dm")

            async def get_participants(self, chat_id, search="", limit=100, filter=None):
                if self.restrict_members:
                    class ChatAdminRequiredError(Exception):
                        pass
                    raise ChatAdminRequiredError("CHAT_ADMIN_REQUIRED")
                return [u_dim, u_ali]

        def _make_exec(*, is_owner: bool, restrict_members: bool = False) -> ToolExecutor:
            tctx = ToolContext(
                client=_FakeClient(restrict_members=restrict_members), db=db, llm=None, memory=None, quotas=None,
                sender=None, art=None, fish=None, sandbox=None, settings=settings,
                chat={"chat_id": CID_A, "title": "Шаристые ребята", "username": "sharysteam18"},
                chat_id=CID_A, msg_id=10, sender_id=OWNER if is_owner else 701,
                sender_name="Embro" if is_owner else "Дмитрий", is_owner_verified=is_owner,
            )
            return ToolExecutor(tctx)

        # Non-owner: sees members with clickable tg://user?id= mention for username-less Дмитрий
        ex_user = _make_exec(is_owner=False)
        out_m = await ex_user.execute("chat_info", {"action": "members"})
        assert "[Дмитрий](tg://user?id=701)" in out_m and "@alina_k" in out_m and "всего в чате: 25" in out_m

        # Non-owner: my_chats lists groups (including other groups!), strictly HIDES private DMs!
        out_chats_u = await ex_user.execute("chat_info", {"action": "my_chats"})
        assert "Шаристые ребята" in out_chats_u and "Тостер Скрипт" in out_chats_u
        assert "Маша" not in out_chats_u and "555000" not in out_chats_u

        # Non-owner: can inspect another group via chat_query, but DENIED on private DM!
        out_other = await ex_user.execute("chat_info", {"action": "info", "chat_query": "Тостер"})
        assert "Тостер Скрипт" in out_other and "участников: 120" in out_other
        out_dm_deny = await ex_user.execute("chat_info", {"action": "info", "chat_query": "Маша"})
        assert "ОТКАЗ" in out_dm_deny

        # Owner (Embro): sees ALL dialogs including private DMs!
        ex_owner = _make_exec(is_owner=True)
        out_chats_o = await ex_owner.execute("chat_info", {"action": "my_chats"})
        assert "Маша" in out_chats_o and "Шаристые ребята" in out_chats_o

        # Graceful honest fallback to local DB when Telegram restricts participants list
        ex_restr = _make_exec(is_owner=False, restrict_members=True)
        out_fb = await ex_restr.execute("chat_info", {"action": "members"})
        assert "локальный архив сообщений" in out_fb and "[Дмитрий](tg://user?id=701)" in out_fb
    finally:
        await db.close()
