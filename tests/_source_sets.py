"""Combined source-file sets for structural tests across v40.5 strangler-fig waves.

Tests that read facade source text from disk (including negative 'must not contain' checks)
use these helpers so moving methods into flat sibling modules keeps assertions honest.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "slavik_bot"

SOURCE_SETS: dict[str, tuple[str, ...]] = {
    "tg_client": (
        "tg_client.py",
        "tg_base.py",
        "tg_core.py",
        "tg_series.py",
        "tg_media.py",
        "tg_sync.py",
        "tg_reactions.py",
        "tg_gate.py",
        "tg_triggers.py",
        "turn_state.py",
        "turn_prelude.py",
        "turn_gather.py",
        "turn_recall.py",
        "turn_prompt.py",
        "turn_loop.py",
        "turn_delivery.py",
        "turn_epilogue.py",
        "agent_loop.py",
    ),
    "turn": (
        "tg_client.py",
        "turn_state.py",
        "turn_prelude.py",
        "turn_gather.py",
        "turn_recall.py",
        "turn_prompt.py",
        "turn_loop.py",
        "turn_delivery.py",
        "turn_epilogue.py",
        "agent_loop.py",
    ),
    "llm": (
        "llm.py",
        "llm_base.py",
        "llm_core.py",
        "llm_embeddings.py",
        "llm_decisions.py",
        "llm_chat.py",
        "llm_audio_in.py",
        "llm_vision.py",
        "llm_safety.py",
        "llm_images.py",
        "llm_speech.py",
    ),
    "art_pipeline": (
        "art_pipeline.py",
        "art_base.py",
        "art_core.py",
        "art_originals.py",
        "art_references.py",
        "art_director.py",
        "art_qa.py",
        "art_runner.py",
        "art_run_state.py",
        "art_run_stages.py",
        "art_stickers.py",
        "art_sync.py",
        "art_submit.py",
    ),
    "db": (
        "db.py",
        "db_base.py",
        "db_schema.py",
        "db_core.py",
        "db_chats.py",
        "db_messages.py",
        "db_quotas.py",
        "db_stickers.py",
        "db_lore.py",
        "db_solutions.py",
        "db_vault.py",
        "db_art_music.py",
        "db_social.py",
        "db_agenda.py",
        "db_personas.py",
        "db_vectors.py",
        "db_games.py",
        "db_traces.py",
        "db_usage.py",
    ),
}


def read_source_set(group: str) -> str:
    """Concatenate existing module sources for `group` in deterministic order."""
    names = SOURCE_SETS[group]
    parts: list[str] = []
    for name in names:
        path = PKG / name
        if path.is_file():
            parts.append(f"\n# --- {name} ---\n" + path.read_text("utf-8"))
    return "\n".join(parts)
