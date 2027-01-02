"""State shared by the seven stages of one background art job."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from .art_spec import ArtBrief, ParentArtState
from .art_base import ArtJob, ArtRenderService, TelegramClient


@dataclass(slots=True, repr=False, eq=False, kw_only=True)
class ArtRun:
    """Keep requests and image bytes out of repr. Stage outputs stay unset until produced."""

    # _run_job parameters
    job: ArtJob
    client: TelegramClient
    chat: dict[str, Any]
    reply_to_msg_id: int
    direct_prompt: str
    participant_names: list[str]
    include_sender_avatar: bool
    ref_msg_ids: list[int]
    ref_media_ids: list[int]
    ref_urls: Optional[list[str]] = None
    extra_ref_paths: list[Path]
    use_prompt_master: bool
    as_sticker: bool = False
    sticker_emoji: str = "😎"
    thread_id: int = 0
    ref_notes: str = ""
    edit_mode: bool = False
    no_refs: bool = False
    aspect_ratio: str = ""
    inputs: Optional[list[dict]] = None
    pack: str = "auto"
    size: str = ""
    edit_box: Optional[Sequence[float]] = None
    mask_path: str = ""
    album: Any = None
    album_slot: int = -1
    ref_msg_pairs: Optional[list[tuple[int, int]]] = None
    ref_msg_chat_map: Optional[dict[int, int]] = None
    participant_chat_id: int = 0
    allowed_ref_chat_ids: Optional[list[int]] = None
    effective_allow_nsfw: Optional[bool] = None
    render_service: Optional[ArtRenderService] = None

    art_brief: ArtBrief | None = None
    parent_state: ParentArtState | None = None
    attempts: list[dict] = field(default_factory=list)
    diff_metrics: dict | None = None
    delivered: str = "first"  # which version goes out: first | repair | composite | clarification
    moderation_say: str = ""  # optional honest message chosen by Slavik after a provider moderation refusal

    # Setup
    album_note: str = field(init=False)
    t0: float = field(init=False)
    allow_nsfw: bool = field(init=False)
    _ref_cmap: dict[int, int] = field(init=False)
    _allowed_rcids: list[int] = field(init=False)
    me_uid: int = field(init=False)
    concepts_task: Optional[asyncio.Task] = field(init=False)
    creative_meta: dict[str, Any] = field(init=False)

    # References and brief
    ref_notes_clean: str = field(init=False)
    img_model: str = field(init=False)
    ref_images: list[tuple[bytes, str]] = field(init=False)
    ref_labels: list[str] = field(init=False)
    gen_ref_labels: list[str] = field(init=False)
    ref_entries: list[dict[str, Any]] = field(init=False)
    slots: list[int] = field(init=False)
    ref_sources: list[str] = field(init=False)
    gaps: str = field(init=False)
    gaps_en: str = field(init=False)
    all_pnames: list[str] = field(init=False)
    unresolved_people: list[str] = field(init=False)
    job_avatar_people: list[str] = field(init=False)
    expected_people_all: list[str] = field(init=False)
    order_ctx: str = field(init=False)
    plan: dict[str, Any] = field(init=False)
    cropped_slots: list[int] = field(init=False)
    prompt: str = field(init=False)
    scene_prompt: str = field(init=False)

    # Generation prompt
    plan_checklist: list[str] = field(init=False)
    gen_ref_indexed: list[str] = field(init=False)
    in_place_ref_labels: list[str] = field(init=False)

    # Render
    eff_aspect_ratio: str = field(init=False)
    gen_meta: dict[str, Any] = field(init=False)
    mask_data: Optional[bytes] = field(init=False)
    img_bytes: bytes = field(init=False)
    mime: str = field(init=False)
    draft_entries: list[dict[str, Any]] = field(init=False)

    # Review and repair
    slavik_words: str = field(init=False)
    review_calls: list[dict[str, Any]] = field(default_factory=list)
    qa_on: bool = field(init=False)
    vis_model: str = field(init=False)
    _qa_kw: dict[str, Any] = field(init=False)

    # Caption and delivery
    st_webp: bytes = field(init=False)
    sent_id: int = field(init=False)
    refs_str: str = field(init=False)
    mtype_saved: str = field(init=False)
    mdesc_saved: str = field(init=False)
    receipt: dict[str, Any] = field(init=False)
