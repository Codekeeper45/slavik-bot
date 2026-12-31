from __future__ import annotations

import json
import types
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import (
    AUTONOMOUS_SKILLS_RULES,
    DEFAULT_PERSONAS,
    SLAVIK_DEEP_PROMPT,
    build_static_system_prompt,
)
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor
from slavik_bot.web_panel import create_app


def _make_fake_msg(mid: int, text: str, sender_id: int, dt: datetime):
    sender = types.SimpleNamespace(id=sender_id, first_name="Avele", last_name="", username="avele")
    return types.SimpleNamespace(
        id=mid,
        text=text,
        raw_text=text,
        message=text,
        date=dt,
        sender_id=sender_id,
        sender=sender,
        media=None,
        photo=None,
        document=None,
        reply_to=None,
    )


def _make_tool_executor(db: Database, fake_client, chat_id: int = -1008001) -> ToolExecutor:
    settings = Settings(owner_id=1529155574, owner_username="Embir1")
    fake_sender = types.SimpleNamespace(is_own_message=lambda _cid, _mid: False)
    ctx = ToolContext(
        client=fake_client,
        db=db,
        llm=None,  # type: ignore[arg-type]
        memory=None,  # type: ignore[arg-type]
        quotas=None,  # type: ignore[arg-type]
        sender=fake_sender,  # type: ignore[arg-type]
        art=None,  # type: ignore[arg-type]
        fish=None,  # type: ignore[arg-type]
        sandbox=None,  # type: ignore[arg-type]
        settings=settings,
        chat={"chat_id": chat_id, "title": "Test Chat", "chat_type": "supergroup"},
        chat_id=chat_id,
        msg_id=9999,
        sender_id=1529155574,
        sender_name="Embro",
        sender_username="Embir1",
    )
    return ToolExecutor(ctx)


def test_1_all_44_tool_schemas_rewritten_and_within_budget():
    names = [t["function"]["name"] for t in TOOL_SCHEMAS]
    assert len(names) == 56
    assert len(set(names)) == 56
    assert "chat_analytics" in names and "chat_info" in names

    raw = json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
    assert len(raw) < 33000, f"TOOL_SCHEMAS too big: {len(raw)}"

    by_name = {t["function"]["name"]: t["function"]["description"] for t in TOOL_SCHEMAS}
    for name, desc in by_name.items():
        assert desc.startswith("КОГДА:"), f"Tool {name} missing clear КОГДА: prefix: {desc[:60]!r}"

    # Key behavioral guarantees in tool descriptions
    assert "s3-pro-free" in by_name["send_voice"] and "Fish Audio" in by_name["send_voice"]
    assert "web_search" in by_name["send_voice"]
    assert "Fish Audio" in by_name["voice_settings"]
    assert "НИКОГДА не вызывай перед финальным ответом" in by_name["chat_update"]
    assert "mode='oldest'" in by_name["chat_read_history"] and "sender" in by_name["chat_read_history"]
    assert "проверь" in by_name["web_search"] and "факты" in by_name["web_search"]
    assert "Гипотезы только для пробелов после проверки" in by_name["web_search"] and "НИКОГДА не гадай" not in by_name["web_search"]
    assert "3 кадра" in by_name["chat_inspect_image"] and "/workspace" in by_name["chat_inspect_image"]
    assert "clean_plot_label" in by_name["python_repl"] and "glob('/**'" in by_name["python_repl"]


def test_2_prompt_self_awareness_search_first_and_budget():
    assert SLAVIK_DEEP_PROMPT.startswith("Ты — Славик (иногда тебя называют Слава")
    assert "ЭПИСТЕМИЧЕСКОЕ ЯДРО" in SLAVIK_DEEP_PROMPT and "СНАЧАЛА проверь в чате/памяти" in SLAVIK_DEEP_PROMPT
    assert "Fish Audio (`s3-pro-free`" in SLAVIK_DEEP_PROMPT
    assert "АНТИ-МОРАЛИЗАТОРСТВО" in SLAVIK_DEEP_PROMPT
    assert "самоуничижение" in SLAVIK_DEEP_PROMPT
    assert "1024МБ RAM" in SLAVIK_DEEP_PROMPT
    assert "МАТРИЦА ВЫБОРА ИНСТРУМЕНТОВ" in AUTONOMOUS_SKILLS_RULES
    assert "НИКОГДА не вызывай `chat_update` прямо перед финальным ответом" in AUTONOMOUS_SKILLS_RULES

    low_p = SLAVIK_DEEP_PROMPT.lower()
    for forbidden in ("ворзел", "буча", "мариупол", "киев", "общаг", "интисар", "васил", "психиатр", "надув", "груш", "стопы"):
        assert forbidden not in low_p, f"Forbidden word leaked: {forbidden}"

    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    max_stickers = [
        {"doc_id": i + 1, "alt_emoji": "😎", "pack_short": "slavik_pack", "description": "x" * 90}
        for i in range(12)
    ]
    static_sys = build_static_system_prompt(p_slavik, {"allow_stickers": 1}, max_stickers)
    assert len(static_sys) <= 18500, f"static_sys with 12 max stickers exceeded 18500: {len(static_sys)}"


def test_3_turn_meta_no_forced_chat_update_and_voice_polish():
    meta, pn, _ = SlavikUserbot._build_step_turn_meta(
        step=1,
        step_tools=["chat_search"],
        elapsed_sec=2.0,
        remaining_sec=598.0,
        allow_progress_updates=True,
        progress_sent=False,
        sent_media=False,
        sent_texts=False,
        progress_nudged=False,
        budget_time_nudged=False,
    )
    assert pn is True and "chat_update" in meta
    assert "progress_sent=false" in meta and "БЕЗ chat_update" not in meta
    assert not hasattr(SlavikUserbot, "_polish_slavik_voice")


@pytest.mark.asyncio
async def test_4_fetch_tg_history_reverse_from_user_no_offset_date_and_fallback(tmp_path: Path):
    db = Database(tmp_path / "hist.db")
    await db.connect()
    try:
        cid = -1008001
        await db.upsert_chat(cid, "Toster", "supergroup")
        await db.save_message(cid, 500, 777, "Avele", "avele", None, "Первое сообщение Авеле")

        calls: list[dict] = []
        anchor_calls: list[dict] = []

        msgs_chron = [
            _make_fake_msg(1010, "Утро", 777, datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)),
            _make_fake_msg(1020, "Вечер", 777, datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)),
        ]

        class _FakeClient:
            async def get_messages(self, chat_id, **kwargs):
                anchor_calls.append(dict(kwargs))
                return [_make_fake_msg(1005, "Anchor", 111, datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc))]

            async def iter_messages(self, chat_id, **kwargs):
                calls.append(dict(kwargs))
                # Simulate Telegram SearchRequest returning 0 items on reverse=True + from_user
                if kwargs.get("reverse") and kwargs.get("from_user"):
                    return
                for m in reversed(msgs_chron):
                    if kwargs.get("min_id") and m.id <= kwargs["min_id"]:
                        continue
                    yield m

        tex = _make_tool_executor(db, _FakeClient(), chat_id=cid)
        rows, _label = await tex._fetch_tg_history(
            limit=10,
            reverse=True,
            sender="Avele",
            date_from="2026-12-01",
            date_to="2026-12-02",
        )
        # Anchor query resolved date_from -> min_id=1005, and SearchRequest NEVER received offset_date!
        assert len(anchor_calls) == 1 and anchor_calls[0].get("offset_date") is not None
        assert len(calls) == 2
        assert calls[0].get("reverse") is True and calls[0].get("from_user") == 777
        assert "offset_date" not in calls[0], f"offset_date must NOT be passed to reverse+from_user: {calls[0]}"
        assert calls[0].get("min_id") == 1005
        # Fallback newest->oldest recovered chronological order
        assert [r["msg_id"] for r in rows] == [1010, 1020]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_5_chat_search_reverse_from_user_avoids_inverted_search_request(tmp_path: Path):
    db = Database(tmp_path / "search.db")
    await db.connect()
    try:
        cid = -1008002
        await db.upsert_chat(cid, "Svetomafia", "supergroup")
        await db.save_message(cid, 42, 888, "Avele", "avele", None, "Проверка текста")

        iter_calls: list[dict] = []
        msgs = [
            _make_fake_msg(202, "Второй пост про песню", 888, datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)),
            _make_fake_msg(201, "Первый пост про песню", 888, datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)),
        ]

        class _FakeClient:
            async def iter_messages(self, chat_id, **kwargs):
                iter_calls.append(dict(kwargs))
                for m in msgs:
                    yield m

        tex = _make_tool_executor(db, _FakeClient(), chat_id=cid)
        out = await tex._do_chat_search(
            query="",
            sender="Avele",
            reverse=True,
            date_from="2026-12-01",
            date_to="2026-12-02",
            limit=10,
        )
        assert len(iter_calls) >= 1
        for c in iter_calls:
            assert not (c.get("reverse") and c.get("from_user")), f"Must not use native reverse+from_user: {c}"
        assert [r["msg_id"] for r in out] == [201, 202], f"Expected chronological [201, 202], got: {out}"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_6_web_panel_v80_dropdowns_and_no_store_cache(tmp_path: Path):
    settings = Settings(
        db_path=tmp_path / "panel.db",
        session_path=tmp_path / "panel.session",
        web_panel_token="tok-v80-test",
        owner_id=1529155574,
        owner_username="Embir1",
    )
    db = Database(settings.db_path)
    await db.connect()
    try:
        class _DummyLLM:
            async def list_models(self):
                return ["opencode-go/deepseek-v4.1-flash", "gpt-image-2.6", "gemini-2.5-pro"]

        bot = SlavikUserbot(settings, db, _DummyLLM())  # type: ignore[arg-type]
        await bot.bootstrap_defaults()
        await bot.memory_engine.ensure_schema()
        app = create_app(settings=settings, db=db, llm=_DummyLLM(), bot=bot)  # type: ignore[arg-type]
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8790") as client:
            r = await client.get("/")
            assert r.status_code == 200
            assert "no-store" in r.headers.get("cache-control", "").lower()
            r_css = await client.get("/static/panel/base.css")
            assert r_css.status_code == 200
            html = r.text + "\n" + r_css.text
            for frag in (
                'id="cmbo_${cid}" class="ax-select sm"',
                'id="chrs_sel_${cid}" class="ax-select sm"',
                'id="cp_${cid}" class="ax-select sm"',
                'id="cm_${cid}" class="ax-select sm"',
                'id="caux_${cid}" class="ax-select sm"',
                'id="cvis_${cid}" class="ax-select sm"',
                'id="caud_${cid}" class="ax-select sm"',
                'id="csup_${cid}" class="ax-select sm"',
                'id="cimg_${cid}" class="ax-select sm"',
                'id="cvov_${cid}" class="ax-select sm"',
                'id="subChat" class="ax-select sm"',
                'id="subTier" class="ax-select sm"',
                'id="memChatSelect" class="ax-select sm',
                "VISION_MODEL_RE",
                "burstOptionsHtml",
                "hoursOptionsHtml",
                "onChatHoursSelect",
                "color-scheme: dark",
            ):
                assert frag in html, f"Missing v8.0 Web UI dropdown contract fragment: {frag}"
    finally:
        await db.close()
