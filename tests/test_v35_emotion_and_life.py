import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from slavik_bot import emotion_engine as em, persona, style_coach
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.living_engine import LivingEngine
from slavik_bot.llm import LLMClient
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.shadow_bench.v35 import SCENES, make_case, transcript
from slavik_bot.web_panel import create_app


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "test.db")
    await d.connect()
    try:
        await d.upsert_chat(-35, "Сцена")
        yield d
    finally:
        await d.close()


def step(state=None, a="hold", f="hold", u=0.65, stop=False, mutual=False, p_a=None, p_f=None, **kw):
    pa = u if p_a is None else p_a
    pf = u if p_f is None else p_f
    return em.advance(em.decay(state or {}, 0), (a, f, u, stop, mutual, pa, pf), **kw)


def test_asymmetric_attack_release_override_and_hysteresis():
    # Single strong praise/joy (u=0.65) enters immediately above 0.42.
    initial = step(a="joy", u=0.65, p_a=0.70)
    assert initial["e"]["joy"] == pytest.approx(0.75 * 0.65)
    assert initial["active"] == {"joy": 1}
    # Weak blip (u=0.25) stays below 0.42 (no whiplash).
    assert not step(a="joy", u=0.25, p_a=0.25)["active"]
    # Strong opposite impulse (u>=0.72) switches immediately instead of sticking to joy!
    swapped = step(initial, a="pissed", u=0.80, p_a=0.85)
    assert "pissed" in swapped["active"] and "joy" not in swapped["active"]
    # Mild cooling holds via hysteresis above 0.24 then exits cleanly.
    cool = step(initial, a="joy", u=0.0, p_a=0.0)
    assert cool["e"]["joy"] == pytest.approx(0.68 * 0.75 * 0.65)
    assert "joy" in cool["active"]
    assert not step(cool, a="joy", u=0.0, p_a=0.0)["active"]
    assert em.decay(initial, 35 * 60)["e"]["joy"] == pytest.approx((0.75 * 0.65) / 2)


def test_short_facets_activate_without_emotion_and_dont_flicker():
    # Calm trickster (affect=hold, u=0.25, p_f=0.68) still activates cleanly.
    st = step(a="hold", f="trickster", u=0.25, p_a=0.10, p_f=0.68)
    assert "trickster" in st["active"]
    # Uncertain next turn (f="hold") keeps facet active (no flickering!).
    st2 = step(st, a="hold", f="hold", u=0.10, p_a=0.10, p_f=0.30)
    assert "trickster" in st2["active"]
    snap_hold = em.freeze(st2, "hybrid", 9, base=False)
    assert any(k == "trickster" for k, _ in snap_hold.levels)
    # Explicit base decays short situational facet cleanly so it doesn't bounce back on next hold turn.
    st_base = step(st2, a="hold", f="base", u=0.10, p_a=0.10, p_f=0.80)
    assert "trickster" not in st_base["active"]
    st_after = step(st_base, a="hold", f="hold", u=0.10, p_a=0.10, p_f=0.30)
    assert "trickster" not in st_after["active"]


def test_residue_and_reconciliation():
    assert step(a="pissed", u=0.55)["r"] == 0
    state = step(a="pissed", u=0.66, p_a=0.90)
    assert state["r"] == 0.7
    assert em.decay(state, 28800)["r"] == pytest.approx(0.35)
    settled = step(state, a="settle", u=0.5)
    # Settle keeps residue at 0.455 so it survives a 2-hour pause instead of evaporating in 2 minutes!
    assert settled["r"] == pytest.approx(0.455) and "pissed" not in settled["active"]
    after_2h = em.decay(settled, 7200)
    assert after_2h["r"] >= 0.35
    assert "дистанцию" in em.freeze(after_2h, "hybrid", 8).anchor
    assert em.decay(settled, 28800)["r"] >= 0.20


@pytest.mark.parametrize("facet", ["crush", "rival"])
def test_slow_not_blocked(facet):
    first = step(f=facet, u=0.75, p_f=0.75, history=True)
    assert not first["active"] and first["e"][facet] == pytest.approx(0.65 * 0.20 + 0.35 * 0.75)
    st = {}
    for _ in range(3):
        st = step(st, f=facet, u=0.70, p_f=0.70)
    assert facet in st["active"]
    assert step(st, f=facet, u=0.70, p_f=0.70, history=True) == step(st, f=facet, u=0.70, p_f=0.70)


def answers():
    return dict(
        affect={"probabilities": {"joy": 0.9, "hold": 0.1}},
        facet={"probabilities": {"trickster": 0.9, "hold": 0.1}},
        strength={"score": 2.34},
        restraint={"noul": 0.03},
        romantic_pull={"noul": 0.05},
    )


def test_decision_contract_sfw_romantic_and_restraint():
    q = em.questions(False)
    assert len(q) == 6 and len(em.questions(True)) == 7
    assert "lust" not in q["affect"]["criteria"] and "lust_pull" not in q
    assert "romantic_pull" in q
    assert "рабочая задача" in q["restraint"]["criteria"]["false"]
    signal = em.parse_answers(answers(), False)
    assert signal[2] == pytest.approx(2.34 / 3)
    state = em.advance(em.decay({}, 0), signal)
    snap = em.freeze(state, "hybrid", 7)
    assert len(snap.levels) == 2
    assert snap.anchor.startswith("Сейчас ты с собеседником:")
    assert not em.freeze(state, "coach", 7).anchor
    # Stop clears joy, excited and playful facets so joy doesn't bounce back after crisis!
    stopped = em.advance(state, ("hold", "base", 0.7, True, False, 0.2, 0.2))
    assert "joy" not in stopped["e"] and "trickster" not in stopped["e"]
    assert em.freeze(state, "hybrid", 7, ["trickster"], stop=True).stop
    # SFW crush requires romantic_pull >= 0.55.
    crush_low = dict(answers(), facet={"probabilities": {"crush": 0.85, "hold": 0.15}}, romantic_pull={"noul": 0.2})
    assert em.parse_answers(crush_low, False)[1] == "hold"
    with pytest.raises(ValueError):
        em.parse_answers(dict(answers(), strength={"score": float("nan")}), False)


def test_pins_preserved_over_residue_and_tired_real():
    state = step(a="pissed", u=0.8)
    # Explicit owner pin survives residue & stays intact (including tired_real label/guide).
    assert em.freeze(state, "hybrid", 7, ["flirty"]).levels == (("flirty", 2),)
    assert em.validate_v35_pins("tired_real+tsundere", -35) == ["tired_real", "tsundere"]
    assert "ночной честный" in em.freeze(em.decay({}, 0), "hybrid", 7, ["tired_real"]).coach
    for raw in ("crush+rival", "pissed+flirty", "cool_cocky+flirty+trickster"):
        with pytest.raises(ValueError):
            em.validate_v35_pins(raw, -35)


@pytest.mark.asyncio
async def test_projected_lore_aliases_and_rollback(db):
    assert db.v35_mode == "off"
    stock = next(r for r in persona.SELF_LORE if r["slug"] == "self_home")
    stock_age = next(r for r in persona.SELF_LORE if r["slug"] == "self_age")
    await db.upsert_lore(**stock)
    await db.upsert_lore(**stock_age)
    assert (await db.get_lore("self_home"))["content"] == stock["content"]
    await db.set_setting("slavik_v35_mode", "hybrid")
    assert "комнату" in (await db.get_lore("self_home"))["content"]
    assert (await db.get_lore("self_home", raw=True))["content"] == stock["content"]
    # Restored aliases for "ты живой / ты человек / откуда ты / фриланс"
    assert await db.search_lore("ты живой", kind="self")
    assert await db.search_lore("откуда ты", kind="self")
    assert await db.search_lore("фриланс", kind="self")
    assert not await db.search_lore("фриланс", kind="self", raw=True)
    await db.upsert_lore(**dict(stock, content="ручная правка"))
    assert (await db.get_lore("self_home"))["content"] == "ручная правка"
    await db.set_setting("slavik_v35_mode", "off")
    assert not await db.get_lore("self_work")
    assert persona.self_core_for(db) == persona.SLAVIK_SELF_CORE


def test_core_style_and_cache():
    core = persona.SLAVIK_SELF_CORE_V35
    for s in ("22 года", "съёмная комната", "подработки", "скептик", "сюжеты", "никогда не биография целиком", "сторителлинг", "байки", "анекдоты"):
        assert s.lower() in core.lower()
    assert "сторителлинг" in persona.SLAVIK_DEEP_PROMPT.lower()
    assert "байку" in style_coach.CONSULT_ONLY_VOICE_ANCHOR.lower()
    assert "анекдот" in style_coach.CONSULT_ONLY_VOICE_ANCHOR.lower()
    by_id = {p["id"]: p for p in persona.DEFAULT_PERSONAS}
    assert "slavik_wise" in by_id
    wise_p = by_id["slavik_wise"]
    assert "мудрый славон" in wise_p["name"].lower()
    assert wise_p["id"] not in persona.NSFW_ONLY_PERSONA_IDS
    wise_sys = persona.build_static_system_prompt(wise_p, {"allow_stickers": 1, "allow_nsfw": 0}, [])
    assert persona.SLAVIK_DEEP_PROMPT.strip() in wise_sys
    assert "мудрый славон" in wise_sys.lower() and "нуар" in wise_sys.lower()
    from slavik_bot import personality_facets as pf
    assert pf.normalize_facet_list("меланхолия+мудрый") == ["melancholy", "philosophical"]
    assert pf.validate_v35_pins("меланхолия+философ", -1001, allow_nsfw=False) == ["melancholy", "philosophical"]
    assert "нуар" in pf.EMOTIONS["melancholy"].guide.lower()
    assert "нуар" in pf.FACETS["philosophical"].guide.lower()
    # v38.1.11: slavik_zato persona, polar_night facet, and Z.A.T.O. lore
    assert "slavik_zato" in by_id
    zato_p = by_id["slavik_zato"]
    assert "zato" in zato_p["name"].lower() and zato_p["id"] not in persona.NSFW_ONLY_PERSONA_IDS
    zato_sys = persona.build_static_system_prompt(zato_p, {"allow_stickers": 1, "allow_nsfw": 0}, [])
    assert persona.SLAVIK_DEEP_PROMPT.strip() in zato_sys
    assert "полярной ночи" in zato_sys.lower() and "код и сердце" in zato_sys.lower()
    assert pf.normalize_facet_list("меланхолия+зато") == ["melancholy", "polar_night"]
    assert pf.validate_v35_pins("меланхолия+полярная_ночь", -1001, allow_nsfw=False) == ["melancholy", "polar_night"]
    assert "polar_night" in pf.FACETS and "polar_night" in em.questions(False)["facet"]["criteria"]
    lore_by_slug = {x["slug"]: x for x in persona.DEFAULT_LORE}
    assert "zato_novel" in lore_by_slug
    z_lore = lore_by_slug["zato_novel"]
    for tok in ("воркута-5", "ася шубина", "ира грачевская", "марина каплан", "тося", "я тебя люблю"):
        assert tok in z_lore["content"].lower()
    day = "спокойный ритм · кручу скрипт · Кадр комикса: ищу позу руки · чайник остыл"
    text = style_coach.build_style_coach_context(
        self_core=core, daily_hint_v35=day, affect_card="карточка"
    )
    assert day in text and "карточка" in text
    opts = dict(
        static_sys="канон", dyn_ctx="контекст", recent_msgs=[], sender_name="А", msg_id=2, trigger_text="что?"
    )
    a, b = [assemble_chat_messages(**opts, affect_anchor=k) for k in ("", "эмоция")]
    assert a.prefix_hash == b.prefix_hash and a.dynamic_hash != b.dynamic_hash
    assert b.messages[-1]["content"].endswith("эмоция")


def day_data():
    return dict(
        blocks=[dict(from_hour=h, to_hour=h + 6, activity=f"блок {h}") for h in range(0, 24, 6)],
        events=[dict(hour=9, detail="чай"), dict(hour=22, detail="будущий ужин")],
        arc=dict(goal="комикс", step="ладонь", days=3, hour=11, status="active"),
        vibe="тихо",
        wants=["рисовать"],
    )


@pytest.mark.asyncio
async def test_day_arc_privacy_future_fallback_and_cache(tmp_path, db):
    await db.set_setting("slavik_v35_mode", "coach")
    await db.set_setting("last_dream_self_day", "ЧУЖОЙСЕКРЕТ")
    llm = SimpleNamespace(chat_complete=AsyncMock(return_value=dict(content=json.dumps(day_data()))))
    living = LivingEngine(db, llm, tmp_path, "aux")
    living._today_local = lambda: ("2026-12-24", 10, "четверг")
    a, b = await asyncio.gather(living.get_or_generate_daily_life(), living.get_or_generate_daily_life())
    assert a == b and len(a["blocks"]) == 1 and not a["arc"]
    assert llm.chat_complete.await_count == 1
    assert "будущий" not in str(a) and "ладонь" not in str(a)
    living._today_local = lambda: ("2026-12-25", 15, "пятница")
    v = await living.get_or_generate_daily_life()
    assert v["arc"]["start"] == "2026-12-24"
    assert "ладонь" in living.format_daily_life_hint(v)
    assert "ЧУЖОЙСЕКРЕТ" not in str(llm.chat_complete.await_args_list)
    assert "будущий ужин" in str(llm.chat_complete.await_args_list[-1])
    # Fallback day works cleanly if aux fails.
    living_bad = LivingEngine(db, SimpleNamespace(chat_complete=AsyncMock(side_effect=RuntimeError("boom"))), tmp_path / "fb", "aux")
    living_bad._today_local = lambda: ("2026-12-26", 15, "суббота")
    fb = await living_bad.get_or_generate_daily_life()
    assert fb["schema"] == 2 and fb["vibe"] and fb["blocks"]
    await db.set_setting("slavik_v35_mode", "off")
    assert not living.get_cached_daily_life().get("schema")


def test_day_validation_auto_repair():
    # Minor glitches (4 events, last-day active arc, 1h tail gap) auto-repair instead of dropping the whole day!
    d = day_data()
    d["events"].extend([dict(hour=12, detail="третье"), dict(hour=16, detail="четвёртое")])
    d["blocks"][-1]["to_hour"] = 23
    prior = dict(id="2026-12-22", start="2026-12-22", goal="комикс", days=3, status="active")
    repaired = LivingEngine._validate_day(d, "2026-12-24", prior)
    assert repaired["blocks"][-1]["to_hour"] == 24
    assert len(repaired["events"]) == 3
    assert repaired["arc"]["status"] == "done"
    # Invalid arc length still rejected.
    bad = day_data()
    bad["arc"]["days"] = 9
    with pytest.raises(ValueError):
        LivingEngine._validate_day(bad, "2026-12-24", {})


@pytest.mark.asyncio
async def test_ram_only_empty_state_keyerror_and_panel(db, tmp_path):
    settings = Settings(db_path=db.path, web_panel_token="local-test")
    llm = LLMClient(settings)
    bot = SimpleNamespace(
        started_at=time.time(),
        connected=False,
        authorized=False,
        me=None,
        sandbox=SimpleNamespace(list_sessions=list),
        art=SimpleNamespace(list_jobs=lambda **kw: []),
        living=LivingEngine(db, llm, tmp_path, "aux"),
    )
    app = create_app(settings, db, llm, bot)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
            url = "/api/emotions/-35/4/reset"
            assert (await api.post(url)).status_code == 401
            api.headers["Authorization"] = "Bearer local-test"
            for v, code in [("invalid", 400), ("hybrid", 200)]:
                assert (
                    await api.post("/api/settings", json={"values": {"slavik_v35_mode": v}})
                ).status_code == code
            now = time.time()
            pair = (-35, 4)
            await db.update_chat(-35, allow_nsfw=1)
            state = step(a="lust", f="flirty", u=0.85, p_a=0.85, p_f=0.8, mutual=True)
            assert "lust" in state["active"]
            assert await em.save_state(db, pair, 0, 2, now, 1, "hybrid", state)
            assert pair in db.scene_heat
            row = await (await db.ro_conn.execute("SELECT state_json FROM emotion_state")).fetchone()
            assert "lust" not in row[0]
            assert not await em.save_state(db, pair, 0, 2, now, 1, "hybrid", state)
            assert await em.save_state(db, (-35, 5), 0, 2, now, 1, "hybrid", step(a="joy"))
            data = (await api.get("/api/status")).json()
            assert data["daily_life"]["schema"] == 2
            assert all(c["id"] != "lust" for r in data["active_emotions"] for c in r["cards"])
            assert {r["user_id"] for r in data["active_emotions"]} == {4, 5}
            assert (await api.post(url)).status_code == 200
            assert pair not in db.scene_heat
            # Regression: fresh Appraisal when state_json=='{}' + RAM scene_heat must NOT raise KeyError('e')!
            db.scene_heat[pair] = (1, 0.7, 1)
            rel = asyncio.create_task(asyncio.sleep(0, result=""))
            mock_llm = SimpleNamespace(decision_evaluate=AsyncMock(return_value=dict(answers=dict(answers(), lust_pull={"noul": 0.9}))))
            ap = em.Appraisal(db, mock_llm, await db.get_chat(-35), 4, 99, 1, [], "привет", rel, "")
            snap = await ap.snapshot()
            assert ap.metrics["ready"] is True
            assert snap.levels
            assert [r["user_id"] for r in await em.active_emotions(db)] == [4, 5]
            await db.set_setting("slavik_v35_mode", "off")
            assert not await em.save_state(db, pair, 9, 100, now, 1, "hybrid", state)
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_short_deadline_and_redaction(monkeypatch):
    llm = LLMClient(Settings(opencode_go_api_key="test", openrouter_api_key="test"))
    events = []
    monkeypatch.setattr("slavik_bot.llm.emit_event", lambda *a, **k: events.append(k))

    async def post(url, headers, json, timeout):
        assert timeout <= 1.85
        if json["model"] == "gemini-decision-2":
            assert timeout <= 1.20
            return httpx.Response(503, text="secret")
        assert json["model"] == "gpt-6-luna-decision"
        return httpx.Response(200, json=dict(answers=answers()))

    monkeypatch.setattr(llm._http, "post", post)
    try:
        result = await llm.decision_evaluate(
            "secret",
            em.questions(False),
            model="gemini-decision-2",
            session_key="emotion_v35",
            allow_short_timeout=True,
            redact_telemetry=True,
            allow_nsfw=True,
            timeout=1.85,
        )
        assert result["answers"] == answers()
        assert events and "answers" not in str(events) and "secret" not in str(events)
    finally:
        await llm.close()


@pytest.mark.asyncio
async def test_late_result_does_not_change_turn(db):
    await db.set_setting("slavik_v35_mode", "hybrid")

    async def slow(*args, **kwargs):
        await asyncio.sleep(0.58)
        return dict(answers=answers())

    rel = asyncio.create_task(asyncio.sleep(0, result=""))
    app = em.Appraisal(
        db, SimpleNamespace(decision_evaluate=slow), await db.get_chat(-35), 8, 123, 0, [], "ку", rel, ""
    )
    snap = await app.snapshot()
    assert not snap.anchor
    assert (await app.task).anchor
    assert not snap.anchor and await em.active_emotions(db)


def test_shadow_matrix():
    assert len(SCENES) == 8
    for i in range(8):
        for branch in "ABC":
            case = make_case(i, branch, True)
            assert len(case["chain"]) == len(case["prompts"]) == 3
            case["deliveries"] = [{}, {"messages": [{"text": "реплика"}]}, {"reactions": [{"emoji": "😅"}]}]
            assert all(s in transcript(case) for s in ("пауза", "реплика", "😅"))


@pytest.mark.asyncio
async def test_revoked_scene_and_old_pins(db):
    await db.update_chat(-35, persona_facets="flirty,trickster,pissed")
    with pytest.raises(ValueError):
        await db.set_setting("slavik_v35_mode", "hybrid")
    await db.update_chat(-35, persona_facets="flustered,tsundere", allow_nsfw=1)
    await db.set_setting("slavik_v35_mode", "hybrid")
    st = step(a="lust", u=0.85, p_a=0.85, mutual=True)
    assert "lust" in st["active"]
    assert await em.save_state(db, (-35, 35), 0, 13, time.time(), 1, "hybrid", st)
    await db.update_chat(-35, allow_nsfw=0)
    assert not db.scene_heat
    assert not await em.save_state(db, (-35, 35), 1, 14, time.time(), 1, "hybrid", st)
    assert "lust" not in step(st, stop=True)["e"]
    assert "lust" not in step(st)["active"]
    assert "pissed" not in step(st, a="pissed", u=1, p_a=1)["active"]


def test_no_emotional_roleplay_on_stop():
    a = dict(answers(), restraint={"noul": 0.99})
    impulse = em.parse_answers(a, False)
    assert impulse[3]
    assert "trickster" not in em.advance(em.decay({}, 0), impulse)["active"]
    assert "дерзко" not in style_coach.post_tool_echo_v35("Идея")
    q = dict(
        answers(),
        affect={"probabilities": {"lust": 0.9, "hold": 0.1}},
        lust_pull={"noul": 0.25},
        romantic_pull={"noul": 0.1},
    )
    assert "lust" not in em.advance(em.decay({}, 0), em.parse_answers(q, True))["active"]


def test_cold_start_short_emotion_and_smart_helium_balance():
    # Vivid first-turn praise (u=0.48, prob=0.55) activates flustered at level 1 without flickering on weak noise.
    st_praise = step(a="flustered", u=0.48, p_a=0.55)
    assert "flustered" in st_praise["active"] and em.level(st_praise["e"]["flustered"]) == 1
    assert not step(a="flustered", u=0.30, p_a=0.40)["active"]

    # Smart GLM <-> Helium balance: affect weights + stop/NSFW guards + anti-streak (<=2 Helium, <=4 GLM).
    llm = SimpleNamespace(
        custom_base_url="https://api.example/v1",
        custom_api_key="k",
        custom_models=["gemini-4-helium", "glm-5.3-flash"],
    )
    prim = "opencode-go/glm-5.3-flash"
    hel = "custom/gemini-4-helium"
    # Warm/flustered boosts 0.30 base -> ~0.495 (roll=0.45 picks Helium).
    assert style_coach.pick_style_coach_model(
        prim, llm, helium_model=hel, helium_ratio=0.30, roll=0.45,
        affect_levels=(("flustered", 1),), smart_balance=True,
    ) == hel
    # Sharp/pissed drops 0.30 base -> ~0.105 (roll=0.20 keeps GLM).
    assert style_coach.pick_style_coach_model(
        prim, llm, helium_model=hel, helium_ratio=0.30, roll=0.20,
        affect_levels=(("pissed", 2),), smart_balance=True,
    ) == prim
    # Stop/crisis or NSFW forces GLM even at roll=0.0.
    assert style_coach.pick_style_coach_model(
        prim, llm, helium_model=hel, helium_ratio=0.30, roll=0.0,
        affect_stop=True, smart_balance=True,
    ) == prim
    assert style_coach.pick_style_coach_model(
        prim, llm, helium_model=hel, helium_ratio=0.30, roll=0.0,
        allow_nsfw=True, smart_balance=True,
    ) == prim
    # Anti-streak per chat: 2 Helium in a row forces GLM on the 3rd; 4 GLM in a row forces Helium on the 5th.
    picks = [
        style_coach.pick_style_coach_model(prim, llm, helium_model=hel, helium_ratio=0.30, roll=0.01, chat_id=-77, smart_balance=True)
        for _ in range(3)
    ]
    assert picks == [hel, hel, prim]
    llm2 = SimpleNamespace(
        custom_base_url="https://api.example/v1",
        custom_api_key="k",
        custom_models=["gemini-4-helium"],
    )
    glm_picks = [
        style_coach.pick_style_coach_model(prim, llm2, helium_model=hel, helium_ratio=0.30, roll=0.99, chat_id=-88, smart_balance=True)
        for _ in range(5)
    ]
    assert glm_picks == [prim, prim, prim, prim, hel]


@pytest.mark.asyncio
async def test_style_coach_silent_reco_on_context_ai_only():
    mock_llm = SimpleNamespace(chat_complete=AsyncMock(return_value={"content": "[SILENT_RECO]"}))
    r_ctx = await style_coach.generate_style_coach_hint(
        mock_llm, chat_id=-10, chat_title="Чат", sender_name="Вася",
        trigger_text="и чо как", recent_msgs=[], trigger_kind="context_ai",
    )
    assert r_ctx["ok"] and r_ctx.get("silent_recommend") is True and r_ctx["hint"] == ""
    r_dir = await style_coach.generate_style_coach_hint(
        mock_llm, chat_id=-10, chat_title="Чат", sender_name="Вася",
        trigger_text="славик привет", recent_msgs=[], trigger_kind="direct",
    )
    assert not r_dir.get("silent_recommend")


@pytest.mark.asyncio
async def test_decision1_v2_other_veto_and_saturation_brake(db):
    from slavik_bot.tg_client import SlavikUserbot

    cid = -350099
    await db.upsert_chat(cid, "Группа")
    captured = []

    class _FakeLLM:
        def __init__(self, answers_dict, model="gemini-decision-2"):
            self.answers_dict = answers_dict
            self.model = model

        async def decision_evaluate(self, state, questions, **kw):
            captured.append((kw.get("model"), list(questions.keys()), state))
            return {"answers": self.answers_dict, "model": self.model}

    llm = _FakeLLM({
        "addressed_to_slavik": {"noul": 0.02},
        "other_dialogue_or_target": {"noul": 0.91},
        "should_reply": {"noul": 0.80},
    })
    bot = SlavikUserbot(Settings(db_path=db.path), db, llm)
    bot.me = SimpleNamespace(id=777, username="slavik_bot")
    bot.client = SimpleNamespace()
    chat = {
        "chat_id": cid, "title": "Группа", "enabled": 1, "allow_mentions": 1,
        "allow_context_ai": 1, "context_reply_threshold": 0.68, "context_reply_cooldown_sec": 25,
    }

    def _ev(mid, txt):
        return SimpleNamespace(
            chat_id=cid, id=mid, sender_id=501, is_reply=False, raw_text=txt,
            message=SimpleNamespace(id=mid, media=None, reply_to=None),
            get_sender=AsyncMock(return_value=SimpleNamespace(id=501, first_name="Макс", last_name="", username="max", bot=False)),
        )

    # 1. Explicit 1-on-1 veto (other=0.91) blocks interjection even when should_reply=0.80!
    assert await bot._decide_context_reply(_ev(10, "Это рофл?"), "Это рофл?", chat) is False
    assert captured[-1][0] == "gemini-decision-2"
    assert set(captured[-1][1]) == {"addressed_to_slavik", "other_dialogue_or_target", "should_reply"}

    # 2. Vivid open moment (other=0.04, should_reply=0.66 >= 0.54) passes cleanly!
    bot._last_ctx_decision_ts.clear()
    llm.answers_dict = {
        "addressed_to_slavik": {"noul": 0.03},
        "other_dialogue_or_target": {"noul": 0.04},
        "should_reply": {"noul": 0.66},
    }
    assert await bot._decide_context_reply(_ev(11, "Я въебал два экзамена"), "Я въебал два экзамена", chat) is True

    # 3. Two consecutive ignored autonomous turns trigger progressive saturation brake (>=150s) & inject note!
    now = time.time()
    for tid, mid, age in ((1, 100, 120), (2, 110, 60)):
        await db.conn.execute(
            """INSERT INTO turn_traces(ts, chat_id, user_id, trigger_msg_id, model, steps_json, trigger_kind, final_text, sent_msg_ids_json, suppressed_reason)
               VALUES(?, ?, 501, ?, 'gpt-6.1-terra', '[]', 'context_ai', 'коммент', ?, '')""",
            (now - age, cid, mid, json.dumps([mid + 1])),
        )
        await db.save_message(cid, mid + 1, 777, "Славик", "", mid, "коммент", is_bot=True, ts=now - age)
        await db.save_message(cid, mid + 2, 502, "Петя", "", None, "вообще о другом", is_bot=False, ts=now - age + 10)
    await db.conn.commit()
    note, cnt_10m, ign = await bot._ctx_decision_saturation_note(cid)
    assert cnt_10m == 2 and ign == 2 and "проигнорировал" in note
    # With elapsed_cd = 60s (< 150s saturation brake):
    # (a) when bot spoke in last 3 msgs, Decision-2 still runs to check addressed_to_slavik (with saturation note!),
    #     but uninvited interjection is blocked by interject_in_cooldown (60 < 150)!
    bot._last_ctx_decision_ts[(cid, 0)] = now - 60.0
    assert await bot._decide_context_reply(_ev(120, "Ещё какое-то сообщение в чате"), "Ещё какое-то сообщение в чате", chat) is False
    assert "проигнорировал" in captured[-1][2]
    # (b) once 3 human messages pass without bot, saturation brake short-circuits BEFORE calling Decision-2!
    for off in (121, 122, 123):
        await db.save_message(cid, off, 502, "Петя", "", None, f"разговор {off}", is_bot=False, ts=now - 5)
    bot._last_ctx_decision_ts[(cid, 0)] = now - 60.0
    before_calls = len(captured)
    assert await bot._decide_context_reply(_ev(124, "Продолжают свой разговор"), "Продолжают свой разговор", chat) is False
    assert len(captured) == before_calls


@pytest.mark.asyncio
async def test_sandbox_fetch_file_any_file_content_disposition_and_html_guard(tmp_path, monkeypatch):
    from slavik_bot.tool_domains import sandbox_bridge as sb
    from slavik_bot.netguard import SafeResponse

    ws = tmp_path / "ws"
    ws.mkdir()

    class _DummyBridge(sb.SandboxBridgeMixin):
        def __init__(self):
            self.ctx = SimpleNamespace(
                chat_id=-10,
                is_owner=True,
                chat={"allow_nsfw": 0},
                sandbox=SimpleNamespace(
                    resolve_workspace_path=lambda cid, fn, is_owner=False, for_write=False: ws / fn,
                ),
            )

        def _consume_rpc_budget(self, *a, **kw):
            pass

        def _ws_root(self):
            return ws

        def _sniff_img_bytes(self, data):
            return (False, "")

    bridge = _DummyBridge()
    seen = {}

    async def _fake_safe_get(url, **kw):
        seen.clear()
        seen.update(kw)
        if url.endswith("/html"):
            return SafeResponse(url=url, status_code=200, headers={"content-type": "text/html; charset=utf-8"}, content=b"<html>nope</html>", truncated=False)
        return SafeResponse(
            url=url,
            status_code=200,
            headers={
                "content-type": "application/pdf",
                "content-disposition": "attachment; filename*=UTF-8''report%202026.pdf",
            },
            content=b"%PDF-1.7 test",
            truncated=False,
        )

    monkeypatch.setattr(sb, "safe_get", _fake_safe_get)
    # 1. Downloads arbitrary file via download_file alias with 48MB limit + Content-Disposition filename!
    out = await bridge._sandbox_rpc("download_file", {"url": "https://example.org/dl/123", "referer": "https://example.org/"})
    assert out == "/workspace/report_2026.pdf" or out.endswith("report_2026.pdf") or out.endswith(".pdf")
    assert seen["max_bytes"] == 48 * 1024 * 1024
    assert seen["headers"] == {"Referer": "https://example.org/"}
    assert (ws / out.split("/")[-1]).read_bytes() == b"%PDF-1.7 test"
    # 2. Rejects HTML landing page cleanly with actionable guidance instead of saving garbage .bin!
    with pytest.raises(RuntimeError, match="HTML-страница"):
        await bridge._sandbox_rpc("fetch_file", {"url": "https://example.org/html"})


def test_philosophical_and_melancholy_cards_decision_pairs_and_helium():
    from slavik_bot import personality_facets as pf

    assert "philosophical" in pf.SLAVIK_FACETS and "philosophical" in pf.FACETS
    assert "melancholy" in pf.SLAVIK_FACETS and "melancholy" in pf.EMOTIONS
    assert "philosophical" in em.questions(False)["facet"]["criteria"]
    assert "melancholy" in em.questions(False)["affect"]["criteria"]
    assert pf.normalize_facet_list("философ") == ["philosophical"]
    assert pf.normalize_facet_list("по_душам") == ["philosophical"]
    assert pf.normalize_facet_list("меланхолия") == ["melancholy"]
    assert pf.normalize_facet_list("ностальгия") == ["melancholy"]
    assert em.validate_v35_pins("tired_real+philosophical", -35) == ["tired_real", "philosophical"]
    assert em.validate_v35_pins("меланхолия+философ", -35) == ["melancholy", "philosophical"]
    assert em.validate_v35_pins("меланхолия", -35) == ["melancholy"]

    st = step(a="melancholy", f="philosophical", u=0.58, p_a=0.72, p_f=0.78)
    assert "melancholy" in st["active"] and "philosophical" in st["active"]
    snap = em.freeze(st, "hybrid", 9)
    cards = {k for k, _ in snap.levels}
    assert cards == {"melancholy", "philosophical"}
    assert "пересказ" in snap.coach and "светлой грустью" in snap.coach and snap.anchor

    llm = SimpleNamespace(
        custom_base_url="https://api.example/v1",
        custom_api_key="k",
        custom_models=["gemini-4-helium"],
    )
    for card_id in ("philosophical", "melancholy"):
        assert style_coach.pick_style_coach_model(
            "opencode-go/glm-5.3-flash", llm, helium_model="custom/gemini-4-helium",
            helium_ratio=0.30, roll=0.45, affect_levels=((card_id, 1),), smart_balance=True,
        ) == "custom/gemini-4-helium"
