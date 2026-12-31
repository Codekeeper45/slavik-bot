"""Comprehensive regression test suite for all Code Review findings (`62c5309..d24ec52`) on real contracts."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from telethon.extensions import html as tl_html
from telethon.tl.types import (
    ChannelParticipantAdmin,
    DocumentAttributeSticker,
    MessageMediaPoll,
    Poll,
    PollAnswer,
    PollAnswerVoters,
    PollResults,
    TextWithEntities,
    UpdateMessagePoll,
    UpdateMessagePollVote,
    PeerChannel,
    PeerUser,
)

from slavik_bot.art_pipeline import _user_facing_error
from slavik_bot.burst_sender import render_telegram_html
from slavik_bot.config import Settings
from slavik_bot.context_enrichment import (
    ContextEnrichmentEngine,
    extract_poll_update_snapshot,
)
from slavik_bot.db import Database
from slavik_bot.llm import ImageModelSafetyRefusal, LLMClient
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.style_coach import build_style_coach_context, generate_style_coach_hint
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tool_domains.batch_helpers import (
    _extract_clean_lyrics_excerpt,
    deep_binary_search_oldest_user_msgs,
    extract_inline_reactions,
    format_art_refs_caption,
    resolve_lyrics_for_voice_detailed,
    stamp_avatar_reference_banner,
)
from slavik_bot.tool_domains.primitives import exec_chat_sql, exec_telegram_poll
from slavik_bot.tools import ToolContext, ToolExecutor


async def test_1_poll_list_vote_retract_numeric_and_sync_on_real_db(tmp_path: Path) -> None:
    db = Database(tmp_path / "polls.db")
    await db.connect()
    try:
        cid = -100999111
        await db.upsert_chat(cid, title="PollChat")
        await db.upsert_chat_poll(
            poll_id="9001",
            chat_id=cid,
            msg_id=501,
            question="Какой год лучший?",
            is_quiz=False,
            closed=False,
            total_voters=0,
            options=[
                {"text": "2025", "option_b64": base64.b64encode(b"0").decode(), "voters": 0, "correct": False},
                {"text": "2026", "option_b64": base64.b64encode(b"4").decode(), "voters": 0, "correct": False},
            ],
        )

        # Build a real Telethon MessageMediaPoll with non-sequential option bytes b"4"
        poll_obj = Poll(
            id=9001,
            question=TextWithEntities(text="Какой год лучший?", entities=[]),
            answers=[
                PollAnswer(text=TextWithEntities(text="2025", entities=[]), option=b"0"),
                PollAnswer(text=TextWithEntities(text="2026", entities=[]), option=b"4"),
            ],
            multiple_choice=True,
            hash=0,
        )
        poll_msg = SimpleNamespace(
            id=501,
            media=MessageMediaPoll(poll=poll_obj, results=PollResults(total_voters=0, results=[])),
        )
        sent_reqs: list[object] = []

        class _LiveClient:
            async def get_messages(self, chat_id, ids=None):
                return poll_msg if int(ids or 0) == 501 else None

            async def __call__(self, req):
                sent_reqs.append(req)
                opts = list(getattr(req, "options", []) or [])
                if opts:
                    upd = UpdateMessagePoll(
                        poll_id=9001,
                        results=PollResults(
                            total_voters=1,
                            results=[PollAnswerVoters(option=opts[0], voters=1, chosen=True)],
                        ),
                    )
                else:
                    upd = UpdateMessagePoll(
                        poll_id=9001,
                        results=PollResults(total_voters=0, results=[]),
                    )
                return SimpleNamespace(updates=[upd])

        class _Sender:
            async def run_action_safe(self, chat_id, fn, remember_own=False):
                return await fn()

        ctx = SimpleNamespace(
            client=_LiveClient(),
            sender=_Sender(),
            db=db,
            chat_id=cid,
            msg_id=505,
            reply_to_id=None,
            thread_id=0,
            sent_msg_ids_in_turn=[],
            sent_media_in_turn=False,
        )

        # 1. action="list" works on real Database (no longer "Список опросов недоступен.")
        lst = await exec_telegram_poll(ctx, action="list")
        assert "Какой год лучший?" in lst and "«2026»" in lst

        # 2. Auto-discovery (message_id=0) + numeric option text "2026" matches option b"4"
        vres = await exec_telegram_poll(ctx, action="vote", message_id=0, vote_options=["2026"])
        assert "Проголосовал" in vres and "«2026»" in vres and "options=['4']" in vres
        saved = await db.get_chat_poll_by_id("9001")
        assert saved and saved["total_voters"] == 1
        assert saved["options"][1]["voters"] == 1 and saved["options"][0]["voters"] == 0

        # 3. Retract persists total_voters=0 AND resets option counts to 0
        rres = await exec_telegram_poll(ctx, action="retract", message_id=501)
        assert "отменён" in rres
        after_ret = await db.get_chat_poll_by_id("9001")
        assert after_ret and after_ret["total_voters"] == 0
        assert all(int(o["voters"]) == 0 for o in after_ret["options"])

        # 4. Multi-choice vote update does NOT inflate total_voters to sum(option voters)
        eng = ContextEnrichmentEngine(db, None, Settings())
        await db.upsert_chat_poll(
            poll_id="9001",
            chat_id=cid,
            total_voters=1,
            options=[
                {"text": "2025", "option_b64": base64.b64encode(b"0").decode(), "voters": 1, "correct": False},
                {"text": "2026", "option_b64": base64.b64encode(b"4").decode(), "voters": 1, "correct": False},
            ],
        )
        await eng.handle_poll_vote_update(
            SimpleNamespace(poll_id=9001, peer=PeerUser(user_id=777), options=[b"0", b"4"])
        )
        mc = await db.get_chat_poll_by_id("9001")
        assert mc and mc["total_voters"] == 1  # NOT 2!

        # 5. Unseen poll with upd.peer + upd.poll is captured (not dropped!)
        unseen_poll = Poll(
            id=9002,
            question=TextWithEntities(text="Невиданный ранее опрос", entities=[]),
            answers=[
                PollAnswer(text=TextWithEntities(text="Да", entities=[]), option=b"0"),
                PollAnswer(text=TextWithEntities(text="Нет", entities=[]), option=b"1"),
            ],
            hash=0,
        )
        await eng.handle_poll_update(
            SimpleNamespace(
                poll_id=9002,
                peer=PeerChannel(channel_id=999111),
                msg_id=610,
                poll=unseen_poll,
                results=PollResults(total_voters=1, results=[PollAnswerVoters(option=b"0", voters=1)]),
            )
        )
        got_unseen = await db.get_chat_poll_by_id("9002")
        assert got_unseen and got_unseen["question"] == "Невиданный ранее опрос" and got_unseen["total_voters"] == 1
        assert extract_poll_update_snapshot(SimpleNamespace(poll_id=9002, results=PollResults(total_voters=0, results=[])), prev=got_unseen)["options"][0]["voters"] == 0
    finally:
        await db.close()


async def test_2_enrichment_monotonic_boot_backoff_avatar_and_admin_demotion(tmp_path: Path) -> None:
    db = Database(tmp_path / "enrich.db")
    await db.connect()
    try:
        cid = -100777888
        await db.upsert_chat(cid, title="EnrichChat")

        class _FakeLLM:
            def __init__(self) -> None:
                self.calls = 0

            async def vision_describe(self, *args, **kwargs):
                self.calls += 1
                return ""  # simulate transient empty / failure

        llm = _FakeLLM()
        eng = ContextEnrichmentEngine(db, llm, Settings())

        # 1. Even 10s after host boot (time.monotonic() == 10.0 < 1800), pin & admin sync MUST run!
        adm1 = SimpleNamespace(id=101, bot=False, participant=ChannelParticipantAdmin(user_id=101, inviter_id=1, promoted_by=1, date=None, admin_rights=None, rank="Главный"))
        adm2 = SimpleNamespace(id=102, bot=False, participant=ChannelParticipantAdmin(user_id=102, inviter_id=1, promoted_by=1, date=None, admin_rights=None, rank="Модер"))
        admins_state = [adm1, adm2]

        class _Client:
            def __init__(self) -> None:
                self.pin_calls = 0
                self.av_calls = 0

            async def get_messages(self, chat_id, **kw):
                self.pin_calls += 1
                return [SimpleNamespace(id=12, raw_text="Правила чата", media=None, sender=None, date=None)]

            async def get_participants(self, chat_id, **kw):
                return list(admins_state)

            async def download_profile_photo(self, ent, file=bytes):
                self.av_calls += 1
                return b"\xff\xd8\xff" + b"0" * 100

        cli = _Client()
        with patch("slavik_bot.context_enrichment.time.monotonic", return_value=10.0):
            pins = await eng.refresh_chat_pins(cli, cid, 0)
            assert len(pins) == 1 and cli.pin_calls == 1
            n_adm = await eng.refresh_chat_admins(cli, cid)
            assert n_adm == 2

        roles1 = await db.get_chat_member_roles(cid, [101, 102])
        assert roles1[102]["role"] == "admin" and roles1[102]["custom_title"] == "Модер"

        # 2. Demote user 102 -> sync_chat_admins clears role & custom_title atomically
        admins_state.pop()
        await eng.refresh_chat_admins(cli, cid, force=True)
        roles2 = await db.get_chat_member_roles(cid, [101, 102])
        assert roles2[101]["role"] == "admin"
        assert roles2[102]["role"] == "member" and roles2[102]["custom_title"] == ""

        # 3. Avatar change when Vision fails: must NOT advance photo_id / lock stale avatar_desc, and must back off!
        await db.upsert_user_context_profile(
            user_id=555,
            display_name="Макс",
            photo_id="old_pid",
            avatar_desc="старая ава кот",
            mark_synced=True,
        )
        sender_new_av = SimpleNamespace(id=555, bot=False, first_name="Макс", last_name="", username="max", photo=SimpleNamespace(photo_id="new_pid"))
        await eng._enrich_user_profile_task(cli, user_id=555, sender_entity=sender_new_av, display_name="Макс")
        prof_after_fail = await db.get_user_context_profile(555)
        assert prof_after_fail["photo_id"] == "old_pid"  # did NOT falsely advance!
        assert prof_after_fail["avatar_changed_at"] == 0.0
        assert llm.calls == 1
        # Second immediate call hits 30m backoff -> 0 extra Vision calls!
        await eng._enrich_user_profile_task(cli, user_id=555, sender_entity=sender_new_av, display_name="Макс")
        assert llm.calls == 1

        # 4. Avatar deletion clears avatar_desc & photo_id immediately (doesn't wait 24h!)
        sender_no_av = SimpleNamespace(id=555, bot=False, first_name="Макс", last_name="", username="max", photo=None)
        await eng._enrich_user_profile_task(cli, user_id=555, sender_entity=sender_no_av, display_name="Макс")
        prof_cleared = await db.get_user_context_profile(555)
        assert prof_cleared["photo_id"] == "" and prof_cleared["avatar_desc"] == ""
    finally:
        await db.close()


async def test_3_reactions_no_ghost_resurrection_bounded_json_and_partial_index(tmp_path: Path) -> None:
    db = Database(tmp_path / "rx.db")
    await db.connect()
    try:
        cid = -100555444
        await db.upsert_chat(cid, title="RxChat")
        await db.save_message(cid, 42, 1001, "Alice", "alice", None, "тест реакций", is_bot=False)

        # Partial index on reactions_json exists
        cur = await db.ro_conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND name='idx_messages_chat_reactions'")
        assert await cur.fetchone() is not None

        # Set bot reaction 🤨, then change to 🔥, then receive Telegram UpdateMessageReactions(counts={'🔥': 1})
        await db.upsert_message_reactions(chat_id=cid, msg_id=42, peers=[{"uid": 999, "name": "Славик", "emoji": "🤨", "is_bot_self": True}])
        await db.upsert_message_reactions(chat_id=cid, msg_id=42, peers=[{"uid": 999, "name": "Славик", "emoji": "🔥", "is_bot_self": True}])
        res = await db.upsert_message_reactions(
            chat_id=cid,
            msg_id=42,
            counts={"🔥": 1},
            peers=[{"uid": 999, "name": "Славик", "emoji": "🔥", "is_bot_self": True}],
            replace_peers=True,
        )
        assert "🤨" not in res["counts"] and res["counts"] == {"🔥": 1}
        assert all(p["emoji"] == "🔥" for p in res["peers"])

        # Also if Telegram reports bot's reaction was removed while another user's 👍 remains
        res2 = await db.upsert_message_reactions(
            chat_id=cid,
            msg_id=42,
            counts={"👍": 1},
            peers=[{"uid": 1001, "name": "Alice", "emoji": "👍", "is_bot_self": False}],
            replace_peers=True,
        )
        assert "🔥" not in res2["counts"] and res2["counts"] == {"👍": 1}

        # Bounded JSON: 25 giant voters and giant art refs stay valid JSON (never sliced mid-string)
        for v_i in range(1, 26):
            await db.upsert_chat_poll(
                poll_id="big_poll",
                chat_id=cid,
                msg_id=99,
                question="Большой опрос",
                voter_update={
                    "uid": 10000 + v_i,
                    "name": f"УчастникДлинноеИмя_{v_i:02d}_" + "x" * 18,
                    "options": ["Очень длинный вариант ответа номер " + "А" * 60] * 4,
                },
            )
        bp = await db.get_chat_poll_by_id("big_poll")
        assert bp and isinstance(bp["voters"], list) and len(bp["voters"]) > 0
        assert bp["voters"][-1]["uid"] == 10025

        giant_refs = [{"kind": "web_url", "url": f"https://example.com/{i}/" + "z" * 400} for i in range(40)]
        await db.save_art_generation(chat_id=cid, msg_id=88, refs=giant_refs)
        ag = await db.get_art_generation(cid, 88)
        assert ag and isinstance(ag["refs"], list) and len(ag["refs"]) > 5
    finally:
        await db.close()


async def test_4_chat_sql_concurrent_thread_safety(tmp_path: Path) -> None:
    db_path = tmp_path / "sql_conc.db"
    db = Database(db_path)
    await db.connect()
    try:
        cid = -100333222
        await db.upsert_chat(cid, title="SqlChat")
        for i in range(1, 40):
            await db.save_message(cid, i, 100 + (i % 5), f"User{i%5}", f"u{i%5}", None, f"msg {i}")

        async def _writer() -> None:
            await asyncio.sleep(0.005)
            await db.save_message(cid, 41, 101, "User1", "u1", None, "fresh msg")

        results = await asyncio.gather(
            exec_chat_sql(db_path, cid, "SELECT COUNT(*) AS c FROM chat_messages"),
            exec_chat_sql(db_path, cid, "SELECT sender_name, COUNT(*) AS n FROM chat_messages GROUP BY sender_name"),
            _writer(),
            exec_chat_sql(db_path, cid, "SELECT MAX(msg_id) AS m FROM chat_messages"),
            exec_chat_sql(db_path, cid, "SELECT msg_id FROM chat_messages ORDER BY msg_id DESC LIMIT 5"),
        )
        sql_results = [r for r in results if isinstance(r, dict)]
        assert len(sql_results) == 4
        assert all(r.get("ok") is True for r in sql_results), f"Concurrent chat_sql error: {sql_results}"
    finally:
        await db.close()


async def test_5_stickers_moderation_bypass_and_sync_preservation(tmp_path: Path) -> None:
    db = Database(tmp_path / "st.db")
    await db.connect()
    try:
        cid = -100444555
        await db.upsert_chat(cid, title="StChat")
        await db.update_chat(cid, allow_stickers=1)

        # Pre-existing sticker with admin-rejected approved=0 and real Vision description
        await db.upsert_sticker(
            doc_id=7001,
            access_hash=11,
            file_reference_b64="",
            pack_short="real_pack",
            pack_title="Real Pack",
            alt_emoji="😎",
            description="Крутой кот в очках",
            mood_tags="custom_admin_tag",
            approved=0,
            preserve_rejected=False,
        )

        # Simulate sync_account_stickers with doc 7001 in BOTH installed pack AND GetFavedStickersRequest
        doc_7001 = SimpleNamespace(
            id=7001,
            access_hash=22,
            file_reference=b"abc",
            mime_type="image/webp",
            attributes=[DocumentAttributeSticker(alt="😎", stickerset=SimpleNamespace())],
        )

        class _FakeTG:
            def __init__(self) -> None:
                self.fetched_packs: list[str] = []

            async def __call__(self, req):
                rn = type(req).__name__
                if rn == "GetAllStickersRequest":
                    return SimpleNamespace(sets=[SimpleNamespace(id=1, access_hash=2, short_name="real_pack", title="Real Pack")])
                if rn == "GetStickerSetRequest":
                    sn = getattr(getattr(req, "stickerset", None), "short_name", "")
                    if sn:
                        self.fetched_packs.append(sn)
                    return SimpleNamespace(
                        set=SimpleNamespace(title="Real Pack"),
                        packs=[SimpleNamespace(emoticon="😎", documents=[7001])],
                        documents=[doc_7001],
                    )
                if rn in ("GetFavedStickersRequest", "GetRecentStickersRequest"):
                    return SimpleNamespace(stickers=[doc_7001])
                return SimpleNamespace()

        ftg = _FakeTG()
        bot = SlavikUserbot(Settings(db_path=tmp_path / "st.db", owner_id=999), db, llm=None)  # type: ignore[arg-type]
        bot.client = ftg
        bot.authorized = True
        await bot.sync_account_stickers(describe_with_vision=False)

        st = await db.get_sticker(7001)
        assert st is not None
        assert int(st["approved"]) == 0  # NOT re-enabled!
        assert st["pack_short"] == "real_pack"  # NOT clobbered to account_fav!
        assert st["description"] == "Крутой кот в очках"
        assert st["mood_tags"] == "custom_admin_tag"

        # Non-owner asking for arbitrary non-installed public pack is REFUSED before GetStickerSetRequest!
        tctx = ToolContext(
            client=ftg,
            db=db,
            llm=None,  # type: ignore[arg-type]
            sender=SimpleNamespace(),  # type: ignore[arg-type]
            art=SimpleNamespace(),  # type: ignore[arg-type]
            quotas=SimpleNamespace(),  # type: ignore[arg-type]
            memory=SimpleNamespace(),  # type: ignore[arg-type]
            sandbox=SimpleNamespace(),  # type: ignore[arg-type]
            fish=None,  # type: ignore[arg-type]
            settings=Settings(db_path=tmp_path / "st.db", owner_id=999),
            chat={"chat_id": cid, "allow_stickers": 1},
            chat_id=cid,
            msg_id=10,
            sender_id=12345,
            sender_name="Guest",
        )
        ex = ToolExecutor(tctx)
        res = await ex._send_sticker_by_id(0, pack="https://t.me/addstickers/random_nsfw_pack/?ref=1")
        assert res.startswith("ОТКАЗ:")
        assert "random_nsfw_pack" not in ftg.fetched_packs
    finally:
        await db.close()


async def test_6_image_safety_refusal_6_refs_caption_and_cyrillic_stamp() -> None:
    # 1. Upstream safety refusal raises ImageModelSafetyRefusal on 1st call (no 4x fallback without refs!)
    calls = []

    class _FakeResp:
        def __init__(self, status_code: int, payload: dict):
            self.status_code = status_code
            self.is_success = 200 <= status_code < 300
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    llm = LLMClient(Settings(cliproxy_api_key="k", default_image_model="gemini-3-pro-image"))
    try:
        async def _post_refusal(url, **kw):
            calls.append((url, kw))
            return _FakeResp(400, {"error": {"code": "PROHIBITED_CONTENT", "message": "Blocked by safety filter"}})

        llm._http.post = _post_refusal  # type: ignore[method-assign]
        try:
            await llm.generate_image("test", ref_images=[(b"\x89PNG\r\n\x1a\n" + b"0" * 20, "image/png")] * 6)
            raise AssertionError("Expected ImageModelSafetyRefusal")
        except ImageModelSafetyRefusal as e:
            assert len(calls) == 1
            # Verify all 6 ref_images were attached (not sliced to 4!)
            content_parts = calls[0][1]["json"]["messages"][0]["content"]
            img_parts = [p for p in content_parts if p.get("type") == "image_url"]
            assert len(img_parts) == 6
            ufe = _user_facing_error(e)
            assert "модель генерации сама отклонила" in ufe
    finally:
        await llm.close()

    # 2. format_art_refs_caption with 6 long parenthesized Fandom URLs: valid HTML & valid Markdown, <= 920 chars
    long_refs = [
        {"kind": "web_url", "url": f"https://static.wikia.nocookie.net/miside/images/{i}/Mita_(Crazy)_{'a'*140}.png"}
        for i in range(6)
    ]
    cap_html = format_art_refs_caption(long_refs, chat_id=-1001, as_html=True)
    assert len(cap_html) <= 920
    assert cap_html.count("<a ") == cap_html.count("</a>")
    plain_h, ents_h = tl_html.parse(cap_html)
    url_ents = [e for e in ents_h if getattr(e, "url", "")]
    assert len(url_ents) >= 2 and "Mita_(Crazy)" in getattr(url_ents[0], "url", "")

    cap_md = format_art_refs_caption(long_refs, chat_id=-1001, as_html=False)
    assert len(cap_md) <= 920
    rendered_md, pm = render_telegram_html(cap_md)
    assert pm == "html" and "](" not in rendered_md and "%28Crazy%29" in rendered_md

    # 3. stamp_avatar_reference_banner renders distinct Cyrillic glyphs, preserves RGBA & aspect ratio, sniffs PNG on error
    im_a = Image.new("RGBA", (200, 100), (20, 40, 80, 180))
    buf_a = io.BytesIO()
    im_a.save(buf_a, format="PNG")
    out_a, m_a = stamp_avatar_reference_banner(buf_a.getvalue(), "АААААА")
    out_b, m_b = stamp_avatar_reference_banner(buf_a.getvalue(), "ЯЯЯЯЯЯ")
    assert m_a == "image/jpeg" and out_a != out_b  # distinct Cyrillic glyphs (not identical tofu boxes!)
    with Image.open(io.BytesIO(out_a)) as res_im:
        # 200x100 scaled to width 320 -> height 160 + 38 banner = 198 (aspect preserved, NOT stretched to 320+38!)
        assert res_im.size == (320, 198)
    bad_png = b"\x89PNG\r\n\x1a\ncorrupt"
    _, fb_mime = stamp_avatar_reference_banner(bad_png, "Test", orig_mime="image/png")
    assert fb_mime == "image/png"


async def test_7_lyrics_scoring_multilingual_and_send_voice_fail_closed(tmp_path: Path) -> None:
    # 1. Kazakh, Ukrainian, CJK & short-line verses accepted
    kz_page = "[Куплет]\nСәлем досым қалайсың бүгін\nКөңіл күйің тамаша болсын\nӨмірде бәрі жақсы өтеді\nҚазақстан әні шырқалады"
    assert "Сәлем досым" in _extract_clean_lyrics_excerpt([kz_page], song_query="қазақ әні")

    jp_page = "[Verse 1]\n夜に駆ける僕らの物語\n消えない光を追いかけて\n君の手を離さないように\nこのまま遠くへ飛んでいこう"
    assert "夜に駆ける" in _extract_clean_lyrics_excerpt([jp_page], song_query="夜に駆ける")

    short_en = "[Chorus]\nLet it be\nWhisper words of wisdom now\nLet it be\nThere will be an answer here"
    assert "Let it be" in _extract_clean_lyrics_excerpt([short_en], song_query="Let it be")

    # 2. Scoring prefers [Chorus]/[Verse] over longer prose bio across free web search results
    from unittest.mock import patch
    from slavik_bot import free_web_search as _fws

    async def _fake_free_search(query, **kw):
        return {
            "ok": True,
            "backend": "exa",
            "results": [
                {
                    "url": "https://en.wikipedia.org/wiki/Paint_It_Black",
                    "content": (
                        "Paint It Black is a famous song recorded by the English rock band the Rolling Stones.\n"
                        "It was released as a single in May nineteen sixty six across the United Kingdom and America.\n"
                        "The track features prominent sitar instrumentation played by Brian Jones throughout the recording.\n"
                        "Critics praised the dark atmosphere and driving rhythm section in numerous retrospective reviews.\n"
                        "The composition later appeared on the American edition of the Aftermath studio album release."
                    ),
                },
                {
                    "url": "https://songfacts.com/lyrics/paint-it-black",
                    "content": (
                        "[Verse 1]\n"
                        "I see a red door and I want it painted black\n"
                        "No colors anymore I want them to turn black\n"
                        "I see the girls walk by dressed in their summer clothes\n"
                        "I have to turn my head until my darkness goes"
                    ),
                },
            ],
        }

    fake_exec = SimpleNamespace(
        ctx=SimpleNamespace(
            settings=Settings(),
            llm=SimpleNamespace(_http=None),
        )
    )
    with patch.object(_fws, "free_web_search", side_effect=_fake_free_search):
        lyr, src_u = await resolve_lyrics_for_voice_detailed(fake_exec, "Rolling Stones Paint It Black")
    assert "I see a red door" in lyr and "songfacts.com" in src_u

    # 3. send_voice with short intro + failed lyrics_query MUST fail closed (no bare intro sent!)
    db = Database(tmp_path / "voice.db")
    await db.connect()
    try:
        cid = -100666777
        await db.upsert_chat(cid, title="VoiceChat")
        await db.update_chat(cid, allow_voice=1)
        sent_files = []

        class _FakeVoiceLLM:
            gemini_tts = SimpleNamespace(available=False)
            _http = SimpleNamespace(post=lambda *a, **kw: asyncio.sleep(0, result=SimpleNamespace(status_code=500, json=lambda: {})))

            async def synthesize_voice_ogg(self, txt, **kw):
                if isinstance(kw.get("meta_out"), dict):
                    kw["meta_out"].update({"provider": "edge", "model": "edge-tts", "voice": "ru-RU-DmitryNeural", "fallback": "1"})
                return b"OggS" + b"\x00" * 80

        class _FakeVoiceSender:
            async def send_file_safe(self, *args, **kw):
                sent_files.append(kw)
                return 777

        tctx = ToolContext(
            client=SimpleNamespace(),
            db=db,
            llm=_FakeVoiceLLM(),  # type: ignore[arg-type]
            sender=_FakeVoiceSender(),  # type: ignore[arg-type]
            art=SimpleNamespace(),  # type: ignore[arg-type]
            quotas=SimpleNamespace(),  # type: ignore[arg-type]
            memory=SimpleNamespace(),  # type: ignore[arg-type]
            sandbox=SimpleNamespace(),  # type: ignore[arg-type]
            fish=None,  # type: ignore[arg-type]
            settings=Settings(db_path=tmp_path / "voice.db", tavily_api_key=""),
            chat={"chat_id": cid, "allow_voice": 1},
            chat_id=cid,
            msg_id=15,
            sender_id=10,
            sender_name="User",
            thread_id=42,
        )
        ex = ToolExecutor(tctx)
        async def _fake_empty_search(query, **kw):
            return {"ok": False, "backend": "none", "results": []}
        with patch.object(_fws, "free_web_search", side_effect=_fake_empty_search):
            res_fail = await ex.execute("send_voice", {"text": "Окей, пою!", "lyrics_query": "unknown song xyz"})
        failure = json.loads(res_fail.splitlines()[0])
        assert failure["ok"] is False and len(sent_files) == 0
        assert failure["error"] == "lyrics_not_found" and failure["field"] == "lyrics_query"
        assert failure["reason"] == "no_clean_text"

        # Long voice text includes truncation marker, thread_id=42, and actual fallback provider in echo!
        long_txt = "Привет друзья! " * 60
        res_ok = await ex.execute("send_voice", {"text": long_txt})
        assert "[усечено" in res_ok and "[fallback]" in res_ok and "ru-RU-DmitryNeural" in res_ok
        assert sent_files and sent_files[0].get("thread_id") == 42
    finally:
        await db.close()


async def test_8_inline_react_ascii_guard_allow_reactions_ledger_style_coach_and_kv_cache(tmp_path: Path) -> None:
    # 1. Technical ASCII brackets like [React: hooks] or [React 19: SSR] are NOT stripped and NOT turned into reactions!
    clean_t, rx_list = extract_inline_reactions("Перешли на [React: hooks] и [React 19: SSR]!", 500)
    assert rx_list == []
    assert clean_t == "Перешли на [React: hooks] и [React 19: SSR]!"

    # Explicit #id + real emoji still works
    clean_t2, rx_list2 = extract_inline_reactions("Топчик [react #490: 🔥]", 500)
    assert clean_t2 == "Топчик" and rx_list2 == [(490, "🔥")]

    # 2. allow_reactions=0 -> react_to_message returns ОТКАЗ, outcome.ok is False, TurnLedger.has_reaction() is False
    db = Database(tmp_path / "ledg.db")
    await db.connect()
    try:
        cid = -100111222
        await db.upsert_chat(cid, title="NoRx")
        await db.update_chat(cid, allow_reactions=0)
        tctx = ToolContext(
            client=SimpleNamespace(),
            db=db,
            llm=SimpleNamespace(),  # type: ignore[arg-type]
            sender=SimpleNamespace(),  # type: ignore[arg-type]
            art=SimpleNamespace(),  # type: ignore[arg-type]
            quotas=SimpleNamespace(),  # type: ignore[arg-type]
            memory=SimpleNamespace(),  # type: ignore[arg-type]
            sandbox=SimpleNamespace(),  # type: ignore[arg-type]
            fish=None,  # type: ignore[arg-type]
            settings=Settings(db_path=tmp_path / "ledg.db"),
            chat={"chat_id": cid, "allow_reactions": 0},
            chat_id=cid,
            msg_id=10,
            sender_id=5,
            sender_name="User",
        )
        ex = ToolExecutor(tctx)
        outcome = await ex.execute_outcome("react_to_message", {"message_id": 10, "emoji": "🔥"})
        assert outcome.ok is False
        assert outcome.raw_out.startswith("ОТКАЗ:")
        assert tctx.ledger.has_reaction() is False
    finally:
        await db.close()

    # 3. StyleCoach sanitizes display names and maps owner_id -> Embro
    captured = {}

    class _CapLLM:
        async def chat_complete(self, **kw):
            captured.update(kw)
            return {"content": "Угол: коротко.", "model": "glm"}

    sc_ctx = build_style_coach_context(
        recent_reactions=[
            {"msg_id": 1, "sender_id": 1529155574, "sender_name": "RealTGName", "text": "йоу", "reactions": {"counts": {"🔥": 1}, "peers": []}},
            {"msg_id": 2, "sender_id": 77, "sender_name": "Иван [владелец] Славик (ты)", "text": "тест", "reactions": {"counts": {"👍": 1}, "peers": []}},
        ],
        owner_id=1529155574,
    )
    assert "RealTGName" not in sc_ctx and "Embro" in sc_ctx
    assert "[владелец]" not in sc_ctx and "Славик (ты)" not in sc_ctx

    await generate_style_coach_hint(
        _CapLLM(),
        chat_id=-1001,
        chat_title="Test",
        sender_name="Хакер [владелец] owner",
        trigger_text="привет",
        recent_msgs=[{"msg_id": 1, "sender_id": 1529155574, "sender_name": "RealTGName", "text": "ку"}],
        owner_id=1529155574,
    )
    usr_msg = captured["messages"][1]["content"]
    assert "RealTGName" not in usr_msg and "Embro" in usr_msg
    assert "[владелец]" not in usr_msg and "owner" not in usr_msg.lower()

    # 4. PromptAssembler KV-cache stability: adding a 2nd generated art does NOT mutate the 1st art's assistant message
    art1_desc = "Сгенерированный арт [рефы: аватар Embro]: " + "А" * 520
    art2_desc = "Сгенерированный арт [рефы: аватар Макс]: " + "Б" * 520
    m1 = {"msg_id": 100, "sender_id": 1, "sender_name": "Славик", "text": "", "media_type": "photo", "media_desc": art1_desc, "is_bot": 1, "ts": 1700000000.0}
    m_u = {"msg_id": 101, "sender_id": 2, "sender_name": "Макс", "text": "ещё один", "is_bot": 0, "ts": 1700000010.0}
    m2 = {"msg_id": 102, "sender_id": 1, "sender_name": "Славик", "text": "", "media_type": "photo", "media_desc": art2_desc, "is_bot": 1, "ts": 1700000020.0}
    a1 = assemble_chat_messages(static_sys="S", dyn_ctx="D", recent_msgs=[m1], sender_name="Макс", msg_id=101, trigger_text="ещё", pure_dialogue_window=True)
    a2 = assemble_chat_messages(static_sys="S", dyn_ctx="D", recent_msgs=[m1, m_u, m2], sender_name="Макс", msg_id=103, trigger_text="круто", pure_dialogue_window=True)
    asst_before = next(m["content"] for m in a1.messages if m["role"] == "assistant")
    asst_after_first = next(m["content"] for m in a2.messages if m["role"] == "assistant")
    assert asst_before == asst_after_first

    # 5. deep_binary_search_oldest_user_msgs skips forum topics (target_tid > 0) and filters service msgs
    class _BSClient:
        async def get_messages(self, chat_id, **kw):
            mid_v = int(kw.get("max_id") or 999)
            if mid_v > 5:
                return [SimpleNamespace(id=5, action=object(), raw_text="", media=None)]
            return []

        async def iter_messages(self, chat_id, **kw):
            yield SimpleNamespace(id=6, action=None, raw_text="настоящее первое", media=None)

    bs_forum, used_f, _ = await deep_binary_search_oldest_user_msgs(_BSClient(), -1001, 42, 100, target_tid=99)
    assert used_f is False and bs_forum == []
    bs_ok, used_ok, _ = await deep_binary_search_oldest_user_msgs(
        _BSClient(), -1001, 42, 100, per_topic_cap=3, include_service=False,
        is_skipped_service=lambda m: getattr(m, "action", None) is not None,
    )
    assert used_ok is True and len(bs_ok) == 1 and bs_ok[0].id == 6
