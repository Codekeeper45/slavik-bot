"""v9.7.0 End-to-End Tests for all 10 Context Enrichment Sources."""
from __future__ import annotations

import base64
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from telethon.tl.types import (
    DocumentAttributeSticker,
    InputStickerSetShortName,
    MessageActionGroupCall,
    MessageActionInviteToGroupCall,
    MessageActionPinMessage,
    MessageEntityCustomEmoji,
    MessageMediaDocument,
    MessageMediaPoll,
    MessageMediaWebPage,
    PeerChannel,
    PeerUser,
    Poll,
    PollAnswer,
    PollAnswerVoters,
    PollResults,
    TextWithEntities,
    WebPage,
)

from slavik_bot.context_enrichment import (
    ContextEnrichmentEngine,
    TZ_LOCAL,
    extract_custom_emojis_hint,
    extract_poll_snapshot,
    extract_webpage_preview,
    format_poll_media_desc,
    is_meaningful_edit,
    render_enrichment_blocks,
)
from slavik_bot.db import Database
from slavik_bot.persona import build_dynamic_context_block


@pytest.mark.asyncio
async def test_v97_all_10_context_enrichments(tmp_path):
    db = Database(tmp_path / "v97.db")
    await db.connect()
    cid = -1002882360485
    other_cid = -1009999999999
    await db.upsert_chat(cid, title="Сборище", username="sharysteam18", chat_type="supergroup")
    await db.update_chat(cid, enabled=1)
    await db.upsert_chat(other_cid, title="Чужой чат", chat_type="supergroup")
    await db.save_message(cid, 100, 1116418372, "Макс ВамНезнать", "StrelokSharys", None, "я вообще не про это говорил")

    settings = SimpleNamespace(owner_id=1529155574, default_aux_model="gpt-6.1-terra")
    eng = ContextEnrichmentEngine(db, llm=None, settings=settings)

    # 1. Pinned messages digest + strict chat isolation
    await db.replace_chat_pins(cid, 0, [
        {"msg_id": 12, "sender_name": "Макс ВамНезнать", "text": "Правила чата: не будь мудаком, 18+ только в спецветках"},
    ])
    await db.replace_chat_pins(other_cid, 0, [
        {"msg_id": 99, "sender_name": "Чужой", "text": "СЕКРЕТНЫЙ ЗАКРЕП ДРУГОГО ЧАТА"},
    ])

    # 2 & 3. Participant avatar cards (incl. avatar change detection) + bio + birthday (today!) + personal channel
    now = time.time()
    today_dm = datetime.fromtimestamp(now, TZ_LOCAL).strftime("%d.%m")
    await db.upsert_user_context_profile(
        user_id=1116418372,
        display_name="Макс ВамНезнать",
        username="StrelokSharys",
        bio="GTA IV, Uma Musume и кошка Лина",
        birthday=f"{today_dm}.2001",
        personal_channel="«Схрон Макса» (@max_arts)",
        photo_id="pid_old",
        avatar_desc="Старая ава",
        mark_synced=True,
    )
    # Simulate avatar change -> sets prev_photo_id & avatar_changed_at
    await db.upsert_user_context_profile(
        user_id=1116418372,
        photo_id="pid_new",
        avatar_desc="Агнес Тахион в белом халате с ухмылкой",
    )

    # 9. Admin custom title + return after 5 days absence
    await db.touch_chat_member_activity(cid, 1116418372, role="creator", custom_title="Главный по артам", seen_ts=now - 5 * 86400)
    await db.touch_chat_member_activity(cid, 1116418372, seen_ts=now - 60)

    # 4. Live Polls & Vote updates (Telethon 1.42 TextWithEntities!)
    poll_obj = Poll(
        id=987654321,
        hash=0,
        question=TextWithEntities(text="Во что играем вечером?", entities=[]),
        answers=[
            PollAnswer(text=TextWithEntities(text="GTA IV", entities=[]), option=b"0"),
            PollAnswer(text=TextWithEntities(text="Uma Musume", entities=[]), option=b"1"),
        ],
        quiz=False,
        public_voters=True,
    )
    poll_msg = SimpleNamespace(
        id=22500,
        media=MessageMediaPoll(
            poll=poll_obj,
            results=PollResults(
                total_voters=3,
                results=[
                    PollAnswerVoters(option=b"0", voters=2),
                    PollAnswerVoters(option=b"1", voters=1),
                ],
            ),
        ),
    )
    snap = extract_poll_snapshot(poll_msg, cid, 0)
    assert snap is not None and snap["question"] == "Во что играем вечером?"
    assert "GTA IV / Uma Musume" in format_poll_media_desc(snap)
    await db.upsert_chat_poll(**snap)
    await eng.handle_poll_vote_update(SimpleNamespace(poll_id=987654321, peer=PeerUser(user_id=1116418372), options=[b"0"]))
    await eng.handle_poll_update(SimpleNamespace(
        poll_id=987654321,
        poll=None,
        results=PollResults(
            total_voters=4,
            results=[
                PollAnswerVoters(option=b"0", voters=3),
                PollAnswerVoters(option=b"1", voters=1),
            ],
        ),
    ))

    # 5. Message edit history (meaningful vs trivial typo)
    assert is_meaningful_edit("привет", "привет!") is False
    assert is_meaningful_edit("я этого не говорил", "я всегда так и говорил") is True
    await db.record_message_edit(
        chat_id=cid, msg_id=100, sender_id=1116418372, sender_name="Макс ВамНезнать",
        old_text="я этого не говорил", new_text="я всегда так и говорил",
    )

    # 6. Rich forward provenance
    class FakeClient:
        async def get_entity(self, peer):
            if isinstance(peer, PeerChannel):
                return SimpleNamespace(title="Новости ИИ", username="ai_news_tg")
            return SimpleNamespace(first_name="Петя", last_name="", username="petya")

        async def __call__(self, req):
            return SimpleNamespace(set=SimpleNamespace(title="хайповые котеки", short_name="kittenkkittek"))

    fwd_msg = SimpleNamespace(
        fwd_from=SimpleNamespace(
            from_id=PeerChannel(channel_id=12345),
            from_name=None,
            post_author="Редакция",
            date=datetime(2026, 12, 4, 4, 30, tzinfo=timezone.utc),
            channel_post=777,
        ),
        views=15400,
    )
    fwd_txt = await eng.format_forwarded_text_rich(FakeClient(), fwd_msg, "Вышла новая модель")
    assert "из канала «Новости ИИ» (@ai_news_tg)" in fwd_txt
    assert "15.4k просм." in fwd_txt and "t.me/ai_news_tg/777" in fwd_txt

    # 7. Zero-ms Link Preview / OpenGraph cards
    wp_msg = SimpleNamespace(
        media=MessageMediaWebPage(
            webpage=WebPage(
                id=1,
                url="https://youtu.be/abc",
                display_url="youtu.be/abc",
                hash=0,
                site_name="YouTube",
                title="Owl City - When Can I See You Again",
                description="Official arcade music video",
                duration=238,
            )
        )
    )
    wp_lbl, wp_desc = extract_webpage_preview(wp_msg)
    assert wp_lbl == "ссылка"
    assert "YouTube: «Owl City - When Can I See You Again» (3:58)" in wp_desc

    # 8. Foreign stickerpack label + custom emoji extraction
    st_msg = SimpleNamespace(
        media=MessageMediaDocument(
            document=SimpleNamespace(
                attributes=[DocumentAttributeSticker(alt="💀", stickerset=InputStickerSetShortName(short_name="kittenkkittek"))]
            )
        )
    )
    st_lbl = await eng.resolve_sticker_pack_label(FakeClient(), st_msg)
    assert "пак «хайповые котеки» (kittenkkittek)" in st_lbl and "эмодзи 💀" in st_lbl

    ce_msg = SimpleNamespace(
        raw_text="Вот это база 🔥",
        entities=[MessageEntityCustomEmoji(offset=13, length=2, document_id=123456)],
    )
    assert extract_custom_emojis_hint(ce_msg) == "[кастом-эмодзи: 🔥]"

    # 10. Group Voice Chat service actions (started, invited, ended)
    async def _fake_sender():
        return SimpleNamespace(id=1529155574, first_name="Embro", last_name="")

    for act in (
        MessageActionGroupCall(call=SimpleNamespace(id=1, access_hash=2), duration=None),
        MessageActionInviteToGroupCall(call=SimpleNamespace(id=1, access_hash=2), users=[1116418372]),
        MessageActionGroupCall(call=SimpleNamespace(id=1, access_hash=2), duration=2820),
    ):
        ev = SimpleNamespace(
            chat_id=cid,
            action_message=SimpleNamespace(id=22510, action=act, get_sender=_fake_sender),
        )
        await eng.handle_service_action(FakeClient(), ev)

    # End-to-end bundle fetch + dynamic context rendering + strict isolation & budget cap
    bundle = await eng.fetch_turn_enrichment(
        client=None, chat_id=cid, thread_id=0, focused_uids=[1116418372], is_dm=False, allow_bg_refresh=False
    )
    rendered_blocks = render_enrichment_blocks(bundle, owner_id=1529155574, sender_id=1116418372, now_ts=now)
    joined = "\n".join(rendered_blocks)
    assert len(joined) <= 2300
    assert "ЗАКРЕПЫ ЭТОГО ЧАТА" in joined and "не будь мудаком" in joined
    assert "СЕКРЕТНЫЙ ЗАКРЕП ДРУГОГО ЧАТА" not in joined
    assert "Главный по артам" in joined
    assert "сменил аву" in joined and "Агнес Тахион" in joined
    assert "СЕГОДНЯ ДР" in joined
    assert "Схрон Макса" in joined
    assert "вернулся после паузы 5 дн." in joined
    assert "АКТИВНЫЕ ОПРОСЫ ЧАТА" in joined and "75%" in joined and "Макс ВамНезнать→GTA IV" in joined
    assert "НЕДАВНИЕ ПРАВКИ СООБЩЕНИЙ" in joined and "было «я этого не говорил» → стало «я всегда так и говорил»" in joined
    assert "ВОЙС-ЧАТЫ И СТРИМЫ" in joined and "47 мин" in joined and "Макс ВамНезнать" in joined

    dyn = build_dynamic_context_block(
        chat={"chat_id": cid, "title": "Сборище", "username": "sharysteam18"},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=1116418372,
        sender_name="Макс ВамНезнать",
        sender_username="StrelokSharys",
        summary_row={},
        matched_lore=[],
        enrichment_bundle=bundle,
    )
    assert "КАРТОЧКИ АКТИВНЫХ УЧАСТНИКОВ" in dyn
    assert "АКТИВНЫЕ ОПРОСЫ ЧАТА" in dyn

    await db.close()


@pytest.mark.asyncio
async def test_v971_reaction_remove_inline_ast_and_style_coach(tmp_path):
    """v9.7.1: removing Slavik's reaction sends reaction=[] + cleans DB; no undefined `steps` in tg_client."""
    import ast
    import json
    from pathlib import Path
    from types import SimpleNamespace
    from telethon.tl.functions.messages import SendReactionRequest
    from slavik_bot.config import Settings
    from slavik_bot.db import Database
    from slavik_bot.style_coach import format_style_coach_tail_block
    from slavik_bot.tool_domains.batch_helpers import extract_inline_reactions
    from slavik_bot.tools import ToolContext, ToolExecutor

    # 1. Inline removal tag parsing
    clean, ir = extract_inline_reactions("[react #22531: remove] [react #22533: снять] Убрал", 22565)
    assert clean == "Убрал"
    assert ir == [(22531, ""), (22533, "")]

    # 2. DB + ToolExecutor._do_react set & remove (preserving other users' reactions)
    db = Database(str(tmp_path / "v971.db"))
    await db.connect()
    cid = -1002882360485
    await db.upsert_chat(cid, title="Сборище", chat_type="supergroup")
    await db.save_message(cid, 22531, 1116418372, "Макс", "StrelokSharys", None, "Да, хреначь сильнее")
    await db.save_message(cid, 22533, 1116418372, "Макс", "StrelokSharys", None, "Славик, когда научился реакции ставить?")

    # Another user put 🔥 on #22531
    await db.upsert_message_reactions(
        chat_id=cid,
        msg_id=22531,
        counts={"🔥": 1},
        peers=[{"uid": 1529155574, "name": "Embro", "emoji": "🔥", "is_bot_self": False}],
        replace_peers=True,
    )

    sent_reqs = []

    class FakeClient:
        async def get_me(self):
            return SimpleNamespace(id=7997367262, first_name="Славик")

        async def __call__(self, req):
            sent_reqs.append(req)
            return True

    class FakeSender:
        async def run_action_safe(self, chat_id, fn, remember_own=False):
            return await fn()

    tctx = ToolContext(
        client=FakeClient(),
        db=db,
        llm=None,
        memory=None,
        quotas=None,
        sender=FakeSender(),
        art=None,
        fish=None,
        sandbox=None,
        settings=Settings(),
        chat={"chat_id": cid, "title": "Сборище", "allow_reactions": 1},
        chat_id=cid,
        msg_id=22565,
        sender_id=1529155574,
        sender_name="Embro",
        sender_username="Embir1",
        is_owner_verified=True,
        turn_id="t_v971",
    )
    te = ToolExecutor(tctx)

    # Set 🤨 on #22531 and #22533
    r1 = await te._do_react(22531, "🤨")
    r2 = await te._do_react(22533, "🤨")
    assert "🤨" in r1 and "🤨" in r2
    assert isinstance(sent_reqs[0], SendReactionRequest) and len(sent_reqs[0].reaction) == 1
    assert sent_reqs[0].reaction[0].emoticon == "🤨"

    m1 = await db.get_message_by_id(cid, 22531)
    j1 = json.loads(m1["reactions_json"])
    assert j1["counts"].get("🤨") == 1 and j1["counts"].get("🔥") == 1

    # Remove via remove=True on #22531 and via emoji="remove" on #22533
    rem1 = await te._do_react(22531, "", remove=True)
    rem2 = await te._do_react(22533, "remove")
    assert "снята" in rem1 and "снята" in rem2
    assert isinstance(sent_reqs[2], SendReactionRequest) and sent_reqs[2].reaction == []
    assert isinstance(sent_reqs[3], SendReactionRequest) and sent_reqs[3].reaction == []

    # #22531 should keep Embro's 🔥 and drop Slavik's 🤨; #22533 should become empty
    m1_after = await db.get_message_by_id(cid, 22531)
    j1_after = json.loads(m1_after["reactions_json"])
    assert "🤨" not in j1_after["counts"]
    assert j1_after["counts"].get("🔥") == 1
    assert all(not p.get("self") for p in j1_after["peers"])

    m2_after = await db.get_message_by_id(cid, 22533)
    assert m2_after["reactions_json"] == ""

    # Empty Telegram update clears remaining reactions cleanly
    await db.upsert_message_reactions(chat_id=cid, msg_id=22531, counts={}, peers=[], replace_peers=True)
    m1_cleared = await db.get_message_by_id(cid, 22531)
    assert m1_cleared["reactions_json"] == ""

    # 3. Static AST guard: zero undefined `steps` loads in tg_client._generate_and_send_reply
    repo_root = Path(__file__).resolve().parent.parent
    tg_tree = ast.parse((repo_root / "slavik_bot" / "tg_client.py").read_text(encoding="utf-8"))
    gen_fn = next(
        n for n in ast.walk(tg_tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_generate_and_send_reply"
    )
    bad_steps = [
        n.lineno for n in ast.walk(gen_fn)
        if isinstance(n, ast.Name) and n.id == "steps" and isinstance(n.ctx, ast.Load)
    ]
    assert bad_steps == [], f"Undefined `steps` reference in _generate_and_send_reply at lines {bad_steps}"

    # 4. StyleCoach tuning & Web UI allow_reactions toggle guard
    tail = format_style_coach_tail_block("Ответь дерзко", intensity="sharp")
    assert "техподдержки" in tail and "«я зря / сорян»" in tail

    ui_html = (repo_root / "slavik_bot" / "web_ui.html").read_text(encoding="utf-8")
    assert 'id="creact_${cid}"' in ui_html
    assert "allow_reactions: document.getElementById('creact_' + id).checked ? 1 : 0" in ui_html

    from slavik_bot.persona import build_dynamic_context_block
    dyn_no_rx = build_dynamic_context_block(
        chat={"chat_id": cid, "title": "Сборище", "allow_reactions": 0},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=1116418372,
        sender_name="Макс",
        sender_username="StrelokSharys",
        summary_row={},
        matched_lore=[],
    )
    assert "Реакции ВЫКЛЮЧЕНЫ" in dyn_no_rx

    await db.close()


@pytest.mark.asyncio
async def test_telegram_poll_vote_retract_and_list(tmp_path):
    """telegram_poll supports voting by text/index (with real Telegram option bytes), retracting, and listing."""
    from types import SimpleNamespace
    from telethon.tl.functions.messages import SendVoteRequest
    from telethon.tl.types import MessageMediaPoll, Poll, PollAnswer, PollResults, TextWithEntities
    from slavik_bot.db import Database
    from slavik_bot.tool_domains.primitives import exec_telegram_poll

    db = Database(str(tmp_path / "poll_vote.db"))
    await db.connect()
    cid = -1002567687026
    await db.upsert_chat(cid, title="Тостер Скрипт", chat_type="supergroup")

    poll_obj = Poll(
        id=5228772088994602943,
        question=TextWithEntities(text="Кого сделать флавери?", entities=[]),
        answers=[
            PollAnswer(text=TextWithEntities(text="Чат твича", entities=[]), option=b"0"),
            PollAnswer(text=TextWithEntities(text="Перплексити (цветы это нейронки)", entities=[]), option=b"1"),
            PollAnswer(text=TextWithEntities(text="Артур Морган", entities=[]), option=b"4"),
        ],
        hash=0,
    )
    poll_msg = SimpleNamespace(
        id=750583,
        media=MessageMediaPoll(poll=poll_obj, results=PollResults(total_voters=7)),
    )
    sent_reqs = []

    class FakeClient:
        async def get_messages(self, chat_id, ids=None):
            return poll_msg if int(ids or 0) == 750583 else None

        async def __call__(self, req):
            sent_reqs.append(req)
            return SimpleNamespace(updates=[])

    class FakeSender:
        async def run_action_safe(self, chat_id, fn, remember_own=False):
            return await fn()

    ctx = SimpleNamespace(
        client=FakeClient(),
        db=db,
        sender=FakeSender(),
        chat_id=cid,
        msg_id=750585,
        reply_to_id=750583,
        thread_id=0,
        sent_msg_ids_in_turn=[],
        sent_media_in_turn=False,
    )

    # 1) Auto-resolves poll from reply_to_id & matches option by substring ("Перплексити")
    r_vote = await exec_telegram_poll(ctx, action="vote", vote_options=["Перплексити"])
    assert "#750583" in r_vote and "Перплексити" in r_vote
    assert isinstance(sent_reqs[-1], SendVoteRequest)
    assert sent_reqs[-1].msg_id == 750583 and sent_reqs[-1].options == [b"1"]

    # 2) Non-sequential option bytes (index 2 has real Telegram bytes b"4"!)
    r_vote2 = await exec_telegram_poll(ctx, action="vote", message_id=750583, vote_options=[2])
    assert "Артур Морган" in r_vote2
    assert sent_reqs[-1].options == [b"4"]

    # 3) Retract vote sends options=[]
    r_ret = await exec_telegram_poll(ctx, action="retract", message_id=750583)
    assert "отменён" in r_ret
    assert sent_reqs[-1].options == []

    # 4) Unknown option returns exact available choices instead of guessing
    r_bad = await exec_telegram_poll(ctx, action="vote", message_id=750583, vote_options=["Несуществующий"])
    assert "Доступны:" in r_bad and "Перплексити" in r_bad

    await db.close()
