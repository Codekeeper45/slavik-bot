"""Tests for Slavik's conscious self-state switching tool (`shift_state`, v38.1.12)."""
from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from slavik_bot import emotion_engine as em
from slavik_bot.capabilities import CAPABILITY_REGISTRY
from slavik_bot.config import Settings
from slavik_bot.db import Database
from slavik_bot.persona import DEFAULT_PERSONAS, build_static_system_prompt
from slavik_bot.tools import TOOL_SCHEMAS, ToolContext, ToolExecutor


def _make_ctx(
    db: Database,
    *,
    chat_id: int = -100777,
    sender_id: int = 42,
    msg_id: int = 100,
    thread_id: int = 0,
    allow_nsfw: int = 0,
    appraisal_stop: bool = False,
) -> ToolContext:
    return ToolContext(
        client=MagicMock(),
        db=db,
        llm=MagicMock(),
        memory=MagicMock(),
        quotas=MagicMock(),
        sender=MagicMock(),
        art=MagicMock(),
        fish=None,
        sandbox=None,
        settings=Settings(),
        chat={
            "chat_id": chat_id,
            "title": "TestChat",
            "allow_nsfw": allow_nsfw,
            "persona_id": "slavik",
        },
        chat_id=chat_id,
        msg_id=msg_id,
        sender_id=sender_id,
        sender_name="Tester",
        sender_username="tester",
        thread_id=thread_id,
        appraisal_stop=appraisal_stop,
    )


def test_shift_state_schema_capability_and_budgets():
    # Core TOOL_SCHEMAS stays untouched at 56 tools while SHIFT_STATE_SCHEMA is attached stably per Slavik persona turn
    assert len(TOOL_SCHEMAS) == 56
    assert em.SHIFT_STATE_SCHEMA["function"]["name"] == "shift_state"
    total_chars = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert total_chars <= 32500, f"TOOL_SCHEMAS exceeded 32500: {total_chars}"

    max_stickers = [
        {"doc_id": i, "alt_emoji": "😼", "pack_title": "PackTitleLong", "description": "x" * 60}
        for i in range(20)
    ]
    for nsfw in (0, 1):
        sys_p = build_static_system_prompt(
            DEFAULT_PERSONAS[0], {"allow_stickers": 1, "allow_nsfw": nsfw}, max_stickers
        )
        assert len(sys_p) <= 18500, f"static_sys (nsfw={nsfw}) exceeded 18500: {len(sys_p)}"
        assert "shift_state" in sys_p

    spec = CAPABILITY_REGISTRY.get("shift_state")
    assert spec is not None
    assert spec.transports == frozenset({"llm"})
    assert ToolExecutor.is_read_only_call("shift_state", {"action": "inspect"}) is True
    assert ToolExecutor.is_read_only_call("shift_state", {"action": "shift", "emotion": "warm"}) is False


@pytest.mark.asyncio
async def test_shift_state_auto_resolves_prior_conflict_and_updates_ctx(tmp_path: Path):
    db = Database(tmp_path / "shift1.db")
    await db.connect()
    try:
        await db.set_setting("slavik_v35_mode", "hybrid")
        await db.upsert_chat(-100777, title="T", chat_type="supergroup")

        # Seed prior Appraisal pissed + high residue on msg 100
        prior = {"e": {"pissed": 0.85, "raw_edge": 0.72}, "active": {"pissed": 2, "raw_edge": 1}, "r": 0.72, "cooldown": []}
        saved = await em.save_state(db, (-100777, 42), 0, 100, time.time(), 0, "hybrid", prior)
        assert saved is True

        ctx = _make_ctx(db, msg_id=100, allow_nsfw=0)
        ex = ToolExecutor(ctx)
        out, _, ok = await ex.execute_detailed(
            "shift_state",
            {"action": "shift", "emotion": "melancholy", "facet": "polar_night", "level": 2},
        )
        assert ok is True
        assert "melancholy" in out and "polar_night" in out
        assert ctx.affect_override is not None
        lvl_ids = {k for k, _ in ctx.affect_override.levels}
        assert lvl_ids == {"melancholy", "polar_night"}
        assert "pissed" not in lvl_ids
        assert ctx.affect_override.spark_live is False

        # Verify persisted row beat same msg_id=100 with revision=2 and cleared residue/pissed
        insp_out, _, insp_ok = await ex.execute_detailed("shift_state", {"action": "inspect"})
        assert insp_ok is True
        insp = json.loads(insp_out)
        assert {c["id"] for c in insp["active"]} == {"melancholy", "polar_night"}
        assert insp["residue"] == 0.0

        # Late background Appraisal trying old revision=1, msg_id=100 MUST NOT overwrite Slavik's choice
        late_ok = await em.save_state(db, (-100777, 42), 1, 100, time.time(), 0, "hybrid", prior)
        assert late_ok is False
        insp2 = await em.inspect_self_state(db, (-100777, 42), 0, adult=False)
        assert {c["id"] for c in insp2["active"]} == {"melancholy", "polar_night"}
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_shift_state_nsfw_zero_leak_and_ram_only_scene_heat(tmp_path: Path):
    db = Database(tmp_path / "shift_nsfw.db")
    await db.connect()
    try:
        await db.set_setting("slavik_v35_mode", "hybrid")
        await db.upsert_chat(-100888, title="SFW", chat_type="supergroup")

        # SFW chat (allow_nsfw=0): all 18+ cards and personas blocked even if caller passes stale adult=True
        ctx_sfw = _make_ctx(db, chat_id=-100888, msg_id=50, allow_nsfw=1)
        ex_sfw = ToolExecutor(ctx_sfw)
        for bad_args in (
            {"action": "shift", "emotion": "lust"},
            {"action": "shift", "facet": "horny_spark"},
            {"action": "shift", "scene_persona": "slavik_horny"},
        ):
            out, _, ok = await ex_sfw.execute_detailed("shift_state", bad_args)
            assert ok is False
            assert "nsfw_disabled_in_chat" in out
        assert (-100888, 42) not in db.scene_heat
        assert (-100888, 42) not in db.scene_personas

        # Turn allow_nsfw=1 -> horny_spark + slavik_horny succeed, RAM-only, spark_live=True
        await db.update_chat(-100888, allow_nsfw=1)
        ctx_18 = _make_ctx(db, chat_id=-100888, msg_id=51, allow_nsfw=1)
        ex_18 = ToolExecutor(ctx_18)
        out, _, ok = await ex_18.execute_detailed(
            "shift_state",
            {"action": "shift", "facet": "horny_spark", "scene_persona": "slavik_horny", "level": 3},
        )
        assert ok is True
        assert ctx_18.affect_override is not None
        assert ctx_18.affect_override.spark_live is True
        assert (-100888, 42) in db.scene_heat
        assert "horny_spark" in db.scene_heat[(-100888, 42)]["active"]

        # Zero-Leak check: SQLite emotion_state MUST NEVER contain horny_spark or lust
        async with db.ro_conn.execute(
            "SELECT state_json FROM emotion_state WHERE chat_id=? AND user_id=?", (-100888, 42)
        ) as cur:
            row = await cur.fetchone()
        assert row is not None
        assert "horny_spark" not in row["state_json"]
        assert "lust" not in row["state_json"]

        # Turning allow_nsfw back off immediately wipes RAM scene_heat AND NSFW scene_persona
        await db.update_chat(-100888, allow_nsfw=0)
        assert (-100888, 42) not in db.scene_heat
        assert (-100888, 42) not in db.scene_personas
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_shift_state_incompatible_pair_restraint_and_release(tmp_path: Path):
    db = Database(tmp_path / "shift_rules.db")
    await db.connect()
    try:
        await db.set_setting("slavik_v35_mode", "hybrid")
        await db.upsert_chat(-100999, title="Adult", chat_type="supergroup")
        await db.update_chat(-100999, allow_nsfw=1)

        # Incompatible explicit pair returns clean factual error with compatible_facets
        ctx = _make_ctx(db, chat_id=-100999, msg_id=10, allow_nsfw=1)
        ex = ToolExecutor(ctx)
        out, raw_out, ok = await ex.execute_detailed(
            "shift_state", {"action": "shift", "emotion": "pissed", "facet": "crush"}
        )
        assert ok is False
        parsed = json.loads(raw_out)
        assert parsed["error"] == "incompatible_pair"
        assert "raw_edge" in parsed["compatible_facets"]

        # Active restraint brake blocks edgy/18+ shifts but allows gentle states & release
        ctx_stop = _make_ctx(db, chat_id=-100999, msg_id=11, allow_nsfw=1, appraisal_stop=True)
        ex_stop = ToolExecutor(ctx_stop)
        out_b, _, ok_b = await ex_stop.execute_detailed("shift_state", {"action": "shift", "facet": "horny_spark"})
        assert ok_b is False and "restraint_active" in out_b
        out_w, _, ok_w = await ex_stop.execute_detailed(
            "shift_state", {"action": "shift", "emotion": "warm", "facet": "polar_night"}
        )
        assert ok_w is True

        # Activate spark then release -> disables spark_live and clears scene_heat + scene_personas
        ctx2 = _make_ctx(db, chat_id=-100999, msg_id=12, allow_nsfw=1)
        ex2 = ToolExecutor(ctx2)
        _, _, ok_sp = await ex2.execute_detailed(
            "shift_state", {"action": "shift", "facet": "horny_spark", "scene_persona": "slavik_horny"}
        )
        assert ok_sp is True and ctx2.affect_override.spark_live is True
        _, _, ok_rel = await ex2.execute_detailed("shift_state", {"action": "release"})
        assert ok_rel is True
        assert ctx2.affect_override.spark_live is False
        assert (-100999, 42) not in db.scene_heat
        assert (-100999, 42) not in db.scene_personas
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_shift_state_scene_persona_ttl_thread_isolation_and_kv_stability(tmp_path: Path):
    db = Database(tmp_path / "shift_sp.db")
    await db.connect()
    try:
        await db.set_setting("slavik_v35_mode", "hybrid")
        await db.upsert_chat(-100555, title="Zato", chat_type="supergroup")

        static_before = build_static_system_prompt(DEFAULT_PERSONAS[0], {"allow_stickers": 1}, [])
        t0 = 1_700_000_000.0
        res = await em.apply_self_state_shift(
            db, (-100555, 42), 20, 10, action="shift", scene_persona="slavik_zato", adult=False, now=t0
        )
        assert res["ok"] is True
        assert res["scene_persona"]["persona_id"] == "slavik_zato"
        assert "Тихий север" in res["affect"].anchor

        # Visible in same thread before TTL, invisible in different thread, expires after TTL
        assert em.get_active_scene_persona(db, (-100555, 42), 10, adult=False, now=t0 + 600) is not None
        assert em.get_active_scene_persona(db, (-100555, 42), 20, adult=False, now=t0 + 600) is None
        assert em.get_active_scene_persona(db, (-100555, 42), 10, adult=False, now=t0 + em.SCENE_PERSONA_TTL_SEC + 5) is None

        # Static system prompt stays byte-identical (zero KV-cache churn)
        static_after = build_static_system_prompt(DEFAULT_PERSONAS[0], {"allow_stickers": 1}, [])
        assert static_before == static_after
    finally:
        await db.close()


def test_tg_client_spark_passive_tools_and_affect_override_wired():
    src = (Path(__file__).resolve().parent.parent / "slavik_bot" / "tg_client.py").read_text(encoding="utf-8")
    assert "SHIFT_STATE_SCHEMA" in src
    assert '"shift_state", "style_consult"' in src
    assert "not tctx.started_bg_job_ids" in src
    assert "not tctx.used_factual_consult" in src
    assert "_eff_affect = tctx.affect_override or affect" in src
    assert "affect_anchor=_eff_affect.anchor" in src
    assert "affect_card=_eff_affect.coach" in src
