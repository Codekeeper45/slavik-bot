import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from slavik_bot.db import Database
from slavik_bot.memory_engine.engine import MemoryEngine
from slavik_bot.ref_engine import RefEngine
from slavik_bot import visual_identity as vi
from slavik_bot.turn_context import speaker_context

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def ctx(tmp_path):
    db = Database(tmp_path / "visual.db")
    await db.connect()
    eng = MemoryEngine(db)
    await eng.ensure_schema()
    try:
        for cid in (-55, -66):
            await db.upsert_chat(cid, "Пример")
            await db.save_message(cid, 10, 77, "Ира", "ira", None, "Это я", media_type="фото")
            await db.save_message(cid, 11, 77, "Ира", "ira", None, "", media_type="стикер")
        yield NS(db=db, eng=eng, chat_id=-55, sender_id=77, is_owner_verified=False,
                 llm=NS(vision_describe=AsyncMock()), chat={"chat_id": -55, "enabled": 1})
    finally:
        await db.close()


heroes = [dict(kind="label", name=n, where=w, look=l, evidence=n) for n,w,l in (
    ("Тач Ачивта", "слева", "большие глаза"), ("Чат Твича", "по центру", "улыбается"),
    ("Квен", "справа", "корона"))]
me = dict(kind="self", name="не доверять", look="короткая стрижка и очки", evidence="Это я")


async def test_auto_vision_learns_multiple_labels_in_one_pass(ctx):
    ctx.llm.vision_describe.return_value = "Три героя\n" + vi.MARK + json.dumps(heroes)
    msg = NS(id=11, raw_text="")
    desc = await vi.describe(ctx, msg, ctx.chat, b"x", prompt="Опиши")
    assert desc == "Три героя" and ctx.llm.vision_describe.await_count == 1
    assert not await vi.record(ctx.db, -55, 11, heroes, caption="")
    ref = RefEngine(ctx.db, ctx.llm, ctx.eng)
    assert len(await ref.list_visual_entities(-55)) == 3
    assert not await ref.list_visual_entities(-66)
    card = await ref.resolve_visual_entity(-55, "Тач Ачивта")
    assert card["observations"][0]["location"] == "слева"
    assert "корона" in await vi.focus(ctx.db, -55, 77, "Нарисуй Квена и Тач Ачивту")
    await ref.delete_visual_entity(-55, card["slug"])
    assert len(await vi.cards(ctx.db, -55)) == 2


async def test_person_binding_and_erasure(ctx):
    assert not await vi.record(ctx.db, -55, 10, [me], caption="Это я")
    assert not await vi.record(ctx.db, -55, 10, [me,me], caption="Это я", allow_self=True)
    assert not await vi.record(ctx.db, -55, 10, [me], caption="поменяли", allow_self=True)
    ctx.llm.vision_describe.return_value = "Портрет\n" + vi.MARK + json.dumps([me])
    msg = NS(id=10, raw_text="Это я", fwd_from=True)
    await vi.describe(ctx, msg, ctx.chat, b"x", prompt="")
    assert not await vi.sightings(ctx.db, -55)
    msg.fwd_from = None
    await vi.describe(ctx, msg, ctx.chat, b"x", prompt="")
    rows = (await vi.command(ctx, {"action":"looks"}))["sources"]
    assert rows[0]["name"] == "Ира" and rows[0]["subject_id"] == 77
    assert rows == await vi.sightings(ctx.db, -55, query="@ira")
    assert not await vi.focus(ctx.db, -55, 99, "привет")
    assert not await vi.focus(ctx.db, -66, 77, "привет")
    assert "очки" in await vi.focus(ctx.db, -55, 77, "нарисуй меня")
    await ctx.eng.forget_user(chat_id=-55,user_id=77)
    assert not await vi.sightings(ctx.db,-55)


async def test_source_edits_and_correction_permissions(ctx):
    await vi.record(ctx.db, -55, 11, heroes, caption="")
    edit = dict(action="learn_look", message_id=11, query="Квен", note="голубой плащ")
    ctx.sender_id = 91
    assert not (await vi.command(ctx, edit))["ok"]
    assert not (await vi.command(ctx, dict(edit, action="forget_look")))["ok"]
    ctx.sender_id = 77
    assert (await vi.command(ctx, edit))["ok"]
    assert "плащ" in await vi.focus(ctx.db, -55, 77, "Квен")
    await vi.record(ctx.db, -55, 11, heroes, caption="")
    assert "плащ" in await vi.focus(ctx.db, -55, 77, "Квен")
    await ctx.db.conn.execute("UPDATE messages SET text='другая подпись' WHERE chat_id=-55 AND msg_id=11")
    await ctx.db.conn.commit()
    assert not await vi.sightings(ctx.db,-55)
    await vi.record(ctx.db,-55,11,heroes,caption="другая подпись")
    await ctx.db.conn.execute("DELETE FROM messages WHERE chat_id=-55 AND msg_id=11")
    await ctx.db.conn.commit()
    assert not await vi.cards(ctx.db,-55)


async def test_prompt_boundaries(ctx):
    assert vi.split_result("что-то\nVISUAL_MEMORY={oops") == ("что-то", [])
    assert vi.split_result("обычный текст") == ("обычный текст", [])
    ctx.llm.vision_describe.return_value="сцена"
    assert await vi.describe(ctx,NS(id=11),ctx.chat,b"x",prompt="")=="сцена"
    assert not await vi.sightings(ctx.db, -55)
    recent = [dict(sender_id=s,msg_id=i,thread_id=t) for i,s,t in [(1,1,0),(2,2,0),(3,1,1),(4,1,0),(5,1,0)]]
    summary = speaker_context(recent,1,4,0)
    assert "#1" in summary and "#2" not in summary and "#3" not in summary and "#5" not in summary


async def test_own_photo_confirmation_by_reply_and_its_removal(ctx):
    ctx.msg_id = 25
    await ctx.db.save_message(-55, 25, 77, "Ира", "ira", 10, "Это я на фото, запомни")
    args = dict(action="learn_look", message_id=10, note="очки, каре")
    ctx.sender_id = 88
    assert not (await vi.command(ctx, args))["ok"]
    ctx.sender_id = 77
    assert (await vi.command(ctx, args))["ok"]
    assert (await vi.command(ctx, {"action":"looks"}))["sources"][0]["proof_id"] == 25
    await ctx.db.conn.execute("DELETE FROM messages WHERE chat_id=-55 AND msg_id=25")
    await ctx.db.conn.commit()
    assert not await vi.sightings(ctx.db,-55)


async def test_tool_and_late_vision_after_forgetting(ctx,tmp_path):
    from slavik_bot.tools import ToolContext, ToolExecutor
    tc = ToolContext(client=None,db=ctx.db,llm=None,memory=None,quotas=None,sender=None,art=None,fish=None,
                    sandbox=None, settings=NS(db_path=tmp_path/"visual.db", owner_id=77),
                    chat=ctx.chat, chat_id=-55, msg_id=20, sender_id=77, sender_name="Ира", is_owner_verified=False)
    ex = ToolExecutor(tc)
    label = dict(character_label="Квен", location="справа", style_note="корона", visible_text="Флэш")
    assert not await vi.learn_matched_label(ctx.db,-55,11,"Квен",label)
    label["visible_text"] = "№8 Квен"
    assert await vi.learn_matched_label(ctx.db,-55,11,"Квен",label)
    assert "корона" in await ex.execute("media_vault", {"action":"looks", "query":"Квен"})
    await ex.execute("media_vault", {"action":"forget_look", "message_id":11})
    assert not await vi.sightings(ctx.db, -55)
    await ctx.eng.forget_user(chat_id=-55,user_id=77)
    assert not await vi.learn_matched_label(ctx.db,-55,11,"Квен",label)


async def test_no_same_name_merge_or_cross_chat_lookup(ctx):
    ref = RefEngine(ctx.db, ctx.llm, ctx.eng)
    await vi.record(ctx.db,-55,10,[me],caption="Это я",allow_self=True)
    await ctx.db.save_message(-55, 12, 88, "Ира", "other", None, "Это я", media_type="фото")
    await vi.record(ctx.db,-55,12,[dict(me,look="кудри")],caption="Это я",allow_self=True)
    assert len(await vi.cards(ctx.db,-55)) == 2
    assert not await ref.resolve_visual_entity(-55,"Ира")
    assert (await ref.resolve_visual_entity(-55,"@other"))["observations"][0]["subject_id"] == 88
    assert "кудри" not in await vi.focus(ctx.db,-55,77,"привет")
    assert not await ref.resolve_visual_entity(-66,"@other")


async def test_uncertain_spelling_is_evidence_not_an_alias(ctx):
    await vi.record(ctx.db, -55, 11, heroes, caption="")
    hit, = await vi.sightings(ctx.db, -55, query="Тач Ачивата")
    assert hit["possible_spelling"] and hit["name"] == "Тач Ачивта"
    assert "проверь имя" in vi.brief([hit])
    assert not await vi.sightings(ctx.db, -66, query="Тач Ачивата")
    assert len(await vi.cards(ctx.db, -55)) == 3


@pytest.mark.parametrize("as_file", [False, True])
async def test_first_reply_caches_source_before_vision(ctx, as_file):
    from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto
    from slavik_bot.tg_client import SlavikUserbot
    bot = SlavikUserbot.__new__(SlavikUserbot)
    bot.db, bot.llm, bot.me = ctx.db, ctx.llm, None
    bot.client = NS(download_media=AsyncMock(return_value=b"png"))
    bot.settings = NS(default_aux_model="test", default_audio_model="test")
    media = (MessageMediaDocument(document=NS(mime_type="image/png", attributes=[]))
             if as_file else MessageMediaPhoto())
    msg = NS(id=27, media=media, raw_text="", date=None, sender_id=77,
             get_sender=AsyncMock(return_value=NS(first_name="Ира")))
    bot.llm.vision_describe.return_value = "Герой в короне\n" + vi.MARK + json.dumps(heroes[-1:])
    await bot._cache_single_message(msg, -55, ctx.chat)
    await bot._cache_single_message(msg, -55, ctx.chat)
    assert bot.llm.vision_describe.await_count == 1
    assert (await ctx.db.get_message_by_id(-55, 27))["media_desc"] == "Герой в короне"
    assert (await vi.sightings(ctx.db, -55, query="Квен"))[0]["msg_id"] == 27
