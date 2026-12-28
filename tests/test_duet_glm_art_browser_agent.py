"""Tests for GPT↔GLM Duet (5.3 Flash pre/post-tool + 5.4 advisor), Gemini Embedding 2 & context
optimizations, Art hand-geometry/style lock, and autonomous DeepSeek browser_agent (sync + background)."""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import style_coach as sc
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import SLAVIK_DEEP_PROMPT, build_dynamic_context_block
from slavik_bot.tool_domains import browser as browser_mod
from slavik_bot.tool_domains import browser_agent as ba
from slavik_bot.tool_domains.dispatch import ToolDispatchMixin
from slavik_bot.vector_memory import EMBED_DIM, HybridVectorMemory, is_worth_msg_embedding


@pytest.mark.asyncio
async def test_style_consult_routes_to_glm54_and_fails_over_to_flash(tmp_path: Path):
    db = Database(tmp_path / "duet.db")
    await db.connect()
    try:
        await db.upsert_chat(-100, "Test", "test")
        await db.set_setting("style_coach_enabled", "1")
        seen_models: list[str] = []

        async def _complete(**kw):
            seen_models.append(kw["model"])
            return {"model": kw["model"], "content": "Походу из-за лимита в 18 знаков и склеили"}

        ctx = SimpleNamespace(
            db=db, chat_id=-100, chat={"allow_nsfw": 0}, sender_name="Макс",
            trigger_text="Почему без пробела?", thread_id=0, trigger_kind="direct",
            llm=SimpleNamespace(chat_complete=AsyncMock(side_effect=_complete)),
            is_owner_verified=False, settings=SimpleNamespace(owner_id=1),
        )
        out = await ToolDispatchMixin._execute_inner(
            SimpleNamespace(ctx=ctx), "style_consult", {"goal": "додумать причину пробела", "facts": "лимит 18 символов"}
        )
        assert seen_models == [sc.DEFAULT_STYLE_CONSULT_MODEL]
        assert "opencode-go/glm-5.4" in out
        kw0 = ctx.llm.chat_complete.call_args.kwargs
        assert kw0["reasoning_effort"] == "low" and kw0["max_tokens"] == 2200

        # Now verify graceful failover from glm-5.4 -> glm-5.3-flash on error
        seen2: list[str] = []

        async def _fail_first(**kw):
            seen2.append(kw["model"])
            if kw["model"] == sc.DEFAULT_STYLE_CONSULT_MODEL:
                raise RuntimeError("503 overloaded")
            return {"model": kw["model"], "content": "Запасной заход"}

        ctx.llm.chat_complete = AsyncMock(side_effect=_fail_first)
        out2 = await ToolDispatchMixin._execute_inner(
            SimpleNamespace(ctx=ctx), "style_consult", {"goal": "подача"}
        )
        assert seen2 == [sc.DEFAULT_STYLE_CONSULT_MODEL, sc.DEFAULT_STYLE_COACH_MODEL]
        assert "Запасной заход" in out2
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_post_tool_style_pass_skip_and_execution():
    assert sc.should_skip_post_tool_style("", ["web_search"]) is True
    assert sc.should_skip_post_tool_style("[SILENT]", ["web_search"]) is True
    assert sc.should_skip_post_tool_style("Ок, готово", ["web_search"]) is True
    assert sc.should_skip_post_tool_style("Держи стикер, надеюсь подойдёт для ситуации", ["send_sticker"]) is True
    assert sc.should_skip_post_tool_style("Вот код:\n```python\n" + "x = 1\n" * 40 + "```", ["python_repl"]) is True
    assert sc.should_skip_post_tool_style(
        "По данным Famitsu, имя сократили из-за лимита, но про пробел источник прямо не говорит.",
        ["web_search", "web_extract"],
    ) is False

    llm = SimpleNamespace(chat_complete=AsyncMock(return_value={
        "model": sc.DEFAULT_STYLE_COACH_MODEL,
        "content": "В 18 знаков пробел тупо не влезал, вот и склеили — с японским лимитом та же история",
    }))
    res = await sc.generate_post_tool_style_pass(
        llm,
        chat_id=-10, chat_title="Sharys", sender_name="Макс",
        trigger_text="Почему без пробела?",
        recent_msgs=[{"msg_id": 1, "sender_name": "Макс", "text": "Почему без пробела?"}],
        tool_evidence=["web_search: JRA 18-char limit; Famitsu article"],
        gpt_draft="Источник прямо не говорит про пробел, подтверждённой нормы нет.",
    )
    assert res["ok"] is True
    assert res["model"] == sc.DEFAULT_STYLE_COACH_MODEL
    kw = llm.chat_complete.call_args.kwargs
    assert kw["reasoning_effort"] == "none"
    assert "СОБРАННЫЙ КОНТЕКСТ ИЗ ИНСТРУМЕНТОВ" in kw["messages"][1]["content"]
    assert "ЧЕРНОВИК GPT" in kw["messages"][1]["content"]
    suggestion = await sc.edit_draft(llm, chat_id=-1, chat_title="чат", sender_name="А", trigger_text="тест",
        recent_msgs=[], gpt_draft="Хочу проверить, что исходный текст сохранится", tool_evidence=[])
    assert suggestion["decision"] == "rewrite" and suggestion["draft"].startswith("Хочу")
    tail = sc.format_style_coach_tail_block("Оба говно, но чернослив хотя бы честно высох")
    assert "решение, факты и инструменты твои" in tail and "Скажи по-своему" in tail
    assert tail.count("Оба говно, но чернослив хотя бы честно высох") == 1
    assert "Двойной ход" in tail and "Поручение доведи до результата" in tail


@pytest.mark.asyncio
async def test_gemini_embedding_gate_batching_and_query_cache(tmp_path: Path):
    assert is_worth_msg_embedding("ахахах") is False
    assert is_worth_msg_embedding("ок лол бля") is False
    assert is_worth_msg_embedding("https://t.me/TosterScriptChat/12345") is False
    assert is_worth_msg_embedding("Сообщение номер 1 про ремонт Windows") is True
    assert is_worth_msg_embedding("Почему у Matikanetannhauser нет пробела в официальном имени?") is True

    db = Database(tmp_path / "emb.db")
    await db.connect()
    try:
        calls: list[list[str]] = []

        class _FakeLLM:
            settings = Settings(opencode_go_api_key="oc_test")

            async def embed_texts(self, texts: list[str], dimensions: int = EMBED_DIM):
                calls.append(list(texts))
                return [[0.2] * dimensions for _ in texts]

        vm = HybridVectorMemory(db, _FakeLLM(), enable_micro_batch=True, batch_delay_sec=30.0)
        # 1. Short noise messages -> local FTS5 ONLY, 0 embedding calls!
        await vm.index_single_message(chat_id=-1, msg_id=1, author="A", text="ахахах")
        await vm.index_single_message(chat_id=-1, msg_id=2, author="B", text="ну ок лол")
        assert await vm.flush_pending_embeds() == 0
        assert len(calls) == 0

        # 2. Meaningful msg + vault item enqueue -> coalesced into ONE single batch call!
        msg3_txt = "Сегодня разбирали архитектуру памяти и оптимизацию эмбеддингов"
        await db.save_message(
            chat_id=-1, msg_id=3, sender_id=10, sender_name="A", sender_username="a",
            reply_to_msg_id=None, is_bot=False, text=msg3_txt, ts=time.time(),
        )
        await vm.index_single_message(chat_id=-1, msg_id=3, author="A", text=msg3_txt)
        await vm.enqueue_item({"chat_id": -1, "thread_id": 0, "kind": "vault", "ref_id": 77, "ts": time.time(), "author": "сейф", "text": "мем с котом"})
        assert len(calls) == 0
        assert await vm.flush_pending_embeds() == 2
        assert len(calls) == 1 and len(calls[0]) == 2

        # 3. Normalized query cache avoids duplicate embed_texts on punctuation/case variants
        v1 = await vm._get_query_vector("Оптимизация эмбеддингов!")
        v2 = await vm._get_query_vector("  оптимизация   эмбеддингов? ")
        assert v1 is not None and v2 is not None
        assert len(calls) == 2  # only 1 query call!
        if vm._batch_flush_task and not vm._batch_flush_task.done():
            vm._batch_flush_task.cancel()
    finally:
        await db.close()


def test_dynamic_context_caps_lore_and_dedups_visible_bot_turns():
    big_lore = [{"title": f"Лор {i}", "content": "x" * 2000} for i in range(5)]
    bot_turns = [
        {"msg_id": 101, "ts": time.time(), "text": "Уже видно в окне"},
        {"msg_id": 50, "ts": time.time() - 3600, "text": "Старый ответ вне окна"},
    ]
    dyn = build_dynamic_context_block(
        chat={"chat_id": -10, "title": "Chat"},
        owner_id=1, owner_username="Embir1",
        sender_id=2, sender_name="User", sender_username="u",
        summary_row={"rolling_summary": "s" * 2000},
        matched_lore=big_lore,
        recent_bot_turns=bot_turns,
        visible_msg_ids={101, 102},
        include_self_core=False,
    )
    assert "Уже видно в окне" not in dyn
    assert "Старый ответ вне окна" in dyn
    assert len(dyn) < 4200
    assert "смело строй догадки" in SLAVIK_DEEP_PROMPT.lower()


@pytest.mark.asyncio
async def test_art_prompt_master_and_qa_include_style_lock_and_hand_chirality(tmp_path: Path):
    from slavik_bot.art_pipeline import ArtPipeline

    db = Database(tmp_path / "art_pm.db")
    await db.connect()
    try:
        captured: list[str] = []

        async def _cc(messages, **kw):
            captured.append(str(messages[0]["content"]) if messages else "")
            if "Visual QA" in str(messages[0].get("content", "")):
                return {"content": json.dumps({"ok": True, "severity": "none", "problems": [], "repair_hint": ""})}
            return {"content": json.dumps({"intent": "ok", "idea": "ok", "style": "anime", "aspect_ratio": "3:2", "prompt": "scene", "checklist": []})}

        ap = ArtPipeline(Settings(), db, SimpleNamespace(chat_complete=AsyncMock(side_effect=_cc)), SimpleNamespace())
        await ap.run_prompt_master("в стиле рефа, держит под руку", {"chat_id": -1}, "Макс", [])
        await ap.visual_qa_check(b"img", "image/jpeg", "scene", "gpt-6.1-terra", False)
        assert "крупность плана референса" in captured[0]
        assert "левой кисти на правой руке" in captured[0]
        assert "хиральность" in captured[1]
        assert "большой палец видимой кисти соответствует левой/правой руке" in captured[1]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_browser_agent_sync_and_background_lifecycle(monkeypatch):
    # Mock browser._run so zero real Camofox container is needed
    browser_calls: list[dict] = []

    async def _fake_browser_run(api, user, ctx, args, executor=None):
        browser_calls.append(dict(args))
        act = args.get("action")
        if act == "open":
            return {"tab": "t-sub-1", "url": args["url"], "title": "Demo Site"}
        if act == "read":
            return {"tab": "t-sub-1", "url": "https://example.com/", "title": "Demo Site", "text": "Price: 42 USD"}
        if act == "screenshot":
            return {"tab": "t-sub-1", "url": "https://example.com/", "artifact": "art_demo_1"}
        if act == "close":
            return {"closed": args.get("tab")}
        return {"tab": "t-sub-1", "ok": True}

    monkeypatch.setattr(browser_mod, "_run", _fake_browser_run)

    step_n = {"i": 0}

    async def _fake_llm_complete(messages, **kw):
        step_n["i"] += 1
        if step_n["i"] == 1:
            # Subagent tries send=True (must be stripped to False!) and takes screenshot
            return {
                "model": kw["model"],
                "content": "",
                "tool_calls": [{
                    "id": "tc1",
                    "type": "function",
                    "function": {"name": "browse", "arguments": json.dumps({"action": "screenshot", "send": True})},
                }],
            }
        return {"model": kw["model"], "content": "Нашёл на https://example.com/ цену: 42 USD. Скрин: art_demo_1.", "tool_calls": []}

    ctx = SimpleNamespace(
        chat_id=-10, thread_id=0, msg_id=55, sender_id=7, sender_name="Embro",
        browser_enabled=True, db=None,
        llm=SimpleNamespace(chat_complete=AsyncMock(side_effect=_fake_llm_complete)),
    )
    res = await ba.run_browser_subagent(
        ctx, None,
        task="Найди цену на сайте",
        url="https://example.com/",
        want_screenshot=True,
        _api_override=object(),
        _user_override="sl-test",
    )
    assert res["ok"] is True and res["status"] == "done"
    assert "42 USD" in res["summary"]
    assert "art_demo_1" in res["artifacts"]
    assert "https://example.com/" in res["urls"]
    # Verify send=True was forced to False AND opened tab was closed in finally!
    sc_calls = [c for c in browser_calls if c.get("action") == "screenshot"]
    assert sc_calls and sc_calls[0].get("send") is False
    assert any(c.get("action") == "close" and c.get("tab") == "t-sub-1" for c in browser_calls)

    # Now test background manager status + cancel + wake-up delivery
    sent_bursts: list[str] = []

    async def _fake_send_burst(client, cid, text, **kw):
        sent_bursts.append(text)
        return [{"msg_id": 777, "text": text, "clean_text": text, "reply_to": kw.get("reply_to")}]

    fake_db = SimpleNamespace(
        get_chat=AsyncMock(return_value={"chat_id": -10, "title": "Chat", "allow_tg_links": 1}),
        get_recent_messages=AsyncMock(return_value=[]),
        get_setting=AsyncMock(side_effect=lambda k, d="": "0" if k == "style_coach_enabled" else d),
    )
    fake_bot = SimpleNamespace(
        client=object(),
        db=fake_db,
        settings=SimpleNamespace(default_chat_model="gpt-6.1-terra", owner_id=7),
        llm=SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "Проверил сайт: цена 42 бакса."})),
        sender=SimpleNamespace(send_burst=AsyncMock(side_effect=_fake_send_burst)),
        _is_write_blocked=lambda cid: False,
        _save_bot_message=AsyncMock(),
    )
    mgr = ba.BrowserAgentManager(fake_bot)

    async def _fast_sub(*a, **kw):
        return {"ok": True, "status": "done", "summary": "Цена 42 USD", "urls": ["https://example.com/"], "artifacts": [], "steps_used": 2}

    monkeypatch.setattr(ba, "run_browser_subagent", _fast_sub)
    ctx_bg = SimpleNamespace(
        chat_id=-10, thread_id=0, msg_id=55, delivery_reply=55, delivery_topic=0,
        sender_id=7, sender_name="Embro", browser_enabled=True, browser_agent=mgr, chat={},
    )
    out_raw = await ba.execute(ctx_bg, {"action": "run", "task": "проверь цену", "mode": "background"})
    out_j = json.loads(out_raw)
    assert out_j["ok"] is True and out_j["mode"] == "background" and out_j["job_id"]
    job = mgr.get_job(-10, out_j["job_id"])
    assert job is not None and job._asyncio_task is not None
    await job._asyncio_task
    assert job.delivered is True and sent_bursts == ["Проверил сайт: цена 42 бакса."]
    st_j = json.loads(await ba.execute(ctx_bg, {"action": "status", "job_id": out_j["job_id"]}))
    assert st_j["status"] == "done" and st_j["delivered"] is True


@pytest.mark.asyncio
async def test_browser_files_deliver_safe_without_action_and_subagent_executor_fallback(tmp_path):
    from slavik_bot.tool_domains import browser_files
    # Minimal 1x1 valid PNG
    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    fake_exec = SimpleNamespace(
        ctx=SimpleNamespace(settings=SimpleNamespace(db_path=tmp_path / "slavik.db"), chat={})
    )
    res = await browser_files.deliver(fake_exec, "sl-" + "a" * 32, {"send": False}, "shot.png", png_1x1)
    assert res["sent"] is False and res["artifact"].endswith(".png") and res["bytes"] == len(png_1x1)


@pytest.mark.asyncio
async def test_browser_agent_review_guards_external_tabs_and_invalid_max_steps(monkeypatch):
    from slavik_bot.tool_domains import browser_agent as ba

    closed_tabs: list[str] = []

    async def _fake_run(api, user, ctx, args, executor=None):
        act = args.get("action")
        if act == "screenshot" and args.get("url"):
            return {"tab": "t-shot-9", "url": args["url"], "artifact": "shot_9.png"}
        if act == "close":
            closed_tabs.append(str(args.get("tab")))
            return {"closed": args.get("tab")}
        return {"ok": True}

    monkeypatch.setattr(ba.browser, "_run", _fake_run)
    llm_step = {"n": 0}

    async def _fake_llm(messages, **kw):
        llm_step["n"] += 1
        if llm_step["n"] == 1:
            return {
                "model": kw["model"],
                "content": "",
                "tool_calls": [
                    {"id": "tc1", "type": "function", "function": {"name": "browse", "arguments": json.dumps({"action": "screenshot", "url": "https://example.com/"})}},
                    {"id": "tc2", "type": "function", "function": {"name": "browse", "arguments": json.dumps({"action": "close", "tab": "t-foreign-manual"})}},
                ],
            }
        return {"model": kw["model"], "content": "Готово", "tool_calls": []}

    ctx = SimpleNamespace(
        chat_id=-10, thread_id=0, msg_id=1, sender_id=7, sender_name="Embro",
        browser_enabled=True, db=None,
        llm=SimpleNamespace(chat_complete=AsyncMock(side_effect=_fake_llm)),
    )
    res = await ba.run_browser_subagent(
        ctx, None, task="скрин", _api_override=object(), _user_override="sl-test"
    )
    assert res["ok"] is True
    # Tab opened by screenshot(url=...) must be tracked and closed in finally,
    # while foreign tab close attempt must be blocked!
    assert "t-shot-9" in closed_tabs
    assert "t-foreign-manual" not in closed_tabs

    # Invalid max_steps string must not raise ValueError
    monkeypatch.setattr(ba, "run_browser_subagent", AsyncMock(return_value={"ok": True, "status": "done", "summary": "ok"}))
    raw = await ba.execute(ctx, {"action": "run", "task": "проверь", "max_steps": "not-an-int"})
    assert json.loads(raw)["ok"] is True


def test_web_panel_settings_full_parity_with_ui():
    import pathlib, re

    root = pathlib.Path(__file__).resolve().parent.parent / "slavik_bot"
    wp = (root / "web_panel.py").read_text(encoding="utf-8")
    ui = (root / "web_ui.html").read_text(encoding="utf-8")
    m_all = re.search(r"allowed\s*=\s*\{(.*?)\}", wp, re.S)
    assert m_all is not None
    allowed_keys = sorted(set(re.findall(r'["\']([a-zA-Z0-9_]+)["\']', m_all.group(1))))
    for key in (
        "style_consult_model",
        "style_post_tool_enabled",
        "style_coach_mode",
        "browser_agent_model",
        "video_model",
        "video_director_effort",
        "afterthought_model",
        "domain_study_model",
        "art_lessons_enabled",
        "art_concepts_enabled",
        "self_growth_enabled",
        "toster_archive_chats",
    ):
        assert key in allowed_keys, f"{key} missing from web_panel.py allowed"
    missing_in_ui = [k for k in allowed_keys if k not in ui]
    assert not missing_in_ui, f"Settings missing in web_ui.html: {missing_in_ui}"
    assert "muse-ember" in ui
