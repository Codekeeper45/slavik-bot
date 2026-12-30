"""v38.4 tests: adaptive StyleCoach gating & fast model selection, acute emotion anti-support anchor,
anti-support/anti-essay voice anchor, overused-motif fact delivery, and clean memory_reflect prompt."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from slavik_bot import emotion_engine as em
from slavik_bot import memory as mem_mod
from slavik_bot import persona
from slavik_bot import prompt_assembler as pa
from slavik_bot import style_coach as sc
from slavik_bot.config import Settings
from slavik_bot.llm import LLMClient


def test_adaptive_style_coach_mode_gating_and_fast_model_selection():
    assert "adaptive" in sc.VALID_STYLE_COACH_MODES

    # Acute/expressive pure-AI emotion cards wake adaptive coach
    for card in ("pissed", "raw_edge", "cool_cocky", "trickster", "flustered", "melancholy", "philosophical", "polar_night"):
        assert sc.should_run_adaptive_style_coach(
            affect_levels=((card, 1),), affect_stop=False, advisor_mode="none", spark_live=False
        ) is True

    # Routine/neutral/joy-only turns stay at 0ms overhead
    assert sc.should_run_adaptive_style_coach(affect_levels=(), affect_stop=False, advisor_mode="none", spark_live=False) is False
    assert sc.should_run_adaptive_style_coach(affect_levels=(("joy", 1),), affect_stop=False, advisor_mode="none", spark_live=False) is False
    assert sc.should_run_adaptive_style_coach(affect_levels=(("excited", 1),), affect_stop=False, advisor_mode="none", spark_live=False) is False

    # Never competes with crisis stop, Auto-Advisor (`theory`/`world`/`creative`/`intent`), or 18+ `spark_live`
    assert sc.should_run_adaptive_style_coach(affect_levels=(("pissed", 2),), affect_stop=True, advisor_mode="none", spark_live=False) is False
    assert sc.should_run_adaptive_style_coach(affect_levels=(("trickster", 1),), affect_stop=False, advisor_mode="theory", spark_live=False) is False
    assert sc.should_run_adaptive_style_coach(affect_levels=(("raw_edge", 1),), affect_stop=False, advisor_mode="none", spark_live=True) is False

    # Fast model selector upgrades slow configured coach (`qwen3.8-max`) to healthy non-thinking flash model
    llm = LLMClient(Settings(
        custom_llm_base_url="https://api.ikhdev.net/v1",
        custom_llm_api_key="test-key",
        custom_llm_models="qwen3.8-max-0902,deepseek-v4.1-flash-1214,glm-5.3-flash",
        cliproxy_api_key="",
        openai_api_key="",
    ))
    picked = sc.pick_adaptive_fast_coach_model("custom/qwen3.8-max-0902", llm, allow_nsfw=False)
    assert picked == "custom/deepseek-v4.1-flash-1214"

    # If deepseek is degraded/warn, skips to next healthy fast model (`glm-5.3-flash`)
    llm._custom_degraded_models = {"deepseek-v4.1-flash-1214"}
    llm._custom_probe_updated_mono = 1e18
    picked_deg = sc.pick_adaptive_fast_coach_model("custom/qwen3.8-max-0902", llm, allow_nsfw=False)
    assert picked_deg == "custom/glm-5.3-flash"

    # Under NSFW, strict models are skipped even if fast
    picked_nsfw = sc.pick_adaptive_fast_coach_model("custom/qwen3.8-max-0902", llm, allow_nsfw=True)
    assert not picked_nsfw.endswith("glm-5.3-flash")


def test_acute_emotion_anchor_holds_edge_on_tasks_without_truncation():
    st = {
        "e": {"pissed": 0.58, "raw_edge": 0.53},
        "active": {"pissed": 1, "raw_edge": 1},
        "r": 0.7,
        "cooldown": [],
    }
    snap = em.freeze(st, "hybrid", mid=8725, pins=(), stop=False, base=False, mutual=False, adult=False)
    assert "не сваливайся в вежливого оператора поддержки" in snap.anchor
    assert "Вслух ярлык не называй" in snap.anchor


def test_anti_support_anti_essay_voice_anchor_and_clean_reflect_and_prompt_assembler():
    # Voice anchor keeps legacy work requirement AND adds anti-support, anti-essay, and shift_state guidance
    assert "просят решить" in sc.CONSULT_ONLY_VOICE_ANCHOR
    assert "техподдержки" in sc.CONSULT_ONLY_VOICE_ANCHOR
    assert "школьного эссе" in sc.CONSULT_ONLY_VOICE_ANCHOR
    assert "shift_state" in sc.CONSULT_ONLY_VOICE_ANCHOR

    # memory_reflect explicitly forbids bureaucratic disclaimer lessons
    assert "ЗАПРЕТ НА БЮРОКРАТИЧЕСКИЕ ШТАМПЫ" in mem_mod._SYS_REFLECT_EPISODE

    # prompt_assembler removed the corporate dampener line before affect_anchor
    pa_src = Path(pa.__file__).read_text(encoding="utf-8")
    assert "На прикладную задачу отвечай чётко без лишних лекций." not in pa_src

    # persona.py keeps legacy header substrings while adding anti-echo guards + stays under strict 15,600 budget
    dyn_art = persona.build_dynamic_context_block(
        chat={"chat_id": 1, "title": "DM"},
        owner_id=1, owner_username="embro", sender_id=2, sender_name="User", sender_username="u",
        summary_row={}, matched_lore=[],
        active_art_jobs=[{"job_id": "abc123", "user_id": 2, "user_name": "User", "raw_request": "кот", "age_sec": 40, "status": "running"}],
    )
    assert "СЕЙЧАС РИСУЕТСЯ В ЭТОМ ЧАТЕ" in dyn_art
    assert "не озвучивай служебными словами" in dyn_art

    base_nsfw = persona.build_static_system_prompt(
        persona.DEFAULT_PERSONAS[0], {"chat_id": 1, "allow_nsfw": 1, "allow_stickers": 1}, []
    )
    assert len(base_nsfw) < 15_600
