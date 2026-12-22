"""v33.1 (review 22): outage alerts, the whole day in a digest, orders that survive a short pause, whole art orders,
an editable own message as a fact, and no automatic trips to the Antigravity account."""
import re
import time
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest

from slavik_bot import quotas
from slavik_bot.chat_scan import DEFAULT_SCAN_FALLBACK_MODELS
from slavik_bot.config import Settings
from slavik_bot.context_threads import build_reply_thread_and_artifact_block
from slavik_bot.db import Database
from slavik_bot.diagnostics import HELPERS, DiagnosticsMonitor
from slavik_bot.image_utils import FALLBACK_REF_IMAGE_MODELS, FALLBACK_TEXT_IMAGE_MODELS, build_vision_fallback_chain
from slavik_bot.llm import LLMClient
from slavik_bot.quotas import QuotaManager, consume_art_when_ready
from slavik_bot.tool_domains.chat_history_digest import run_chat_digest

pytestmark = pytest.mark.asyncio
LIMIT = '{"type":"error","error":{"type":"GoUsageLimitError","message":"OpenCode Go usage limit reached (monthly, resets in 18d 17h)."}}'


async def _db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "t.db")
    await db.connect()
    return db


async def test_outage_is_told_once_and_the_return_once(tmp_path: Path):
    db, said = await _db(tmp_path), []

    async def alert(text):
        said.append(text)

    try:
        diag = DiagnosticsMonitor(db, 1)
        assert await diag.note_helper("embeddings", True, alert_fn=alert) == "" and diag.helper_healthy("embeddings")
        await diag.note_helper("initiative", False, LIMIT, alert_fn=alert)
        for _ in range(2):
            assert await diag.note_helper("director", False, LIMIT, alert_fn=alert) == ""
        assert said == [], "one or two failures are not an outage"
        assert await diag.note_helper("director", False, LIMIT, alert_fn=alert) == "down"
        assert len(said) == 1 and HELPERS["director"][0] in said[0] and HELPERS["initiative"][0] not in said[0]
        assert HELPERS["embeddings"][0] not in said[0] and "resets in 18d 17h" in said[0] and "{" not in said[0]
        for _ in range(5):
            await diag.note_helper("director", False, LIMIT, alert_fn=alert)
            await diag.note_helper("initiative", False, LIMIT, alert_fn=alert)
        assert len(said) == 2 and HELPERS["initiative"][0] in said[1]

        again = DiagnosticsMonitor(db, 1)   # restart in the middle of the outage
        for _ in range(4):
            await again.note_helper("director", False, LIMIT, alert_fn=alert)
        assert len(said) == 2
        assert await again.note_helper("director", True, alert_fn=alert) == "restored"
        assert await again.note_helper("director", True, alert_fn=alert) == ""
        assert len(said) == 3 and HELPERS["director"][0] in said[2] and again.helper_healthy("director")
    finally:
        await db.close()


async def test_a_success_between_failures_keeps_quiet(tmp_path: Path):
    db, said = await _db(tmp_path), []

    async def alert(text):
        said.append(text)

    try:
        diag = DiagnosticsMonitor(db, 1)
        for ok in (False, False, True, False, False, True):
            await diag.note_helper("director", ok, "timeout", alert_fn=alert)
        assert said == []
    finally:
        await db.close()


async def test_embeddings_report_limit_and_recovery(monkeypatch):
    import slavik_bot.llm as mod

    monkeypatch.setattr(mod, "_OPENCODE_429_UNTIL", 0.0)
    llm, seen, status = LLMClient(Settings(opencode_go_api_key="k")), [], [429]

    async def post(url, **kw):
        body = {"data": [{"index": 0, "embedding": [0.1]}]}
        return NS(status_code=status[0], text=LIMIT, json=lambda: body, raise_for_status=lambda: None)

    llm._http.post = post  # type: ignore[method-assign]
    llm.set_helper_callback(lambda name, ok, detail: seen.append((name, ok, "18d 17h" in detail)))
    try:
        await llm.embed_texts(["а"])
        assert await llm.embed_texts(["б"]) == []   # paused: no request, but the outage is still reported
        assert seen == [("embeddings", False, True)] * 2
        monkeypatch.setattr(mod, "_OPENCODE_429_UNTIL", 0.0)
        status[0] = 200
        assert await llm.embed_texts(["в"]) == [[0.1]]
        assert seen[-1][:2] == ("embeddings", True)
    finally:
        await llm.close()


@pytest.mark.parametrize("focus", ["", "смешные события"])
async def test_digest_reads_the_whole_day(focus):
    rows = [dict(msg_id=i, ts=1.7e9 + i * 20, sender_name="А", text=f"событие {i} " + "слово " * 14) for i in range(1, 3001)]
    read, live, peak = set(), [0], [0]

    class Ex:
        _resolve_time_bounds = staticmethod(lambda **kw: (None, None, ""))

        async def _resolve_topic_ids(self, ids):
            return [], {}

        async def _fetch_tg_history(self, **kw):
            return rows, "день"

        async def chat_complete(self, messages, **kw):
            import asyncio
            live[0] += 1
            peak[0] = max(peak[0], live[0])
            await asyncio.sleep(0)
            live[0] -= 1
            read.update(int(x) for x in re.findall(r"\[#(\d+) ", messages[0]["content"]))
            return {"content": "сводка части"}

    ex = Ex()
    ex.ctx = NS(chat_id=-1, thread_id=0, chat={"aux_model_override": "m"}, turn_id="t", llm=ex)
    out = await run_chat_digest(ex, limit=3000, focus=focus)
    assert read == set(range(1, 3001)) and "ЧАСТИЧНЫЙ" not in out and "реально обработано=3000" in out
    assert 1 < peak[0] <= 10


async def test_order_waits_out_the_short_pause(tmp_path: Path, monkeypatch):
    db, slept = await _db(tmp_path), []
    clock = [time.time()]
    monkeypatch.setattr(quotas.time, "time", lambda: clock[0])

    async def sleep(sec):
        slept.append(sec)
        clock[0] += sec

    monkeypatch.setattr(quotas.asyncio, "sleep", sleep)
    try:
        cid = -100331
        await db.upsert_chat(cid, "Чат")
        await db.update_chat(cid, art_cooldown_sec=25, daily_art_limit=10, user_daily_art_limit=1)
        q = QuotaManager(db, owner_id=1)

        def ask(uid):
            return consume_art_when_ready(lambda: q.check_and_consume(cid, uid, kind="art", is_dm=False))

        assert (await ask(10)).allowed and slept == []
        clock[0] += 7
        assert (await ask(11)).allowed, "18 seconds of pause do not lose the order"
        assert len(slept) == 1 and 17 <= slept[0] <= 19
        clock[0] += 60
        refused = await ask(11)
        assert not refused.allowed and refused.reason != "chat_art_cooldown" and len(slept) == 1, "limits stay limits"
    finally:
        await db.close()


async def test_own_message_is_shown_whole_and_editable(tmp_path: Path):
    db = await _db(tmp_path)
    try:
        menu = "Меню\n" + "\n".join(f"• блюдо {i} с подробным описанием состава" for i in range(40)) + "\n• Пивус"
        tgt = {"is_bot": 1, "text": menu, "msg_id": 77}
        kw = dict(chat_id=-1, sender_name="Настя", reply_to_id=77)
        on = await build_reply_thread_and_artifact_block(db, tgt=tgt, can_edit_own=True, **kw)
        assert "msg_ids=[77]" in on and "• Пивус" in on
        off = await build_reply_thread_and_artifact_block(db, tgt=tgt, **kw)
        other = await build_reply_thread_and_artifact_block(db, tgt=dict(tgt, is_bot=0), can_edit_own=True, **kw)
        photo = await build_reply_thread_and_artifact_block(db, tgt=dict(tgt, media_type="photo"), can_edit_own=True, **kw)
        assert not any("new_text" in x for x in (off, other, photo))
    finally:
        await db.close()


async def test_no_automatic_fallback_reaches_antigravity():
    st = Settings(openrouter_api_key="o", cliproxy_api_key="c")
    pools = [*FALLBACK_REF_IMAGE_MODELS, *FALLBACK_TEXT_IMAGE_MODELS, *DEFAULT_SCAN_FALLBACK_MODELS,
             *st.default_scan_fallback_models.split(",")]
    for nsfw in (False, True):
        pools += build_vision_fallback_chain("opencode-go/muse-ember-1.1", allow_nsfw=nsfw, settings=st)
    assert not [m for m in pools if "gemini" in m]
    assert build_vision_fallback_chain("gemini-3.8-flash", settings=st)[0] == "gemini-3.8-flash", "Embro's own choice stays"


async def test_slavik_judges_his_picture_himself_with_the_whole_order(tmp_path: Path):
    from slavik_bot.art_review import ask_slavik_about_art

    db, calls = await _db(tmp_path), []

    class Llm:
        async def chat_complete(self, messages, **kw):
            calls.append((kw["model"], messages[-1]["content"][0]["text"]))
            return {"content": '{"do":"redo","mode":"redraw","fix":"верни Нявку"}'}

    try:
        await db.set_setting("vision_model", "opencode-go/muse-ember-1.1")
        await db.set_setting("chat_model", "gpt-6.1-terra")
        order = "Комикс из шести кадров. " + "Кадр с подробностями. " * 60 + "Кадр 6: гора событий."
        call = await ask_slavik_about_art(
            db=db, llm=Llm(), settings=Settings(cliproxy_api_key="c"), chat={"chat_id": -1}, author="Embro",
            order="Лучше сделай комиксом", full_order=order, remark="нет Нявки || FIX: add her", image_part=None, can_redo=True)
        assert call.redo and calls[0][0] == "gpt-6.1-terra"
        assert "Лучше сделай комиксом" in calls[0][1] and "гора событий" in calls[0][1]
    finally:
        await db.close()


async def test_edit_changes_only_his_own_message(tmp_path: Path):
    from slavik_bot.tools import ToolContext, ToolExecutor

    db, edits, deleted = await _db(tmp_path), [], []

    class Client:
        async def get_me(self):
            return NS(id=999)

        async def get_messages(self, chat, ids=None, **kw):
            from datetime import datetime, timezone
            return NS(id=ids, sender_id=999 if ids == 77 else 5, date=datetime.now(timezone.utc),
                      reply_to=NS(reply_to_msg_id=76, forum_topic=False))

        async def edit_message(self, chat, mid, text, parse_mode=None):
            edits.append((mid, text))

        async def delete_messages(self, *a, **kw):
            deleted.append(a)

    try:
        cid = -100332
        await db.upsert_chat(cid, "Чат")
        await db.save_message(cid, 76, 10, "Настя", "", None, "Меню", is_bot=False)
        await db.save_message(cid, 77, 999, "Славик", "s", None, "Меню: виски", is_bot=True)
        off = NS()
        ex = ToolExecutor(ToolContext(
            client=Client(), db=db, llm=off, memory=off, quotas=off, sender=off, art=off, fish=off, sandbox=off,
            settings=Settings(db_path=tmp_path / "t.db"), chat=await db.get_chat(cid), chat_id=cid, msg_id=80, sender_id=10,
            sender_name="Настя"))
        out = await ex.execute("delete_my_message", {"msg_ids": [77], "new_text": "**Меню**: виски, ром"})
        assert "изменён" in out and edits == [(77, "<b>Меню</b>: виски, ром")]
        assert "ром" in (await db.get_message_by_id(cid, 77))["text"]
        for ids in ([78], [], [77, 78]):
            assert (await ex.execute("delete_my_message", {"msg_ids": ids, "new_text": "x"})).startswith("Ошибка")
        assert len(edits) == 1 and deleted == []
    finally:
        await db.close()


async def test_background_work_falls_back_to_terra_61(monkeypatch):
    monkeypatch.setattr("slavik_bot.llm._OPENCODE_429_UNTIL", 0.0)   # restored after the test: the pause is module-wide
    llm, tried = LLMClient(Settings(opencode_go_api_key="k", cliproxy_api_key="c")), []

    async def post(url, **kw):
        model = (kw.get("json") or {}).get("model")
        tried.append(model)
        if "terra" not in model:
            return httpx.Response(429, text=LIMIT, request=httpx.Request("POST", url))
        body = {"model": model, "choices": [{"message": {"content": "ок"}, "finish_reason": "stop"}], "usage": {}}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))

    llm._http.post = post  # type: ignore[method-assign]
    try:
        out = await llm.chat_complete([{"role": "user", "content": "x"}], model="opencode-go/deepseek-v4.1-flash",
                                      session_key="memory_1")
        assert out["content"] == "ок" and tried[-1] == "gpt-6.1-terra" and "gpt-5.6-terra" not in tried
    finally:
        await llm.close()
