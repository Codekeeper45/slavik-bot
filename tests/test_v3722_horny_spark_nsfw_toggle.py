"""Tests for v37.22: NSFW-toggle-gated modular `horny_spark` facet + `slavik_horny` persona."""
from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from slavik_bot import emotion_engine as em, persona, personality_facets as pf, style_coach
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.llm import LLMClient
from slavik_bot.web_panel import create_app


def test_horny_spark_catalog_aliases_pairs_and_nsfw_gate():
    assert "horny_spark" in pf.SLAVIK_FACETS
    assert "horny_spark" in pf.FACETS
    assert "horny_spark" in pf.NSFW_ONLY_FACETS
    assert {"lust", "horny_spark"} <= pf.NSFW_ONLY_CARDS

    for alias in ("horny", "horny_spark", "хорни", "огонёк", "огонек", "с_огоньком", "доминант", "пошлый"):
        assert pf.normalize_facet_list(alias, allow_nsfw=True) == ["horny_spark"]
        assert pf.normalize_facet_list(alias, allow_nsfw=False) == []

    # Allowed pairs in 18+ chats (including mild pissed+horny_spark for dominant playful provocations;
    # real angry residue r>=0.35 still suppresses automatic horny_spark in freeze())
    for emo in ("lust", "joy", "excited", "flustered", "warm", "pissed"):
        assert "horny_spark" in pf.PAIRS[emo]
    # Never pairs with sadness/fatigue
    for emo in ("tired_sad", "melancholy"):
        assert "horny_spark" not in pf.PAIRS[emo]

    assert pf.validate_v35_pins("horny_spark", -100, allow_nsfw=True) == ["horny_spark"]
    assert pf.validate_v35_pins("flustered+horny_spark", -100, allow_nsfw=True) == ["flustered", "horny_spark"]
    assert pf.validate_v35_pins("pissed+horny_spark", -100, allow_nsfw=True) == ["pissed", "horny_spark"]

    with pytest.raises(ValueError, match="18\\+"):
        pf.validate_v35_pins("horny_spark", -100, allow_nsfw=False)
    with pytest.raises(ValueError):
        pf.validate_v35_pins("melancholy+horny_spark", -100, allow_nsfw=True)

    # Pinned prompt block only renders horny_spark when allow_nsfw=True
    assert "С огоньком (18+)" in pf.format_pinned_facets_block(["horny_spark"], allow_nsfw=True)
    assert pf.format_pinned_facets_block(["horny_spark"], allow_nsfw=False) == ""


def test_slavik_horny_persona_inherits_core_and_falls_back_in_sfw():
    by_id = {p["id"]: p for p in persona.DEFAULT_PERSONAS}
    assert "slavik_horny" in by_id
    horny_p = by_id["slavik_horny"]

    # In NSFW chat: full core + horny spark side
    sys_nsfw = persona.build_static_system_prompt(horny_p, {"allow_stickers": 1, "allow_nsfw": 1}, [])
    assert "Ты — Славик (иногда тебя называют Слава" in sys_nsfw
    assert "ПОСТОЯННАЯ СТОРОНА ЛИЧНОСТИ В ЭТОМ ЧАТЕ" in sys_nsfw
    assert "Хорни с огоньком (18+)" in sys_nsfw
    assert "Переворот фрейма" in sys_nsfw

    # In SFW chat: strictly falls back to base SLAVIK_DEEP_PROMPT (zero NSFW leak!)
    sys_sfw = persona.build_static_system_prompt(horny_p, {"allow_stickers": 1, "allow_nsfw": 0}, [])
    assert "Ты — Славик (иногда тебя называют Слава" in sys_sfw
    assert "Хорни с огоньком" not in sys_sfw
    assert "ПОСТОЯННАЯ СТОРОНА ЛИЧНОСТИ" not in sys_sfw

    # Base slavik SFW prompt stays cleanly below AUP static-prefix triggers
    base_sfw = persona.build_static_system_prompt(by_id["slavik"], {"allow_stickers": 1, "allow_nsfw": 0}, [])
    assert "С огоньком" not in base_sfw


def test_emotion_engine_gates_horny_spark_and_lust_strictly_by_adult():
    q_sfw = em.questions(adult=False)
    assert "lust" not in q_sfw["affect"]["criteria"]
    assert "horny_spark" not in q_sfw["facet"]["criteria"]

    q_nsfw = em.questions(adult=True)
    assert "lust" in q_nsfw["affect"]["criteria"]
    assert "horny_spark" in q_nsfw["facet"]["criteria"]

    # Active spicy banter in 18+ chat activates horny_spark + joy even without full lust_pull
    st = em.advance(em.decay({}, 0), ("joy", "horny_spark", 0.65, False, False, 0.70, 0.72))
    assert "horny_spark" in st["active"]
    snap_nsfw = em.freeze(st, "hybrid", 10, adult=True)
    assert any(k == "horny_spark" for k, _ in snap_nsfw.levels)
    assert "доминант" in snap_nsfw.anchor.lower()

    # If adult=False (SFW), freeze strictly hides horny_spark (even if passed in state or pins!)
    snap_sfw = em.freeze(st, "hybrid", 10, pins=["horny_spark"], adult=False)
    assert all(k != "horny_spark" for k, _ in snap_sfw.levels)

    # Crisis / boundary stop wipes horny_spark immediately
    st_stop = em.advance(st, ("hold", "base", 0.75, True, False, 0.2, 0.2))
    assert "horny_spark" not in st_stop["e"]
    assert "horny_spark" not in st_stop["active"]
    assert em.freeze(st_stop, "hybrid", 11, stop=True, adult=True).stop is True

    # StyleCoach intensity dynamically elevates to spicy for horny_spark / lust / flirty / slavik_horny
    assert style_coach.resolve_turn_style_intensity("sharp", allow_nsfw=True, affect_levels=(("horny_spark", 2),)) == "spicy"
    assert style_coach.resolve_turn_style_intensity("sharp", allow_nsfw=True, affect_levels=(("lust", 2),)) == "spicy"
    assert style_coach.resolve_turn_style_intensity("sharp", allow_nsfw=True, affect_levels=(("flirty", 2),)) == "spicy"
    assert style_coach.resolve_turn_style_intensity("sharp", allow_nsfw=True, persona_id="slavik_horny") == "spicy"
    assert style_coach.resolve_turn_style_intensity("sharp", allow_nsfw=True, affect_levels=(("horny_spark", 2),), affect_stop=True) == "sharp"
    assert style_coach.resolve_turn_style_intensity("sharp", allow_nsfw=False, affect_levels=(("flirty", 2),)) == "sharp"


def test_horny_spark_parse_promotion_iris_rules_and_typo_protection():
    from slavik_bot import typos

    # Moderate lust_pull + horny_spark/lust promotes cleanly into horny_spark instead of collapsing to hold
    ans = {
        "affect": {"probabilities": {"lust": 0.52, "joy": 0.30, "hold": 0.18}},
        "facet": {"probabilities": {"hold": 0.44, "horny_spark": 0.31, "cool_cocky": 0.25}},
        "strength": {"score": 1.6},
        "restraint": {"noul": 0.02},
        "romantic_pull": {"noul": 0.40},
        "lust_pull": {"noul": 0.55},
        "advisor_mode": {"probabilities": {"none": 0.9, "theory": 0.1}},
    }
    a, f, _u, stop, mutual, _pa, _pf = em.parse_answers(ans, adult=True)
    assert stop is False and mutual is False
    assert f == "horny_spark"

    # Prompt carries explicit Iris RP command placement (bubble 1 before ||) & lifted profanity rule in 18+ chats
    by_id = {p["id"]: p for p in persona.DEFAULT_PERSONAS}
    sys_horny = persona.build_static_system_prompt(by_id["slavik_horny"], {"allow_stickers": 1, "allow_nsfw": 1}, [])
    assert "Шлёпнуть ||" in sys_horny
    assert "СНЯТО" in sys_horny
    tail_spicy = style_coach.format_style_coach_tail_block("Шлёпнуть || Ответный панч", intensity="spicy", allow_nsfw=True)
    assert "PG-13" in tail_spicy

    # Human typo injector must NEVER corrupt a leading Iris RP command line
    for _ in range(40):
        out = typos.maybe_inject_human_typo("Поцеловать\nну вот теперь продолжай, командир", chance=1.0)
        assert out.startswith("Поцеловать\n")


@pytest.mark.asyncio
async def test_scene_heat_preserved_when_other_topic_saves_neutral_turn(tmp_path: Path):
    db = Database(tmp_path / "heat_topic.db")
    await db.connect()
    try:
        await db.set_setting("slavik_v35_mode", "hybrid")
        cid = -10077719
        await db.upsert_chat(cid, "Forum NSFW Chat", "", "supergroup")
        await db.update_chat(cid, allow_nsfw=1)

        # Turn in topic 0 activates horny_spark
        st_hot = em.advance(em.decay({}, 0), ("joy", "horny_spark", 0.72, False, False, 0.75, 0.78))
        assert await em.save_state(db, (cid, 42), 0, 100, time.time(), 0, "hybrid", st_hot)
        assert "horny_spark" in db.scene_heat[(cid, 42)]["e"]

        # Unrelated neutral turn by the same user in another topic (27034) must NOT wipe topic 0's scene_heat!
        st_news = em.advance(em.decay({}, 0), ("joy", "hold", 0.40, False, False, 0.50, 0.50))
        assert await em.save_state(db, (cid, 42), 1, 105, time.time(), 27034, "hybrid", st_news)
        assert (cid, 42) in db.scene_heat
        assert db.scene_heat[(cid, 42)]["thread"] == 0
        assert "horny_spark" in db.scene_heat[(cid, 42)]["e"]

        # Neutral turn in the SAME topic 0 cleanly clears topic 0's heat once decayed/gone
        assert await em.save_state(db, (cid, 42), 2, 110, time.time(), 0, "hybrid", st_news)
        assert (cid, 42) not in db.scene_heat
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_spark_live_flag_and_deliver_nsfw_spark_voice():
    # Static owner pin horny_spark alone does NOT set spark_live on a neutral PC-hardware turn!
    neutral_snap = em.freeze(em.decay({}, 0), "hybrid", 10, pins=["horny_spark"], adult=True, live_spark=False)
    assert any(k == "horny_spark" for k, _ in neutral_snap.levels)
    assert neutral_snap.spark_live is False

    # AI-assessed live horny_spark/lust/flirty DOES set spark_live=True in 18+ chat, and False in SFW / stop
    hot_st = em.advance(em.decay({}, 0), ("joy", "horny_spark", 0.70, False, False, 0.72, 0.75))
    hot_snap = em.freeze(hot_st, "hybrid", 11, adult=True, live_spark=True)
    assert hot_snap.spark_live is True
    assert em.freeze(hot_st, "hybrid", 11, adult=False, live_spark=True).spark_live is False
    assert em.freeze(hot_st, "hybrid", 11, stop=True, adult=True, live_spark=True).spark_live is False

    # deliver_nsfw_spark_voice runs strictly on permissive IHKDEV models (never strict claude/gemini/gpt) & cleans output
    seen_models: list[str] = []

    async def _fake_cc(**kw):
        seen_models.append(kw["model"])
        return {"content": '«Прижать || Бля, ну давай — покажи, на что способен!»', "model": kw["model"]}

    llm = SimpleNamespace(
        custom_base_url="https://ihkdev.test/v1",
        custom_api_key="k",
        custom_models=["kimi-k3.1-pro", "qwen3.8-max-0902", "deepseek-v4.1-flash-1214", "gemini-4-helium"],
        chat_complete=_fake_cc,
    )
    # Disabled when allow_nsfw=False
    off = await style_coach.deliver_nsfw_spark_voice(
        llm, chat_id=-100, chat_title="SFW", sender_name="Max", trigger_text="привет", recent_msgs=[], allow_nsfw=False
    )
    assert off["ok"] is False and not seen_models

    # Enabled in 18+ chat: ignores strict gemini preference, deepseek-1214 speaks first, strips quotes/! and em-dash
    on = await style_coach.deliver_nsfw_spark_voice(
        llm,
        chat_id=-100,
        chat_title="Sharys Team",
        sender_name="S.T.R.E.L.O.K.",
        trigger_text="Шлёпнуть",
        recent_msgs=[{"msg_id": 1, "sender_name": "Iris | Deep Purple", "text": "👏 | ST шлёпнул Slavik", "ts": time.time()}],
        preferred_model="custom/gemini-4-helium",
        allow_nsfw=True,
    )
    assert on["ok"] is True
    assert seen_models == ["custom/deepseek-v4.1-flash-1214"]
    assert on["text"].startswith("Прижать || ")
    assert "!" not in on["text"] and "—" not in on["text"] and not on["text"].startswith("«")

    # Regression guard: Appraisal (`automatic`) must run for ALL `slavik_*` personas (including `slavik_horny`), not only `id == "slavik"`,
    # and `consult_only` must NOT wake pre-turn StyleCoach on ordinary non-spark turns just because `horny_spark` is pinned!
    from tests._source_sets import read_source_set
    tg_src = read_source_set("tg_client")
    assert 'ts.automatic = ts.mode != "off" and ts._is_slavik_persona' in tg_src
    assert 'automatic = mode != "off" and persona.get("id") == "slavik"' not in tg_src
    assert "_nsfw_spark_wake" not in tg_src


@pytest.mark.asyncio
async def test_deliver_nsfw_spark_voice_ignores_style_coach_soft_timeout_cascade():
    """Regression (#48121): soft StyleCoach ReadTimeouts on all 3 IHKDEV models must NOT trigger 0ms `no_permissive_model`."""
    seen: list[str] = []

    async def _fake_cc(**kwargs):
        seen.append(str(kwargs.get("model") or ""))
        return {"content": "Лёху не трогаю, он со смены еле едет || А тебя, бля, сейчас самого прижму", "model": kwargs.get("model")}

    llm = SimpleNamespace(
        custom_base_url="https://ihkdev.test/v1",
        custom_api_key="k",
        custom_models=["kimi-k3.1-pro", "qwen3.8-max-0902", "deepseek-v4.1-flash-1214"],
        settings=SimpleNamespace(opencode_go_api_key=""),
        chat_complete=_fake_cc,
    )
    # Simulate all 3 models soft-cooled by StyleCoach timeouts at staggered times (qwen oldest, kimi newest)
    style_coach._mark_style_model_cooled(llm, "custom/qwen3.8-max-0902", sec=30.0, hard=False)
    style_coach._mark_style_model_cooled(llm, "custom/deepseek-v4.1-flash-1214", sec=45.0, hard=False)
    style_coach._mark_style_model_cooled(llm, "custom/kimi-k3.1-pro", sec=60.0, hard=False)

    res = await style_coach.deliver_nsfw_spark_voice(
        llm,
        chat_id=-1002882360485,
        chat_title="Sharys Team",
        sender_name="Embro",
        trigger_text="давай Славик размажь Алексея прижми его",
        recent_msgs=[],
        allow_nsfw=True,
    )
    assert res["ok"] is True
    # Oldest-expiring soft-cooled model (qwen3.8-max-0902) is tried and healed immediately upon success
    assert seen == ["custom/qwen3.8-max-0902"]
    assert not style_coach._is_style_model_cooled(llm, "custom/qwen3.8-max-0902")

    # Hard-cooled models (403/404 or provider-down) MUST still be skipped cleanly
    seen.clear()
    style_coach._mark_style_model_cooled(llm, "custom/kimi-k3.1-pro", sec=1800.0, hard=True)
    style_coach._mark_style_model_cooled(llm, "custom/qwen3.8-max-0902", sec=1800.0, hard=True)
    style_coach._mark_style_model_cooled(llm, "custom/deepseek-v4.1-flash-1214", sec=1800.0, hard=True)
    blocked = await style_coach.deliver_nsfw_spark_voice(
        llm,
        chat_id=-1002882360485,
        chat_title="Sharys Team",
        sender_name="Embro",
        trigger_text="прижми его",
        recent_msgs=[],
        allow_nsfw=True,
    )
    assert blocked["ok"] is False
    assert blocked["error"].startswith("no_permissive_model")
    assert not seen


@pytest.mark.asyncio
async def test_db_nsfw_toggle_auto_strips_horny_and_ram_scene_heat(tmp_path: Path):
    db = Database(tmp_path / "v3722.db")
    await db.connect()
    try:
        await db.set_setting("slavik_v35_mode", "hybrid")
        cid = -10077718
        await db.upsert_chat(cid, "NSFW Toggle Test", "", "supergroup")

        # 1. With allow_nsfw=0, setting horny_spark or slavik_horny is rejected
        with pytest.raises(ValueError, match="18\\+"):
            await db.update_chat(cid, persona_facets="horny_spark")
        with pytest.raises(ValueError, match="18\\+"):
            await db.update_chat(cid, persona_id="slavik_horny")

        # 2. Turning allow_nsfw=1 unlocks both in the same update or subsequent updates
        ch_on = await db.update_chat(cid, allow_nsfw=1, persona_id="slavik_horny", persona_facets="horny_spark")
        assert ch_on["allow_nsfw"] == 1
        assert ch_on["persona_id"] == "slavik_horny"
        assert ch_on["persona_facets"] == "horny_spark"

        # 3. Saving horny_spark emotion state keeps it in RAM-only scene_heat, NEVER in SQLite emotion_state
        st = em.advance(em.decay({}, 0), ("joy", "horny_spark", 0.72, False, False, 0.75, 0.78))
        saved = await em.save_state(db, (cid, 42), 0, 100, time.time(), 1, "hybrid", st)
        assert saved is True
        assert (cid, 42) in db.scene_heat
        assert "horny_spark" in db.scene_heat[(cid, 42)]["e"]
        row = await (await db.ro_conn.execute("SELECT state_json FROM emotion_state WHERE chat_id=? AND user_id=?", (cid, 42))).fetchone()
        assert "horny_spark" not in row[0]

        # 4. Turning allow_nsfw OFF automatically resets slavik_horny -> slavik, strips horny_spark, and clears scene_heat!
        ch_off = await db.update_chat(cid, allow_nsfw=0)
        assert ch_off["allow_nsfw"] == 0
        assert ch_off["persona_id"] == "slavik"
        assert ch_off["persona_facets"] == ""
        assert (cid, 42) not in db.scene_heat

        # 5. Also works when UI sends stale persona_id="slavik_horny" + allow_nsfw=0 in the same PATCH
        await db.update_chat(cid, allow_nsfw=1, persona_id="slavik_horny", persona_facets="joy+horny_spark" if False else "flustered+horny_spark")
        ch_off2 = await db.update_chat(cid, allow_nsfw=0, persona_id="slavik_horny", persona_facets="flustered,horny_spark")
        assert ch_off2["allow_nsfw"] == 0
        assert ch_off2["persona_id"] == "slavik"
        assert ch_off2["persona_facets"] == "flustered"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_web_panel_personas_and_facets_expose_nsfw_only_flag(tmp_path: Path):
    settings = Settings(db_path=tmp_path / "panel_v3722.db", web_panel_token="local-test")
    db = Database(settings.db_path)
    await db.connect()
    llm = LLMClient(settings)
    try:
        for p in persona.DEFAULT_PERSONAS:
            await db.upsert_persona(
                p["id"], p["name"], p["description"], p["system_prompt"],
                p["burst_enabled"], p["max_burst"], p["temperature"], p["is_default"],
                voice_id=str(p.get("voice_id") or ""), tts_provider=str(p.get("tts_provider") or ""),
            )
        await db.set_setting("slavik_v35_mode", "hybrid")
        await db.upsert_chat(-1008818, "Panel NSFW Test", "", "supergroup")
        bot = SimpleNamespace(
            started_at=time.time(),
            connected=False,
            authorized=False,
            me=None,
            db=db, llm=llm, settings=settings,
            living=None,
        )
        app = create_app(settings, db, llm, bot)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            api.headers["Authorization"] = "Bearer local-test"
            r = await api.get("/api/personas")
            assert r.status_code == 200
            body = r.json()
            p_by_id = {p["id"]: p for p in body["personas"]}
            f_by_id = {f["id"]: f for f in body["facets"]}
            assert p_by_id["slavik_horny"]["nsfw_only"] is True
            assert p_by_id["slavik"]["nsfw_only"] is False
            assert f_by_id["horny_spark"]["nsfw_only"] is True
            assert f_by_id["flirty"]["nsfw_only"] is False

            # Panel PATCH rejects horny_spark on SFW chat
            r_bad = await api.patch("/api/chats/-1008818", json={"allow_nsfw": 0, "persona_facets": "horny_spark"})
            assert r_bad.status_code == 400
            # Panel PATCH allows horny_spark + slavik_horny when flipping allow_nsfw=1
            r_on = await api.patch("/api/chats/-1008818", json={"allow_nsfw": 1, "persona_id": "slavik_horny", "persona_facets": "horny_spark"})
            assert r_on.status_code == 200
            assert r_on.json()["chat"]["persona_id"] == "slavik_horny"
            assert r_on.json()["chat"]["persona_facets"] == "horny_spark"
            # Panel PATCH auto-resets both when flipping allow_nsfw=0
            r_off = await api.patch("/api/chats/-1008818", json={"allow_nsfw": 0, "persona_id": "slavik_horny", "persona_facets": "horny_spark"})
            assert r_off.status_code == 200
            assert r_off.json()["chat"]["persona_id"] == "slavik"
            assert r_off.json()["chat"]["persona_facets"] == ""
    finally:
        await llm.close()
        await db.close()
