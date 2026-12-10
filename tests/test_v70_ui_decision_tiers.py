"""v7.0 regression tests: Gemini Decision-1 contextual reply mode, editable persistent subscription tiers,
minimalist cube Admin Panel UI contract, and approved Skills Forge recipes."""
from __future__ import annotations

import copy
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.memory_engine import MemoryEngine
from slavik_bot.quotas import DEFAULT_TIER_SPECS, TIER_SPECS, QuotaManager
from slavik_bot.tg_client import SlavikUserbot
from slavik_bot.web_panel import create_app


class _FakeDecisionLLM:
    def __init__(self, score: float = 0.85, fail: bool = False):
        self.score = score
        self.fail = fail
        self.calls: list[dict] = []

    async def decision_evaluate(self, state, questions, *, model="gemini-decision-1", session_key="", timeout=25.0, allow_fallback=True, allow_nsfw=False):
        self.calls.append({"state": state, "questions": questions, "model": model, "session_key": session_key, "allow_nsfw": allow_nsfw})
        if self.fail:
            raise RuntimeError("Simulated Decision-1 outage")
        return {
            "model": model,
            "answers": {"should_reply": {"noul": self.score}},
        }

    async def list_models(self):
        return ["opencode-go/deepseek-v4.1-flash", "gemini-3.8-flash", "gpt-image-2.6"]

    async def close(self):
        pass


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        telegram_api_id=12345,
        telegram_api_hash="testhash",
        owner_id=1529155574,
        owner_username="Embir1",
        web_panel_token="v70_secret_token",
        db_path=tmp_path / "v70.db",
    )


def _fake_event(chat_id: int, msg_id: int, sender_id: int, text: str, *, is_bot: bool = False):
    async def _get_sender():
        return SimpleNamespace(id=sender_id, first_name="Алиса", last_name="", username="alice", bot=is_bot)

    async def _get_reply():
        return None

    return SimpleNamespace(
        chat_id=chat_id,
        id=msg_id,
        sender_id=sender_id,
        is_reply=False,
        raw_text=text,
        message=SimpleNamespace(media=None, reply_to=None),
        get_sender=_get_sender,
        get_reply_message=_get_reply,
    )


@pytest.mark.asyncio
async def test_1_context_ai_decision1_reply_mode_and_random_chance(tmp_path: Path):
    """Verify 3 per-chat reply modes: mentions, random %, and context_ai (Gemini Decision-1),
    including threshold, cooldown, bot skip, and fail-closed safety."""
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.connect()
    try:
        cid = -1007001
        await db.upsert_chat(cid, "Minimalist Test Chat", "supergroup")
        await db.save_message(cid, 1, 101, "Боб", "bob", None, "Кто-нибудь пробовал новый релиз?")
        await db.save_message(cid, 2, 102, "Алиса", "alice", None, "Да, интересно что Славик скажет про бенчмарки")

        llm = _FakeDecisionLLM(score=0.82)
        bot = SlavikUserbot(settings, db, llm)
        bot.me = SimpleNamespace(id=6783932220, username="slavik_sweet", first_name="Славик")
        await bot.bootstrap_defaults()

        # Mode 1: mentions -> normal chatter does NOT trigger; direct mention DOES trigger
        chat = await db.update_chat(cid, enabled=1, reply_mode="mentions", allow_spontaneous=0, spontaneous_chance=0.0)
        ev_plain = _fake_event(cid, 10, 102, "Как вообще дела сегодня у всех в чате?")
        assert await bot._is_triggered(ev_plain, ev_plain.raw_text, chat, is_dm=False) is False
        assert len(llm.calls) == 0

        ev_mention = _fake_event(cid, 11, 102, "Славик, оцени этот график")
        assert await bot._is_triggered(ev_mention, ev_mention.raw_text, chat, is_dm=False) is True

        # Mode 2: random -> 100% chance triggers, 0% chance stays silent
        chat_r100 = await db.update_chat(cid, reply_mode="random", allow_spontaneous=1, spontaneous_chance=1.0)
        assert await bot._is_triggered(ev_plain, ev_plain.raw_text, chat_r100, is_dm=False) is True

        chat_r0 = await db.update_chat(cid, reply_mode="random", allow_spontaneous=1, spontaneous_chance=0.0)
        assert await bot._is_triggered(ev_plain, ev_plain.raw_text, chat_r0, is_dm=False) is False

        # Mode 3: context_ai (Gemini Decision-1) -> triggers when score >= threshold, enforces cooldown
        chat_ctx = await db.update_chat(
            cid,
            reply_mode="",
            allow_mentions=1,
            allow_spontaneous=0,
            allow_context_ai=1,
            context_reply_threshold=0.70,
            context_reply_cooldown_sec=30,
        )
        assert await bot._is_triggered(ev_plain, ev_plain.raw_text, chat_ctx, is_dm=False) is True
        assert len(llm.calls) == 1
        assert llm.calls[0]["model"] == "gemini-decision-1"
        assert "новый релиз" in llm.calls[0]["state"]

        # Immediate second message within 30s cooldown -> skipped without calling Decision-1 again!
        ev_plain2 = _fake_event(cid, 12, 102, "Ещё одно сообщение подряд через секунду")
        assert await bot._is_triggered(ev_plain2, ev_plain2.raw_text, chat_ctx, is_dm=False) is False
        assert len(llm.calls) == 1

        # Combo mode: Random % (0% miss) + Decision-1 ON -> falls through to Decision-1 and replies!
        bot._last_ctx_decision_ts.clear()
        chat_combo = await db.update_chat(
            cid,
            allow_mentions=1,
            allow_spontaneous=1,
            spontaneous_chance=0.0,
            allow_context_ai=1,
            context_reply_threshold=0.70,
        )
        assert await bot._is_triggered(ev_plain2, ev_plain2.raw_text, chat_combo, is_dm=False) is True
        assert len(llm.calls) == 2

        # Disabling mentions (allow_mentions=0) + all others off -> even direct mention stays silent
        chat_off = await db.update_chat(
            cid,
            reply_mode="",
            allow_mentions=0,
            allow_spontaneous=0,
            allow_context_ai=0,
        )
        assert await bot._is_triggered(ev_mention, ev_mention.raw_text, chat_off, is_dm=False) is False

        # Below threshold -> stays silent
        bot._last_ctx_decision_ts.clear()
        llm.score = 0.42
        assert await bot._is_triggered(ev_plain2, ev_plain2.raw_text, chat_ctx, is_dm=False) is False

        # Fail-closed on Decision-1 error
        bot._last_ctx_decision_ts.clear()
        llm.fail = True
        assert await bot._is_triggered(ev_plain2, ev_plain2.raw_text, chat_ctx, is_dm=False) is False
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_2_editable_persistent_tiers_and_panel_v70_contract(tmp_path: Path):
    """Verify GET/PUT/POST /api/tiers persist & hot-apply to QuotaManager, chat reply_mode PATCH works,
    and GET / serves the v7.0 minimalist cube UI contract cleanly."""
    # Preserve global TIER_SPECS after test completes
    orig_tiers = copy.deepcopy(TIER_SPECS)
    settings = _make_settings(tmp_path)
    db = Database(settings.db_path)
    await db.connect()
    try:
        cid = -1007002
        await db.upsert_chat(cid, "Tier & Cube Chat", "supergroup")
        await db.update_chat(cid, enabled=1, user_daily_msg_limit=10, user_daily_art_limit=2)

        llm = _FakeDecisionLLM()
        bot = SlavikUserbot(settings, db, llm)
        await bot.bootstrap_defaults()
        await bot.memory_engine.ensure_schema()

        app = create_app(settings=settings, db=db, llm=llm, bot=bot)
        headers = {"Authorization": f"Bearer {settings.web_panel_token}"}
        transport = httpx.ASGITransport(app=app)

        async with httpx.AsyncClient(transport=transport, base_url="http://100.85.202.124:8790") as client:
            # 1. Verify v7.0 Minimalist UI contract on `/` + extracted `base.css`
            r_ui = await client.get("/")
            assert r_ui.status_code == 200
            html = r_ui.text
            r_css = await client.get("/static/panel/base.css")
            assert r_css.status_code == 200
            bundle = html + "\n" + r_css.text
            assert "Slavik Minimalist Control Surface (v7.0)" in bundle
            assert "FINISH:" not in html
            assert "chats-grid" in bundle
            assert "folder-tab" in bundle
            assert "num-sq" in bundle
            assert "field-sizing: content" in bundle
            assert "Decision-1" in html
            assert "tiersEditorGrid" in html
            assert '<select id="setTtsVoice"' in html
            assert '<select id="subChat"' in html
            assert '<select id="pVoice"' in html
            assert '<select id="cm_${cid}"' in html
            assert '<select id="cvov_${cid}"' in html
            assert "theme-y2k.css" not in html
            assert "Эмир" not in html

            # 1b. Verify /api/models includes categorized voices catalog (30 Gemini + Edge + Grok)
            r_mod = await client.get("/api/models", headers=headers)
            assert r_mod.status_code == 200
            voices = r_mod.json().get("voices") or {}
            assert len(voices.get("gemini") or []) >= 30
            assert len(voices.get("edge") or []) >= 5
            assert len(voices.get("grok") or []) >= 5

            # 2. Verify PATCH /api/chats/{cid} for combinable reply flags + legacy reply_mode validation
            r_bad = await client.patch(f"/api/chats/{cid}", json={"reply_mode": "bogus"}, headers=headers)
            assert r_bad.status_code == 400

            r_ctx = await client.patch(
                f"/api/chats/{cid}",
                json={
                    "allow_mentions": 1,
                    "allow_spontaneous": 1,
                    "allow_context_ai": 1,
                    "spontaneous_chance": 0.15,
                    "context_reply_threshold": 0.72,
                    "context_reply_cooldown_sec": 45,
                },
                headers=headers,
            )
            assert r_ctx.status_code == 200
            c_upd = r_ctx.json()["chat"]
            assert int(c_upd["allow_mentions"]) == 1
            assert int(c_upd["allow_spontaneous"]) == 1
            assert int(c_upd["allow_context_ai"]) == 1
            assert abs(float(c_upd["spontaneous_chance"]) - 0.15) < 1e-6
            assert abs(float(c_upd["context_reply_threshold"]) - 0.72) < 1e-6
            assert int(c_upd["context_reply_cooldown_sec"]) == 45

            # 3. Verify GET / PUT / POST /api/tiers + persistence across fresh QuotaManager
            r_get = await client.get("/api/tiers", headers=headers)
            assert r_get.status_code == 200
            assert set(r_get.json()["tiers"].keys()) == {"free", "plus", "pro", "pro10", "max"}

            custom = copy.deepcopy(r_get.json()["tiers"])
            custom["pro"] = {
                "msg_mult": 9,
                "min_5h_msg": 25,
                "art_mult": 7,
                "window_5h_pct": 50,
                "label": "PRO Custom (x9)",
            }
            r_put = await client.put("/api/tiers", json={"tiers": custom}, headers=headers)
            assert r_put.status_code == 200
            assert r_put.json()["tiers"]["pro"]["msg_mult"] == 9

            chat_row = await db.get_chat(cid)
            daily_cap, w5h_cap, art_cap = bot.quotas.compute_user_caps(chat_row, "pro", 0, 0, False)
            assert daily_cap == 90 and w5h_cap == 45 and art_cap == 14

            # Reload from SQLite into a fresh QuotaManager instance
            qm2 = QuotaManager(db, owner_id=settings.owner_id)
            loaded = await qm2.load_tier_specs()
            assert loaded["pro"]["label"] == "PRO Custom (x9)" and loaded["pro"]["msg_mult"] == 9

            # Reset back to defaults
            r_rst = await client.post("/api/tiers/reset", headers=headers)
            assert r_rst.status_code == 200
            assert r_rst.json()["tiers"]["pro"]["msg_mult"] == DEFAULT_TIER_SPECS["pro"]["msg_mult"]
    finally:
        TIER_SPECS.clear()
        TIER_SPECS.update(orig_tiers)
        await db.close()


def test_3_approved_skills_present_in_repo():
    """Verify the 3 curated Skills Forge recipes approved for Slavik are tracked in skills/."""
    root = Path(__file__).resolve().parent.parent / "skills"
    for slug in ("chat_leader_race_gif.md", "cover_text_replacement_ocr.md", "docx_with_image_and_caption.md"):
        fp = root / slug
        assert fp.is_file(), f"Missing approved skill file: {fp}"
        txt = fp.read_text(encoding="utf-8")
        assert "```python" in txt and len(txt) > 300
