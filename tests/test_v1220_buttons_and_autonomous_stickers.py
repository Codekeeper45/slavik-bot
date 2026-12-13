"""v12.2.0 tests: Telegram bot button inspection/clicking & autonomous inline stickers/GIFs + #3345/#3352 fixes."""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


class _FakeKeyboardButtonCallback:
    def __init__(self, text: str, data: bytes = b"cb"):
        self.text = text
        self.data = data


class _FakeKeyboardButtonUrl:
    def __init__(self, text: str, url: str):
        self.text = text
        self.url = url


class _FakeKeyboardButtonBuy:
    def __init__(self, text: str):
        self.text = text


class _FakeKeyboardButton:
    def __init__(self, text: str):
        self.text = text


class _FakeKeyboardButtonRequestPhone:
    def __init__(self, text: str):
        self.text = text


class _FakeReplyInlineMarkup:
    def __init__(self, rows):
        self.rows = [SimpleNamespace(buttons=r) for r in rows]


class _FakeReplyKeyboardMarkup:
    def __init__(self, rows):
        self.rows = [SimpleNamespace(buttons=r) for r in rows]


def test_bot_buttons_extract_serialize_format_and_offer_gate():
    from slavik_bot import bot_buttons as bb

    # 1. Inline markup with callback, url, and buy
    msg_inline = SimpleNamespace(
        reply_markup=_FakeReplyInlineMarkup([
            [_FakeKeyboardButtonCallback("✅ Принять", b"duel:yes"), _FakeKeyboardButtonCallback("❌ Отказаться", b"duel:no")],
            [_FakeKeyboardButtonUrl("📖 Правила", "https://iris.tg/rules"), _FakeKeyboardButtonBuy("💳 Оплатить")],
        ])
    )
    btns = bb.extract_buttons_from_message(msg_inline)
    assert len(btns) == 4
    assert btns[0] == {"r": 0, "c": 0, "text": "✅ Принять", "kind": "callback"}
    assert btns[2]["kind"] == "url" and btns[2]["url"] == "https://iris.tg/rules"
    assert btns[3]["kind"] == "buy"

    bjson = bb.serialize_buttons_json(btns)
    assert bb.parse_buttons_json(bjson) == btns
    tag = bb.format_buttons_tag(bjson)
    assert tag.startswith("[кнопки:")
    assert "[0,0] «✅ Принять»" in tag and "(url: https://iris.tg/rules)" in tag and "(оплата)" in tag

    # 2. ReplyKeyboardMarkup with normal + restricted phone button
    msg_rk = SimpleNamespace(
        reply_markup=_FakeReplyKeyboardMarkup([
            [_FakeKeyboardButton("🔫 Выстрел"), _FakeKeyboardButtonRequestPhone("Отправить номер")],
        ])
    )
    r_btns = bb.extract_buttons_from_message(msg_rk)
    assert r_btns[0]["kind"] == "reply" and r_btns[1]["kind"] == "restricted"
    assert bb.format_buttons_tag(r_btns).startswith("[клавиатура:")

    # 3. Dynamic tool offer gate
    assert bb.should_offer_bot_button_tool([{"sender_name": "Вася", "text": "привет"}], trigger_text="как дела") is False
    assert bb.should_offer_bot_button_tool([{"sender_name": "Iris [бот]", "text": "дуэль"}], trigger_text="ок") is True
    assert bb.should_offer_bot_button_tool([{"sender_name": "Вася", "buttons_json": bjson}], trigger_text="ок") is True
    assert bb.should_offer_bot_button_tool([], trigger_text="нажми кнопку принять") is True


@pytest.mark.asyncio
async def test_click_message_button_callback_list_safety_and_reply_keyboard(tmp_path):
    from slavik_bot import bot_buttons as bb
    from slavik_bot.db import Database

    db = Database(tmp_path / "b.db")
    await db.connect()
    cid = -1001000001516
    await db.save_message(cid, 500, 707, "Iris [бот]", "iris_dp_bot", None, "Вызов на дуэль!", is_bot=False)

    clicked: list[tuple[int, int]] = []
    state = {"step": 0}

    class _FakeMsg:
        def __init__(self, mid: int, text: str, markup, sender_id: int = 707, is_bot: bool = True):
            self.id = mid
            self.raw_text = text
            self.reply_markup = markup
            self.sender_id = sender_id
            self.sender = SimpleNamespace(bot=is_bot)

        async def click(self, r: int, c: int):
            clicked.append((r, c))
            state["step"] = 1
            return SimpleNamespace(message="Вызов принят!", alert=False, url="")

    markup_before = _FakeReplyInlineMarkup([
        [_FakeKeyboardButtonCallback("✅ Принять", b"yes"), _FakeKeyboardButtonCallback("❌ Отказаться", b"no")],
        [_FakeKeyboardButtonUrl("Сайт", "https://iris.tg"), _FakeKeyboardButtonBuy("Донат")],
    ])
    markup_after = _FakeReplyInlineMarkup([
        [_FakeKeyboardButtonCallback("🔫 Выстрел", b"shoot"), _FakeKeyboardButtonCallback("🎯 Прицелиться", b"aim")],
    ])

    sent_texts: list[str] = []

    class _FakeClient:
        async def get_messages(self, chat_id, ids=None, limit=None):
            if ids == 500:
                if state["step"] == 0:
                    return _FakeMsg(500, "Вызов на дуэль!", markup_before)
                return _FakeMsg(500, "Дуэль началась! Ваш ход.", markup_after)
            if ids == 510:
                return _FakeMsg(510, "Выбери действие:", _FakeReplyKeyboardMarkup([[_FakeKeyboardButton("Выстрел")]]))
            if limit:
                if state["step"] == 1:
                    return [_FakeMsg(501, "Право первого выстрела у Slavik!", markup_after)]
                if state["step"] == 2:
                    return [_FakeMsg(512, "Попадание!", None)]
            return []

        async def send_message(self, chat_id, txt, reply_to=None):
            sent_texts.append(txt)
            state["step"] = 2
            return SimpleNamespace(id=511)

    ctx = SimpleNamespace(
        chat_id=cid,
        reply_to_id=0,
        thread_id=0,
        bot_id=999,
        client=_FakeClient(),
        sender=None,
        db=db,
        settings=SimpleNamespace(bot_name="Славик"),
        verified_msg_ids=set(),
        sent_texts_in_turn=[],
        sent_msg_ids=[],
    )

    # 1. List mode
    listed = await bb.click_message_button(ctx, message_id=500)
    assert "✅ Принять" in listed and "https://iris.tg" in listed

    # 2. Safety: URL and Buy do not call click()
    url_res = await bb.click_message_button(ctx, message_id=500, button_text="Сайт")
    assert "https://iris.tg" in url_res and clicked == []
    buy_res = await bb.click_message_button(ctx, message_id=500, button_text="Донат")
    assert "небезопасно" in buy_res and clicked == []

    # 3. Click callback by emoji-free text "Принять" -> observes toast, edited text, new buttons & bot reply!
    cb_res = await bb.click_message_button(ctx, message_id=500, button_text="Принять")
    assert clicked == [(0, 0)]
    assert "Вызов принят!" in cb_res
    assert "Дуэль началась!" in cb_res
    assert "🔫 Выстрел" in cb_res
    assert "#501" in cb_res
    # DB copy updated with refreshed text + new buttons_json
    row_after = await db.get_message_by_id(cid, 500)
    assert "Дуэль началась!" in row_after["text"]
    assert "Выстрел" in row_after["buttons_json"]

    # 4. ReplyKeyboard click sends text and observes bot followup
    rk_res = await bb.click_message_button(ctx, message_id=510, button_text="Выстрел")
    assert sent_texts == ["Выстрел"]
    assert "Попадание!" in rk_res
    await db.close()


@pytest.mark.asyncio
async def test_db_buttons_json_persistence_and_prompt_visibility(tmp_path):
    from slavik_bot import bot_buttons as bb
    from slavik_bot.context_threads import build_reply_thread_and_artifact_block
    from slavik_bot.db import Database
    from slavik_bot.memory import format_history_lines
    from slavik_bot.prompt_assembler import assemble_chat_messages

    db = Database(tmp_path / "vis.db")
    await db.connect()
    cid = -100123
    bjson = bb.serialize_buttons_json([
        {"r": 0, "c": 0, "text": "✅ Принять", "kind": "callback"},
        {"r": 0, "c": 1, "text": "❌ Отказаться", "kind": "callback"},
    ])
    now = time.time()
    await db.save_message(
        cid, 10, 777, "Iris [бот]", "iris_dp_bot", None, "Вызов на дуэль", is_bot=False, ts=now - 5, buttons_json=bjson
    )
    row = await db.get_message_by_id(cid, 10)
    assert row and row["buttons_json"] == bjson

    # History lines, prompt assembler, and reply block ALL show the buttons!
    h_lines = format_history_lines([row])
    assert any("[кнопки: [0,0] «✅ Принять» | [0,1] «❌ Отказаться»]" in ln for ln in h_lines)

    assembled = assemble_chat_messages(
        static_sys="sys", dyn_ctx="dyn", recent_msgs=[row],
        sender_name="Макс", msg_id=11, trigger_text="нажми принять",
    )
    joined_msgs = "\n".join(str(m.get("content") or "") for m in assembled.messages)
    assert "[кнопки: [0,0] «✅ Принять» | [0,1] «❌ Отказаться»]" in joined_msgs

    rblock = await build_reply_thread_and_artifact_block(
        db, chat_id=cid, sender_name="Макс", reply_to_id=10, tgt=row
    )
    assert "Кнопки на #10: [кнопки: [0,0] «✅ Принять»" in rblock
    await db.close()


def test_extract_inline_stickers_and_code_safety():
    from slavik_bot.tool_domains.batch_helpers import extract_inline_stickers

    # 1. Solo sticker by doc_id
    t1, m1 = extract_inline_stickers("[sticker: 5449614565711061306]")
    assert t1 == "" and m1 == [("sticker", "5449614565711061306")]

    # 2. Quip + GIF query (and cap at 1 tag)
    t2, m2 = extract_inline_stickers("Ну ты конечно выдал [gif: угар] [sticker: кот]")
    assert t2 == "Ну ты конечно выдал"
    assert m2 == [("gif", "угар")]

    # 3. Russian alias + doc_id=... syntax
    t3, m3 = extract_inline_stickers("Ладно [стикер: doc_id=123456789]")
    assert t3 == "Ладно" and m3 == [("sticker", "123456789")]

    # 4. Never corrupt inline/fenced code spans or copied history labels
    code_txt = "Синтаксис: `[sticker: тест]`\n```\n[gif: sample]\n```"
    t4, m4 = extract_inline_stickers(code_txt)
    assert t4 == code_txt and m4 == []

    hist_txt = "Видел [стикер: Стикер 🐈 из пака «Кот»]"
    t5, m5 = extract_inline_stickers(hist_txt)
    assert t5 == hist_txt and m5 == []


@pytest.mark.asyncio
async def test_send_sticker_bugfixes_3345_caption_and_3352_live_fallback(tmp_path, monkeypatch):
    from slavik_bot import sticker_gif_engine as sge
    from slavik_bot.db import Database
    from slavik_bot.tools import ToolContext, ToolExecutor

    db = Database(tmp_path / "st.db")
    await db.connect()
    cid = -1001000001516
    await db.upsert_sticker(
        doc_id=5449614565711061306,
        access_hash=111222,
        file_reference_b64="",
        pack_short="dogs_pack",
        pack_title="Собаки",
        alt_emoji="🐶",
        description="Собака в шляпе для азартной рулетки и смеха",
        mood_tags="рулетка собака смех",
        approved=1,
        vision_done=1,
        chat_scope=0,
    )

    sent_files: list = []
    sent_texts: list[str] = []

    class _FakeSender:
        async def send_file_safe(self, client, chat_id, inp, **kw):
            sent_files.append(inp)
            return 9001

        async def send_burst(self, client, chat_id, txt, **kw):
            sent_texts.append(txt)
            return [9002]

    ctx = SimpleNamespace(
        chat_id=cid,
        msg_id=100,
        delivery_reply=100,
        delivery_topic=0,
        sender_id=1,
        sender_name="Owner",
        is_owner=True,
        thread_id=0,
        bot_id=999,
        chat={"chat_id": cid, "allow_stickers": 1, "allow_nsfw": 0},
        db=db,
        vec_mem=None,
        llm=SimpleNamespace(),
        client=SimpleNamespace(),
        sender=_FakeSender(),
        settings=SimpleNamespace(bot_name="Славик", default_aux_model="aux", owner_id=1, db_path=tmp_path / "st.db"),
        sent_media_in_turn=False,
        sent_texts_in_turn=[],
        sent_msg_ids_in_turn=[],
        media_sends_in_turn=0,
        max_media_sends=4,
    )
    ex = ToolExecutor(ctx)
    ex._consume_media_send = lambda: None  # type: ignore[method-assign]
    async def _noop_rec(*a, **kw):
        return None
    ex._record_bot_media = _noop_rec  # type: ignore[method-assign]

    # 1. Bug #3345 fix: non-empty caption on sticker MUST be delivered as follow-up text (never dropped!)
    res1 = await ex._send_sticker_by_id(5449614565711061306, caption="Автопортрет в три ночи")
    assert "Подпись отправлена следом" in res1
    assert sent_texts == ["Автопортрет в три ночи"]
    assert "Автопортрет в три ночи" in ctx.sent_texts_in_turn

    # 2. Bug #3352 fix: live_search=True returning empty MUST fall back to local hybrid stickers (and relax rigid emoji!)
    async def _empty_live(*a, **kw):
        return {"ok": False, "error": "empty"}

    monkeypatch.setattr(sge, "search_live_telegram_sticker", _empty_live)
    ctx.sent_media_in_turn = False
    res2 = await ex._send_sticker_by_id(0, query="рулетка", emoji="🎲", live_search=True)
    assert "Стикер отправлен" in res2 and "5449614565711061306" in res2
    await db.close()


def test_persona_budgets_tool_count_54_and_sandbox_exports():
    from slavik_bot import sandbox_video_helpers as svh
    from slavik_bot import sandbox_worker as sw
    from slavik_bot.persona import DEFAULT_PERSONAS, build_dynamic_context_block, build_static_system_prompt
    from slavik_bot.tools import TOOL_SCHEMAS

    # Global TOOL_SCHEMAS contract strictly preserved (click_bot_button is dynamically offered per turn!)
    assert len(TOOL_SCHEMAS) == 54
    assert len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False)) < 31100

    static_sys = build_static_system_prompt(DEFAULT_PERSONAS[0], {}, [])
    assert len(static_sys) <= 18500
    assert "[sticker:" in static_sys and "click_bot_button" in static_sys

    dyn = build_dynamic_context_block(
        chat={"chat_id": -1001, "title": "Сборище", "allow_stickers": 1},
        owner_id=1, owner_username="owner", sender_id=2, sender_name="Макс", sender_username="max",
        summary_row={}, matched_lore=[],
        matched_stickers=[{"doc_id": 123456, "alt_emoji": "😂", "pack_short": "p1", "description": "Кот смеётся"}],
    )
    assert "ДОСТУПНЫЕ СТИКЕРЫ И GIF АККАУНТА" in dyn
    # v13: no artificial sticker-push quota nudges!
    assert "последние 6 реплик" not in dyn

    assert hasattr(svh.SandboxVideoHelpersMixin, "click_bot_button")
    sw_src = Path(sw.__file__).read_text(encoding="utf-8")
    assert '"click_bot_button"' in sw_src
    assert len(sw_src.splitlines()) < 2000
