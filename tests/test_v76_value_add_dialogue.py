from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from slavik_bot import burst_sender as bs_mod
from slavik_bot.burst_sender import AntiBanSender
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine
from slavik_bot.memory import MemoryManager
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.persona import (
    AUTONOMOUS_SKILLS_RULES,
    DEFAULT_PERSONAS,
    SLAVIK_DEEP_PROMPT,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import ToolContext, ToolExecutor


def test_1_persona_anti_mirror_and_prompt_assembler_trigger_kinds():
    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    assert "Рентген людей и логики" in SLAVIK_DEEP_PROMPT
    assert "Приноси новое, не будь зеркалом" in SLAVIK_DEEP_PROMPT
    assert "Анти-заезженная пластинка и точность в споре" in SLAVIK_DEEP_PROMPT
    assert "ЖЁСТКИЙ ЗАПРЕТ на книжные AI-афоризмы" in SLAVIK_DEEP_PROMPT
    assert "НИКОГДА не называй его «владельцем» или «создателем»" in SLAVIK_DEEP_PROMPT
    assert "НИКОГДА не обещай в чате «потом сам дособеру" in AUTONOMOUS_SKILLS_RULES
    static_sys = build_static_system_prompt(p_slavik, {"allow_stickers": 1}, [])
    assert len(static_sys) <= 18500, f"static_sys too long: {len(static_sys)}"

    dyn = build_dynamic_context_block(
        chat={"chat_id": -1001, "title": "PBS", "chat_type": "group"},
        owner_id=1000000001,
        owner_username="owner",
        sender_id=42,
        sender_name="Mirs",
        sender_username="mirs",
        summary_row={},
        matched_lore=[],
        daily_life_hint="- Настрой дня: бодрый\n- Интересные темы: Новая модель X",
    )
    assert "ТОЛЬКО если прямо спросят" not in dyn
    assert "ЗАЦЕПКИ ДНЯ" in dyn

    base_msgs = [
        {"msg_id": 10, "ts": time.time() - 10, "sender_id": 42, "sender_name": "Mirs", "text": "Все препятствия собрал", "is_bot": 0},
    ]
    p_direct = assemble_chat_messages(
        static_sys="SYS",
        dyn_ctx="",
        recent_msgs=base_msgs,
        sender_name="Mirs",
        msg_id=10,
        trigger_text="Все препятствия собрал",
        trigger_kind="direct",
    )
    tail_direct = p_direct.messages[-1]["content"]
    assert "Последнее сообщение #10 написал Mirs" in tail_direct
    assert "прикладную задачу" in tail_direct
    assert "[SILENT]" not in tail_direct

    p_ctx = assemble_chat_messages(
        static_sys="SYS",
        dyn_ctx="",
        recent_msgs=base_msgs,
        sender_name="Mirs",
        msg_id=10,
        trigger_text="Все препятствия собрал",
        trigger_kind="context_ai",
    )
    tail_ctx = p_ctx.messages[-1]["content"]
    assert "напрямую к тебе не обращались" in tail_ctx
    assert "[SILENT]" in tail_ctx

    p_spont = assemble_chat_messages(
        static_sys="SYS",
        dyn_ctx="",
        recent_msgs=base_msgs,
        sender_name="Mirs",
        msg_id=10,
        trigger_text="Все препятствия собрал",
        trigger_kind="spontaneous",
    )
    assert "[SILENT]" in p_spont.messages[-1]["content"]


async def test_2_classify_trigger_kinds_and_silent_opt_out():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            cid = -1001000001500
            await db.upsert_chat(cid, title="PBS", username="pbs", chat_type="group")
            await db.update_chat(cid, enabled=1, allow_mentions=1, allow_spontaneous=0, allow_context_ai=0)

            class _FakeLLM:
                def __init__(self, reply_text: str):
                    self.reply_text = reply_text
                    self.calls = 0

                async def decision_evaluate(self, **kw):
                    return {"answers": {"should_reply": {"noul": 0.91}}, "model": "gemini-decision-1"}

                async def chat_complete(self, messages, **kw):
                    self.calls += 1
                    return {
                        "content": self.reply_text if self.calls == 1 else "Норм ответ после ретрая",
                        "tool_calls": [],
                        "model": "test-model",
                        "prompt_tokens": 100,
                        "cached_tokens": 0,
                        "completion_tokens": 10,
                        "latency_ms": 20,
                    }

            settings = Settings(db_path=Path(td) / "t.db", cache_dir=Path(td) / "cache")
            llm = _FakeLLM("[SILENT]")
            bot = SlavikUserbot(settings=settings, db=db, llm=llm)
            bot.me = SimpleNamespace(id=7000000001, username="slavik_userbot")
            bot.client = SimpleNamespace()
            await bot.bootstrap_defaults()

            class _Ev:
                def __init__(self, mid: int, txt: str):
                    self.chat_id = cid
                    self.id = mid
                    self.sender_id = 555
                    self.is_reply = False
                    self.raw_text = txt
                    self.message = SimpleNamespace(id=mid, media=None, reply_to=None)

                async def get_sender(self):
                    return SimpleNamespace(id=555, first_name="User", last_name="", username="usr", bot=False)

            chat_direct = await db.get_chat(cid)
            assert await bot._classify_trigger(_Ev(1, "Славик привет"), "Славик привет", chat_direct, False) == "direct"
            assert await bot._is_triggered(_Ev(1, "Славик привет"), "Славик привет", chat_direct, False) is True
            assert bot._trigger_kinds.get((cid, 1)) == "direct"

            chat_spont = dict(chat_direct, allow_spontaneous=1, spontaneous_chance=0.0)
            assert await bot._classify_trigger(_Ev(2, "просто длинная фраза в чат"), "просто длинная фраза в чат", chat_spont, False) == "context_ai"
            bot._last_ctx_decision_ts.clear()

            chat_ctx = dict(chat_direct, allow_spontaneous=0, allow_context_ai=1, context_reply_threshold=0.68, context_reply_cooldown_sec=5)
            assert await bot._classify_trigger(_Ev(3, "интересный вопрос по теме"), "интересный вопрос по теме", chat_ctx, False) == "context_ai"

            # Verify [SILENT] suppresses outbound send & reflection on context_ai
            sent_calls: list[str] = []
            reflected_calls: list[int] = []

            async def _fake_send_burst(*a, **kw):
                sent_calls.append(str(a[2] if len(a) > 2 else kw.get("text", "")))
                return [{"msg_id": 999, "text": "sent", "clean_text": "sent", "reply_to": 3, "chunk_idx": 0}]

            async def _fake_reflect(*a, **kw):
                reflected_calls.append(1)

            async def _fake_daily():
                return {"date": "2026-12-01", "vibe": "ровный", "blocks": [], "topics": []}

            bot.sender.send_burst = _fake_send_burst
            bot.memory.maybe_reflect_episode = _fake_reflect
            bot.living.get_or_generate_daily_life = _fake_daily

            await bot._generate_and_send_reply(
                chat=chat_ctx,
                chat_id=cid,
                msg_id=3,
                sender_id=555,
                sender_name="User",
                sender_username="usr",
                trigger_text="Все препятствия собрал",
                is_dm=False,
                trigger_kind="context_ai",
            )
            assert sent_calls == [], f"Expected silent opt-out, got sent={sent_calls}"
            assert reflected_calls == [], "Should not reflect on silent opt-out"

            # Silence is his choice on a direct mention too: nobody asks again
            llm.calls = 0
            await bot._generate_and_send_reply(
                chat=chat_direct,
                chat_id=cid,
                msg_id=4,
                sender_id=555,
                sender_name="User",
                sender_username="usr",
                trigger_text="Славик ответь",
                is_dm=False,
                trigger_kind="direct",
            )
            assert sent_calls == [] and llm.calls == 1
        finally:
            await db.close()


async def test_3_burst_sender_preserves_clean_text_when_typo_injected(monkeypatch):
    sent_payloads: list[str] = []
    sender = AntiBanSender(max_msgs_per_min=60, min_cross_chat_gap_sec=0.0)

    async def _fake_send_one(client, chat_id, chunk, **kw):
        sent_payloads.append(chunk)
        return 7001

    async def _no_sleep(*a, **kw):
        return None

    monkeypatch.setattr(bs_mod, "maybe_inject_human_typo", lambda s: s.replace("донеси", "донищи"))
    monkeypatch.setattr(sender, "_send_one_text", _fake_send_one)
    monkeypatch.setattr(bs_mod.asyncio, "sleep", _no_sleep)

    class _DummyClient:
        def action(self, *a, **kw):
            class _Ctx:
                async def __aenter__(self): return None
                async def __aexit__(self, *e): return False
            return _Ctx()

    receipts = await sender.send_burst(
        _DummyClient(),
        -1001,
        "Иди цветы маме донеси, там хоть смысл есть",
        reply_to=10,
        burst_enabled=True,
        max_burst=3,
        human_typos=True,
        return_receipts=True,
    )
    assert len(receipts) == 1
    assert "донищи" in sent_payloads[0]
    assert "донищи" in receipts[0]["text"]
    assert "донеси" in receipts[0]["clean_text"]
    assert "донищи" not in receipts[0]["clean_text"]


async def test_4_living_engine_real_topics_and_no_fake_malfunctions():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            captured_prompts: list[str] = []

            class _FakeLLM:
                async def chat_complete(self, messages, **kw):
                    captured_prompts.append(messages[0]["content"])
                    return {
                        "content": json.dumps(
                            {
                                "vibe": "острый аналитический",
                                "blocks": [{"from_hour": 0, "to_hour": 24, "activity": "разбираю релизы и статьи", "mood": "бодрый"}],
                                "topics": ["У новой модели X падает подхалимство при xhigh", "Учёные нашли древний кратер"],
                                "events": ["Новая модель X и xhigh", "Древний кратер"],
                                "wants": ["найти годный спор"],
                            },
                            ensure_ascii=False,
                        )
                    }

            eng = LivingEngine(db, _FakeLLM(), Path(td), "test-aux", tavily_api_key="dummy")

            async def _fake_fetch(day_str: str):
                return ["Model X benchmark: xhigh cuts sycophancy (https://example.com/x)"]

            eng._fetch_daily_real_topics = _fake_fetch
            dl = await eng.get_or_generate_daily_life()
            assert "topics" in dl and len(dl["topics"]) == 2
            assert "СВЕЖИЕ РЕАЛЬНЫЕ НОВОСТИ СЕГОДНЯ" in captured_prompts[0]
            assert "СТРОГО ЗАПРЕЩЕНО придумывать фейковую бытовую биографию" in captured_prompts[0]

            hint = eng.format_daily_life_hint(dl)
            assert "Интересные темы/факты" in hint
            assert "У новой модели X" in hint
        finally:
            await db.close()


async def test_5_inspect_image_chart_precision_and_reflection_anti_softening():
    with tempfile.TemporaryDirectory() as td:
        db = Database(Path(td) / "t.db")
        await db.connect()
        try:
            vision_prompts: list[str] = []
            reflect_prompts: list[str] = []

            class _FakeLLM:
                async def vision_describe(self, raw, mime_type="image/jpeg", prompt="", model=""):
                    vision_prompts.append(prompt)
                    return "Модель A: Slop=70 (меньше=лучше)"

                async def chat_complete(self, messages, **kw):
                    reflect_prompts.append(messages[0]["content"])
                    return {"content": '{"worth_saving": false, "is_injection_or_manipulation": false}'}

            llm = _FakeLLM()
            ws = Path(td) / "ws"
            ws.mkdir()
            (ws / "radar.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

            class _FakeSandbox:
                def resolve_workspace_read(self, chat_id, path, is_owner=False):
                    return ws / "radar.png", ws

            settings = Settings(db_path=Path(td) / "t.db", cache_dir=Path(td) / "cache")
            tctx = ToolContext(
                client=None,
                db=db,
                llm=llm,
                memory=None,
                quotas=None,
                sender=None,
                art=None,
                fish=None,
                settings=settings,
                chat_id=-1001,
                chat={"chat_id": -1001, "title": "Test"},
                sender_id=10,
                sender_name="Owner",
                sender_username="owner",
                msg_id=1,
                sandbox=_FakeSandbox(),
            )
            exe = ToolExecutor(tctx)
            out = await exe._do_inspect_image("radar.png", "Кто выше по Slop?")
            assert "Slop=70" in out
            assert "выпиши сырые числа/позиции" in vision_prompts[0]
            assert "направление шкалы" in vision_prompts[0]

            me = MemoryEngine(db)
            await me.ensure_schema()
            mm = MemoryManager(db, llm, memory_engine=me)
            await mm._reflect_episode(
                chat_id=-1001,
                sender_id=42,
                sender_name="Mirs",
                trigger_text="В этом кстати ты прав, я поискал в сети про фонетику",
                bot_reply="Твоя аналогия с видео не срабатывает по одной причине",
                tail_msgs=[],
                is_owner=False,
                owner_id=1000000001,
                had_error=False,
                aux_model="test-aux",
            )
            assert "ЗАПРЕТ НА РАЗМЯГЧЕНИЕ ХАРАКТЕРА" in reflect_prompts[0]
        finally:
            await db.close()
