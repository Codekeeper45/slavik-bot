"""Regressions found by review 16 on the live v28. Real Database, no model or Telegram traffic."""
import io
from types import SimpleNamespace

import pytest
from PIL import Image

from slavik_bot import art_evidence
from slavik_bot.db import Database
from slavik_bot.search_notebook import research_step
from slavik_bot.style_coach import polish_keeps_answer

CID = -10055


async def test_unrelated_deletion_keeps_research(tmp_path):
    db = Database(tmp_path / "r.db")
    await db.connect()
    try:
        async def left():
            async with db.conn.execute("SELECT data FROM research_steps ORDER BY id") as cur:
                return [r[0] for r in await cur.fetchall()]

        ctx = SimpleNamespace(db=db, chat_id=CID, thread_id=7, sender_id=2, is_dm=False, msg_id=900, research_id=0,
                              trigger_text="Найди первую публикацию")
        await db.save_message(chat_id=CID, msg_id=700, sender_id=3, sender_name="А", sender_username="", reply_to_msg_id=None, text="Секретный рецепт шарлотки от бабушки")
        await db.save_message(chat_id=CID, msg_id=701, sender_id=3, sender_name="А", sender_username="", reply_to_msg_id=None, text="Совсем посторонняя болтовня про погоду")
        await research_step(ctx, "chat_search", {"query": "урара"}, "#555 найдено", "completed")
        await research_step(ctx, "chat_search", {"query": "рецепт"}, "#700 нашлось", "completed")
        await research_step(ctx, "chat_search", {"query": "торт"}, "кто-то писал: секретный рецепт шарлотки от бабушки", "completed")
        await db.delete_messages_by_ids(CID, [701, 99999])
        assert len(await left()) == 3
        await db.delete_messages_by_ids(CID, [700])
        rows = await left()
        assert len(rows) == 1 and "урара" in rows[0]
        await db.delete_messages_by_ids(CID, [900])
        assert not await left()
    finally:
        await db.close()


def test_caption_names_unsupported_signs_before_drawing():
    assert art_evidence.unsupported_signs("Ну ты и клоун 🤡") == ["🤡"]
    assert not art_evidence.unsupported_signs("Обычная подпись №1 «да»")
    buf = io.BytesIO()
    Image.new("RGB", (256, 256), "blue").save(buf, "PNG")
    with pytest.raises(ValueError):
        art_evidence.caption_strip(buf.getvalue(), "Топ 👍")


def test_closing_pass_changes_wording_only():
    draft = "Подтверждения нет, но похоже да, вот #12 и [сайт](https://example.org/a) [sticker: 5]"
    assert polish_keeps_answer(draft, "Походу да, #12, [сайт](https://example.org/a) [sticker: 5]")
    for bad in ("", "[SILENT]", "Походу да", draft + " [react: 👍]", draft.replace("#12", "#13")):
        assert not polish_keeps_answer(draft, bad)


@pytest.mark.parametrize("polished, delivered", [
    ("Походу сорок два, чел", "Походу сорок два, чел"),
    ("[SILENT]", "Расчёт показал, что итоговый результат равен 42"),
])
async def test_closing_pass_in_a_whole_turn(tmp_path, monkeypatch, polished, delivered):
    """GLM directs after the tools, Terra rewrites, and a silent rewrite never loses the answer."""
    from test_v82_live_progress_feedback import _as_outcome, _fake_client, _init_db, _make_light_bot
    from slavik_bot.tools import ToolExecutor

    db, settings, chat = await _init_db(tmp_path, allow_progress_updates=1)
    try:
        await db.set_setting("style_coach_enabled", "1")
        await db.set_setting("style_post_tool_enabled", "1")
        calls, sent = [], []

        async def chat_complete(messages, **kw):
            last = str(messages[-1].get("content") or "")
            base = dict(model="m", prompt_tokens=1, completion_tokens=1, latency_ms=1, tool_calls=[])
            if "glm" in str(kw.get("model")):
                calls.append("closing" if "ФИНАЛЬНАЯ РЕЖИССУРА" in str(messages[0]["content"]) else "opening")
                return dict(base, content="Походу сорок два")
            if last.startswith("[ФИНАЛЬНАЯ РЕЖИССУРА"):
                calls.append("polish")
                assert messages[-2]["content"].startswith("Расчёт показал") and kw["tools"] is None
                return dict(base, content=polished)
            if not any(m.get("role") == "tool" for m in messages):
                tcs = [{"id": "t1", "type": "function", "function": {"name": "python_repl", "arguments": '{"code": "print(42)"}'}}]
                return dict(base, content="", tool_calls=tcs, raw_message={"role": "assistant", "content": "", "tool_calls": tcs})
            return dict(base, content="Расчёт показал, что итоговый результат равен 42")

        async def tool(self_ex, name, args):
            return "42", "42", True

        async def send_burst(client, chat_id, text, **kw):
            sent.append(text)
            return [{"msg_id": 501, "text": text, "clean_text": text}] if kw.get("return_receipts") else [501]

        monkeypatch.setattr(ToolExecutor, "execute_outcome", _as_outcome(tool))
        bot = _make_light_bot(db, llm=SimpleNamespace(chat_complete=chat_complete), sender=SimpleNamespace(send_burst=send_burst),
                              client=_fake_client([]), settings=settings)
        await bot._generate_and_send_reply(
            chat=chat, chat_id=-1009982, msg_id=101, sender_id=1529155574, sender_name="Embro", sender_username="Embir1",
            trigger_text="посчитай сложную таблицу", reply_to_id=None, is_dm=False)
        assert calls[-2:] == ["closing", "polish"]
        assert sent == [delivered]
    finally:
        await db.close()
