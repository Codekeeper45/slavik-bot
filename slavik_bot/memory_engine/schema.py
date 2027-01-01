"""Canonical SQLite DDL for Slavik Unified Cognitive Memory Engine + Ref Engine + Graph + Policy."""
from __future__ import annotations

LEGACY_MEMORY_TABLES: tuple[str, ...] = (
    "user_dossiers",
    "dossier_facts",
    "person_portraits",
    "memory_palace",
    "experience_journal",
)

SOURCE_DDL = """-- Durable monotonic pair-epochs per (chat_id, user_id) for erasure fencing (chat_id=0 => global)
CREATE TABLE IF NOT EXISTS memory_epochs (
    chat_id    INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    epoch      INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS project_runs (
    project_id TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    thread_id INTEGER NOT NULL DEFAULT 0,
    requester_id INTEGER NOT NULL,
    trigger_msg_id INTEGER NOT NULL DEFAULT 0,
    root_op_id TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL,
    requested_revision INTEGER NOT NULL DEFAULT 1,
    applied_revision INTEGER NOT NULL DEFAULT 0,
    checkpoint_revision INTEGER NOT NULL DEFAULT 0,
    lease_owner TEXT NOT NULL DEFAULT '',
    lease_generation INTEGER NOT NULL DEFAULT 0,
    lease_until REAL NOT NULL DEFAULT 0.0,
    heartbeat_at REAL NOT NULL DEFAULT 0.0,
    active_step_id TEXT NOT NULL DEFAULT '',
    active_attempt INTEGER NOT NULL DEFAULT 0,
    cancel_requested_at REAL,
    last_consumed_note_seq INTEGER NOT NULL DEFAULT 0,
    spec_json TEXT NOT NULL DEFAULT '{}',
    checkpoint_json TEXT NOT NULL DEFAULT '{}',
    notes_json TEXT NOT NULL DEFAULT '[]',
    artifacts_json TEXT NOT NULL DEFAULT '{}',
    delivery_json TEXT NOT NULL DEFAULT '{}',
    privacy_scope_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_project_runs_runnable ON project_runs(state, lease_until);
CREATE INDEX IF NOT EXISTS idx_project_runs_chat ON project_runs(chat_id, updated_at DESC);

-- L0 source state tracking (detects edits, expiration, and erasures cleanly)
CREATE TABLE IF NOT EXISTS memory_source_state (
    chat_id         INTEGER NOT NULL,
    msg_id          INTEGER NOT NULL,
    content_rev     INTEGER NOT NULL DEFAULT 1,
    content_hash    TEXT NOT NULL DEFAULT '',
    speaker_user_id INTEGER NOT NULL DEFAULT 0,
    thread_id       INTEGER NOT NULL DEFAULT 0,
    availability    TEXT NOT NULL DEFAULT 'available', -- available | edited | expired | erased
    updated_at      REAL NOT NULL,
    PRIMARY KEY (chat_id, msg_id)
);

CREATE TABLE IF NOT EXISTS chat_people_directory (
    chat_id      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    username     TEXT NOT NULL DEFAULT '',
    aliases_json TEXT NOT NULL DEFAULT '[]',
    prev_names   TEXT NOT NULL DEFAULT '[]',
    last_seen_ts REAL NOT NULL DEFAULT 0.0,
    msg_count    INTEGER NOT NULL DEFAULT 0,
    updated_at   REAL NOT NULL DEFAULT 0.0,
    last_msg_id INTEGER NOT NULL DEFAULT 0,
    last_msg_ts REAL NOT NULL DEFAULT 0.0,
    msg_seq INTEGER NOT NULL DEFAULT 0,
    portrait_cursor INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_people_dir_chat
    ON chat_people_directory(chat_id, last_seen_ts DESC);

"""


async def ensure_source_schema(conn):
    """Shared by early Telegram ingress and the standalone memory bootstrap."""
    await conn.executescript(SOURCE_DDL)
    if not any(r[1] == "outcome_rev" for r in await (await conn.execute("PRAGMA table_info(memory_source_state)")).fetchall()):
        await conn.execute("ALTER TABLE memory_source_state ADD COLUMN outcome_rev INTEGER NOT NULL DEFAULT 0")
    cols = {row[1] for row in await (await conn.execute("PRAGMA table_info(chat_people_directory)")).fetchall()}
    for name in ("last_msg_id", "last_msg_ts", "msg_seq", "portrait_cursor"):
        if name not in cols:
            spec = "REAL NOT NULL DEFAULT 0.0" if name == "last_msg_ts" else "INTEGER NOT NULL DEFAULT 0"
            await conn.execute(f"ALTER TABLE chat_people_directory ADD COLUMN {name} {spec}")


async def source_revision(conn, cid, mid, now, availability="available"):
    """Materialize only referenced sources. An erased source cannot be revived by stale evidence."""
    if not mid:
        return 1
    cur = await conn.execute(
        """INSERT INTO memory_source_state
           (chat_id,msg_id,content_rev,speaker_user_id,thread_id,availability,updated_at)
           SELECT ?,?,COALESCE(m.content_rev,1),COALESCE(m.sender_id,0),COALESCE(m.thread_id,0),?,?
           FROM (SELECT 1) LEFT JOIN messages m ON m.chat_id=? AND m.msg_id=? WHERE 1
           ON CONFLICT(chat_id,msg_id) DO UPDATE SET
             content_rev=max(content_rev,excluded.content_rev),
             speaker_user_id=COALESCE(NULLIF(excluded.speaker_user_id,0),speaker_user_id),
             thread_id=COALESCE(NULLIF(excluded.thread_id,0),thread_id),
             availability=CASE WHEN availability='erased' OR excluded.availability='available'
                               THEN availability ELSE excluded.availability END,
             updated_at=excluded.updated_at
           RETURNING content_rev""",
        (cid, mid, availability, now, cid, mid),
    )
    return int((await cur.fetchone())[0])


MEMORY3_DDL = SOURCE_DDL + """
-- Unified versioned canonical memory items (L1 atomic, L2 situation, L3 portrait/culture, experience)
CREATE TABLE IF NOT EXISTS memory_items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    series_id           TEXT NOT NULL,
    scope_chat_id       INTEGER NOT NULL DEFAULT 0,
    origin_chat_id      INTEGER NOT NULL DEFAULT 0,   -- prevents 2-hop re-ingestion leakage across federated chats!
    visibility_scope    TEXT NOT NULL DEFAULT 'chat', -- chat | global | private
    share_scope         TEXT NOT NULL DEFAULT 'federated', -- federated | local
    family              TEXT NOT NULL,                -- atomic | situation | portrait | culture | experience
    kind                TEXT NOT NULL DEFAULT 'fact', -- fact | preference | open_loop | meme | event | situation | portrait | culture | insight
    subject_user_id     INTEGER NOT NULL DEFAULT 0,
    slot_key            TEXT NOT NULL DEFAULT '',
    statement           TEXT NOT NULL,
    associative_cues    TEXT NOT NULL DEFAULT '',     -- up to 8 Russian source-grounded cue phrases
    provenance          TEXT NOT NULL DEFAULT 'inferred', -- admin_policy | self_confirmed | self_asserted | peer_report | inferred | joke | legacy_unknown
    authority_tier      INTEGER NOT NULL DEFAULT 0,   -- 0..4 (Eq. 4)
    status              TEXT NOT NULL DEFAULT 'active', -- active | shadow | cooling | archived | superseded | quarantined | erased
    superseded_by_id    INTEGER,
    confidence          REAL NOT NULL DEFAULT 0.5,
    salience            INTEGER NOT NULL DEFAULT 5,
    pinned              INTEGER NOT NULL DEFAULT 0,
    authored_at         REAL NOT NULL,                -- effective real-world time (NEVER refreshed by panel edits!)
    valid_from          REAL NOT NULL,
    valid_to            REAL,
    recorded_at         REAL NOT NULL,                -- transaction time
    modified_at         REAL NOT NULL,
    last_confirmed_at   REAL NOT NULL,
    story_state         TEXT NOT NULL DEFAULT 'unknown',
    last_activity_at    REAL NOT NULL DEFAULT 0.0,
    last_verified_use_at REAL NOT NULL,
    verified_use_count  INTEGER NOT NULL DEFAULT 0,
    version_num         INTEGER NOT NULL DEFAULT 1,
    legacy_ref          TEXT,
    UNIQUE(legacy_ref)
);

CREATE INDEX IF NOT EXISTS idx_mem_items_scope_fam_status
    ON memory_items(scope_chat_id, family, status, authored_at DESC);
CREATE INDEX IF NOT EXISTS idx_mem_items_scope_status_fam
    ON memory_items(scope_chat_id, status, family, superseded_by_id);
CREATE INDEX IF NOT EXISTS idx_mem_items_subject
    ON memory_items(scope_chat_id, subject_user_id, status);
CREATE INDEX IF NOT EXISTS idx_mem_items_series
    ON memory_items(series_id, version_num DESC);
CREATE INDEX IF NOT EXISTS idx_mem_items_superseded_by
    ON memory_items(superseded_by_id) WHERE superseded_by_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_mem_items_active_slot
    ON memory_items(scope_chat_id, subject_user_id, slot_key)
    WHERE status = 'active' AND slot_key != '';

-- Before-images for destructive edits in historical Shadow copies. No story text duplicated.
CREATE TABLE IF NOT EXISTS continuity_history (
    id INTEGER PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL DEFAULT 0,
    event_id INTEGER NOT NULL DEFAULT 0,
    msg_id INTEGER NOT NULL,
    changed_at REAL NOT NULL,
    previous TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_continuity_event ON continuity_history(event_id);
CREATE INDEX IF NOT EXISTS idx_continuity_item ON continuity_history(item_id);
CREATE TRIGGER IF NOT EXISTS purge_story_history AFTER DELETE ON memory_items
BEGIN DELETE FROM continuity_history WHERE item_id=OLD.id; END;

-- Bidirectional evidence ledger (L0 msg <-> memory_item version)
CREATE TABLE IF NOT EXISTS memory_evidence (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    item_version_id  INTEGER NOT NULL,
    chat_id          INTEGER NOT NULL,
    msg_id           INTEGER NOT NULL DEFAULT 0,
    content_rev      INTEGER NOT NULL DEFAULT 1,
    speaker_user_id  INTEGER NOT NULL DEFAULT 0,
    polarity         INTEGER NOT NULL DEFAULT 1,     -- +1 corroborates | -1 contradicts
    authority_tier   INTEGER NOT NULL DEFAULT 0,
    source_event_key TEXT NOT NULL,
    snippet          TEXT NOT NULL DEFAULT '',
    created_at       REAL NOT NULL,
    UNIQUE(item_version_id, source_event_key)
);
CREATE INDEX IF NOT EXISTS idx_mem_ev_item ON memory_evidence(item_version_id);
CREATE INDEX IF NOT EXISTS idx_mem_ev_msg  ON memory_evidence(chat_id, msg_id);

-- Bidirectional derivations (L1 <-> L2 <-> L3/Experience)
CREATE TABLE IF NOT EXISTS memory_derivations (
    parent_version_id  INTEGER NOT NULL,
    derived_version_id INTEGER NOT NULL,
    kind               TEXT NOT NULL DEFAULT 'derived_from',
    created_at         REAL NOT NULL,
    PRIMARY KEY (parent_version_id, derived_version_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_mem_deriv_derived ON memory_derivations(derived_version_id);

-- Multi-speaker privacy & role linkage (forget_me checks ALL people on an item, not just subject_user_id!)
CREATE TABLE IF NOT EXISTS memory_item_people (
    item_version_id INTEGER NOT NULL,
    user_id         INTEGER NOT NULL,
    role            TEXT NOT NULL DEFAULT 'subject', -- speaker | subject | mentioned | participant
    PRIMARY KEY (item_version_id, user_id, role)
);
CREATE INDEX IF NOT EXISTS idx_mem_people_uid ON memory_item_people(user_id, item_version_id);
CREATE INDEX IF NOT EXISTS idx_mem_people_item_uid ON memory_item_people(item_version_id, user_id);

-- Chat-scoped entity aliases
CREATE TABLE IF NOT EXISTS entity_aliases (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id     INTEGER NOT NULL,
    alias_norm  TEXT NOT NULL,
    display     TEXT NOT NULL DEFAULT '',
    user_id     INTEGER NOT NULL,
    valid_from  REAL NOT NULL,
    valid_to    REAL,
    confidence  REAL NOT NULL DEFAULT 0.8,
    UNIQUE(chat_id, alias_norm, user_id)
);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_lookup ON entity_aliases(chat_id, alias_norm);

-- Typed L2 Situation details (Eq. 3 heat & hysteresis)
CREATE TABLE IF NOT EXISTS situation_details (
    item_version_id INTEGER PRIMARY KEY,
    title           TEXT NOT NULL,
    stage           TEXT NOT NULL DEFAULT 'active', -- active | cooling | archived
    heat            REAL NOT NULL DEFAULT 1.0,
    last_obs_at     REAL NOT NULL,
    last_use_at     REAL NOT NULL,
    open_topic_key  TEXT NOT NULL DEFAULT ''
);

-- Typed L3 subjective portrait vector details
CREATE TABLE IF NOT EXISTS portrait_details (
    item_version_id INTEGER PRIMARY KEY,
    display_name    TEXT NOT NULL DEFAULT '',
    username        TEXT NOT NULL DEFAULT '',
    respect         INTEGER NOT NULL DEFAULT 0,
    trust           INTEGER NOT NULL DEFAULT 0,
    friction        INTEGER NOT NULL DEFAULT 0,
    debate_style    TEXT NOT NULL DEFAULT '',
    dynamic_note    TEXT NOT NULL DEFAULT '',
    stage           TEXT NOT NULL DEFAULT ''
);

-- Phase 2 / v11.0 / v13: Relationship timeline (shared Slavik<->person episodes with grounded action/reaction/unresolved/refs; scrubbed by forget_me!)
CREATE TABLE IF NOT EXISTS relationship_events (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id          INTEGER NOT NULL,
    user_id          INTEGER NOT NULL,
    kind             TEXT NOT NULL DEFAULT 'moment', -- moment | inside_joke | debate | help | art | praise | conflict | reconciliation | dream_note | promise | shift
    summary          TEXT NOT NULL,
    msg_id           INTEGER NOT NULL DEFAULT 0,
    salience         INTEGER NOT NULL DEFAULT 5,
    created_at       REAL NOT NULL,
    slavik_action    TEXT NOT NULL DEFAULT '',
    human_reaction   TEXT NOT NULL DEFAULT '',
    unresolved_note  TEXT NOT NULL DEFAULT '',
    note_revision    INTEGER NOT NULL DEFAULT 1,
    resolved_at      REAL NOT NULL DEFAULT 0.0,
    resolved_by_msg_id INTEGER NOT NULL DEFAULT 0,
    used_at          REAL NOT NULL DEFAULT 0.0,
    reaction_msg_id  INTEGER NOT NULL DEFAULT 0,
    evidence_kind    TEXT NOT NULL DEFAULT 'observation', -- observation | impression
    turn_id          TEXT NOT NULL DEFAULT '',
    bot_msg_ids_json TEXT NOT NULL DEFAULT '[]',
    refs_json        TEXT NOT NULL DEFAULT '[]',
    author           TEXT NOT NULL DEFAULT 'legacy', -- slavik | slavik_afterthought | dream | code | extractor | legacy
    status           TEXT NOT NULL DEFAULT 'accepted', -- accepted | candidate | archived
    last_recalled_at REAL NOT NULL DEFAULT 0.0,
    recall_count     INTEGER NOT NULL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS purge_episode_history AFTER DELETE ON relationship_events
BEGIN DELETE FROM continuity_history WHERE event_id=OLD.id; END;
CREATE INDEX IF NOT EXISTS idx_rel_events_chat_user
    ON relationship_events(chat_id, user_id, created_at DESC);
-- Note: idx_rel_events_chat_user_status is created in MemoryEngine.ensure_schema() AFTER ALTER TABLE migration!

-- Phase 3: Nightly Dream ("Сон") run logs & cost/citation observability
CREATE TABLE IF NOT EXISTS dream_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL,
    dream_date    TEXT NOT NULL,
    model         TEXT NOT NULL DEFAULT '',
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0.0,
    summary_md    TEXT NOT NULL DEFAULT '',
    stats_json    TEXT NOT NULL DEFAULT '{}',
    created_at    REAL NOT NULL,
    UNIQUE(chat_id, dream_date)
);
CREATE INDEX IF NOT EXISTS idx_dream_logs_chat
    ON dream_logs(chat_id, dream_date DESC);

-- Associative Graph edges (v6.0 Eq. 2 — zero-LLM creation + persistent admin suppression)
CREATE TABLE IF NOT EXISTS memory_edges (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id             INTEGER NOT NULL,
    src_version         INTEGER NOT NULL,
    dst_version         INTEGER NOT NULL,
    edge_type           TEXT NOT NULL, -- explicit_reference | verified_relation | shared_specific_entity | cooccurrence | causes | contrasts | elaborates | same_series | temporal_next
    direction           TEXT NOT NULL DEFAULT 'directed', -- directed | symmetric
    weight              REAL NOT NULL DEFAULT 0.5,
    basis               TEXT NOT NULL DEFAULT '',
    evidence_ref        TEXT NOT NULL DEFAULT '',
    active              INTEGER NOT NULL DEFAULT 1,
    suppressed_by_admin INTEGER NOT NULL DEFAULT 0,
    suppress_reason     TEXT NOT NULL DEFAULT '',
    created_at          REAL NOT NULL,
    last_used_at        REAL NOT NULL DEFAULT 0.0,
    use_count           INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chat_id, src_version, dst_version, edge_type)
);
CREATE INDEX IF NOT EXISTS idx_mem_edges_out ON memory_edges(chat_id, src_version, active, suppressed_by_admin);
CREATE INDEX IF NOT EXISTS idx_mem_edges_in  ON memory_edges(chat_id, dst_version, active, suppressed_by_admin);

-- Durable erasure fences (survive backfill & backup restore!)
CREATE TABLE IF NOT EXISTS memory_erasure_fences (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL, -- 0 = all chats
    user_id       INTEGER NOT NULL,
    global_epoch  INTEGER NOT NULL DEFAULT 0,
    chat_epoch    INTEGER NOT NULL DEFAULT 0,
    cutoff_ts     REAL NOT NULL,
    receipt_json  TEXT NOT NULL DEFAULT '{}',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mem_fences_uid ON memory_erasure_fences(user_id, chat_id, created_at DESC);

-- Inheritable memory policy (global scope_chat_id=0 + per-chat override)
CREATE TABLE IF NOT EXISTS memory_policy (
    scope_chat_id INTEGER PRIMARY KEY,
    mode          TEXT NOT NULL DEFAULT 'pro', -- legacy | lite | pro | ultra
    config_json   TEXT NOT NULL DEFAULT '{}',
    policy_ver    INTEGER NOT NULL DEFAULT 1,
    updated_at    REAL NOT NULL
);

-- Cache-stable published L2/L3 world snapshots (NO volatile heat inside bytes!)
CREATE TABLE IF NOT EXISTS memory_snapshots (
    chat_id         INTEGER PRIMARY KEY,
    snapshot_ver    INTEGER NOT NULL DEFAULT 1,
    content_hash    TEXT NOT NULL DEFAULT '',
    world_text      TEXT NOT NULL DEFAULT '',
    included_ids    TEXT NOT NULL DEFAULT '[]',
    published_at    REAL NOT NULL
);

-- Async System 2 jobs (Reflect / Defrag / Reindex / Migrate / Snapshot) with cancel & progress
CREATE TABLE IF NOT EXISTS memory_jobs (
    id           TEXT PRIMARY KEY,
    chat_id      INTEGER NOT NULL DEFAULT 0,
    job_type     TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'queued', -- queued | running | completed | failed | cancelled
    progress_pct INTEGER NOT NULL DEFAULT 0,
    detail       TEXT NOT NULL DEFAULT '',
    result_json  TEXT NOT NULL DEFAULT '{}',
    created_at   REAL NOT NULL,
    updated_at   REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mem_jobs_status ON memory_jobs(status, created_at DESC);

-- Verified-use feedback ledger (NEVER incremented by prompt injection or preview!)
CREATE TABLE IF NOT EXISTS memory_verified_uses (
    turn_id         TEXT NOT NULL,
    item_version_id INTEGER NOT NULL,
    use_kind        TEXT NOT NULL DEFAULT 'delivered_reference',
    created_at      REAL NOT NULL,
    PRIMARY KEY (turn_id, item_version_id, use_kind)
);

-- Conformal Eq. 1 null maxima calibration per (scope_key, lane)
CREATE TABLE IF NOT EXISTS memory_null_calibrations (
    scope_key    TEXT NOT NULL,
    lane         TEXT NOT NULL, -- lexical | dense
    corpus_rev   INTEGER NOT NULL DEFAULT 1,
    encoder_id   TEXT NOT NULL DEFAULT '',
    maxima_json  TEXT NOT NULL DEFAULT '[]',
    updated_at   REAL NOT NULL,
    PRIMARY KEY (scope_key, lane)
);

-- Ref Engine 2.0: Visual Entity Registry (community_oc vs public_canon vs real_person)
CREATE TABLE IF NOT EXISTS visual_entities (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id             INTEGER NOT NULL DEFAULT 0,
    slug                TEXT NOT NULL,
    name                TEXT NOT NULL,
    aliases             TEXT NOT NULL DEFAULT '',
    namespace           TEXT NOT NULL DEFAULT 'community_oc', -- community_oc | public_canon | real_person
    anchor_media_ids    TEXT NOT NULL DEFAULT '[]',
    must_have           TEXT NOT NULL DEFAULT '',
    not_to_confuse_with TEXT NOT NULL DEFAULT '',
    canon_source_url    TEXT NOT NULL DEFAULT '',
    updated_at          REAL NOT NULL,
    UNIQUE(chat_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_vis_ent_chat ON visual_entities(chat_id, namespace);
-- Source-backed observations, never federated. No copy of the original image.
CREATE TABLE IF NOT EXISTS visual_sightings (
    chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, slug TEXT NOT NULL,
    name TEXT NOT NULL, subject_id INTEGER NOT NULL DEFAULT 0,
    source_user INTEGER NOT NULL, source_kind TEXT NOT NULL, proof_id INTEGER NOT NULL DEFAULT 0,
    appearance TEXT NOT NULL, location TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL, changed_at REAL NOT NULL,
    PRIMARY KEY(chat_id,msg_id,slug)
);
CREATE TABLE IF NOT EXISTS visual_fragments (
    chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL, slug TEXT NOT NULL,
    box TEXT NOT NULL, descriptor BLOB NOT NULL,
    PRIMARY KEY(chat_id,msg_id,slug)
);
CREATE TRIGGER IF NOT EXISTS visual_fragment_removed AFTER DELETE ON visual_sightings BEGIN
    DELETE FROM visual_fragments WHERE chat_id=OLD.chat_id AND msg_id=OLD.msg_id AND slug=OLD.slug;
END;
CREATE INDEX IF NOT EXISTS visual_sightings_subject ON visual_sightings(chat_id,subject_id,changed_at);
CREATE INDEX IF NOT EXISTS visual_sightings_slug ON visual_sightings(chat_id,slug,changed_at);
CREATE INDEX IF NOT EXISTS visual_proof ON visual_sightings(chat_id,proof_id);
CREATE TRIGGER IF NOT EXISTS visual_source_removed AFTER DELETE ON messages BEGIN
    DELETE FROM visual_sightings WHERE chat_id=OLD.chat_id AND msg_id=OLD.msg_id;
    DELETE FROM visual_sightings WHERE chat_id=OLD.chat_id AND proof_id=OLD.msg_id;
END;
CREATE TRIGGER IF NOT EXISTS visual_source_edited AFTER UPDATE OF text,media_type,sender_id ON messages
WHEN NEW.text IS NOT OLD.text OR NEW.media_type IS NOT OLD.media_type OR NEW.sender_id IS NOT OLD.sender_id
BEGIN
    DELETE FROM visual_sightings WHERE chat_id=OLD.chat_id AND msg_id=OLD.msg_id;
    DELETE FROM visual_sightings WHERE chat_id=OLD.chat_id AND proof_id=OLD.msg_id;
END;


-- Ref Engine 2.0: Separated media index (caption_text vs ocr_text ON PIXELS vs visual_desc)
CREATE TABLE IF NOT EXISTS media_ocr_index (
    chat_id       INTEGER NOT NULL,
    source_kind   TEXT NOT NULL, -- msg | vault | sticker_pack
    source_ref    TEXT NOT NULL, -- msg_id | vault_id | pack:doc_id
    media_kind    TEXT NOT NULL DEFAULT 'photo',
    file_path     TEXT NOT NULL DEFAULT '',
    caption_text  TEXT NOT NULL DEFAULT '',
    ocr_text      TEXT NOT NULL DEFAULT '',
    visual_desc   TEXT NOT NULL DEFAULT '',
    updated_at    REAL NOT NULL,
    PRIMARY KEY (chat_id, source_kind, source_ref)
);

CREATE VIRTUAL TABLE IF NOT EXISTS media_ocr_fts USING fts5(
    scope,
    caption_text,
    ocr_text,
    visual_desc,
    source_kind UNINDEXED,
    source_ref UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 0'
);

-- High-speed scope-indexed FTS5 for Memory 3.0 (11.3x faster via indexed scope token!)
CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts_v3 USING fts5(
    scope,
    entity_aliases,
    body,
    associative_cues,
    item_id UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 0'
);

-- v6.0 Artifact versioning (exact chart/image/document provenance for surgical edits)
CREATE TABLE IF NOT EXISTS artifact_versions (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id       INTEGER NOT NULL,
    msg_id        INTEGER NOT NULL DEFAULT 0,
    artifact_key  TEXT NOT NULL,
    version_num   INTEGER NOT NULL DEFAULT 1,
    file_path     TEXT NOT NULL,
    recipe_code   TEXT NOT NULL DEFAULT '',
    meta_json     TEXT NOT NULL DEFAULT '{}',
    created_at    REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_art_ver_chat ON artifact_versions(chat_id, artifact_key, version_num DESC);

-- Cross-Chat Federation links (canonical chat_a < chat_b; bilateral precedence: blocked/isolated veto everything)
CREATE TABLE IF NOT EXISTS chat_federation_links (
    chat_a               INTEGER NOT NULL,
    chat_b               INTEGER NOT NULL,
    status               TEXT NOT NULL DEFAULT 'auto', -- auto | linked | blocked
    overlap_ratio        REAL NOT NULL DEFAULT 0.0,
    jaccard              REAL NOT NULL DEFAULT 0.0,
    shared_users         INTEGER NOT NULL DEFAULT 0,
    shared_user_ids_json TEXT NOT NULL DEFAULT '[]',
    origin               TEXT NOT NULL DEFAULT 'auto_overlap', -- auto_overlap | admin
    updated_at           REAL NOT NULL,
    PRIMARY KEY (chat_a, chat_b)
);
CREATE INDEX IF NOT EXISTS idx_fed_links_status ON chat_federation_links(status, updated_at DESC);

-- Cache-preserving strided dialogue sliding window state (persisted monotonic anchor per chat/thread)
CREATE TABLE IF NOT EXISTS chat_window_state (
    chat_id        INTEGER NOT NULL,
    thread_id      INTEGER NOT NULL DEFAULT 0,
    anchor_msg_id  INTEGER NOT NULL DEFAULT 0,
    window_size    INTEGER NOT NULL DEFAULT 50,
    updated_at     REAL NOT NULL,
    PRIMARY KEY (chat_id, thread_id)
);

-- Search 2.0: Lightweight per-chat people directory (names, usernames, nicknames/aliases — ~50KB, zero full-chat dump!)
-- Search Working Memory sliding window (persists recent search/investigation findings across turns & feeds Dream)
CREATE TABLE IF NOT EXISTS search_findings (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id        INTEGER NOT NULL,
    thread_id      INTEGER NOT NULL DEFAULT 0,
    tool_name      TEXT NOT NULL,
    query_summary  TEXT NOT NULL,
    compact_digest TEXT NOT NULL,
    full_payload   TEXT NOT NULL,
    msg_ids_json   TEXT NOT NULL DEFAULT '[]',
    people_json    TEXT NOT NULL DEFAULT '[]',
    promoted       INTEGER NOT NULL DEFAULT 0,
    created_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_search_findings_chat
    ON search_findings(chat_id, created_at DESC);

-- Controlled Self-Evolution layer (sparse, versioned, evidence-grounded; separate from immutable SLAVIK_SELF_CORE)
CREATE TABLE IF NOT EXISTS self_evolution (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_chat_id  INTEGER NOT NULL DEFAULT 0,
    category       TEXT NOT NULL DEFAULT 'view', -- view | habit | community_note | lesson | taste
    topic          TEXT NOT NULL,
    statement      TEXT NOT NULL,
    prev_statement TEXT NOT NULL DEFAULT '',
    evidence_ref   TEXT NOT NULL DEFAULT '',
    origin         TEXT NOT NULL DEFAULT 'self', -- self | dream | finding
    version_num    INTEGER NOT NULL DEFAULT 1,
    salience       INTEGER NOT NULL DEFAULT 5,
    status         TEXT NOT NULL DEFAULT 'active', -- active | cooled | archived
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_self_evo_scope
    ON self_evolution(scope_chat_id, status, salience DESC, updated_at DESC);

-- v13 Voluntary Personal Visual & Sticker Memory links (1 technical object <-> many contextual memories!)
CREATE TABLE IF NOT EXISTS memory_media_links (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    item_version_id INTEGER NOT NULL,
    scope_chat_id   INTEGER NOT NULL DEFAULT 0,
    media_source    TEXT NOT NULL, -- sticker | gif | vault | chat_msg | art_gen | visual_entity
    media_key       TEXT NOT NULL, -- doc:<id> | vault:<id> | msg:<chat>:<msg> | art:<chat>:<msg> | ent:<slug>
    role_in_memory  TEXT NOT NULL DEFAULT 'subject', -- subject | favorite | source_ref | delivered_art | reaction_sticker
    created_at      REAL NOT NULL,
    UNIQUE(item_version_id, media_source, media_key, role_in_memory)
);
CREATE INDEX IF NOT EXISTS idx_mem_media_item ON memory_media_links(item_version_id);
CREATE INDEX IF NOT EXISTS idx_mem_media_key  ON memory_media_links(media_source, media_key, scope_chat_id);
CREATE INDEX IF NOT EXISTS idx_mem_media_scope ON memory_media_links(scope_chat_id, item_version_id);

-- v13 Durable delivered-media map (chat_id, msg_id) -> object (survives restarts for late reaction feedback!)
CREATE TABLE IF NOT EXISTS sent_media_log (
    chat_id      INTEGER NOT NULL,
    msg_id       INTEGER NOT NULL,
    media_source TEXT NOT NULL, -- sticker | gif | vault | art_gen
    media_key    TEXT NOT NULL,
    turn_id      TEXT NOT NULL DEFAULT '',
    created_at   REAL NOT NULL,
    PRIMARY KEY (chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS idx_sent_media_ts ON sent_media_log(created_at DESC);

-- v37.28 Structured Dossiers for people, OCs, fandom canons, and bots (sparse JSON sections + epistemic provenance)
CREATE TABLE IF NOT EXISTS entity_dossiers (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_chat_id      INTEGER NOT NULL,
    entity_kind        TEXT NOT NULL DEFAULT 'person', -- person | oc | canon | bot
    entity_key         TEXT NOT NULL,                  -- u:<uid> | oc:<slug> | canon:<slug> | bot:<slug>
    user_id            INTEGER NOT NULL DEFAULT 0,     -- TG user_id for person; 0 for OC/canon/bot
    owner_user_id      INTEGER NOT NULL DEFAULT 0,     -- owner TG user_id for OCs
    display_name       TEXT NOT NULL DEFAULT '',
    raw_display_name   TEXT NOT NULL DEFAULT '',       -- preserves raw TG nick with [pronouns] and #tags
    username           TEXT NOT NULL DEFAULT '',
    visual_entity_slug TEXT NOT NULL DEFAULT '',       -- optional link to visual_entities for art generation
    share_scope        TEXT NOT NULL DEFAULT 'federated', -- federated | local
    sections_json      TEXT NOT NULL DEFAULT '{}',
    field_meta_json    TEXT NOT NULL DEFAULT '{}',
    authority_tier     INTEGER NOT NULL DEFAULT 1,
    created_at         REAL NOT NULL,
    updated_at         REAL NOT NULL,
    UNIQUE(scope_chat_id, entity_key)
);
CREATE INDEX IF NOT EXISTS idx_dossiers_chat_kind ON entity_dossiers(scope_chat_id, entity_kind, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_dossiers_user      ON entity_dossiers(user_id, scope_chat_id);
CREATE INDEX IF NOT EXISTS idx_dossiers_owner     ON entity_dossiers(owner_user_id, scope_chat_id);

-- v37.28 Explicit relations & ships with consent/veto immunity
CREATE TABLE IF NOT EXISTS entity_relations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_chat_id   INTEGER NOT NULL,
    src_key         TEXT NOT NULL,
    dst_key         TEXT NOT NULL,
    src_label       TEXT NOT NULL DEFAULT '',
    dst_label       TEXT NOT NULL DEFAULT '',
    rel_type        TEXT NOT NULL DEFAULT 'relation', -- ship | friend | rival | owner_of | family | ally | meme_pair | teammate | relation
    status          TEXT NOT NULL DEFAULT 'active',   -- canon | mutual | joke | one_sided | rejected | vetoed_by_target | past | active
    epistemic_stance TEXT NOT NULL DEFAULT 'peer_report',
    ship_name       TEXT NOT NULL DEFAULT '',
    note            TEXT NOT NULL DEFAULT '',
    asserted_by_uid INTEGER NOT NULL DEFAULT 0,
    vetoed_by_uid   INTEGER NOT NULL DEFAULT 0,
    vetoed_by_uids_json TEXT NOT NULL DEFAULT '[]',
    source_msg_id   INTEGER NOT NULL DEFAULT 0,
    share_scope     TEXT NOT NULL DEFAULT 'federated',
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    UNIQUE(scope_chat_id, src_key, dst_key, rel_type)
);
CREATE INDEX IF NOT EXISTS idx_relations_chat_type ON entity_relations(scope_chat_id, rel_type, status);
CREATE INDEX IF NOT EXISTS idx_relations_src       ON entity_relations(scope_chat_id, src_key);
CREATE INDEX IF NOT EXISTS idx_relations_dst       ON entity_relations(scope_chat_id, dst_key);
"""

async def save_story_state(conn, row, mid, now):
    if row["kind"] not in ("open_loop", "storyline"):
        return
    import json
    fields = ("status", "story_state", "valid_to", "modified_at", "superseded_by_id",
              "version_num", "last_activity_at", "last_confirmed_at", "salience")
    await conn.execute(
        "INSERT INTO continuity_history(chat_id,item_id,msg_id,changed_at,previous) VALUES(?,?,?,?,?)",
        (row["scope_chat_id"], row["id"], mid, now, json.dumps({k: row[k] for k in fields})))

# Installed by SkillStore on startup or first use, independently of the core memory migration.
OPERATIONAL_DDL = """
CREATE TABLE IF NOT EXISTS operational_skills (
    item_version_id     INTEGER PRIMARY KEY,
    capability          TEXT NOT NULL,
    task_family         TEXT NOT NULL,
    routing_json        TEXT NOT NULL DEFAULT '{}',
    execution_json      TEXT NOT NULL DEFAULT '{}',
    schema_version      INTEGER NOT NULL DEFAULT 1,
    source_turn_id      TEXT NOT NULL DEFAULT '',
    source_operation_id TEXT NOT NULL DEFAULT '',
    source_content_rev  INTEGER NOT NULL DEFAULT 1,
    mutation_key        TEXT NOT NULL UNIQUE,
    created_at          REAL NOT NULL
);
CREATE TRIGGER IF NOT EXISTS purge_skill AFTER DELETE ON memory_items
BEGIN DELETE FROM operational_skills WHERE item_version_id=OLD.id; END;
CREATE TRIGGER IF NOT EXISTS erase_skill AFTER UPDATE OF status ON memory_items
WHEN NEW.status='erased'
BEGIN DELETE FROM operational_skills WHERE item_version_id=NEW.id; END;
"""
