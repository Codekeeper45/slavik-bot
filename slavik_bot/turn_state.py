"""Typed per-turn state passed across the 7 stages of SlavikUserbot._generate_and_send_reply."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

_PRE_TURN_TASK_ATTRS = (
    "_helium_advisor_task",
    "_sc_bg_task",
    "_s1_bg_task",
    "_vec_warm_task",
    "_art_orig_task",
    "_traces_task",
    "_native_vis_task",
    "_terra_inputs",
    "_enrichment",
)


@dataclass(slots=True, repr=False, eq=False, kw_only=True)
class TurnState:
    """Holds all turn parameters and cross-stage locals. repr=False keeps DM text out of tracebacks."""

    # Turn parameters (22)
    chat: dict[str, Any]
    chat_id: int
    msg_id: int
    sender_id: int
    sender_name: str
    sender_username: str
    trigger_text: str
    is_dm: bool
    reply_to_id: Optional[int] = None
    quote_text: str = ""
    thread_id: int = 0
    is_owner: bool = False
    trigger_kind: str = "direct"
    decision_score: float = 0.0
    decision_log_id: int = 0
    trigger_reason: str = ""
    repeat_note: str = ""
    forwarded: bool = False
    message_charge: Any = None
    event_received_mono: float = 0.0
    trigger_completed_mono: float = 0.0
    chat_lock_acquired_mono: float = 0.0

    # Cross-stage state (set by owning stage; reading earlier raises AttributeError)
    _art_orig_task: Any = field(init=False)
    _domain_brief: Any = field(init=False)
    _eff_primary_now: Any = field(init=False)
    _enrichment: Any = field(init=False)
    _helium_advisor_joined: Any = field(init=False)
    _helium_advisor_mode: Any = field(init=False)
    _helium_advisor_started_t0: Any = field(init=False)
    _helium_advisor_task: Any = field(init=False)
    _is_silent_opt_out: Any = field(init=False)
    _is_slavik_persona: Any = field(init=False)
    _lock_wait_ms: Any = field(init=False)
    _native_vis_task: Any = field(init=False)
    _overused_motifs_turn: Any = field(init=False)
    _pending_brief_str: Any = field(init=False)
    _pre_marks: Any = field(init=False)
    _pre_t0: Any = field(init=False)
    _queue_wait_ms: Any = field(init=False)
    _reply_media_cue: Any = field(init=False)
    _rm: Any = field(init=False)
    _s1_bg_task: Any = field(init=False)
    _sc_bg_task: Any = field(init=False)
    _sc_blocked_ms: Any = field(init=False)
    _sc_chat_override: Any = field(init=False)
    _sc_ctx_chars: Any = field(init=False)
    _sc_delivery_stage: Any = field(init=False)
    _sc_enabled: Any = field(init=False)
    _sc_generated: Any = field(init=False)
    _sc_int: Any = field(init=False)
    _sc_mdl: Any = field(init=False)
    _sc_mode: Any = field(init=False)
    _sc_overlap_ms: Any = field(init=False)
    _sc_prm: Any = field(init=False)
    _sc_started_t0: Any = field(init=False)
    _sem_focus_q: Any = field(init=False)
    _terra_inputs: Any = field(init=False)
    _traces_task: Any = field(init=False)
    _trigger_eval_ms: Any = field(init=False)
    _vec_warm_task: Any = field(init=False)
    _visual_focus_note: Any = field(init=False)
    _voice_anchor_injected: Any = field(init=False)
    affect: Any = field(init=False)
    appraisal: Any = field(init=False)
    art_versions: Any = field(init=False)
    assoc_res: Any = field(init=False)
    automatic: Any = field(init=False)
    base_messages: Any = field(init=False)
    bg_live: Any = field(init=False)
    clean_trig: Any = field(init=False)
    delivery_thread: Any = field(init=False)
    dl: Any = field(init=False)
    dl_hint: Any = field(init=False)
    duplicate_tool_calls: Any = field(init=False)
    dyn_ctx: Any = field(init=False)
    echo_for_turn: Any = field(init=False)
    eff_is_owner: Any = field(init=False)
    effort: Any = field(init=False)
    enrichment_bundle: Any = field(init=False)
    err_txt: Any = field(init=False)
    executor: Any = field(init=False)
    extra_reply_targets: Any = field(init=False)
    final_text: Any = field(init=False)
    first_llm_started_ms: Any = field(init=False)
    focused_uids: Any = field(init=False)
    gather_branch_ms: Any = field(init=False)
    gather_branch_status: Any = field(init=False)
    gather_slow_branches: Any = field(init=False)
    gather_unavailable: Any = field(init=False)
    golden_replies: Any = field(init=False)
    initial_row: Any = field(init=False)
    inline_images: Any = field(init=False)
    inline_media_tags: Any = field(init=False)
    last_effort_chosen: Any = field(init=False)
    live_direct: Any = field(init=False)
    live_tail_ids: Any = field(init=False)
    llm_rounds: Any = field(init=False)
    lore_hits: Any = field(init=False)
    matched_gifs: Any = field(init=False)
    matched_stickers: Any = field(init=False)
    meme_hits: Any = field(init=False)
    meme_q: Any = field(init=False)
    messages: Any = field(init=False)
    mode: Any = field(init=False)
    model: Any = field(init=False)
    ok_tool_names: Any = field(init=False)
    origins: Any = field(init=False)
    persona: Any = field(init=False)
    pre_steps_ms: Any = field(init=False)
    pre_turn_db_only_ms: Any = field(init=False)
    prior: Any = field(init=False)
    python_runs: Any = field(init=False)
    reasoning_parts: Any = field(init=False)
    recall_query: Any = field(init=False)
    recent: Any = field(init=False)
    recent_art_gens: Any = field(init=False)
    recent_bot_turns: Any = field(init=False)
    recent_media_note: Any = field(init=False)
    recent_react_rows: Any = field(init=False)
    rel_brief: Any = field(init=False)
    rel_query: Any = field(init=False)
    reply_anchor: Any = field(init=False)
    reply_block: Any = field(init=False)
    s1_res: Any = field(init=False)
    sandbox_allowed: Any = field(init=False)
    sandbox_boot_ms_total: Any = field(init=False)
    sbx_status: Any = field(init=False)
    self_core: Any = field(init=False)
    self_lore_hits: Any = field(init=False)
    self_prof: Any = field(init=False)
    sender_pacing_ms: Any = field(init=False)
    sent_inline_reaction: Any = field(init=False)
    sent_receipts: Any = field(init=False)
    series_ids: Any = field(init=False)
    series_rows: Any = field(init=False)
    shadow_turn: Any = field(init=False)
    shared_groups: Any = field(init=False)
    skill_block: Any = field(init=False)
    skill_hint: Any = field(init=False)
    stable_world_block: Any = field(init=False)
    static_sys: Any = field(init=False)
    sticker_packs_summary: Any = field(init=False)
    style_coach_block: Any = field(init=False)
    style_coach_echo: Any = field(init=False)
    style_coach_res: Any = field(init=False)
    summary_row: Any = field(init=False)
    suppressed_reason: Any = field(init=False)
    tail_hist_lines: Any = field(init=False)
    tctx: Any = field(init=False)
    temp: Any = field(init=False)
    tgt_for_recall: Any = field(init=False)
    tool_errors_count: Any = field(init=False)
    tool_names: Any = field(init=False)
    total_cat: Any = field(init=False)
    total_ct: Any = field(init=False)
    total_ms: Any = field(init=False)
    total_pt: Any = field(init=False)
    total_rt: Any = field(init=False)
    total_tools_ms: Any = field(init=False)
    trace_steps: Any = field(init=False)
    turn: Any = field(init=False)
    turn_id: Any = field(init=False)
    unlinked_broken_cnt: Any = field(init=False)
    used_model: Any = field(init=False)
    vault_items: Any = field(init=False)
    vid: Any = field(init=False)
    voice_sources: Any = field(init=False)
    win_meta: Any = field(init=False)

    def cancel_pre_turn_tasks(self) -> None:
        """Cancel all pending pre-turn background tasks cleanly in one place (Bug #9)."""
        for attr in _PRE_TURN_TASK_ATTRS:
            task = getattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
