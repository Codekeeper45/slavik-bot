from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot.commands import CommandHandler
from slavik_bot.context_enrichment import has_real_reply, real_reply_to_msg_id
from slavik_bot.db import Database
from slavik_bot.harness import ToolOutcome
from slavik_bot.quotas import QuotaManager
from slavik_bot.sandbox_worker import SlavikSandboxAPI
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.primitives import exec_telegram_poll
from slavik_bot.tools import ToolContext, ToolExecutor


ROOT = Path(__file__).resolve().parent.parent


def test_p02_forum_topic_reply_helpers():
    # Plain message inside a non-General forum topic (#100): NOT a real reply!
    rt_topic_root = SimpleNamespace(forum_topic=True, reply_to_top_id=None, reply_to_msg_id=100)
    ev_plain_topic = SimpleNamespace(is_reply=True, message=SimpleNamespace(reply_to=rt_topic_root), reply_to=rt_topic_root)
    assert real_reply_to_msg_id(ev_plain_topic) is None
    assert has_real_reply(ev_plain_topic) is False

    # Real reply to message #500 inside forum topic #100
    rt_topic_reply = SimpleNamespace(forum_topic=True, reply_to_top_id=100, reply_to_msg_id=500)
    ev_topic_reply = SimpleNamespace(is_reply=True, message=SimpleNamespace(reply_to=rt_topic_reply), reply_to=rt_topic_reply)
    assert real_reply_to_msg_id(ev_topic_reply) == 500
    assert has_real_reply(ev_topic_reply) is True

    # Normal group reply
    rt_norm = SimpleNamespace(forum_topic=False, reply_to_top_id=None, reply_to_msg_id=77)
    ev_norm = SimpleNamespace(is_reply=True, message=SimpleNamespace(reply_to=rt_norm), reply_to=rt_norm)
    assert real_reply_to_msg_id(ev_norm) == 77
    assert has_real_reply(ev_norm) is True

    # Lightweight unit-test mock without reply_to header still works
    ev_mock = SimpleNamespace(is_reply=True)
    assert has_real_reply(ev_mock) is True


@pytest.mark.asyncio
async def test_p02_sllimit_in_forum_topic_shows_caller_not_topic_creator(tmp_path):
    db = Database(tmp_path / "forum_sllimit.db")
    await db.connect()
    cid = -100999888
    try:
        await db.upsert_chat(cid, "Forum Chat")
        await db.update_chat(cid, daily_msg_limit=50, user_daily_msg_limit=5)
        qm = QuotaManager(db, owner_id=1529155574)
        ch = CommandHandler.__new__(CommandHandler)
        ch.db = db
        ch.quotas = qm
        ch.settings = SimpleNamespace(owner_id=1529155574)
        sent: list[str] = []

        async def _fake_send(_client, _cid, msg, **kw):
            sent.append(msg)

        ch._send_cmd_reply = _fake_send
        # Plain /сллимит inside forum topic #26369: Telethon sets is_reply=True -> #26369!
        rt = SimpleNamespace(forum_topic=True, reply_to_top_id=None, reply_to_msg_id=26369)
        ev = SimpleNamespace(
            chat_id=cid,
            id=29500,
            is_reply=True,
            reply_to=rt,
            message=SimpleNamespace(reply_to=rt),
            get_reply_message=AsyncMock(return_value=SimpleNamespace(sender_id=999999, get_sender=AsyncMock())),
        )
        await ch._apply_limit_command(
            None, ev, [], sender_id=12345, sender_name="Макс", is_dm=False, show_chat_on_empty=False, is_owner=False
        )
        assert len(sent) == 1
        assert "Тариф (Макс)" in sent[0]
        assert "Лимит всего чата" in sent[0]
        ev.get_reply_message.assert_not_awaited()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p01_sandbox_send_poll_explanation_serializes_and_syncs_chat_polls(tmp_path):
    db = Database(tmp_path / "poll_rpc.db")
    await db.connect()
    cid = -100777
    try:
        await db.upsert_chat(cid, "Poll Chat")
        sent_payloads = []

        class _FakeClient:
            async def send_file(self, chat_id, media, reply_to=None):
                # Telethon's bytes(media) raises AssertionError if solution is set without solution_entities=[]!
                raw = bytes(media)
                assert len(raw) > 10
                sent_payloads.append((chat_id, media, reply_to))
                from telethon.tl.types import MessageMediaPoll, PollResults
                media.poll.id = 987654
                return SimpleNamespace(id=4321, media=MessageMediaPoll(poll=media.poll, results=PollResults()))

        class _FakeSender:
            async def run_action_safe(self, chat_id, fn):
                return await fn()

        ctx = ToolContext(
            client=_FakeClient(),
            db=db,
            llm=SimpleNamespace(),
            memory=SimpleNamespace(),
            quotas=SimpleNamespace(),
            sender=_FakeSender(),
            art=SimpleNamespace(),
            fish=SimpleNamespace(),
            sandbox=SimpleNamespace(),
            settings=SimpleNamespace(owner_id=1, bot_name="Славик", max_stored_msgs_per_chat=2000, db_path=tmp_path / "poll_rpc.db"),
            chat={"chat_id": cid},
            chat_id=cid,
            msg_id=100,
            sender_id=1,
            sender_name="Embro",
            sender_username="Embir1",
            is_owner_verified=True,
            thread_id=42,
        )
        ex = ToolExecutor(ctx)
        res = await ex._sandbox_rpc(
            "send_poll",
            {"question": "2+2?", "options": ["3", "4"], "quiz_correct_index": 1, "explanation": "Потому что 4"},
        )
        assert res["ok"] is True and res["sent_msg_id"] == 4321
        assert sent_payloads[0][2] == 42  # routes to forum topic thread_id
        polls = await db.list_active_polls(cid)
        assert any(int(p.get("msg_id") or 0) == 4321 for p in polls)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_p17_telegram_poll_create_saves_into_messages_table(tmp_path):
    db = Database(tmp_path / "tg_poll_msgs.db")
    await db.connect()
    cid = -100555
    try:
        await db.upsert_chat(cid, "Poll Msg Chat")

        class _FakeClient:
            async def send_file(self, chat_id, media, reply_to=None):
                from telethon.tl.types import MessageMediaPoll, PollResults
                return SimpleNamespace(id=8888, media=MessageMediaPoll(poll=media.poll, results=PollResults()))

        class _FakeSender:
            async def run_action_safe(self, chat_id, fn):
                return await fn()

        ctx = SimpleNamespace(
            client=_FakeClient(),
            sender=_FakeSender(),
            db=db,
            settings=SimpleNamespace(bot_name="Славик"),
            chat_id=cid,
            msg_id=10,
            thread_id=0,
            sent_msg_ids_in_turn=[],
            sent_media_in_turn=False,
        )
        out = await exec_telegram_poll(ctx, action="create", question="Чай или кофе?", options=["Чай", "Кофе"])
        assert "#8888" in out
        row = await db.get_message_by_id(cid, 8888)
        assert row is not None
        assert row["media_type"] == "опрос"
        assert "Чай или кофе?" in (row["media_desc"] or "")
    finally:
        await db.close()


def test_p04_media_label_handles_story_geo_venue_contact_game():
    class MessageMediaStory:
        id = 77

    class MessageMediaVenue:
        title = "Кофейня"
        address = "Абая 10"

    class MessageMediaGeo:
        geo = SimpleNamespace(lat=43.23895, long=76.88971)

    class MessageMediaContact:
        first_name = "Иван"
        last_name = "Петров"
        phone_number = "+77001234567"

    class MessageMediaGame:
        game = SimpleNamespace(title="LumberJack")

    assert SlavikUserbot._media_label(SimpleNamespace(media=MessageMediaStory())) == ("сторис", "сторис #77")
    assert SlavikUserbot._media_label(SimpleNamespace(media=MessageMediaVenue())) == ("геометка", "Кофейня (Абая 10)")
    assert SlavikUserbot._media_label(SimpleNamespace(media=MessageMediaGeo())) == ("геометка", "43.23895, 76.88971")
    assert SlavikUserbot._media_label(SimpleNamespace(media=MessageMediaContact())) == ("контакт", "Иван Петров (+77001234567)")
    assert SlavikUserbot._media_label(SimpleNamespace(media=MessageMediaGame())) == ("игра", "LumberJack")


@pytest.mark.asyncio
async def test_p04_describe_incoming_media_preserves_pdf_filename():
    from telethon.tl.types import DocumentAttributeFilename, MessageMediaDocument

    doc = SimpleNamespace(
        mime_type="application/pdf",
        attributes=[DocumentAttributeFilename(file_name="report_2026.pdf")],
    )
    msg = SimpleNamespace(
        media=MessageMediaDocument(document=doc),
        file=SimpleNamespace(size=1024),
    )
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot.client = None
    bot.db = SimpleNamespace(get_setting=AsyncMock(return_value="m"))
    bot.settings = SimpleNamespace(default_aux_model="m", default_audio_model="a")
    lbl, desc = await bot._describe_incoming_media(msg, {})
    assert "application/pdf" in lbl
    assert "report_2026.pdf" in desc


def test_p16_read_only_call_and_outcome_flag():
    assert ToolExecutor.is_read_only_call("inspect_video", {}) is True
    assert ToolExecutor.is_read_only_call("telegram_poll", {"action": "list"}) is True
    assert ToolExecutor.is_read_only_call("telegram_poll", {"action": "create"}) is False
    assert ToolExecutor.is_read_only_call("media_vault", {"action": "list"}) is True
    assert ToolExecutor.is_read_only_call("media_vault", {"action": "send"}) is False
    assert ToolExecutor.is_read_only_call("chat_game", {"action": "dice"}) is False
    assert ToolExecutor.is_read_only_call("toster_archive", {"action": "mashup"}) is False
    assert ToolExecutor.is_read_only_call("toster_archive", {"action": "search"}) is True

    o_ro = ToolOutcome(tool="media_vault", call_id="1", ok=True, display_out="ok", raw_out="ok", read_only=True)
    o_wr = ToolOutcome(tool="media_vault", call_id="2", ok=True, display_out="ok", raw_out="ok", read_only=False)
    assert all(o.read_only for o in [o_ro]) is True
    assert all(o.read_only for o in [o_ro, o_wr]) is False


def test_p18_sandbox_worker_sdk_parity():
    assert "remove" in inspect.signature(SlavikSandboxAPI.react).parameters
    assert "prefer_canon" in inspect.signature(SlavikSandboxAPI.web_image_search).parameters
    assert {"title", "performer"} <= set(inspect.signature(SlavikSandboxAPI.send_file).parameters)
    assert "speakers" in inspect.signature(SlavikSandboxAPI.send_voice).parameters
    assert {"query", "emoji", "pack"} <= set(inspect.signature(SlavikSandboxAPI.send_sticker).parameters)
    assert "move_to_topic" in inspect.signature(SlavikSandboxAPI.delete_my_message).parameters
    assert {"appearance", "include_self_generated", "ref_type", "verify_canon"} <= set(
        inspect.signature(SlavikSandboxAPI.find_chat_references).parameters
    )
    assert {"offset", "exact_only", "meaning"} <= set(
        inspect.signature(SlavikSandboxAPI.toster_archive_query).parameters
    )
    assert hasattr(SlavikSandboxAPI, "video_to_meme")


def test_p03_p29_p210_skills_hygiene_and_ungrounded_whitelists():
    memes_md = (ROOT / "skills/memes_and_collages.md").read_text(encoding="utf-8")
    qr_md = (ROOT / "skills/math_qr_code.md").read_text(encoding="utf-8")
    deep_md = (ROOT / "skills/deep_research_and_context.md").read_text(encoding="utf-8")
    stream_md = (ROOT / "skills/stream_moments.md").read_text(encoding="utf-8")
    assert "show(img" not in memes_md
    assert "show(img" not in qr_md
    assert "send_photo(" in memes_md and "send_photo(" in qr_md
    assert "max_results=8" in deep_md and "limit=8" not in deep_md
    assert "reminders(action=\"schedule\"" in stream_md

    # P2-10: modern read tools must not trigger false ungrounded-claim warnings
    claim = "Я проверил в интернете и в архиве чата, там чисто"
    for tool_name in ("web_extract", "web_crawl", "web_map", "toster_archive", "chat_analytics", "chat_info", "inspect_video"):
        assert SlavikUserbot._detect_ungrounded_claim(claim, {tool_name}) == ""
    assert {"fetch_url", "web_digest_link", "inspect_attachment", "live_quote", "find_chat_references"} <= SlavikUserbot.CONTEXT_RECON_TOOLS
