SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-8000;

CREATE TABLE IF NOT EXISTS emotion_state (
    chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
    last_msg_id INTEGER NOT NULL, last_ts REAL NOT NULL, thread_id INTEGER NOT NULL DEFAULT 0,
    state_json TEXT NOT NULL, PRIMARY KEY(chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS dm_turns (
    target_uid INTEGER NOT NULL,
    root_key TEXT NOT NULL,
    state TEXT NOT NULL,
    started_at REAL NOT NULL,
    first_msg_id INTEGER,
    first_sent_at REAL,
    PRIMARY KEY (target_uid, root_key)
);
CREATE INDEX IF NOT EXISTS idx_dm_turns_target_ts ON dm_turns(target_uid, started_at DESC);

CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    chat_type TEXT NOT NULL DEFAULT 'group',
    enabled INTEGER NOT NULL DEFAULT 0,
    daily_msg_limit INTEGER NOT NULL DEFAULT 50,
    daily_art_limit INTEGER NOT NULL DEFAULT 10,
    user_daily_msg_limit INTEGER NOT NULL DEFAULT 10,
    user_daily_art_limit INTEGER NOT NULL DEFAULT 2,
    art_cooldown_sec INTEGER NOT NULL DEFAULT 30,
    limit_stub_text TEXT NOT NULL DEFAULT '',
    dynamic_limits_enabled INTEGER NOT NULL DEFAULT 1,
    dynamic_active_users_threshold INTEGER NOT NULL DEFAULT 4,
    dynamic_chat_budget_pct INTEGER NOT NULL DEFAULT 55,
    model_override TEXT NOT NULL DEFAULT '',
    aux_model_override TEXT NOT NULL DEFAULT '',
    vision_model_override TEXT NOT NULL DEFAULT '',
    audio_model_override TEXT NOT NULL DEFAULT '',
    supervisor_model_override TEXT NOT NULL DEFAULT '',
    image_model_override TEXT NOT NULL DEFAULT '',
    style_coach_model_override TEXT NOT NULL DEFAULT '',
    style_coach_intensity_override TEXT NOT NULL DEFAULT '',
    voice_override TEXT NOT NULL DEFAULT '',
    persona_id TEXT NOT NULL DEFAULT 'slavik',
    persona_facets TEXT NOT NULL DEFAULT '',
    allow_art INTEGER NOT NULL DEFAULT 1,
    allow_voice INTEGER NOT NULL DEFAULT 1,
    allow_stickers INTEGER NOT NULL DEFAULT 1,
    allow_user_save_stickers INTEGER NOT NULL DEFAULT 0,
    allow_reactions INTEGER NOT NULL DEFAULT 1,
    allow_spontaneous INTEGER NOT NULL DEFAULT 0,
    allow_nsfw INTEGER NOT NULL DEFAULT 0,
    allow_tg_links INTEGER NOT NULL DEFAULT 1,
    spontaneous_chance REAL NOT NULL DEFAULT 0.0,
    cross_chat_visible INTEGER NOT NULL DEFAULT 0,
    active_hours TEXT NOT NULL DEFAULT '',
    custom_note TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL,
    sender_name TEXT NOT NULL DEFAULT '',
    sender_username TEXT NOT NULL DEFAULT '',
    reply_to_msg_id INTEGER,
    text TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT '',
    media_desc TEXT NOT NULL DEFAULT '',
    is_bot INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL,
    content_rev INTEGER NOT NULL DEFAULT 1,
    edit_ts REAL NOT NULL DEFAULT 0.0,
    UNIQUE(chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_chat_ts ON messages(chat_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_msgid ON messages(chat_id, msg_id DESC);
CREATE INDEX IF NOT EXISTS idx_messages_chat_bot_ts ON messages(chat_id, is_bot, ts DESC);

CREATE TABLE IF NOT EXISTS chat_summaries (
    chat_id INTEGER PRIMARY KEY,
    rolling_summary TEXT NOT NULL DEFAULT '',
    last_summarized_msg_id INTEGER NOT NULL DEFAULT 0,
    daily_pulse TEXT NOT NULL DEFAULT '',
    pulse_date TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS subscriptions (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    tier TEXT NOT NULL DEFAULT 'free',
    expires_at REAL,
    bonus_msg INTEGER NOT NULL DEFAULT 0,
    bonus_art INTEGER NOT NULL DEFAULT 0,
    bonus_music INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS usage_daily (
    day TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    msg_used INTEGER NOT NULL DEFAULT 0,
    art_used INTEGER NOT NULL DEFAULT 0,
    music_used INTEGER NOT NULL DEFAULT 0,
    warned_msg INTEGER NOT NULL DEFAULT 0,
    warned_art INTEGER NOT NULL DEFAULT 0,
    warned_music INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(day, chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS usage_window (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'msg'
);
CREATE INDEX IF NOT EXISTS idx_usage_window ON usage_window(chat_id, user_id, kind, ts);

CREATE TABLE IF NOT EXISTS chat_budget_daily (
    day TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    msg_used INTEGER NOT NULL DEFAULT 0,
    art_used INTEGER NOT NULL DEFAULT 0,
    music_used INTEGER NOT NULL DEFAULT 0,
    extra_msg INTEGER NOT NULL DEFAULT 0,
    extra_art INTEGER NOT NULL DEFAULT 0,
    extra_music INTEGER NOT NULL DEFAULT 0,
    last_art_ts REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(day, chat_id)
);

CREATE TABLE IF NOT EXISTS stickers (
    doc_id INTEGER PRIMARY KEY,
    access_hash INTEGER NOT NULL,
    file_reference_b64 TEXT NOT NULL DEFAULT '',
    pack_short TEXT NOT NULL DEFAULT '',
    pack_title TEXT NOT NULL DEFAULT '',
    alt_emoji TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    mood_tags TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT 'image/webp',
    approved INTEGER NOT NULL DEFAULT 1,
    use_count INTEGER NOT NULL DEFAULT 0,
    added_by INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0,
    ocr_text TEXT NOT NULL DEFAULT '',
    chat_scope INTEGER NOT NULL DEFAULT 0,
    vision_done INTEGER NOT NULL DEFAULT 0,
    likes_count INTEGER NOT NULL DEFAULT 0,
    set_id INTEGER NOT NULL DEFAULT 0,
    set_access_hash INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS discovered_sticker_packs (
    pack_key TEXT PRIMARY KEY,
    set_id INTEGER NOT NULL DEFAULT 0,
    set_access_hash INTEGER NOT NULL DEFAULT 0,
    short_name TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    chat_scope INTEGER NOT NULL DEFAULT 0,
    seen_chats_json TEXT NOT NULL DEFAULT '[]',
    allow_nsfw INTEGER NOT NULL DEFAULT 0,
    sightings INTEGER NOT NULL DEFAULT 1,
    unique_senders_json TEXT NOT NULL DEFAULT '[]',
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'seen',
    sticker_count INTEGER NOT NULL DEFAULT 0,
    last_seen_ts REAL NOT NULL DEFAULT 0,
    synced_at REAL NOT NULL DEFAULT 0,
    error_text TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_disc_packs_status ON discovered_sticker_packs(status, priority DESC, sightings DESC, last_seen_ts DESC);

CREATE TABLE IF NOT EXISTS saved_gifs (
    doc_id INTEGER PRIMARY KEY,
    access_hash INTEGER NOT NULL,
    file_reference_b64 TEXT NOT NULL DEFAULT '',
    chat_scope INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'account',
    query_hint TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    mood_tags TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT 'video/mp4',
    approved INTEGER NOT NULL DEFAULT 1,
    use_count INTEGER NOT NULL DEFAULT 0,
    likes_count INTEGER NOT NULL DEFAULT 0,
    vision_done INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_saved_gifs_scope ON saved_gifs(chat_scope, approved, use_count DESC);

CREATE TABLE IF NOT EXISTS media_vault (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL DEFAULT 0,
    source_msg_id INTEGER NOT NULL DEFAULT 0,
    media_kind TEXT NOT NULL DEFAULT 'photo',
    title TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    vision_desc TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '',
    added_by INTEGER NOT NULL DEFAULT 0,
    use_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_media_vault_chat ON media_vault(chat_id, created_at DESC);

CREATE TABLE IF NOT EXISTS owner_manual_msgs (
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    ts REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, msg_id)
);

CREATE TABLE IF NOT EXISTS ignored_users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL DEFAULT 0,
    username TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    added_by INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_ignored_uid ON ignored_users(user_id);
CREATE INDEX IF NOT EXISTS idx_ignored_uname ON ignored_users(username);

CREATE TABLE IF NOT EXISTS agenda_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    target_user TEXT NOT NULL DEFAULT '',
    about TEXT NOT NULL,
    ping_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_agenda_due ON agenda_items(status, ping_at);

CREATE TABLE IF NOT EXISTS event_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    event_type TEXT NOT NULL DEFAULT 'member_join',
    instruction TEXT NOT NULL,
    media_ref TEXT NOT NULL DEFAULT '',
    created_by INTEGER NOT NULL DEFAULT 0,
    thread_id INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    created_at REAL NOT NULL DEFAULT 0,
    last_fired_at REAL NOT NULL DEFAULT 0,
    fire_count INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_evsub_chat ON event_subscriptions(chat_id, status, event_type);

CREATE TABLE IF NOT EXISTS event_subscription_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    sub_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    target_user_id INTEGER NOT NULL DEFAULT 0,
    event_msg_id INTEGER NOT NULL DEFAULT 0,
    fired_at REAL NOT NULL DEFAULT 0,
    UNIQUE(sub_id, chat_id, target_user_id, event_msg_id)
);

CREATE TABLE IF NOT EXISTS lore (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    image_path TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL DEFAULT 'global',
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS solution_cards (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT UNIQUE NOT NULL,
    scope TEXT NOT NULL DEFAULT 'global',
    problem_signature TEXT NOT NULL,
    non_obvious_fix TEXT NOT NULL,
    why_it_works TEXT NOT NULL DEFAULT '',
    gotchas TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    source_kind TEXT NOT NULL DEFAULT 'chat_proven',
    source_ref TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    outdated_reason TEXT NOT NULL DEFAULT '',
    confirmations INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL DEFAULT 0,
    verified_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_solcards_scope ON solution_cards(scope, status, updated_at);

CREATE TABLE IF NOT EXISTS personas (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    system_prompt TEXT NOT NULL,
    burst_enabled INTEGER NOT NULL DEFAULT 1,
    max_burst INTEGER NOT NULL DEFAULT 3,
    temperature REAL NOT NULL DEFAULT 0.85,
    is_default INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chat_id INTEGER NOT NULL DEFAULT 0,
    user_id INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts DESC);

CREATE TABLE IF NOT EXISTS media_safety_cache (
    sha256 TEXT PRIMARY KEY,
    dhash TEXT NOT NULL DEFAULT '',
    safe INTEGER NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    score REAL NOT NULL DEFAULT 0.0,
    model TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    frames_checked INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_safety_dhash ON media_safety_cache(dhash);

CREATE TABLE IF NOT EXISTS vec_index (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT 'msg',
    ref_id INTEGER NOT NULL,
    ts REAL NOT NULL DEFAULT 0,
    author TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    vec BLOB,
    dim INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, kind, ref_id)
);
CREATE INDEX IF NOT EXISTS idx_vec_chat_kind ON vec_index(chat_id, kind, ts DESC);

CREATE VIRTUAL TABLE IF NOT EXISTS vec_fts USING fts5(
    text,
    author,
    vec_id UNINDEXED,
    chat_id UNINDEXED,
    kind UNINDEXED
);

CREATE TABLE IF NOT EXISTS game_sessions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    game_type TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    state_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_games_chat_status ON game_sessions(chat_id, status);

CREATE TABLE IF NOT EXISTS game_scores (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    points INTEGER NOT NULL DEFAULT 0,
    wins INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL,
    PRIMARY KEY(chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS turn_traces (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 0,
    trigger_msg_id INTEGER NOT NULL DEFAULT 0,
    model TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_ms INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_traces_ts ON turn_traces(ts DESC);

CREATE TABLE IF NOT EXISTS skill_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    markdown TEXT NOT NULL,
    source_chat_id INTEGER NOT NULL DEFAULT 0,
    proposed_by INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_skill_drafts_status ON skill_drafts(status, id DESC);

CREATE INDEX IF NOT EXISTS idx_messages_chat_sender_ts ON messages(chat_id, sender_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_turn_traces_chat_id ON turn_traces(chat_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_vec_chat_thread_ts ON vec_index(chat_id, thread_id, ts DESC);

CREATE TABLE IF NOT EXISTS decision_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chat_id INTEGER NOT NULL DEFAULT 0,
    thread_id INTEGER NOT NULL DEFAULT 0,
    msg_id INTEGER NOT NULL DEFAULT 0,
    user_id INTEGER NOT NULL DEFAULT 0,
    turn_id TEXT NOT NULL DEFAULT '',
    subsystem TEXT NOT NULL,
    decision TEXT NOT NULL DEFAULT '',
    score REAL,
    threshold REAL,
    model TEXT NOT NULL DEFAULT '',
    latency_ms INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    input_state TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_decision_log_chat_id ON decision_log(chat_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_decision_log_sub_id ON decision_log(subsystem, id DESC);
CREATE INDEX IF NOT EXISTS idx_decision_log_turn_id ON decision_log(turn_id);

CREATE TABLE IF NOT EXISTS chat_feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL DEFAULT 0,
    turn_id TEXT NOT NULL DEFAULT '',
    trigger_kind TEXT NOT NULL DEFAULT '',
    bot_msg_id INTEGER NOT NULL DEFAULT 0,
    actor_user_id INTEGER NOT NULL DEFAULT 0,
    actor_name TEXT NOT NULL DEFAULT '',
    feedback_kind TEXT NOT NULL,
    sentiment TEXT NOT NULL DEFAULT 'neutral',
    emoji TEXT NOT NULL DEFAULT '',
    followup_msg_id INTEGER NOT NULL DEFAULT 0,
    delay_sec REAL NOT NULL DEFAULT 0.0,
    preview TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_chat_feedback_chat_id ON chat_feedback(chat_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_chat_feedback_turn_id ON chat_feedback(turn_id);
CREATE INDEX IF NOT EXISTS idx_chat_feedback_bot_msg ON chat_feedback(chat_id, bot_msg_id);

CREATE TABLE IF NOT EXISTS model_usage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chat_id INTEGER NOT NULL DEFAULT 0,
    user_id INTEGER NOT NULL DEFAULT 0,
    turn_id TEXT NOT NULL DEFAULT '',
    subsystem TEXT NOT NULL DEFAULT 'main_llm',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    images_count INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1,
    error TEXT NOT NULL DEFAULT '',
    cost_usd REAL NOT NULL DEFAULT 0.0,
    cost_rub REAL NOT NULL DEFAULT 0.0,
    bot_version TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_model_usage_ts ON model_usage_log(ts DESC);
CREATE INDEX IF NOT EXISTS idx_model_usage_chat_ts ON model_usage_log(chat_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_model_usage_turn ON model_usage_log(turn_id);

CREATE TABLE IF NOT EXISTS benchmark_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chat_id INTEGER NOT NULL DEFAULT 0,
    window_hours REAL NOT NULL DEFAULT 24.0,
    bot_version TEXT NOT NULL DEFAULT '',
    overall_index REAL,
    grade TEXT NOT NULL DEFAULT '—',
    subsystems_json TEXT NOT NULL DEFAULT '{}',
    turns_count INTEGER NOT NULL DEFAULT 0,
    anomalies_count INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_rub REAL NOT NULL DEFAULT 0.0,
    ai_review_score REAL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_bench_snap_chat_ts ON benchmark_snapshots(chat_id, ts DESC);

CREATE TABLE IF NOT EXISTS eval_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    bot_version TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT 'deterministic',
    status TEXT NOT NULL DEFAULT 'done',
    total_cases INTEGER NOT NULL DEFAULT 0,
    passed_cases INTEGER NOT NULL DEFAULT 0,
    overall_score REAL NOT NULL DEFAULT 0.0,
    total_ms INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    total_cost_rub REAL NOT NULL DEFAULT 0.0,
    category_scores_json TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL DEFAULT '',
    meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_eval_runs_ts ON eval_runs(ts DESC);

CREATE TABLE IF NOT EXISTS eval_case_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    case_id TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    passed INTEGER NOT NULL DEFAULT 0,
    score REAL NOT NULL DEFAULT 0.0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    llm_rounds INTEGER NOT NULL DEFAULT 0,
    tool_calls_count INTEGER NOT NULL DEFAULT 0,
    tools_json TEXT NOT NULL DEFAULT '[]',
    detail TEXT NOT NULL DEFAULT '',
    output_preview TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_eval_cases_run ON eval_case_results(run_id, id ASC);

CREATE TABLE IF NOT EXISTS ai_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chat_id INTEGER NOT NULL DEFAULT 0,
    reviewer TEXT NOT NULL DEFAULT 'antigravity',
    bot_version TEXT NOT NULL DEFAULT '',
    from_trace_id INTEGER NOT NULL DEFAULT 0,
    to_trace_id INTEGER NOT NULL DEFAULT 0,
    turns_reviewed INTEGER NOT NULL DEFAULT 0,
    anomalies_reviewed INTEGER NOT NULL DEFAULT 0,
    overall_score REAL NOT NULL DEFAULT 0.0,
    auto_index_at_review REAL,
    scores_json TEXT NOT NULL DEFAULT '{}',
    summary TEXT NOT NULL DEFAULT '',
    findings_json TEXT NOT NULL DEFAULT '[]',
    action_items_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'completed'
);
CREATE INDEX IF NOT EXISTS idx_ai_reviews_chat_ts ON ai_reviews(chat_id, ts DESC);

CREATE TABLE IF NOT EXISTS art_visual_forms (
    form_id TEXT PRIMARY KEY, scope_chat_id INTEGER NOT NULL, subject_id TEXT NOT NULL,
    label TEXT NOT NULL, origin_kind TEXT NOT NULL, source_json TEXT NOT NULL, traits_json TEXT NOT NULL,
    status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_art_visual_forms_scope ON art_visual_forms(scope_chat_id, subject_id, status);

CREATE TABLE IF NOT EXISTS art_specs (
    spec_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, job_id TEXT NOT NULL,
    revision INTEGER NOT NULL, parent_spec_id TEXT, source_msg_id INTEGER,
    delivered_msg_id INTEGER, schema_version INTEGER NOT NULL,
    spec_json TEXT NOT NULL, observed_json TEXT, created_at REAL NOT NULL,
    UNIQUE(chat_id, job_id, revision)
);
CREATE INDEX IF NOT EXISTS idx_art_specs_delivery ON art_specs(chat_id, delivered_msg_id);
CREATE INDEX IF NOT EXISTS idx_art_specs_parent ON art_specs(parent_spec_id);

CREATE TABLE IF NOT EXISTS art_attempts (
    attempt_id TEXT PRIMARY KEY, chat_id INTEGER NOT NULL, job_id TEXT NOT NULL,
    revision INTEGER NOT NULL, stage TEXT NOT NULL, requested_model TEXT, actual_model TEXT,
    status TEXT NOT NULL, started_at REAL NOT NULL, finished_at REAL,
    input_manifest_json TEXT, result_json TEXT, qa_report_json TEXT, error_code TEXT, artifact_id TEXT,
    source_msg_id INTEGER, delivered_msg_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_art_attempts_job ON art_attempts(chat_id, job_id, revision);

CREATE TABLE IF NOT EXISTS art_job_state (
    job_id TEXT NOT NULL, chat_id INTEGER NOT NULL, revision INTEGER NOT NULL,
    execution_key TEXT NOT NULL UNIQUE, stage TEXT NOT NULL, spec_id TEXT,
    artifact_id TEXT, delivery_key TEXT, delivered_msg_id INTEGER,
    quota_state TEXT, updated_at REAL NOT NULL,
    PRIMARY KEY(chat_id, job_id, revision)
);
CREATE INDEX IF NOT EXISTS idx_art_job_state_stage ON art_job_state(chat_id, stage, updated_at DESC);

CREATE TABLE IF NOT EXISTS art_series_pages (
    series_id TEXT NOT NULL, chat_id INTEGER NOT NULL, page_index INTEGER NOT NULL,
    revision INTEGER NOT NULL, spec_id TEXT, status TEXT NOT NULL,
    artifact_id TEXT, delivered_msg_id INTEGER, updated_at REAL NOT NULL,
    PRIMARY KEY(series_id, page_index, revision)
);
CREATE INDEX IF NOT EXISTS idx_art_series_chat ON art_series_pages(chat_id, series_id, page_index);

CREATE TABLE IF NOT EXISTS art_generations (
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    job_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'photo',
    model TEXT NOT NULL DEFAULT '',
    edit_mode INTEGER NOT NULL DEFAULT 0,
    raw_request TEXT NOT NULL DEFAULT '',
    scene_prompt TEXT NOT NULL DEFAULT '',
    ref_notes TEXT NOT NULL DEFAULT '',
    refs_json TEXT NOT NULL DEFAULT '[]',
    participants_json TEXT NOT NULL DEFAULT '[]',
    qa_verdict TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS idx_art_generations_chat_ts ON art_generations(chat_id, created_at DESC);

CREATE TABLE IF NOT EXISTS music_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL DEFAULT 0,
    user_id INTEGER NOT NULL DEFAULT 0,
    parent_track_id INTEGER NOT NULL DEFAULT 0,
    turn_number INTEGER NOT NULL DEFAULT 1,
    model TEXT NOT NULL DEFAULT 'openrouter/google/lyria-4',
    mode TEXT NOT NULL DEFAULT 'generate',
    title TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    song_plan TEXT NOT NULL DEFAULT '',
    audio_path TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT 'audio/mpeg',
    duration_sec REAL NOT NULL DEFAULT 0.0,
    ref_summary TEXT NOT NULL DEFAULT '',
    messages_json TEXT NOT NULL DEFAULT '[]',
    cost_usd REAL NOT NULL DEFAULT 0.1,
    created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_music_tracks_chat_ts ON music_tracks(chat_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_music_tracks_chat_msg ON music_tracks(chat_id, msg_id);

CREATE TABLE IF NOT EXISTS message_reactions (
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL DEFAULT 0,
    user_name TEXT NOT NULL DEFAULT '',
    emoji TEXT NOT NULL,
    is_bot_self INTEGER NOT NULL DEFAULT 0,
    ts REAL NOT NULL,
    PRIMARY KEY(chat_id, msg_id, user_id, emoji)
);
CREATE INDEX IF NOT EXISTS idx_msg_reactions_chat_msg ON message_reactions(chat_id, msg_id);
CREATE INDEX IF NOT EXISTS idx_msg_reactions_chat_ts ON message_reactions(chat_id, ts DESC);

CREATE TABLE IF NOT EXISTS chat_pins (
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL DEFAULT 0,
    msg_id INTEGER NOT NULL,
    sender_name TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT '',
    pinned_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, thread_id, msg_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_pins_chat ON chat_pins(chat_id, thread_id, msg_id DESC);

CREATE TABLE IF NOT EXISTS user_context_profiles (
    user_id INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    birthday TEXT NOT NULL DEFAULT '',
    personal_channel TEXT NOT NULL DEFAULT '',
    photo_id TEXT NOT NULL DEFAULT '',
    prev_photo_id TEXT NOT NULL DEFAULT '',
    avatar_desc TEXT NOT NULL DEFAULT '',
    avatar_changed_at REAL NOT NULL DEFAULT 0,
    profile_synced_at REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chat_member_roles (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    role TEXT NOT NULL DEFAULT 'member',
    custom_title TEXT NOT NULL DEFAULT '',
    last_seen_ts REAL NOT NULL DEFAULT 0,
    prev_seen_ts REAL NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_chat_member_roles_chat ON chat_member_roles(chat_id, role);

CREATE TABLE IF NOT EXISTS chat_polls (
    poll_id TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL DEFAULT 0,
    thread_id INTEGER NOT NULL DEFAULT 0,
    question TEXT NOT NULL DEFAULT '',
    is_quiz INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0,
    total_voters INTEGER NOT NULL DEFAULT 0,
    options_json TEXT NOT NULL DEFAULT '[]',
    voters_json TEXT NOT NULL DEFAULT '[]',
    updated_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_chat_polls_chat_ts ON chat_polls(chat_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS message_edits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    sender_id INTEGER NOT NULL DEFAULT 0,
    sender_name TEXT NOT NULL DEFAULT '',
    old_text TEXT NOT NULL DEFAULT '',
    new_text TEXT NOT NULL DEFAULT '',
    edited_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_msg_edits_chat_ts ON message_edits(chat_id, edited_at DESC);

CREATE TABLE IF NOT EXISTS chat_visual_index (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL DEFAULT 0,
    thread_id INTEGER NOT NULL DEFAULT 0,
    sender_id INTEGER NOT NULL DEFAULT 0,
    is_bot INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    dhash TEXT NOT NULL DEFAULT '',
    canonical_url TEXT NOT NULL DEFAULT '',
    work_url TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_chat_visual_chat_ts ON chat_visual_index(chat_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_visual_sha ON chat_visual_index(chat_id, sha256);
CREATE INDEX IF NOT EXISTS idx_chat_visual_url ON chat_visual_index(chat_id, canonical_url);

CREATE TABLE IF NOT EXISTS chat_group_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL DEFAULT 0,
    event_kind TEXT NOT NULL DEFAULT '',
    actor_name TEXT NOT NULL DEFAULT '',
    participants_json TEXT NOT NULL DEFAULT '[]',
    duration_sec INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_group_calls_chat_ts ON chat_group_calls(chat_id, ts DESC);
"""

MIGRATIONS: list[tuple[str, str, str]] = [
    ("delivery_receipts", "delivery_group_id", "TEXT NOT NULL DEFAULT ''"),
    ("messages", "content_rev", "INTEGER NOT NULL DEFAULT 1"),
    ("messages", "edit_ts", "REAL NOT NULL DEFAULT 0.0"),
    ("model_usage_log", "operation", "TEXT NOT NULL DEFAULT ''"),
    ("model_usage_log", "error_kind", "TEXT NOT NULL DEFAULT ''"),
    ("model_usage_log", "http_status", "INTEGER"),
    ("saved_gifs", "source_chat_id", "INTEGER NOT NULL DEFAULT 0"),
    ("saved_gifs", "source_msg_id", "INTEGER NOT NULL DEFAULT 0"),
    ("saved_gifs", "ref_checked_at", "REAL NOT NULL DEFAULT 0"),
    ("saved_gifs", "ref_retry_after", "REAL NOT NULL DEFAULT 0"),
    ("saved_gifs", "ref_fail_count", "INTEGER NOT NULL DEFAULT 0"),
    ("saved_gifs", "ref_error_kind", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "user_daily_msg_limit", "INTEGER NOT NULL DEFAULT 10"),
    ("chats", "user_daily_art_limit", "INTEGER NOT NULL DEFAULT 2"),
    ("chats", "art_cooldown_sec", "INTEGER NOT NULL DEFAULT 30"),
    ("chats", "limit_stub_text", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "dynamic_limits_enabled", "INTEGER NOT NULL DEFAULT 1"),
    ("chats", "dynamic_active_users_threshold", "INTEGER NOT NULL DEFAULT 4"),
    ("chats", "dynamic_chat_budget_pct", "INTEGER NOT NULL DEFAULT 55"),
    ("chats", "aux_model_override", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "vision_model_override", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "audio_model_override", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "supervisor_model_override", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "image_model_override", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "voice_override", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "allow_user_save_stickers", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "allow_nsfw", "INTEGER NOT NULL DEFAULT 0"),
    ("chat_budget_daily", "last_art_ts", "REAL NOT NULL DEFAULT 0"),
    ("chats", "allow_sandbox", "INTEGER NOT NULL DEFAULT 1"),
    ("chats", "sandbox_owner_only", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "human_typos", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "allow_deletion_react", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "allow_proactive", "INTEGER NOT NULL DEFAULT 0"),
    ("audit_log", "cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("messages", "thread_id", "INTEGER NOT NULL DEFAULT 0"),
    ("agenda_items", "recurrence", "TEXT NOT NULL DEFAULT ''"),
    ("agenda_items", "created_by", "INTEGER NOT NULL DEFAULT 0"),
    ("agenda_items", "thread_id", "INTEGER NOT NULL DEFAULT 0"),
    ("personas", "voice_id", "TEXT NOT NULL DEFAULT ''"),
    ("personas", "tts_provider", "TEXT NOT NULL DEFAULT ''"),
    ("media_vault", "dhash", "TEXT NOT NULL DEFAULT ''"),
    ("media_vault", "source_kind", "TEXT NOT NULL DEFAULT 'manual'"),
    ("media_vault", "sender_name", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "allow_tg_links", "INTEGER NOT NULL DEFAULT 1"),
    ("chats", "max_burst_override", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "allow_progress_updates", "INTEGER NOT NULL DEFAULT 1"),
    ("chats", "silent_on_limit", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "strict_hard_limits", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "limit_owner", "INTEGER NOT NULL DEFAULT 0"),
    ("chat_budget_daily", "warned_chat", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "reply_mode", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "allow_mentions", "INTEGER NOT NULL DEFAULT 1"),
    ("chats", "allow_context_ai", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "context_reply_threshold", "REAL NOT NULL DEFAULT 0.68"),
    ("chats", "context_reply_cooldown_sec", "INTEGER NOT NULL DEFAULT 25"),
    ("chats", "context_ai_condition", "TEXT NOT NULL DEFAULT ''"),
    ("turn_traces", "turn_id", "TEXT NOT NULL DEFAULT ''"),
    ("turn_traces", "trigger_kind", "TEXT NOT NULL DEFAULT 'direct'"),
    ("turn_traces", "trigger_text", "TEXT NOT NULL DEFAULT ''"),
    ("turn_traces", "final_text", "TEXT NOT NULL DEFAULT ''"),
    ("turn_traces", "sent_msg_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("turn_traces", "recall_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("turn_traces", "decision_score", "REAL"),
    ("turn_traces", "reasoning_preview", "TEXT NOT NULL DEFAULT ''"),
    ("turn_traces", "suppressed_reason", "TEXT NOT NULL DEFAULT ''"),
    ("turn_traces", "llm_rounds", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "tool_calls_count", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "tool_errors_count", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "duplicate_tool_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "reasoning_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "recall_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "llm_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "tools_ms", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "cost_usd", "REAL NOT NULL DEFAULT 0.0"),
    ("turn_traces", "cost_rub", "REAL NOT NULL DEFAULT 0.0"),
    ("turn_traces", "bot_version", "TEXT NOT NULL DEFAULT ''"),
    ("turn_traces", "flags_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("turn_traces", "anomaly_score", "INTEGER NOT NULL DEFAULT 0"),
    ("turn_traces", "efficiency_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("turn_traces", "phases_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("chat_feedback", "actor_name", "TEXT NOT NULL DEFAULT ''"),
    ("messages", "reactions_json", "TEXT NOT NULL DEFAULT ''"),
    ("messages", "buttons_json", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "dream_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "afterthought_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "style_coach_model_override", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "style_coach_intensity_override", "TEXT NOT NULL DEFAULT ''"),
    ("chats", "persona_facets", "TEXT NOT NULL DEFAULT ''"),
    ("agenda_items", "source_event_id", "INTEGER NOT NULL DEFAULT 0"),
    ("agenda_items", "source_loop_id", "INTEGER NOT NULL DEFAULT 0"),
    ("agenda_items", "intent", "TEXT NOT NULL DEFAULT ''"),
    ("agenda_items", "sent_at", "REAL NOT NULL DEFAULT 0"),
    ("stickers", "ocr_text", "TEXT NOT NULL DEFAULT ''"),
    ("stickers", "chat_scope", "INTEGER NOT NULL DEFAULT 0"),
    ("stickers", "vision_done", "INTEGER NOT NULL DEFAULT 0"),
    ("stickers", "likes_count", "INTEGER NOT NULL DEFAULT 0"),
    ("stickers", "set_id", "INTEGER NOT NULL DEFAULT 0"),
    ("stickers", "set_access_hash", "INTEGER NOT NULL DEFAULT 0"),
    # v15.2: the art director's plan (what the person wanted, the idea, the chosen style, the person's own words)
    ("art_generations", "plan_json", "TEXT NOT NULL DEFAULT '{}'"),
    # v38.5: origin provenance & cumulative edit chain spec on art_generations
    ("art_generations", "source_msg_id", "INTEGER NOT NULL DEFAULT 0"),
    ("art_generations", "chain_spec_json", "TEXT NOT NULL DEFAULT '[]'"),
    # v29.5–v29.6: Lyria 4 music studio chat controls & fully independent song quotas (1 song/user default)
    ("chats", "allow_music", "INTEGER NOT NULL DEFAULT 1"),
    ("chats", "daily_music_limit", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "user_daily_music_limit", "INTEGER NOT NULL DEFAULT 1"),
    ("chats", "music_model_override", "TEXT NOT NULL DEFAULT ''"),
    ("subscriptions", "bonus_music", "INTEGER NOT NULL DEFAULT 0"),
    ("usage_daily", "music_used", "INTEGER NOT NULL DEFAULT 0"),
    ("usage_daily", "warned_music", "INTEGER NOT NULL DEFAULT 0"),
    ("chat_budget_daily", "music_used", "INTEGER NOT NULL DEFAULT 0"),
    ("chat_budget_daily", "extra_music", "INTEGER NOT NULL DEFAULT 0"),
    # v37.15: per-chat native vision override (-1=auto !allow_nsfw, 0=off, 1=on) + DM lifecycle controls
    ("chats", "native_vision", "INTEGER NOT NULL DEFAULT -1"),
    ("chats", "dm_initiated_by_bot", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "dm_opt_out", "INTEGER NOT NULL DEFAULT 0"),
    ("chats", "dm_source_chat_id", "INTEGER NOT NULL DEFAULT 0"),
    # v37.18: O(1) progress counters on analysis_jobs (zero analysis_rows scans in pending_brief)
    ("analysis_jobs", "collected_count", "INTEGER NOT NULL DEFAULT 0"),
    ("analysis_jobs", "processed_count", "INTEGER NOT NULL DEFAULT 0"),
    # v39.1: explicit parent art message link for branching multi-iteration art lineage
    ("art_generations", "parent_art_msg_id", "INTEGER NOT NULL DEFAULT 0"),
]
