"""v42.2 tests: Embro-inspired open initiative, ordinary & unconventional ideas,
reciprocal storytelling, LivingEngine v35 Groundhog-Day fix, and ts.origins StyleCoach restoration."""
from __future__ import annotations

import ast
import asyncio
import hashlib
import json
import pathlib
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from slavik_bot import emotion_engine, persona, personality_facets, style_coach
from slavik_bot.living_engine import LivingEngine
from slavik_bot.prompt_assembler import assemble_chat_messages
from slavik_bot.tools import TOOL_SCHEMAS
from slavik_bot.turn_recall import run_turn_recall
from slavik_bot.turn_state import TurnState


def test_budgets_and_legacy_invariants_preserved():
    static_sys = persona.build_static_system_prompt(
        persona.DEFAULT_PERSONAS[0],
        {"allow_nsfw": 1, "allow_stickers": 1},
        [],
    )
    assert len(static_sys) <= 15678, f"static_sys budget exceeded: {len(static_sys)} > 15678"

    stickers12 = [
        {"doc_id": i, "alt_emoji": "🔥", "pack_short": f"p{i % 3}", "pack_title": f"Pack {i}"}
        for i in range(1, 13)
    ]
    max12 = persona.build_static_system_prompt(
        persona.DEFAULT_PERSONAS[0],
        {"allow_nsfw": 1, "allow_stickers": 1},
        stickers12,
    )
    assert len(max12) <= 18500, f"max12 budget exceeded: {len(max12)} > 18500"

    schemas_size = len(json.dumps(TOOL_SCHEMAS, ensure_ascii=False))
    assert schemas_size <= 30464, f"TOOL_SCHEMAS budget exceeded: {schemas_size} > 30464"

    # Pinned December SLAVIK_SELF_CORE hash & exact 16-facet catalog count must stay intact.
    assert hashlib.sha256(persona.SLAVIK_SELF_CORE.encode("utf-8")).hexdigest()[:16] == "1003b45ba60a04cd"
    assert len(personality_facets.SLAVIK_FACETS) == 16
    for k, card in (personality_facets.EMOTIONS | personality_facets.FACETS).items():
        if k in personality_facets.SLAVIK_FACETS:
            assert personality_facets.SLAVIK_FACETS[k]["guide"] == card.guide


def test_initiative_ideas_and_storytelling_guidance_across_voice_and_dm():
    # Static deep prompt + live v35 self core + self_ideas lore card
    assert "нестандартные идеи" in persona.SLAVIK_DEEP_PROMPT.lower()
    assert "нестандартные" in persona.SLAVIK_SELF_CORE_V35.lower()
    assert "расскажи что-то своё" in persona.SLAVIK_SELF_CORE_V35.lower()
    assert "self_ideas" in persona.SELF_LORE_V35

    # DM dynamic block encourages initiative, ordinary/unconventional ideas & reciprocal storytelling
    dm_dyn = persona.build_dynamic_context_block(
        chat={"chat_id": 1529155574, "chat_type": "dm", "title": "Embro"},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=1529155574,
        sender_name="Embro",
        sender_username="Embir1",
        summary_row={},
        matched_lore=[],
    )
    assert "ФОРМАТ: ЛИЧНЫЙ ДИАЛОГ 1-НА-1 (ЛС)" in dm_dyn
    assert "нестандартные идеи" in dm_dyn.lower()
    assert "рассказывай что-то в ответ" in dm_dyn.lower()

    grp_dyn = persona.build_dynamic_context_block(
        chat={"chat_id": -1001953788663, "chat_type": "group", "title": "Мафия от Светы"},
        owner_id=1529155574,
        owner_username="Embir1",
        sender_id=1529155574,
        sender_name="Embro",
        sender_username="Embir1",
        summary_row={},
        matched_lore=[],
    )
    assert "ФОРМАТ: ЛИЧНЫЙ ДИАЛОГ 1-НА-1 (ЛС)" not in grp_dyn

    # StyleCoach & Voice Anchor contracts
    anchor_low = style_coach.CONSULT_ONLY_VOICE_ANCHOR.lower()
    for required in ("байку", "анекдот", "шарящим", "[sticker: id]", "просят решить", "техподдержки", "школьного эссе", "shift_state"):
        assert required in anchor_low
    assert "нестандартные идеи" in anchor_low
    assert "рассказывай что-то своё в ответ" in anchor_low
    assert "нестандартн" in style_coach.CHAT_RHYTHM.lower()
    assert "нестандартн" in style_coach.DM_STYLE_COACH_NOTE.lower()
    assert "угадайк" in style_coach.COACH_PRINCIPLES.lower()
    assert "встречный сторителлинг" in style_coach.DEFAULT_STYLE_COACH_PROMPT.lower()

    # Forwarded & context_ai volatile tail framing
    fwd = assemble_chat_messages(
        static_sys="sys",
        dyn_ctx="",
        recent_msgs=[],
        sender_name="Embro",
        msg_id=10,
        trigger_text="[переслано] новость про ИИ",
        forwarded=True,
    )
    fwd_tail = fwd.messages[-1]["content"].lower()
    assert "не ограничивайся сухим переводом или пересказом" in fwd_tail
    assert "нестандартную идею" in fwd_tail

    ctx_ai = assemble_chat_messages(
        static_sys="sys",
        dyn_ctx="",
        recent_msgs=[],
        sender_name="User",
        msg_id=11,
        trigger_text="сегодня делал странного бота",
        trigger_kind="context_ai",
    )
    assert "встречная история" in ctx_ai.messages[-1]["content"].lower()

    # Emotion appraisal director_needed includes ideas, forwarded posts & personal stories
    q_dir = emotion_engine.questions(False)["director_needed"]
    assert "обмен идеями" in q_dir["instructions"].lower()
    assert "пересланный пост" in q_dir["instructions"].lower()
    assert "а что если" in personality_facets.EMOTIONS["excited"].guide.lower()
    assert "а что если" in personality_facets.FACETS["trickster"].guide.lower()


def test_living_v35_wild_idea_curiosity_and_fallback_contract(tmp_path):
    db_stub = SimpleNamespace(v35_mode="hybrid")
    le = LivingEngine(db=db_stub, llm=None, data_dir=tmp_path, aux_model_default="test")

    base_day = {
        "vibe": "бодрый и любопытный",
        "sleep": "лёг в час",
        "wants": ["собрать прототип"],
        "blocks": [
            {"from_hour": 0, "to_hour": 8, "status": "offline", "activity": "сплю", "mood": "тихо"},
            {"from_hour": 8, "to_hour": 16, "status": "online", "activity": "кручу прототип бота", "mood": "азарт"},
            {"from_hour": 16, "to_hour": 24, "status": "online", "activity": "инди-игра и чат", "mood": "живой"},
        ],
        "events": [{"hour": 11, "detail": "поймал ладонью кружку со стола"}],
        "arc": {"goal": "собрать странный скрипт", "days": 3, "hour": 14, "step": "накидал ядро", "status": "active"},
    }
    # Legacy JSON without wild_idea/curiosity still validates cleanly
    legacy = LivingEngine._validate_day(dict(base_day), "2027-01-02", {})
    assert legacy["wild_idea"] == ""
    assert legacy["curiosity"] == ""
    assert "ладонь" in le.format_daily_life_hint(legacy)

    # Enriched JSON with wild_idea & curiosity surfaces in format_daily_life_hint & get_spark_seeds
    enriched_raw = dict(
        base_day,
        wild_idea="Сделать бота-судью, который раздаёт чатерам ачивки как после катки в CS2",
        curiosity="Нашёл инди-игру, где NPC сами торгуются за свои же баги в диалогах",
    )
    enriched = LivingEngine._validate_day(enriched_raw, "2027-01-02", {})
    hint = le.format_daily_life_hint(enriched)
    assert "ладонь" in hint
    assert "идея дня:" in hint
    assert "зацепка дня:" in hint
    assert len(hint) <= 360

    # Non-fallback get_spark_seeds puts wild_idea & curiosity ahead of routine events
    le._visible_day = lambda: enriched
    le._fetch_daily_real_topics = AsyncMock(return_value=[])
    seeds = asyncio.run(le.get_spark_seeds())
    assert seeds[0].startswith("Идея дня:")
    assert seeds[1].startswith("Наблюдение дня:")

    # Fallback day MUST still yield [] (Marinara zero-hallucination spark contract)
    fallback_day = dict(enriched, _is_fallback=True)
    le._visible_day = lambda: fallback_day
    assert asyncio.run(le.get_spark_seeds()) == []


def test_turn_state_no_unassigned_init_false_fields_and_origins_restores_style_coach():
    # Static AST guard: every init=False field on TurnState that is read in turn_*.py MUST be assigned somewhere!
    root = pathlib.Path(__file__).resolve().parents[1] / "slavik_bot"
    ts_tree = ast.parse((root / "turn_state.py").read_text(encoding="utf-8"))
    init_false = {
        node.target.id
        for node in ast.walk(ts_tree)
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.value is not None
        and "init=False" in ast.unparse(node.value)
    }
    assigned, read = set(), set()
    for p in sorted(root.glob("turn_*.py")):
        if p.name == "turn_state.py":
            continue
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "ts":
                if isinstance(node.ctx, ast.Store):
                    assigned.add(node.attr)
                elif isinstance(node.ctx, ast.Load):
                    read.add(node.attr)
    missing = (init_false & read) - assigned
    assert not missing, f"TurnState init=False fields read without assignment: {sorted(missing)}"

    # Runtime regression: run_turn_recall MUST NOT abort on ts.origins when shared_recall is non-empty,
    # and MUST launch StyleCoach when director_needed=True in adaptive mode!
    async def _run():
        s1_res = SimpleNamespace(
            stable_world_block="",
            rendered_dynamic_block="• Embro любит нестандартные идеи [M-1]",
            facts_situations=[{"id": 1, "statement": "Embro любит нестандартные идеи", "authored_at": 1.0, "provenance": "observed"}],
            open_loops=[],
            shown_refs=["M-1"],
            timed_out=False,
            elapsed_ms=20.0,
        )

        async def _get_setting(key, default=""):
            return {
                "chat_model": "gpt-6.1-terra",
                "style_coach_enabled": "1",
                "style_coach_mode": "adaptive",
                "style_coach_model": "custom/deepseek-v4.1-flash-1017",
                "style_coach_intensity": "sharp",
                "style_coach_prompt": "",
                "style_coach_helium_ratio": "0",
                "style_coach_helium_model": "",
            }.get(key, default)

        db = SimpleNamespace(
            get_setting=AsyncMock(side_effect=_get_setting),
            get_message_by_id=AsyncMock(return_value=None),
            ro_conn=None,
        )
        llm = SimpleNamespace(
            chat_complete=AsyncMock(return_value={"content": "Смысл: тест\nПодача: кинь идею"}),
            is_custom_model_degraded=lambda _m: False,
            custom_base_url="http://localhost",
            custom_api_key="k",
            custom_models=["deepseek-v4.1-flash-1017"],
            settings=SimpleNamespace(cliproxy_api_key="k", openai_api_key=""),
            health=None,
        )
        bot = SimpleNamespace(
            db=db,
            llm=llm,
            client=None,
            settings=SimpleNamespace(owner_id=1529155574, default_chat_model="gpt-6.1-terra"),
            memory_engine=SimpleNamespace(recall_system1=AsyncMock(return_value=s1_res)),
            skills_forge=SimpleNamespace(match_approved_custom_skill=lambda _t: ""),
            sandbox=SimpleNamespace(workspace_for=lambda _cid, is_owner=False: pathlib.Path("/nonexistent_ws_v422")),
            ingress_series_facts=lambda *_a, **_kw: [],
            _on_helper_state=lambda *_a, **_kw: None,
        )
        ts = TurnState(
            chat_id=1529155574,
            msg_id=100,
            sender_id=1529155574,
            sender_name="Embro",
            sender_username="Embir1",
            trigger_text="прикинь, я тут крутил агента и вышло странно",
            trigger_kind="direct",
            trigger_reason="dm",
            reply_to_id=None,
            quote_text="",
            chat={"chat_id": 1529155574, "chat_type": "dm", "title": "Embro", "allow_nsfw": 0},
            is_dm=True,
            thread_id=0,
            is_owner=True,
            decision_score=1.0,
            decision_log_id=None,
            repeat_note="",
            forwarded=False,
            message_charge=None,
            event_received_mono=0.0,
            trigger_completed_mono=0.0,
            chat_lock_acquired_mono=0.0,
        )
        ts.turn_id = "t_v422"
        ts.prior = []
        ts.recall_query = ts.trigger_text
        ts._reply_media_cue = ""
        ts._sem_focus_q = ts.trigger_text
        ts.focused_uids = []
        ts.shared_groups = []
        ts.tgt_for_recall = None
        ts.eff_is_owner = True
        ts._visual_focus_note = ""
        ts.recent = [{"msg_id": 100, "sender_id": 1529155574, "sender_name": "Embro", "is_bot": 0, "text": ts.trigger_text, "ts": 1.0}]
        ts.live_direct = False
        ts._art_orig_task = None
        ts._pre_marks = [("start", 0.0)]
        ts._pre_t0 = 0.0
        ts._is_slavik_persona = True
        ts.self_core = persona.SLAVIK_SELF_CORE_V35
        ts.self_lore_hits = []
        ts.lore_hits = []
        ts.tail_hist_lines = []
        ts.live_tail_ids = {100}
        ts.appraisal = SimpleNamespace(
            snapshot=AsyncMock(
                return_value=emotion_engine.TurnAffect(
                    coach="", anchor="", levels=(), stop=False, advisor_mode="none",
                    spark_live=False, director_needed=True, tool_likely=False,
                )
            ),
            metrics={},
        )
        ts._enrichment = asyncio.create_task(asyncio.sleep(0, result={}))
        ts._traces_task = asyncio.create_task(asyncio.sleep(0, result=[]))
        ts.recent_bot_turns = []
        ts.golden_replies = []
        ts._domain_brief = ""
        ts.self_prof = None
        ts.dl = {}
        ts.dl_hint = ""
        ts.automatic = True
        ts.rel_brief = ""
        ts.summary_row = {}
        ts.recent_art_gens = []
        ts.recent_react_rows = []
        ts.meme_hits = []
        ts.vault_items = []
        ts.matched_stickers = []
        ts.matched_gifs = []
        ts.recent_media_note = ""
        ts.sandbox_allowed = False
        ts.extra_reply_targets = {}
        # Deliberately DO NOT set ts.origins to prove run_turn_recall is self-sufficient!
        await run_turn_recall(bot, ts)
        assert ts._sc_bg_task is not None, "StyleCoach task failed to launch (ts.origins regression!)"
        res = await ts._sc_bg_task
        assert res["ok"] is True

    asyncio.run(_run())
