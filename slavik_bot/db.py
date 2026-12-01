from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any, Optional
import aiosqlite


def lore_vec_ref_id(slug: str) -> int:
    """Stable integer ref_id in vec_index for a lore slug."""
    return int(hashlib.sha256(str(slug).encode("utf-8")).hexdigest()[:8], 16) % 2_000_000_000


def _norm_text(s: str) -> str:
    """Normalization used for de-duplication of facts / palace drawers."""
    s = str(s or "").casefold().replace("ё", "е")
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _escape_like(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


PALACE_MAX_PER_CHAT = 400

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;
PRAGMA synchronous=NORMAL;
PRAGMA temp_store=MEMORY;
PRAGMA cache_size=-8000;

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at REAL NOT NULL
);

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
    voice_override TEXT NOT NULL DEFAULT '',
    persona_id TEXT NOT NULL DEFAULT 'slavik',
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

CREATE TABLE IF NOT EXISTS user_dossiers (
    user_id INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    facts_json TEXT NOT NULL DEFAULT '[]',
    msg_count_since_update INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0
);


CREATE TABLE IF NOT EXISTS dossier_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL DEFAULT 0,
    fact TEXT NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(user_id, chat_id, fact)
);
CREATE INDEX IF NOT EXISTS idx_dossier_facts_chat_user ON dossier_facts(chat_id, user_id);

CREATE TABLE IF NOT EXISTS subscriptions (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    tier TEXT NOT NULL DEFAULT 'free',
    expires_at REAL,
    bonus_msg INTEGER NOT NULL DEFAULT 0,
    bonus_art INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, user_id)
);

CREATE TABLE IF NOT EXISTS usage_daily (
    day TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    msg_used INTEGER NOT NULL DEFAULT 0,
    art_used INTEGER NOT NULL DEFAULT 0,
    warned_msg INTEGER NOT NULL DEFAULT 0,
    warned_art INTEGER NOT NULL DEFAULT 0,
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
    extra_msg INTEGER NOT NULL DEFAULT 0,
    extra_art INTEGER NOT NULL DEFAULT 0,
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
    created_at REAL NOT NULL DEFAULT 0
);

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

CREATE TABLE IF NOT EXISTS memory_palace (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL DEFAULT 0,
    hall TEXT NOT NULL DEFAULT 'facts',
    room TEXT NOT NULL DEFAULT 'general',
    quote TEXT NOT NULL,
    keywords TEXT NOT NULL DEFAULT '',
    salience INTEGER NOT NULL DEFAULT 5,
    created_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_palace_chat ON memory_palace(chat_id, salience DESC, id DESC);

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

CREATE TABLE IF NOT EXISTS person_portraits (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    portrait TEXT NOT NULL DEFAULT '',
    debate_style TEXT NOT NULL DEFAULT '',
    dynamic_note TEXT NOT NULL DEFAULT '',
    respect INTEGER NOT NULL DEFAULT 0,
    trust INTEGER NOT NULL DEFAULT 0,
    friction INTEGER NOT NULL DEFAULT 0,
    msg_count_since_update INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_portraits_chat_upd ON person_portraits(chat_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS experience_journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL DEFAULT 0,
    episode_type TEXT NOT NULL DEFAULT 'social',
    situation TEXT NOT NULL,
    lesson TEXT NOT NULL,
    people_json TEXT NOT NULL DEFAULT '[]',
    salience INTEGER NOT NULL DEFAULT 5,
    times_recalled INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    last_used_at REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_exp_chat_active ON experience_journal(chat_id, active, salience DESC, id DESC);

CREATE TABLE IF NOT EXISTS memory_epochs (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    epoch INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_chat_sender_ts ON messages(chat_id, sender_id, ts DESC);
CREATE INDEX IF NOT EXISTS idx_turn_traces_chat_id ON turn_traces(chat_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_vec_chat_thread_ts ON vec_index(chat_id, thread_id, ts DESC);
"""

MIGRATIONS: list[tuple[str, str, str]] = [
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
    ("user_dossiers", "rapport", "INTEGER NOT NULL DEFAULT 0"),
    ("user_dossiers", "annoyance", "INTEGER NOT NULL DEFAULT 0"),
    ("audit_log", "cached_tokens", "INTEGER NOT NULL DEFAULT 0"),
    ("messages", "thread_id", "INTEGER NOT NULL DEFAULT 0"),
    ("memory_palace", "thread_id", "INTEGER NOT NULL DEFAULT 0"),
    ("agenda_items", "recurrence", "TEXT NOT NULL DEFAULT ''"),
    ("agenda_items", "created_by", "INTEGER NOT NULL DEFAULT 0"),
    ("agenda_items", "thread_id", "INTEGER NOT NULL DEFAULT 0"),
    ("personas", "voice_id", "TEXT NOT NULL DEFAULT ''"),
    ("personas", "tts_provider", "TEXT NOT NULL DEFAULT ''"),
    ("dossier_facts", "shareable", "INTEGER NOT NULL DEFAULT 0"),
    ("dossier_facts", "expires_at", "REAL NOT NULL DEFAULT 0"),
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
]


class Database:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.conn: Optional[aiosqlite.Connection] = None
        self._vec_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        # SQLite's built-in lower() is ASCII-only; override with full Unicode lower() for Cyrillic queries.
        await self.conn.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
        await self.conn.executescript(SCHEMA_SQL)
        await self._apply_migrations()
        await self._sync_vec_fts_rowids()
        await self.conn.commit()

    async def _sync_vec_fts_rowids(self) -> None:
        """One-time migration ensuring vec_fts.rowid == vec_index.id (O(log N) updates, zero duplicates)."""
        try:
            cur = await self.conn.execute("SELECT 1 FROM vec_fts WHERE rowid != vec_id LIMIT 1")
            needs_rebuild = (await cur.fetchone()) is not None
            if not needs_rebuild:
                cur_dup = await self.conn.execute(
                    "SELECT (SELECT COUNT(*) FROM vec_fts) AS fts_cnt, (SELECT COUNT(*) FROM vec_index) AS idx_cnt"
                )
                r = await cur_dup.fetchone()
                if r and int(r["fts_cnt"]) != int(r["idx_cnt"]):
                    needs_rebuild = True
            if needs_rebuild:
                await self.conn.execute("SAVEPOINT fts_sync")
                try:
                    await self.conn.execute("DELETE FROM vec_fts")
                    await self.conn.execute(
                        "INSERT INTO vec_fts(rowid, text, author, vec_id, chat_id, kind) "
                        "SELECT id, text, author, id, chat_id, kind FROM vec_index"
                    )
                    await self.conn.execute("RELEASE SAVEPOINT fts_sync")
                except Exception:
                    await self.conn.execute("ROLLBACK TO SAVEPOINT fts_sync")
                    await self.conn.execute("RELEASE SAVEPOINT fts_sync")
                    raise
        except Exception:
            pass

    async def _apply_migrations(self) -> None:
        cols_cache: dict[str, set[str]] = {}
        for table, col, ddl in MIGRATIONS:
            if table not in cols_cache:
                cur = await self.conn.execute(f"PRAGMA table_info({table})")
                cols_cache[table] = {r["name"] for r in await cur.fetchall()}
            if col not in cols_cache[table]:
                await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                cols_cache[table].add(col)
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_chat_thread_ts ON messages(chat_id, thread_id, ts DESC)"
        )

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()
            self.conn = None

    # ---- Settings ----
    async def get_setting(self, key: str, default: str = "") -> str:
        cur = await self.conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.conn.execute(
            "INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, str(value), time.time()),
        )
        await self.conn.commit()

    async def get_all_settings(self) -> dict[str, str]:
        cur = await self.conn.execute("SELECT key, value FROM settings")
        return {r["key"]: r["value"] for r in await cur.fetchall()}

    # ---- Chats ----
    async def upsert_chat(
        self, chat_id: int, title: str = "", username: str = "", chat_type: str = ""
    ) -> dict[str, Any]:
        now = time.time()
        ins_type = chat_type or "group"
        upd_type = chat_type or ""
        await self.conn.execute(
            """
            INSERT INTO chats(chat_id, title, username, chat_type, updated_at)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE chats.title END,
                username = CASE WHEN excluded.username != '' THEN excluded.username ELSE chats.username END,
                chat_type = CASE WHEN ? != '' THEN ? ELSE chats.chat_type END,
                updated_at = excluded.updated_at
            """,
            (chat_id, title or "", username or "", ins_type, now, upd_type, upd_type),
        )
        await self.conn.commit()
        return await self.get_chat(chat_id)

    async def get_chat(self, chat_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM chats WHERE chat_id = ?", (chat_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_chats(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM chats ORDER BY enabled DESC, updated_at DESC")
        return [dict(r) for r in await cur.fetchall()]

    async def update_chat(self, chat_id: int, **fields: Any) -> dict[str, Any]:
        allowed = {
            "title", "username", "chat_type", "enabled",
            "daily_msg_limit", "daily_art_limit",
            "user_daily_msg_limit", "user_daily_art_limit", "art_cooldown_sec",
            "limit_stub_text", "dynamic_limits_enabled",
            "dynamic_active_users_threshold", "dynamic_chat_budget_pct",
            "model_override", "aux_model_override", "vision_model_override",
            "audio_model_override", "supervisor_model_override",
            "image_model_override", "voice_override",
            "persona_id", "allow_art", "allow_voice", "allow_stickers",
            "allow_user_save_stickers", "allow_reactions", "allow_spontaneous",
            "allow_nsfw", "spontaneous_chance", "cross_chat_visible",
            "active_hours", "custom_note",
            # v2 columns (were silently dropped by the panel PATCH before)
            "allow_sandbox", "sandbox_owner_only", "human_typos",
            "allow_deletion_react", "allow_proactive", "allow_tg_links",
            # v4.1+ first-class per-chat strict limits & pacing controls
            "max_burst_override", "allow_progress_updates", "silent_on_limit",
            "strict_hard_limits", "limit_owner",
        }
        clean = {k: v for k, v in fields.items() if k in allowed}
        if not await self.get_chat(chat_id):
            await self.upsert_chat(chat_id)
        if clean:
            clean["updated_at"] = time.time()
            sets = ", ".join(f"{k} = ?" for k in clean)
            vals = list(clean.values()) + [chat_id]
            await self.conn.execute(f"UPDATE chats SET {sets} WHERE chat_id = ?", vals)
            await self.conn.commit()
        return await self.get_chat(chat_id)

    # ---- Messages ----
    async def save_message(
        self,
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str,
        reply_to_msg_id: Optional[int],
        text: str,
        media_type: str = "",
        media_desc: str = "",
        is_bot: bool = False,
        ts: Optional[float] = None,
        max_keep: int = 4000,
        commit: bool = True,
        thread_id: int = 0,
    ) -> None:
        now = ts or time.time()
        # Upsert that PRESERVES the original timestamp / reply link / description of an already stored
        # message (re-saving a message to attach a media description must not move it to the end of the
        # history or drop who it replied to).
        await self.conn.execute(
            """
            INSERT INTO messages
            (chat_id, msg_id, sender_id, sender_name, sender_username, reply_to_msg_id, text, media_type, media_desc, is_bot, ts, thread_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                sender_name = CASE WHEN excluded.sender_name != '' THEN excluded.sender_name ELSE messages.sender_name END,
                sender_username = CASE WHEN excluded.sender_username != '' THEN excluded.sender_username ELSE messages.sender_username END,
                reply_to_msg_id = COALESCE(messages.reply_to_msg_id, excluded.reply_to_msg_id),
                text = CASE WHEN excluded.text != '' THEN excluded.text ELSE messages.text END,
                media_type = CASE WHEN excluded.media_type != '' THEN excluded.media_type ELSE messages.media_type END,
                media_desc = CASE WHEN excluded.media_desc != '' THEN excluded.media_desc ELSE messages.media_desc END
            """,
            (
                chat_id, msg_id, sender_id, sender_name or "", sender_username or "",
                reply_to_msg_id, text or "", media_type or "", media_desc or "",
                1 if is_bot else 0, now, int(thread_id or 0),
            ),
        )
        if msg_id % 100 == 0:
            pcur = await self.conn.execute(
                """
                SELECT msg_id FROM messages WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM messages WHERE chat_id = ? ORDER BY ts DESC LIMIT ?
                )
                """,
                (chat_id, chat_id, max_keep),
            )
            pruned_mids = [int(r["msg_id"]) for r in await pcur.fetchall()]
            if pruned_mids:
                await self.conn.execute(
                    """
                    DELETE FROM messages WHERE chat_id = ? AND id NOT IN (
                        SELECT id FROM messages WHERE chat_id = ? ORDER BY ts DESC LIMIT ?
                    )
                    """,
                    (chat_id, chat_id, max_keep),
                )
                for i in range(0, len(pruned_mids), 400):
                    chunk = pruned_mids[i : i + 400]
                    ph = ",".join("?" for _ in chunk)
                    await self._delete_vec_by_query(
                        f"chat_id = ? AND kind = 'msg' AND ref_id IN ({ph})",
                        [int(chat_id), *chunk],
                        commit=False,
                    )
        if commit:
            await self.conn.commit()

    async def get_recent_messages(
        self, chat_id: int, limit: int = 80, thread_id: Optional[int] = None
    ) -> list[dict[str, Any]]:
        if thread_id is not None and int(thread_id) > 0:
            cur = await self.conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND thread_id = ? ORDER BY ts DESC LIMIT ?",
                (chat_id, int(thread_id), limit),
            )
        else:
            cur = await self.conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? ORDER BY ts DESC LIMIT ?",
                (chat_id, limit),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def search_messages(
        self, chat_id: int, query: str, sender_filter: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        q = f"%{_escape_like((query or '').strip().lower())}%"
        if sender_filter.strip():
            sf = f"%{_escape_like(sender_filter.strip().lstrip('@').lower())}%"
            cur = await self.conn.execute(
                """
                SELECT * FROM messages
                WHERE chat_id = ? AND lower(text || ' ' || media_desc) LIKE ? ESCAPE '\\'
                  AND (lower(sender_name) LIKE ? ESCAPE '\\' OR lower(sender_username) LIKE ? ESCAPE '\\')
                ORDER BY ts DESC LIMIT ?
                """,
                (chat_id, q, sf, sf, limit),
            )
        else:
            cur = await self.conn.execute(
                """
                SELECT * FROM messages
                WHERE chat_id = ? AND lower(text || ' ' || media_desc) LIKE ? ESCAPE '\\'
                ORDER BY ts DESC LIMIT ?
                """,
                (chat_id, q, limit),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def get_messages_since(self, chat_id: int, after_msg_id: int, limit: int = 500) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id > ? ORDER BY msg_id ASC LIMIT ?",
            (chat_id, after_msg_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_messages_today(self, chat_id: int, start_ts: float, limit: int = 500) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND ts >= ? ORDER BY ts DESC LIMIT ?",
            (chat_id, start_ts, limit),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def get_message_by_id(self, chat_id: int, msg_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND msg_id = ?",
            (chat_id, msg_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_messages_by_ids(self, chat_id: int, msg_ids: list[int]) -> dict[int, dict[str, Any]]:
        """Batch-fetch stored messages by IDs for hydrating out-of-window reply targets."""
        ids = list(dict.fromkeys(int(i) for i in (msg_ids or []) if int(i) > 0))[:40]
        if not ids:
            return {}
        ph = ",".join("?" for _ in ids)
        cur = await self.conn.execute(
            f"SELECT * FROM messages WHERE chat_id = ? AND msg_id IN ({ph})",
            [int(chat_id), *ids],
        )
        return {int(r["msg_id"]): dict(r) for r in await cur.fetchall()}

    async def get_recent_bot_interactions(
        self, chat_id: int, limit: int = 6, thread_id: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Return Slavik's recent replies in this chat (optionally thread-scoped), enriched with trigger msg context."""
        lim = max(1, min(15, int(limit or 6)))
        if thread_id is not None and int(thread_id) > 0:
            cur = await self.conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND is_bot = 1 AND thread_id = ? ORDER BY ts DESC LIMIT ?",
                (int(chat_id), int(thread_id), lim),
            )
        else:
            cur = await self.conn.execute(
                "SELECT * FROM messages WHERE chat_id = ? AND is_bot = 1 ORDER BY ts DESC LIMIT ?",
                (int(chat_id), lim),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        if not rows:
            return []
        rows.reverse()
        rids = [int(r["reply_to_msg_id"]) for r in rows if r.get("reply_to_msg_id")]
        parents = await self.get_messages_by_ids(chat_id, rids) if rids else {}
        out: list[dict[str, Any]] = []
        for r in rows:
            rid = int(r["reply_to_msg_id"]) if r.get("reply_to_msg_id") else 0
            p_row = parents.get(rid) if rid else None
            item = dict(r)
            if p_row:
                item["trigger_msg_id"] = int(p_row["msg_id"])
                item["trigger_sender"] = str(p_row.get("sender_name") or "")
                item["trigger_text"] = str(p_row.get("text") or "")
                item["trigger_media_desc"] = str(p_row.get("media_desc") or "")
            elif rid:
                item["trigger_msg_id"] = rid
            out.append(item)
        return out

    async def count_messages_since(self, chat_id: int, after_msg_id: int) -> int:
        cur = await self.conn.execute(
            "SELECT count(*) AS cnt FROM messages WHERE chat_id = ? AND msg_id > ?",
            (int(chat_id), int(after_msg_id or 0)),
        )
        row = await cur.fetchone()
        return int(row["cnt"] or 0) if row else 0

    async def update_message_media_desc(self, chat_id: int, msg_id: int, media_desc: str) -> None:
        desc = (media_desc or "").strip()[:700]
        if not desc:
            return
        await self.conn.execute(
            "UPDATE messages SET media_desc=? WHERE chat_id=? AND msg_id=?",
            (desc, int(chat_id), int(msg_id)),
        )
        await self.conn.commit()

    async def get_vault_desc_by_msg_id(self, chat_id: int, source_msg_id: int) -> str:
        cur = await self.conn.execute(
            "SELECT vision_desc FROM media_vault WHERE chat_id=? AND source_msg_id=? AND vision_desc != '' ORDER BY id DESC LIMIT 1",
            (int(chat_id), int(source_msg_id)),
        )
        row = await cur.fetchone()
        return str(row["vision_desc"] or "").strip() if row else ""

    async def get_media_descs_map(self, chat_id: int, msg_ids: list[int]) -> dict[int, str]:
        """Batch-fetch cached vision descriptions for live Telegram messages."""
        ids = [int(i) for i in (msg_ids or []) if int(i) > 0]
        if not ids:
            return {}
        out: dict[int, str] = {}
        for i in range(0, len(ids), 400):
            chunk = ids[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            cur = await self.conn.execute(
                f"SELECT msg_id, media_desc FROM messages WHERE chat_id = ? AND media_desc != '' AND msg_id IN ({ph})",
                [chat_id, *chunk],
            )
            for row in await cur.fetchall():
                out[int(row["msg_id"])] = str(row["media_desc"] or "")
        return out

    async def update_message_text(self, chat_id: int, msg_id: int, text: str) -> bool:
        """Apply a Telegram edit to the stored copy and invalidate/sync its hybrid search index."""
        new_text = text or ""
        cur = await self.conn.execute(
            "UPDATE messages SET text = ? WHERE chat_id = ? AND msg_id = ?", (new_text, chat_id, msg_id)
        )
        updated = (cur.rowcount or 0) > 0
        if updated:
            async with self._vec_lock:
                vcur = await self.conn.execute(
                    "SELECT id, author FROM vec_index WHERE chat_id = ? AND kind = 'msg' AND ref_id = ?",
                    (int(chat_id), int(msg_id)),
                )
                vrow = await vcur.fetchone()
                if vrow:
                    vid = int(vrow["id"])
                    mcur = await self.conn.execute(
                        "SELECT media_desc FROM messages WHERE chat_id = ? AND msg_id = ?",
                        (int(chat_id), int(msg_id)),
                    )
                    mrow = await mcur.fetchone()
                    body = f"{new_text} {(mrow['media_desc'] if mrow else '') or ''}".strip()[:900]
                    await self.conn.execute(
                        "UPDATE vec_index SET text = ?, vec = NULL, dim = 0 WHERE id = ?",
                        (body, vid),
                    )
                    await self.conn.execute("DELETE FROM vec_fts WHERE rowid = ?", (vid,))
                    if len(body) >= 4:
                        await self.conn.execute(
                            "INSERT INTO vec_fts(rowid, text, author, vec_id, chat_id, kind) VALUES(?, ?, ?, ?, ?, 'msg')",
                            (vid, body, str(vrow["author"] or "")[:64], vid, int(chat_id)),
                        )
        await self.conn.commit()
        return updated

    async def _delete_vec_by_query(self, where_sql: str, params: list[Any], *, commit: bool = False) -> int:
        async with self._vec_lock:
            cur = await self.conn.execute(f"SELECT id FROM vec_index WHERE {where_sql}", params)
            vids = [int(r["id"]) for r in await cur.fetchall()]
            if not vids:
                return 0
            for i in range(0, len(vids), 400):
                chunk = vids[i : i + 400]
                ph = ",".join("?" for _ in chunk)
                await self.conn.execute(f"DELETE FROM vec_fts WHERE rowid IN ({ph})", chunk)
                await self.conn.execute(f"DELETE FROM vec_index WHERE id IN ({ph})", chunk)
            if commit:
                await self.conn.commit()
            return len(vids)

    async def delete_messages_by_ids(self, chat_id: int, msg_ids: list[int]) -> int:
        ids = [int(i) for i in (msg_ids or []) if int(i) > 0]
        if not ids:
            return 0
        deleted = 0
        for i in range(0, len(ids), 400):
            chunk = ids[i : i + 400]
            ph = ",".join("?" for _ in chunk)
            cur = await self.conn.execute(
                f"DELETE FROM messages WHERE chat_id = ? AND msg_id IN ({ph})",
                [chat_id, *chunk],
            )
            deleted += int(cur.rowcount or 0)
            await self._delete_vec_by_query(
                f"chat_id = ? AND kind = 'msg' AND ref_id IN ({ph})",
                [int(chat_id), *chunk],
                commit=False,
            )
        await self.conn.commit()
        return deleted

    async def get_recent_bot_messages(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT msg_id, reply_to_msg_id, text, ts FROM messages WHERE chat_id = ? AND is_bot = 1 ORDER BY msg_id DESC LIMIT ?",
            (chat_id, max(1, min(20, int(limit)))),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def clear_chat_context(self, chat_id: int) -> None:
        await self.conn.execute("DELETE FROM messages WHERE chat_id = ?", (chat_id,))
        await self.conn.execute("DELETE FROM chat_summaries WHERE chat_id = ?", (chat_id,))
        await self._delete_vec_by_query("chat_id = ? AND kind = 'msg'", [int(chat_id)], commit=False)
        await self.conn.commit()

    # ---- Summaries & Pulse ----
    async def get_summary(self, chat_id: int) -> dict[str, Any]:
        cur = await self.conn.execute("SELECT * FROM chat_summaries WHERE chat_id = ?", (chat_id,))
        row = await cur.fetchone()
        if row:
            return dict(row)
        return {
            "chat_id": chat_id, "rolling_summary": "", "last_summarized_msg_id": 0,
            "daily_pulse": "", "pulse_date": "", "updated_at": 0.0,
        }

    async def save_summary(
        self,
        chat_id: int,
        rolling_summary: Optional[str] = None,
        last_summarized_msg_id: Optional[int] = None,
        daily_pulse: Optional[str] = None,
        pulse_date: Optional[str] = None,
    ) -> None:
        # Atomic partial upsert: preserves concurrent updates to unspecified columns
        now = time.time()
        await self.conn.execute(
            """
            INSERT INTO chat_summaries(chat_id, rolling_summary, last_summarized_msg_id, daily_pulse, pulse_date, updated_at)
            VALUES(?, COALESCE(?, ''), COALESCE(?, 0), COALESCE(?, ''), COALESCE(?, ''), ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                rolling_summary=COALESCE(?, chat_summaries.rolling_summary),
                last_summarized_msg_id=COALESCE(?, chat_summaries.last_summarized_msg_id),
                daily_pulse=COALESCE(?, chat_summaries.daily_pulse),
                pulse_date=COALESCE(?, chat_summaries.pulse_date),
                updated_at=?
            """,
            (
                chat_id,
                rolling_summary, last_summarized_msg_id, daily_pulse, pulse_date, now,
                rolling_summary, last_summarized_msg_id, daily_pulse, pulse_date, now,
            ),
        )
        await self.conn.commit()

    # ---- User Dossiers ----
    async def touch_user(self, user_id: int, display_name: str, username: str) -> int:
        now = time.time()
        await self.conn.execute(
            """
            INSERT INTO user_dossiers(user_id, display_name, username, facts_json, msg_count_since_update, updated_at)
            VALUES(?, ?, ?, '[]', 1, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE user_dossiers.display_name END,
                username = CASE WHEN excluded.username != '' THEN excluded.username ELSE user_dossiers.username END,
                msg_count_since_update = user_dossiers.msg_count_since_update + 1
            """,
            (user_id, display_name or "", username or "", now),
        )
        await self.conn.commit()
        cur = await self.conn.execute(
            "SELECT msg_count_since_update FROM user_dossiers WHERE user_id = ?", (user_id,)
        )
        row = await cur.fetchone()
        return int(row["msg_count_since_update"]) if row else 0

    async def _get_chat_facts(self, user_id: int, chat_id: Optional[int]) -> list[str]:
        now = time.time()
        if chat_id is None:
            cur = await self.conn.execute(
                "SELECT fact FROM dossier_facts WHERE user_id = ? AND (expires_at = 0 OR expires_at IS NULL OR expires_at > ?) ORDER BY id ASC",
                (user_id, now),
            )
        else:
            cur = await self.conn.execute(
                "SELECT fact FROM dossier_facts WHERE user_id = ? AND chat_id IN (?, 0) AND (expires_at = 0 OR expires_at IS NULL OR expires_at > ?) ORDER BY id ASC",
                (user_id, int(chat_id), now),
            )
        return [str(r["fact"]) for r in await cur.fetchall()]

    async def get_local_dossier_facts(self, user_id: int, chat_id: int) -> list[str]:
        cur = await self.conn.execute(
            "SELECT fact FROM dossier_facts WHERE user_id = ? AND chat_id = ? ORDER BY updated_at ASC, id ASC",
            (int(user_id), int(chat_id)),
        )
        return [str(r["fact"]) for r in await cur.fetchall() if str(r["fact"]).strip()]

    async def get_dossier(self, user_id: int, chat_id: Optional[int] = None) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM user_dossiers WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            global_facts = json.loads(d["facts_json"] or "[]")
        except Exception:
            global_facts = []
        scoped_facts = await self._get_chat_facts(user_id, chat_id)
        d["global_facts"] = list(global_facts)
        d["chat_facts"] = list(scoped_facts)
        if chat_id is not None:
            # Strict chat isolation: ONLY facts from this chat_id + admin-global (chat_id=0 / user_dossiers legacy global)
            merged: list[str] = []
            seen: set[str] = set()
            for f in (scoped_facts + global_facts):
                k = _norm_text(f)
                if k and k not in seen:
                    seen.add(k)
                    merged.append(f)
            d["facts"] = merged[-16:]
        else:
            merged_all: list[str] = []
            seen_all: set[str] = set()
            for f in (global_facts + scoped_facts):
                k = _norm_text(f)
                if k and k not in seen_all:
                    seen_all.add(k)
                    merged_all.append(f)
            d["facts"] = merged_all[-24:]
        return d

    async def find_dossier_by_name(self, query: str) -> Optional[dict[str, Any]]:
        q = query.strip().lstrip("@").lower()
        ql = f"%{_escape_like(q)}%"
        cur = await self.conn.execute(
            "SELECT * FROM user_dossiers WHERE lower(username) = ? OR lower(display_name) LIKE ? ESCAPE '\\' LIMIT 1",
            (q, ql),
        )
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["facts"] = json.loads(d["facts_json"] or "[]")
        return d

    async def get_dossiers_for_users(self, user_ids: list[int], chat_id: Optional[int] = None) -> list[dict[str, Any]]:
        if not user_ids:
            return []
        out = []
        for uid in dict.fromkeys(int(u) for u in user_ids):
            d = await self.get_dossier(uid, chat_id=chat_id)
            if d:
                out.append(d)
        return out

    async def list_dossiers(self, limit: int = 200) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT user_id FROM user_dossiers ORDER BY updated_at DESC LIMIT ?", (limit,)
        )
        out = []
        for r in await cur.fetchall():
            d = await self.get_dossier(int(r["user_id"]), chat_id=None)
            if d:
                out.append(d)
        return out

    async def delete_dossier(self, user_id: int, chat_id: Optional[int] = None) -> None:
        if chat_id is not None:
            await self.conn.execute(
                "DELETE FROM dossier_facts WHERE user_id = ? AND chat_id = ?", (user_id, int(chat_id))
            )
        else:
            await self.conn.execute("DELETE FROM dossier_facts WHERE user_id = ?", (user_id,))
            await self.conn.execute("DELETE FROM user_dossiers WHERE user_id = ?", (user_id,))
        await self.conn.commit()

    async def save_dossier_facts(
        self, user_id: int, facts: list[str], display_name: str = "", username: str = "",
        reset_counter: bool = True, chat_id: int = 0,
    ) -> None:
        clean_facts: list[str] = []
        seen: set[str] = set()
        for f in facts or []:
            txt = re.sub(r"\s+", " ", str(f)).strip()[:200]
            key = _norm_text(txt)
            if not key or key in seen:
                continue
            seen.add(key)
            clean_facts.append(txt)
        clean_facts = clean_facts[-16:]
        now = time.time()
        counter_sql = "0" if reset_counter else "user_dossiers.msg_count_since_update"
        # Global admin edit (chat_id==0) writes to user_dossiers.facts_json; chat-scoped writes ONLY to dossier_facts!
        async with self._write_lock:
            if int(chat_id) == 0:
                await self.conn.execute(
                    f"""
                    INSERT INTO user_dossiers(user_id, display_name, username, facts_json, msg_count_since_update, updated_at)
                    VALUES(?, ?, ?, ?, 0, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE user_dossiers.display_name END,
                        username = CASE WHEN excluded.username != '' THEN excluded.username ELSE user_dossiers.username END,
                        facts_json = excluded.facts_json,
                        msg_count_since_update = {counter_sql},
                        updated_at = excluded.updated_at
                    """,
                    (user_id, display_name or "", username or "", json.dumps(clean_facts, ensure_ascii=False), now),
                )
            else:
                await self.conn.execute(
                    f"""
                    INSERT INTO user_dossiers(user_id, display_name, username, facts_json, msg_count_since_update, updated_at)
                    VALUES(?, ?, ?, '[]', 0, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE user_dossiers.display_name END,
                        username = CASE WHEN excluded.username != '' THEN excluded.username ELSE user_dossiers.username END,
                        msg_count_since_update = {counter_sql},
                        updated_at = excluded.updated_at
                    """,
                    (user_id, display_name or "", username or "", now),
                )
                await self.conn.execute(
                    "DELETE FROM dossier_facts WHERE user_id = ? AND chat_id = ?", (user_id, int(chat_id))
                )
                for txt in clean_facts:
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO dossier_facts(user_id, chat_id, fact, updated_at) VALUES(?, ?, ?, ?)",
                        (user_id, int(chat_id), txt, now),
                    )
            await self.conn.commit()

    async def reset_dossier_counter(self, user_id: int) -> None:
        await self.conn.execute("UPDATE user_dossiers SET msg_count_since_update = 0 WHERE user_id = ?", (user_id,))
        await self.conn.commit()

    async def get_user_recent_messages(self, chat_id: int, user_id: int, limit: int = 40) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND sender_id = ? ORDER BY ts DESC LIMIT ?",
            (chat_id, user_id, limit),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    # ---- Quotas & Subscriptions ----
    async def get_subscription(self, chat_id: int, user_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM subscriptions WHERE chat_id = ? AND user_id = ?", (chat_id, user_id)
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def set_subscription(
        self,
        chat_id: int,
        user_id: int,
        tier: str,
        expires_at: Optional[float] = None,
        bonus_msg: Optional[int] = None,
        bonus_art: Optional[int] = None,
    ) -> None:
        cur = await self.get_subscription(chat_id, user_id)
        bm = (cur["bonus_msg"] if cur else 0) if bonus_msg is None else bonus_msg
        ba = (cur["bonus_art"] if cur else 0) if bonus_art is None else bonus_art
        await self.conn.execute(
            """
            INSERT INTO subscriptions(chat_id, user_id, tier, expires_at, bonus_msg, bonus_art, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                tier=excluded.tier, expires_at=excluded.expires_at,
                bonus_msg=excluded.bonus_msg, bonus_art=excluded.bonus_art, updated_at=excluded.updated_at
            """,
            (chat_id, user_id, tier, expires_at, bm, ba, time.time()),
        )
        await self.conn.commit()

    async def adjust_user_bonus(self, chat_id: int, user_id: int, delta_msg: int = 0, delta_art: int = 0) -> dict[str, Any]:
        cur = await self.get_subscription(chat_id, user_id)
        tier = cur["tier"] if cur else "free"
        exp = cur["expires_at"] if cur else None
        bm = int((cur["bonus_msg"] if cur else 0) + delta_msg)
        ba = int((cur["bonus_art"] if cur else 0) + delta_art)
        await self.set_subscription(chat_id, user_id, tier, exp, bm, ba)
        return await self.get_subscription(chat_id, user_id)

    async def reset_user_daily_usage(self, day: str, chat_id: int, user_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM usage_daily WHERE day = ? AND chat_id = ? AND user_id = ?",
            (day, chat_id, user_id),
        )
        await self.conn.execute(
            "DELETE FROM usage_window WHERE chat_id = ? AND user_id = ?",
            (chat_id, user_id),
        )
        await self.conn.commit()

    async def reset_all_usage(self, day: str, chat_id: Optional[int] = None) -> None:
        if chat_id is not None:
            await self.conn.execute("DELETE FROM usage_daily WHERE day = ? AND chat_id = ?", (day, int(chat_id)))
            await self.conn.execute("DELETE FROM usage_window WHERE chat_id = ?", (int(chat_id),))
            await self.conn.execute(
                "UPDATE chat_budget_daily SET msg_used = 0, art_used = 0, last_art_ts = 0, warned_chat = 0 WHERE day = ? AND chat_id = ?",
                (day, int(chat_id)),
            )
        else:
            await self.conn.execute("DELETE FROM usage_daily WHERE day = ?", (day,))
            await self.conn.execute("DELETE FROM usage_window")
            await self.conn.execute(
                "UPDATE chat_budget_daily SET msg_used = 0, art_used = 0, last_art_ts = 0, warned_chat = 0 WHERE day = ?",
                (day,),
            )
        await self.conn.commit()

    async def list_subscriptions(self, chat_id: Optional[int] = None) -> list[dict[str, Any]]:
        if chat_id is not None:
            cur = await self.conn.execute(
                """
                SELECT s.*, COALESCE(d.display_name, '') as display_name, COALESCE(d.username, '') as username
                FROM subscriptions s
                LEFT JOIN user_dossiers d ON d.user_id = s.user_id
                WHERE s.chat_id = ?
                ORDER BY s.updated_at DESC
                """,
                (chat_id,),
            )
        else:
            cur = await self.conn.execute(
                """
                SELECT s.*, COALESCE(d.display_name, '') as display_name, COALESCE(d.username, '') as username
                FROM subscriptions s
                LEFT JOIN user_dossiers d ON d.user_id = s.user_id
                ORDER BY s.updated_at DESC LIMIT 200
                """
            )
        return [dict(r) for r in await cur.fetchall()]

    async def get_user_daily_usage(self, day: str, chat_id: int, user_id: int) -> dict[str, Any]:
        cur = await self.conn.execute(
            "SELECT * FROM usage_daily WHERE day = ? AND chat_id = ? AND user_id = ?",
            (day, chat_id, user_id),
        )
        row = await cur.fetchone()
        if row:
            return dict(row)
        return {"day": day, "chat_id": chat_id, "user_id": user_id, "msg_used": 0, "art_used": 0, "warned_msg": 0, "warned_art": 0}

    async def get_chat_budget_daily(self, day: str, chat_id: int) -> dict[str, Any]:
        cur = await self.conn.execute(
            "SELECT * FROM chat_budget_daily WHERE day = ? AND chat_id = ?", (day, chat_id)
        )
        row = await cur.fetchone()
        if row:
            return dict(row)
        return {
            "day": day, "chat_id": chat_id, "msg_used": 0, "art_used": 0,
            "extra_msg": 0, "extra_art": 0, "last_art_ts": 0.0, "warned_chat": 0,
        }

    async def mark_chat_budget_warned(self, day: str, chat_id: int) -> None:
        await self.conn.execute(
            """
            INSERT INTO chat_budget_daily(day, chat_id, msg_used, art_used, warned_chat)
            VALUES(?, ?, 0, 0, 1)
            ON CONFLICT(day, chat_id) DO UPDATE SET warned_chat = 1
            """,
            (day, int(chat_id)),
        )
        await self.conn.commit()

    async def add_chat_budget_used(self, day: str, chat_id: int, delta_msg: int = 0, delta_art: int = 0) -> None:
        dm = max(0, int(delta_msg or 0))
        da = max(0, int(delta_art or 0))
        if not dm and not da:
            return
        await self.conn.execute(
            """
            INSERT INTO chat_budget_daily(day, chat_id, msg_used, art_used)
            VALUES(?, ?, ?, ?)
            ON CONFLICT(day, chat_id) DO UPDATE SET
                msg_used = chat_budget_daily.msg_used + excluded.msg_used,
                art_used = chat_budget_daily.art_used + excluded.art_used
            """,
            (day, int(chat_id), dm, da),
        )
        await self.conn.commit()

    async def add_chat_budget(self, day: str, chat_id: int, extra_msg: int = 0, extra_art: int = 0) -> None:
        await self.conn.execute(
            """
            INSERT INTO chat_budget_daily(day, chat_id, msg_used, art_used, extra_msg, extra_art)
            VALUES(?, ?, 0, 0, ?, ?)
            ON CONFLICT(day, chat_id) DO UPDATE SET
                extra_msg = chat_budget_daily.extra_msg + excluded.extra_msg,
                extra_art = chat_budget_daily.extra_art + excluded.extra_art
            """,
            (day, chat_id, extra_msg, extra_art),
        )
        await self.conn.commit()

    async def count_window_usage(self, chat_id: int, user_id: int, since_ts: float, kind: str = "msg") -> int:
        cur = await self.conn.execute(
            "SELECT count(*) as c FROM usage_window WHERE chat_id = ? AND user_id = ? AND kind = ? AND ts >= ?",
            (chat_id, user_id, kind, since_ts),
        )
        row = await cur.fetchone()
        return int(row["c"]) if row else 0

    async def count_active_users_in_window(self, chat_id: int, since_ts: float) -> int:
        cur = await self.conn.execute(
            "SELECT count(DISTINCT user_id) as c FROM usage_window WHERE chat_id = ? AND ts >= ?",
            (chat_id, since_ts),
        )
        row = await cur.fetchone()
        return int(row["c"]) if row else 0

    async def increment_usage(self, day: str, chat_id: int, user_id: int, kind: str, now_ts: float) -> None:
        m_inc = 1 if kind == "msg" else 0
        a_inc = 1 if kind == "art" else 0
        last_art = now_ts if kind == "art" else 0.0
        await self.conn.execute(
            """
            INSERT INTO usage_daily(day, chat_id, user_id, msg_used, art_used)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(day, chat_id, user_id) DO UPDATE SET
                msg_used = usage_daily.msg_used + excluded.msg_used,
                art_used = usage_daily.art_used + excluded.art_used
            """,
            (day, chat_id, user_id, m_inc, a_inc),
        )
        await self.conn.execute(
            """
            INSERT INTO chat_budget_daily(day, chat_id, msg_used, art_used, last_art_ts)
            VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(day, chat_id) DO UPDATE SET
                msg_used = chat_budget_daily.msg_used + excluded.msg_used,
                art_used = chat_budget_daily.art_used + excluded.art_used,
                last_art_ts = CASE WHEN excluded.last_art_ts > 0 THEN excluded.last_art_ts ELSE chat_budget_daily.last_art_ts END
            """,
            (day, chat_id, m_inc, a_inc, last_art),
        )
        await self.conn.execute(
            "INSERT INTO usage_window(chat_id, user_id, ts, kind) VALUES(?, ?, ?, ?)",
            (chat_id, user_id, now_ts, kind),
        )
        await self.conn.execute("DELETE FROM usage_window WHERE ts < ?", (now_ts - 86400,))
        await self.conn.commit()

    async def clear_user_warned(self, day: str, chat_id: int, user_id: int, kind: str) -> None:
        col = "warned_msg" if kind == "msg" else "warned_art"
        await self.conn.execute(
            f"UPDATE usage_daily SET {col} = 0 WHERE day = ? AND chat_id = ? AND user_id = ?",
            (day, chat_id, user_id),
        )
        await self.conn.commit()

    async def mark_user_warned(self, day: str, chat_id: int, user_id: int, kind: str) -> None:
        col = "warned_msg" if kind == "msg" else "warned_art"
        await self.conn.execute(
            f"""
            INSERT INTO usage_daily(day, chat_id, user_id, {col}) VALUES(?, ?, ?, 1)
            ON CONFLICT(day, chat_id, user_id) DO UPDATE SET {col} = 1
            """,
            (day, chat_id, user_id),
        )
        await self.conn.commit()

    async def get_top_daily_users(self, day: str, chat_id: int, limit: int = 30) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            """
            SELECT u.user_id, u.msg_used, u.art_used, u.warned_msg,
                   COALESCE(s.tier, 'free') as tier,
                   COALESCE(s.bonus_msg, 0) as bonus_msg,
                   COALESCE(s.bonus_art, 0) as bonus_art,
                   COALESCE(NULLIF(d.display_name, ''), NULLIF(d.username, ''), CAST(u.user_id AS TEXT)) as name,
                   COALESCE(d.username, '') as username
            FROM usage_daily u
            LEFT JOIN user_dossiers d ON d.user_id = u.user_id
            LEFT JOIN subscriptions s ON s.chat_id = u.chat_id AND s.user_id = u.user_id
            WHERE u.day = ? AND u.chat_id = ?
            ORDER BY u.msg_used DESC, u.art_used DESC LIMIT ?
            """,
            (day, chat_id, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    # ---- Stickers ----
    async def upsert_sticker(
        self,
        doc_id: int,
        access_hash: int,
        file_reference_b64: str,
        pack_short: str,
        pack_title: str,
        alt_emoji: str,
        description: str,
        mood_tags: str,
        mime_type: str = "image/webp",
        approved: int = 1,
        added_by: int = 0,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO stickers
            (doc_id, access_hash, file_reference_b64, pack_short, pack_title, alt_emoji, description, mood_tags, mime_type, approved, added_by, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(doc_id) DO UPDATE SET
                access_hash=excluded.access_hash,
                file_reference_b64=excluded.file_reference_b64,
                pack_short=CASE WHEN excluded.pack_short != '' THEN excluded.pack_short ELSE stickers.pack_short END,
                pack_title=CASE WHEN excluded.pack_title != '' THEN excluded.pack_title ELSE stickers.pack_title END,
                alt_emoji=CASE WHEN excluded.alt_emoji != '' THEN excluded.alt_emoji ELSE stickers.alt_emoji END,
                description=CASE WHEN excluded.description != '' THEN excluded.description ELSE stickers.description END,
                mood_tags=CASE WHEN excluded.mood_tags != '' THEN excluded.mood_tags ELSE stickers.mood_tags END,
                mime_type=excluded.mime_type,
                approved=excluded.approved
            """,
            (
                doc_id, access_hash, file_reference_b64, pack_short, pack_title,
                alt_emoji, description, mood_tags, mime_type, approved, added_by, time.time(),
            ),
        )
        await self.conn.commit()

    async def list_stickers(self, approved_only: bool = True) -> list[dict[str, Any]]:
        sql = "SELECT * FROM stickers" + (" WHERE approved = 1" if approved_only else "") + " ORDER BY use_count DESC, created_at DESC"
        cur = await self.conn.execute(sql)
        return [dict(r) for r in await cur.fetchall()]

    async def get_sticker(self, doc_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM stickers WHERE doc_id = ?", (doc_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def update_sticker_ref(self, doc_id: int, access_hash: int, file_reference_b64: str) -> None:
        await self.conn.execute(
            "UPDATE stickers SET access_hash = ?, file_reference_b64 = ? WHERE doc_id = ?",
            (access_hash, file_reference_b64, doc_id),
        )
        await self.conn.commit()

    async def bump_sticker_use(self, doc_id: int) -> None:
        await self.conn.execute("UPDATE stickers SET use_count = use_count + 1 WHERE doc_id = ?", (doc_id,))
        await self.conn.commit()

    async def update_sticker_meta(self, doc_id: int, description: str, mood_tags: str, approved: int) -> None:
        await self.conn.execute(
            "UPDATE stickers SET description = ?, mood_tags = ?, approved = ? WHERE doc_id = ?",
            (description, mood_tags, approved, doc_id),
        )
        await self.conn.commit()

    # ---- Lore / Fandom ----
    async def upsert_lore(
        self, slug: str, title: str, aliases: str, content: str, image_path: str = "", scope: str = "global"
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO lore(slug, title, aliases, content, image_path, scope, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                title=excluded.title, aliases=excluded.aliases, content=excluded.content,
                image_path=CASE WHEN excluded.image_path != '' THEN excluded.image_path ELSE lore.image_path END,
                scope=excluded.scope, updated_at=excluded.updated_at
            """,
            (slug, title, aliases, content, image_path, scope, time.time()),
        )
        await self.conn.commit()

    async def list_lore(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM lore ORDER BY title ASC")
        return [dict(r) for r in await cur.fetchall()]

    async def list_lore_for_chat(self, chat_id: int) -> list[dict[str, Any]]:
        """Strictly chat-scoped lore list (global + this chat only; never leaks DM or other groups)."""
        rows = await self.list_lore()
        return [r for r in rows if self._lore_visible(r, int(chat_id))]

    async def delete_lore(self, slug: str) -> None:
        await self.conn.execute("DELETE FROM lore WHERE slug = ?", (slug,))
        await self._delete_vec_by_query("kind = 'lore' AND ref_id = ?", [lore_vec_ref_id(slug)], commit=False)
        await self.conn.commit()

    async def get_lore(self, slug: str) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM lore WHERE slug = ?", (slug,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def find_lore_by_title(self, title: str, scope: str) -> Optional[dict[str, Any]]:
        """Same-title note in the same scope -> update instead of piling up duplicates."""
        want = _norm_text(title)
        if not want:
            return None
        cur = await self.conn.execute("SELECT * FROM lore WHERE scope = ?", (scope,))
        for r in await cur.fetchall():
            if _norm_text(r["title"]) == want:
                return dict(r)
        return None

    @staticmethod
    def _lore_visible(row: dict[str, Any], chat_id: Optional[int]) -> bool:
        if chat_id is None:
            return True
        scope = (row.get("scope") or "global").strip()
        return scope in ("global", "", f"chat_{chat_id}")

    @staticmethod
    def _lore_key_variants(key: str) -> set[str]:
        """Generate normalized + Russian case-stemmed forms for a lore key (e.g. 'мита' -> {'мита', 'мит'})."""
        k = (key or "").strip().lower().replace("ё", "е")
        if len(k) < 3:
            return set()
        out = {k}
        # Only stem single words >= 4 chars (avoid chopping multi-word phrases falsely)
        if " " not in k and len(k) >= 4:
            for suf in ("ами", "ями", "ого", "его", "ому", "ему", "ов", "ев", "ей", "ом", "ем", "ой", "ам", "ям", "ах", "ях", "ую", "юю", "а", "я", "у", "ю", "е", "и", "ы"):
                if k.endswith(suf) and len(k) - len(suf) >= 3:
                    out.add(k[: -len(suf)])
                    break
        return out

    async def search_lore(self, text: str, limit: int = 6, chat_id: Optional[int] = None) -> list[dict[str, Any]]:
        """Keyword + Russian-stemmed lore match. Strictly chat-scoped when chat_id is provided."""
        low = (text or "").lower().replace("ё", "е")
        words = set(re.findall(r"[a-zа-я0-9]{3,}", low))
        word_stems: set[str] = set(words)
        for w in words:
            if len(w) >= 4:
                for suf in ("ами", "ями", "ого", "его", "ому", "ему", "ов", "ев", "ей", "ом", "ем", "ой", "ам", "ям", "ах", "ях", "ую", "юю", "а", "я", "у", "ю", "е", "и", "ы"):
                    if w.endswith(suf) and len(w) - len(suf) >= 3:
                        word_stems.add(w[: -len(suf)])
                        break
        all_rows = await self.list_lore()
        matched = []
        for r in all_rows:
            if not self._lore_visible(r, chat_id):
                continue
            raw_keys = [r["slug"].lower(), r["title"].lower()] + [
                a.strip().lower() for a in (r["aliases"] or "").split(",") if a.strip()
            ]
            hit = False
            for rk in raw_keys:
                kn = rk.replace("ё", "е").strip()
                if len(kn) < 3:
                    continue
                if kn in low:
                    hit = True
                    break
                if " " not in kn:
                    kvars = self._lore_key_variants(kn)
                    if kvars & word_stems:
                        hit = True
                        break
            if hit:
                matched.append(r)
        return matched[:limit]


    # ---- Universal Per-Chat Visual Gallery (Media Vault) ----
    async def save_media_item(
        self,
        chat_id: int,
        source_msg_id: int,
        media_kind: str,
        title: str,
        tags: str,
        note: str,
        vision_desc: str,
        file_path: str,
        mime_type: str,
        added_by: int = 0,
        *,
        dhash: str = "",
        source_kind: str = "manual",
        sender_name: str = "",
    ) -> int:
        cur = await self.conn.execute(
            """
            INSERT INTO media_vault(
                chat_id, source_msg_id, media_kind, title, tags, note, vision_desc,
                file_path, mime_type, added_by, created_at, dhash, source_kind, sender_name
            )
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id, source_msg_id, media_kind, title[:160], tags[:300], note[:400], vision_desc[:600],
                file_path, mime_type, added_by, time.time(), (dhash or "")[:32], (source_kind or "manual")[:24], (sender_name or "")[:64],
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def find_media_by_dhash(self, chat_id: int, dhash: str, max_hamming: int = 4) -> Optional[dict[str, Any]]:
        if not dhash or len(dhash) != 16:
            return None
        cur = await self.conn.execute(
            "SELECT * FROM media_vault WHERE chat_id = ? AND length(dhash) = 16 ORDER BY id DESC LIMIT 400",
            (int(chat_id),),
        )
        try:
            dh_int = int(dhash, 16)
        except ValueError:
            return None
        for r in await cur.fetchall():
            try:
                if (dh_int ^ int(r["dhash"], 16)).bit_count() <= max_hamming:
                    return dict(r)
            except ValueError:
                continue
        return None

    async def count_chat_auto_pack_stickers(self, chat_id: int, pack_short: str) -> int:
        ps = (pack_short or "").strip().lower()
        if not ps:
            return 0
        like = f"%pack:{_escape_like(ps)}%"
        cur = await self.conn.execute(
            "SELECT count(*) AS c FROM media_vault WHERE chat_id = ? AND source_kind = 'auto_sticker' AND lower(tags) LIKE ? ESCAPE '\\'",
            (int(chat_id), like),
        )
        r = await cur.fetchone()
        return int(r["c"]) if r else 0

    async def rotate_chat_auto_gallery(self, chat_id: int, max_auto: int = 160) -> int:
        """Keep per-chat auto-archived gallery bounded without ever deleting manual or generated items."""
        cur = await self.conn.execute(
            """
            SELECT id, file_path FROM media_vault
            WHERE chat_id = ? AND source_kind IN ('auto_photo', 'auto_sticker')
            ORDER BY use_count DESC, id DESC
            LIMIT -1 OFFSET ?
            """,
            (int(chat_id), max(10, int(max_auto))),
        )
        old = await cur.fetchall()
        if not old:
            return 0
        ids = [int(r["id"]) for r in old]
        for r in old:
            fp = Path(str(r["file_path"] or ""))
            if fp.is_file():
                try:
                    fp.unlink()
                except OSError:
                    pass
        ph = ",".join("?" for _ in ids)
        await self.conn.execute(f"DELETE FROM media_vault WHERE id IN ({ph})", ids)
        await self._delete_vec_by_query(f"kind = 'vault' AND ref_id IN ({ph})", ids, commit=False)
        await self.conn.commit()
        return len(ids)

    async def list_chat_media_only(self, chat_id: int, limit: int = 100) -> list[dict[str, Any]]:
        """Strictly return gallery items belonging ONLY to this chat_id (for per-chat gallery UI & ref hunter)."""
        cur = await self.conn.execute(
            "SELECT * FROM media_vault WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (int(chat_id), int(limit)),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def list_media_messages_for_chat(self, chat_id: int, limit: int = 120) -> list[dict[str, Any]]:
        """Recent messages containing visual media (photos, stickers, GIFs, images) strictly within chat_id."""
        cur = await self.conn.execute(
            """
            SELECT msg_id, sender_id, sender_name, sender_username, text, media_type, media_desc, ts
            FROM messages
            WHERE chat_id = ? AND media_type IN ('photo', 'фото', 'стикер', 'картинка-файл', 'гифка', 'sticker')
            ORDER BY ts DESC LIMIT ?
            """,
            (int(chat_id), int(limit)),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_media_item(self, media_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM media_vault WHERE id = ?", (media_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    # Visibility rule: an item is visible in chat X if it was saved in X, is global (chat_id=0), or was saved
    # in a GROUP that allows cross-chat sharing. Items saved in DMs never leak into other chats.
    _MV_VISIBLE_SQL = (
        "(mv.chat_id IN (?, 0) OR (COALESCE(c.chat_type, 'group') != 'dm' AND COALESCE(c.cross_chat_visible, 0) = 1))"
    )

    async def get_media_item_for_chat(self, media_id: int, chat_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            f"SELECT mv.* FROM media_vault mv LEFT JOIN chats c ON c.chat_id = mv.chat_id "
            f"WHERE mv.id = ? AND {self._MV_VISIBLE_SQL}",
            (media_id, chat_id),
        )
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_media_vault(self, limit: int = 60, chat_id: Optional[int] = None) -> list[dict[str, Any]]:
        if chat_id is None:
            cur = await self.conn.execute("SELECT * FROM media_vault ORDER BY use_count DESC, id DESC LIMIT ?", (limit,))
        else:
            cur = await self.conn.execute(
                f"SELECT mv.* FROM media_vault mv LEFT JOIN chats c ON c.chat_id = mv.chat_id "
                f"WHERE {self._MV_VISIBLE_SQL} ORDER BY (mv.chat_id = ?) DESC, mv.use_count DESC, mv.id DESC LIMIT ?",
                (chat_id, chat_id, limit),
            )
        return [dict(r) for r in await cur.fetchall()]

    async def search_media_vault(self, query: str = "", limit: int = 20, chat_id: Optional[int] = None) -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        if not q:
            return await self.list_media_vault(limit=limit, chat_id=chat_id)
        _mv_stop = {
            "славик", "привет", "скинь", "кинь", "сделай", "пожалуйста", "спасибо",
            "это", "этот", "эта", "эти", "как", "что", "чего", "где", "когда",
            "просто", "меня", "тебя", "него", "неё", "очень", "давай", "можно",
            "надо", "нужно", "вообще", "типа", "короче", "кстати", "будет", "было",
            "есть", "нет", "для", "или", "под", "про", "при", "там", "тут", "вот",
            "уже", "еще", "ещё", "тоже", "тебе", "мне", "его", "она", "они", "мы", "вы",
        }
        raw_words = [
            w for w in re.findall(r"[a-zа-яё0-9]{3,}", q.replace("ё", "е"))
            if w not in _mv_stop
        ]
        # Deduplicate while preserving order; include shorter stem for Russian inflections (>=5 chars)
        toks: list[tuple[str, str]] = []
        seen_w: set[str] = set()
        for w in raw_words[:12]:
            if w in seen_w:
                continue
            seen_w.add(w)
            stem = w[:-1] if len(w) >= 6 else (w[:-1] if len(w) == 5 and w[-1] in "аяеиоуыюь" else w)
            toks.append((w, stem))

        if chat_id is None:
            cur = await self.conn.execute(
                "SELECT * FROM media_vault ORDER BY use_count DESC, id DESC LIMIT 250"
            )
        else:
            cur = await self.conn.execute(
                f"SELECT mv.* FROM media_vault mv LEFT JOIN chats c ON c.chat_id = mv.chat_id "
                f"WHERE {self._MV_VISIBLE_SQL} ORDER BY (mv.chat_id = ?) DESC, mv.use_count DESC, mv.id DESC LIMIT 250",
                (chat_id, chat_id),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        if not rows:
            return []

        q_norm = q.replace("ё", "е")
        scored: list[tuple[float, int, int, dict[str, Any]]] = []
        for r in rows:
            title_l = str(r.get("title") or "").lower().replace("ё", "е")
            tags_l = str(r.get("tags") or "").lower().replace("ё", "е")
            vis_l = str(r.get("vision_desc") or "").lower().replace("ё", "е")
            note_l = str(r.get("note") or "").lower().replace("ё", "е")
            kind_l = str(r.get("media_kind") or "").lower()
            full_hay = f"{title_l} {tags_l} {note_l} {vis_l} {kind_l}"

            score = 0.0
            if len(q_norm) >= 3 and q_norm in full_hay:
                score += 8.0
            matched_toks = 0
            for w, stem in toks:
                hit = 0.0
                if w in title_l or (len(stem) >= 4 and stem in title_l):
                    hit = max(hit, 3.0)
                if w in tags_l or (len(stem) >= 4 and stem in tags_l):
                    hit = max(hit, 2.5)
                if w in vis_l or (len(stem) >= 4 and stem in vis_l):
                    hit = max(hit, 2.0)
                if w in note_l or (len(stem) >= 4 and stem in note_l):
                    hit = max(hit, 1.5)
                if w == kind_l:
                    hit = max(hit, 1.0)
                if hit > 0.0:
                    matched_toks += 1
                    score += hit
            if score <= 0.0:
                continue
            # Multi-token bonus for topical relevance
            if matched_toks >= 2:
                score += matched_toks * 1.2
            if chat_id is not None and int(r.get("chat_id") or 0) == int(chat_id):
                score += 1.0
            score += min(10, int(r.get("use_count") or 0)) * 0.15
            scored.append((score, int(r.get("use_count") or 0), int(r["id"]), r))

        scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        return [item[3] for item in scored[:limit]]

    async def update_media_item(self, media_id: int, title: str, tags: str, note: str) -> None:
        await self.conn.execute(
            "UPDATE media_vault SET title = ?, tags = ?, note = ? WHERE id = ?",
            (title, tags, note, media_id),
        )
        await self.conn.commit()

    async def bump_media_use(self, media_id: int) -> None:
        await self.conn.execute("UPDATE media_vault SET use_count = use_count + 1 WHERE id = ?", (media_id,))
        await self.conn.commit()

    async def delete_media_item(self, media_id: int) -> Optional[str]:
        row = await self.get_media_item(media_id)
        await self.conn.execute("DELETE FROM media_vault WHERE id = ?", (media_id,))
        await self._delete_vec_by_query("kind = 'vault' AND ref_id = ?", [int(media_id)], commit=False)
        await self.conn.commit()
        return row["file_path"] if row else None

    async def get_chat_vault_stats(self, chat_id: int) -> tuple[int, int]:
        """Return (item_count, total_bytes_on_disk) for this chat's media_vault."""
        cur = await self.conn.execute("SELECT file_path FROM media_vault WHERE chat_id = ?", (int(chat_id),))
        rows = await cur.fetchall()
        total_bytes = 0
        for r in rows:
            fp = Path(str(r["file_path"] or ""))
            if fp.is_file():
                try:
                    total_bytes += fp.stat().st_size
                except OSError:
                    pass
        return len(rows), total_bytes

    async def search_dossiers(
        self, query: str, limit: int = 5, chat_id: Optional[int] = None
    ) -> list[dict[str, Any]]:
        """Chat-scoped dossier search: in a group chat_id, NEVER returns users or facts from DMs or other groups!"""
        q = (query or "").strip().lower()
        if not q:
            return []
        like = f"%{_escape_like(q)}%"
        now = time.time()
        if chat_id is None:
            cur = await self.conn.execute(
                """
                SELECT DISTINCT ud.user_id FROM user_dossiers ud
                LEFT JOIN dossier_facts df ON df.user_id = ud.user_id AND (df.expires_at = 0 OR df.expires_at IS NULL OR df.expires_at > ?)
                WHERE lower(ud.display_name || ' ' || ud.username || ' ' || ud.facts_json || ' ' || COALESCE(df.fact, '')) LIKE ? ESCAPE '\\'
                ORDER BY ud.updated_at DESC LIMIT ?
                """,
                (now, like, limit),
            )
            uids = [int(r["user_id"]) for r in await cur.fetchall()]
            return await self.get_dossiers_for_users(uids, chat_id=None)

        # Strictly chat-scoped: user MUST have appeared in this chat (messages or dossier_facts for chat_id)
        # AND match ONLY against their profile + non-expired facts belonging to this chat_id (or global chat_id=0)!
        cur = await self.conn.execute(
            """
            SELECT DISTINCT ud.user_id FROM user_dossiers ud
            LEFT JOIN dossier_facts df ON df.user_id = ud.user_id AND df.chat_id IN (?, 0) AND (df.expires_at = 0 OR df.expires_at IS NULL OR df.expires_at > ?)
            WHERE (
                EXISTS (SELECT 1 FROM messages m WHERE m.chat_id = ? AND m.sender_id = ud.user_id)
                OR EXISTS (SELECT 1 FROM dossier_facts df2 WHERE df2.chat_id = ? AND df2.user_id = ud.user_id AND (df2.expires_at = 0 OR df2.expires_at IS NULL OR df2.expires_at > ?))
            )
            AND lower(ud.display_name || ' ' || ud.username || ' ' || ud.facts_json || ' ' || COALESCE(df.fact, '')) LIKE ? ESCAPE '\\'
            ORDER BY ud.updated_at DESC LIMIT ?
            """,
            (int(chat_id), now, int(chat_id), int(chat_id), now, like, limit),
        )
        uids = [int(r["user_id"]) for r in await cur.fetchall()]
        return await self.get_dossiers_for_users(uids, chat_id=int(chat_id))

    async def prune_old_records(self) -> dict[str, int]:
        """Keep audit_log, usage_window, and done agenda_items bounded so SQLite never bloats."""
        now = time.time()
        c1 = await self.conn.execute("DELETE FROM usage_window WHERE ts < ?", (now - 48 * 3600,))
        c2 = await self.conn.execute(
            "DELETE FROM audit_log WHERE id NOT IN (SELECT id FROM audit_log ORDER BY id DESC LIMIT 5000)"
        )
        c3 = await self.conn.execute(
            "DELETE FROM agenda_items WHERE status != 'pending' AND ping_at < ?", (now - 30 * 86400,)
        )
        c4 = await self.conn.execute(
            "DELETE FROM dossier_facts WHERE (expires_at > 0 AND expires_at < ?) OR (updated_at > 0 AND updated_at < ?)",
            (now, now - 180 * 86400),
        )
        await self.conn.execute(
            "DELETE FROM turn_traces WHERE id NOT IN (SELECT id FROM turn_traces ORDER BY id DESC LIMIT 1500)"
        )
        await self.conn.commit()
        return {
            "usage_window": int(c1.rowcount or 0),
            "audit_log": int(c2.rowcount or 0),
            "agenda_items": int(c3.rowcount or 0),
            "expired_facts": int(c4.rowcount or 0),
        }

    # ---- Memory Palace, Attitude & Proactive Agenda (girl-agent inspired) ----
    async def add_palace_drawer(
        self, chat_id: int, hall: str, room: str, quote: str, keywords: str = "", salience: int = 6
    ) -> int:
        """Insert a drawer, de-duplicating by (chat, hall, normalized quote) and capping per-chat volume."""
        sal = max(1, min(10, int(salience)))
        quote = (quote or "")[:500]
        key = _norm_text(quote)
        key_words = {w for w in key.split() if len(w) >= 3}
        async with self._write_lock:
            cur = await self.conn.execute(
                "SELECT id, quote, salience, keywords, created_at FROM memory_palace WHERE chat_id = ? AND hall = ? ORDER BY id DESC LIMIT 300",
                (chat_id, hall),
            )
            for r in await cur.fetchall():
                rk = _norm_text(r["quote"])
                if not key or not rk:
                    continue
                is_dup = (rk == key) or (len(key) >= 24 and len(rk) >= 24 and (key in rk or rk in key))
                if not is_dup and len(key_words) >= 4:
                    rw = {w for w in rk.split() if len(w) >= 3}
                    if rw:
                        jacc = len(key_words & rw) / float(len(key_words | rw))
                        if jacc >= 0.78:
                            is_dup = True
                if is_dup:
                    better_q = quote if len(quote) > len(str(r["quote"] or "")) else str(r["quote"] or "")
                    merged_kw = " ".join(dict.fromkeys((f"{r['keywords'] or ''} {keywords or ''}").split()))[:300]
                    # Preserve original created_at for open_loops so stale promises never reset their 72h TTL!
                    kept_ts = float(r["created_at"] or time.time()) if hall == "open_loops" else time.time()
                    await self.conn.execute(
                        "UPDATE memory_palace SET quote = ?, salience = MAX(salience, ?), keywords = ?, room = ?, created_at = ? WHERE id = ?",
                        (better_q, sal, merged_kw, room, kept_ts, r["id"]),
                    )
                    await self.conn.commit()
                    return int(r["id"])
            ins = await self.conn.execute(
                "INSERT INTO memory_palace(chat_id, hall, room, quote, keywords, salience, created_at) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (chat_id, hall, room, quote, (keywords or "")[:300], sal, time.time()),
            )
            pruned_cur = await self.conn.execute(
                """
                SELECT id FROM memory_palace WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM memory_palace WHERE chat_id = ? ORDER BY salience DESC, id DESC LIMIT ?
                )
                """,
                (chat_id, chat_id, PALACE_MAX_PER_CHAT),
            )
            pruned_ids = [int(pr["id"]) for pr in await pruned_cur.fetchall()]
            if pruned_ids:
                ph = ",".join("?" for _ in pruned_ids)
                await self.conn.execute(f"DELETE FROM memory_palace WHERE id IN ({ph})", pruned_ids)
                await self._delete_vec_by_query(
                    f"kind = 'palace' AND ref_id IN ({ph})", pruned_ids, commit=False
                )
            await self.conn.commit()
            return int(ins.lastrowid or 0)

    async def close_palace_loop(self, chat_id: int, room: str) -> None:
        """An open loop that was followed up becomes a plain event (stops being force-injected)."""
        await self.conn.execute(
            "UPDATE memory_palace SET hall = 'events', salience = MAX(1, salience - 3) WHERE chat_id = ? AND room = ? AND hall = 'open_loops'",
            (chat_id, room),
        )
        await self.conn.commit()

    # ---- Ignored Users (Blacklist) ----
    async def add_ignored_user(
        self,
        user_id: int = 0,
        username: str = "",
        reason: str = "",
        added_by: int = 0,
    ) -> int:
        uid = int(user_id or 0)
        un = (username or "").strip().lstrip("@").lower()
        if uid <= 0 and not un:
            raise ValueError("Нужен user_id или username")
        # Deduplicate by user_id or username
        if uid > 0:
            cur = await self.conn.execute("SELECT id FROM ignored_users WHERE user_id = ?", (uid,))
            row = await cur.fetchone()
            if row:
                await self.conn.execute(
                    "UPDATE ignored_users SET username = CASE WHEN ? != '' THEN ? ELSE username END, reason = CASE WHEN ? != '' THEN ? ELSE reason END WHERE id = ?",
                    (un, un, reason, reason, row["id"]),
                )
                await self.conn.commit()
                return int(row["id"])
        if un:
            cur = await self.conn.execute("SELECT id FROM ignored_users WHERE LOWER(username) = ?", (un,))
            row = await cur.fetchone()
            if row:
                await self.conn.execute(
                    "UPDATE ignored_users SET user_id = CASE WHEN ? > 0 THEN ? ELSE user_id END, reason = CASE WHEN ? != '' THEN ? ELSE reason END WHERE id = ?",
                    (uid, uid, reason, reason, row["id"]),
                )
                await self.conn.commit()
                return int(row["id"])
        cur = await self.conn.execute(
            "INSERT INTO ignored_users(user_id, username, reason, added_by, created_at) VALUES(?, ?, ?, ?, ?)",
            (uid, un, (reason or "").strip()[:200], int(added_by or 0), time.time()),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def remove_ignored_user(self, *, item_id: int = 0, user_id: int = 0, username: str = "") -> int:
        if item_id > 0:
            cur = await self.conn.execute("DELETE FROM ignored_users WHERE id = ?", (int(item_id),))
            await self.conn.commit()
            return int(cur.rowcount or 0)
        uid = int(user_id or 0)
        un = (username or "").strip().lstrip("@").lower()
        deleted = 0
        if uid > 0:
            cur = await self.conn.execute("DELETE FROM ignored_users WHERE user_id = ?", (uid,))
            deleted += int(cur.rowcount or 0)
        if un:
            cur = await self.conn.execute("DELETE FROM ignored_users WHERE LOWER(username) = ?", (un,))
            deleted += int(cur.rowcount or 0)
        await self.conn.commit()
        return deleted

    async def list_ignored_users(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM ignored_users ORDER BY id DESC")
        return [dict(r) for r in await cur.fetchall()]

    async def is_user_ignored(self, user_id: int = 0, username: str = "") -> bool:
        uid = int(user_id or 0)
        un = (username or "").strip().lstrip("@").lower()
        if uid > 0 and un:
            cur = await self.conn.execute(
                "SELECT 1 FROM ignored_users WHERE user_id = ? OR LOWER(username) = ? LIMIT 1",
                (uid, un),
            )
        elif uid > 0:
            cur = await self.conn.execute("SELECT 1 FROM ignored_users WHERE user_id = ? LIMIT 1", (uid,))
        elif un:
            cur = await self.conn.execute("SELECT 1 FROM ignored_users WHERE LOWER(username) = ? LIMIT 1", (un,))
        else:
            return False
        return (await cur.fetchone()) is not None

    async def list_palace_drawers(
        self, chat_id: Optional[int] = None, limit: int = 80, thread_id: int = 0
    ) -> list[dict[str, Any]]:
        if chat_id is not None:
            if int(thread_id or 0) > 0:
                cur = await self.conn.execute(
                    "SELECT * FROM memory_palace WHERE chat_id IN (?, 0) AND thread_id IN (0, ?) ORDER BY salience DESC, id DESC LIMIT ?",
                    (chat_id, int(thread_id), limit),
                )
            else:
                cur = await self.conn.execute(
                    "SELECT * FROM memory_palace WHERE chat_id IN (?, 0) ORDER BY salience DESC, id DESC LIMIT ?",
                    (chat_id, limit),
                )
        else:
            cur = await self.conn.execute("SELECT * FROM memory_palace ORDER BY salience DESC, id DESC LIMIT ?", (limit,))
        return [dict(r) for r in await cur.fetchall()]

    async def adjust_user_attitude(self, user_id: int, rapport_delta: int = 0, annoyance_delta: int = 0) -> None:
        now = time.time()
        rd = int(rapport_delta or 0)
        ad = int(annoyance_delta or 0)
        await self.conn.execute(
            """
            INSERT INTO user_dossiers(user_id, display_name, username, facts_json, msg_count_since_update, rapport, annoyance, updated_at)
            VALUES(?, '', '', '[]', 0, MAX(-50, MIN(100, ?)), MAX(0, MIN(100, ?)), ?)
            ON CONFLICT(user_id) DO UPDATE SET
                rapport = MAX(-50, MIN(100, rapport + ?)),
                annoyance = MAX(0, MIN(100, annoyance + ?)),
                updated_at = excluded.updated_at
            """,
            (user_id, rd, ad, now, rd, ad),
        )
        await self.conn.commit()

    async def create_agenda_item(
        self,
        chat_id: int,
        target_user: str,
        about: str,
        ping_at: float,
        *,
        recurrence: str = "",
        created_by: int = 0,
        thread_id: int = 0,
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO agenda_items(chat_id, target_user, about, ping_at, status, created_at, recurrence, created_by, thread_id) "
            "VALUES(?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (chat_id, target_user[:80], about[:280], ping_at, time.time(), (recurrence or "")[:20], int(created_by or 0), int(thread_id or 0)),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def list_chat_agenda(self, chat_id: int, status: str = "pending", limit: int = 20) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM agenda_items WHERE chat_id = ? AND status = ? ORDER BY ping_at ASC LIMIT ?",
            (int(chat_id), status, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def cancel_agenda_item(self, item_id: int, chat_id: Optional[int] = None) -> bool:
        if chat_id is not None:
            cur = await self.conn.execute(
                "UPDATE agenda_items SET status = 'cancelled' WHERE id = ? AND chat_id = ? AND status = 'pending'",
                (int(item_id), int(chat_id)),
            )
        else:
            cur = await self.conn.execute(
                "UPDATE agenda_items SET status = 'cancelled' WHERE id = ? AND status = 'pending'",
                (int(item_id),),
            )
        await self.conn.commit()
        return (cur.rowcount or 0) > 0

    async def list_due_agenda(self, now_ts: float, limit: int = 5) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM agenda_items WHERE status = 'pending' AND ping_at <= ? ORDER BY ping_at ASC LIMIT ?",
            (now_ts, limit),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def list_agenda(self, limit: int = 20) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM agenda_items ORDER BY ping_at ASC LIMIT ?", (limit,))
        return [dict(r) for r in await cur.fetchall()]

    async def mark_agenda_status(self, item_id: int, status: str) -> None:
        await self.conn.execute("UPDATE agenda_items SET status = ? WHERE id = ?", (status, item_id))
        await self.conn.commit()

    async def reschedule_agenda(self, item_id: int, ping_at: float) -> None:
        await self.conn.execute("UPDATE agenda_items SET ping_at = ? WHERE id = ?", (ping_at, item_id))
        await self.conn.commit()

    async def count_pending_agenda(self, chat_id: int) -> int:
        cur = await self.conn.execute(
            "SELECT count(*) AS c FROM agenda_items WHERE chat_id = ? AND status = 'pending'", (chat_id,)
        )
        row = await cur.fetchone()
        return int(row["c"]) if row else 0

    # ---- Personas ----
    async def upsert_persona(
        self,
        pid: str,
        name: str,
        description: str,
        system_prompt: str,
        burst_enabled: int = 1,
        max_burst: int = 3,
        temperature: float = 0.85,
        is_default: int = 0,
        voice_id: str = "",
        tts_provider: str = "",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO personas(id, name, description, system_prompt, burst_enabled, max_burst, temperature, is_default, voice_id, tts_provider, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name=excluded.name, description=excluded.description, system_prompt=excluded.system_prompt,
                burst_enabled=excluded.burst_enabled, max_burst=excluded.max_burst,
                temperature=excluded.temperature, is_default=excluded.is_default,
                voice_id=CASE WHEN excluded.voice_id != '' THEN excluded.voice_id ELSE personas.voice_id END,
                tts_provider=CASE WHEN excluded.tts_provider != '' THEN excluded.tts_provider ELSE personas.tts_provider END,
                updated_at=excluded.updated_at
            """,
            (pid, name, description, system_prompt, burst_enabled, max_burst, temperature, is_default, voice_id or "", tts_provider or "", time.time()),
        )
        await self.conn.commit()

    async def get_persona(self, pid: str) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM personas WHERE id = ?", (pid,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_personas(self) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM personas ORDER BY is_default DESC, name ASC")
        return [dict(r) for r in await cur.fetchall()]

    # ---- Audit & Diagnostics ----
    async def log_audit(
        self,
        kind: str,
        chat_id: int = 0,
        user_id: int = 0,
        model: str = "",
        prompt_tokens: int = 0,
        cached_tokens: int = 0,
        completion_tokens: int = 0,
        latency_ms: int = 0,
        summary: str = "",
        error: str = "",
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO audit_log(ts, chat_id, user_id, kind, model, prompt_tokens, cached_tokens, completion_tokens, latency_ms, summary, error)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(), chat_id, user_id, kind, model,
                prompt_tokens, cached_tokens, completion_tokens, latency_ms,
                summary[:400], error[:400],
            ),
        )
        await self.conn.execute(
            "DELETE FROM audit_log WHERE id NOT IN (SELECT id FROM audit_log ORDER BY id DESC LIMIT 1000)"
        )
        await self.conn.commit()

    async def get_audit_log(self, limit: int = 60) -> list[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in await cur.fetchall()]

    async def get_stats_summary(self) -> dict[str, Any]:
        now = time.time()
        day_ago = now - 86400
        cur1 = await self.conn.execute(
            "SELECT count(*) as cnt, COALESCE(sum(prompt_tokens),0) as pt, COALESCE(sum(cached_tokens),0) as cat, "
            "COALESCE(sum(completion_tokens),0) as ct, COALESCE(avg(latency_ms),0) as avg_ms "
            "FROM audit_log WHERE ts >= ? AND kind = 'chat_reply'",
            (day_ago,),
        )
        r1 = dict(await cur1.fetchone())
        pt = int(r1["pt"] or 0)
        cat = int(r1["cat"] or 0)
        cache_hit_pct = round((cat / pt) * 100, 1) if pt > 0 else 0.0

        cur2 = await self.conn.execute("SELECT count(*) as c FROM chats WHERE enabled = 1")
        enabled_chats = (await cur2.fetchone())["c"]
        cur3 = await self.conn.execute("SELECT count(*) as c FROM user_dossiers")
        dossiers_cnt = (await cur3.fetchone())["c"]
        cur4 = await self.conn.execute("SELECT count(*) as c FROM stickers WHERE approved = 1")
        stickers_cnt = (await cur4.fetchone())["c"]
        cur5 = await self.conn.execute("SELECT count(*) as c FROM lore")
        lore_cnt = (await cur5.fetchone())["c"]
        cur5b = await self.conn.execute("SELECT count(*) as c FROM media_vault")
        mv_cnt = (await cur5b.fetchone())["c"]

        # Breakdown by model in last 24h
        cur6 = await self.conn.execute(
            "SELECT model, count(*) as calls, COALESCE(sum(prompt_tokens),0) as pt, COALESCE(sum(cached_tokens),0) as cat, "
            "COALESCE(sum(completion_tokens),0) as ct, COALESCE(avg(latency_ms),0) as avg_ms "
            "FROM audit_log WHERE ts >= ? AND model != '' GROUP BY model ORDER BY calls DESC",
            (day_ago,),
        )
        by_model = [dict(r) for r in await cur6.fetchall()]
        db_size_mb = round(self.path.stat().st_size / (1024 * 1024), 2) if self.path.exists() else 0.0

        return {
            "replies_24h": r1["cnt"],
            "prompt_tokens_24h": pt,
            "cached_tokens_24h": cat,
            "cache_hit_pct": cache_hit_pct,
            "completion_tokens_24h": int(r1["ct"] or 0),
            "avg_latency_ms_24h": int(r1["avg_ms"] or 0),
            "enabled_chats": enabled_chats,
            "dossiers_count": dossiers_cnt,
            "stickers_count": stickers_cnt,
            "lore_count": lore_cnt,
            "media_vault_count": mv_cnt,
            "palace_count": (await (await self.conn.execute("SELECT count(*) as c FROM memory_palace")).fetchone())["c"],
            "db_size_mb": db_size_mb,
            "by_model": by_model,
        }

    # ---- v3: Media Safety Persistent Cache (SHA-256 + Perceptual dHash) ----
    async def get_media_safety_cache(
        self, sha256: str, *, dhash: str = "", max_hamming: int = 4
    ) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM media_safety_cache WHERE sha256 = ?", (sha256,))
        row = await cur.fetchone()
        if row:
            r = dict(row)
            r["safe"] = bool(r["safe"])
            return r
        if dhash and len(dhash) == 16:
            cur2 = await self.conn.execute("SELECT * FROM media_safety_cache WHERE dhash = ? LIMIT 1", (dhash,))
            row2 = await cur2.fetchone()
            if row2:
                r = dict(row2)
                r["safe"] = bool(r["safe"])
                return r
            # Near-duplicate perceptual match (Hamming <= max_hamming) over recent 1000 cached items
            cur3 = await self.conn.execute(
                "SELECT * FROM media_safety_cache WHERE length(dhash) = 16 ORDER BY updated_at DESC LIMIT 1000"
            )
            try:
                dh_int = int(dhash, 16)
                for rr in await cur3.fetchall():
                    if (dh_int ^ int(rr["dhash"], 16)).bit_count() <= max_hamming:
                        r = dict(rr)
                        r["safe"] = bool(r["safe"])
                        return r
            except ValueError:
                pass
        return None

    async def save_media_safety_cache(
        self,
        *,
        sha256: str,
        dhash: str,
        safe: bool,
        category: str,
        score: float,
        model: str,
        reason: str,
        frames_checked: int = 1,
    ) -> None:
        await self.conn.execute(
            """
            INSERT INTO media_safety_cache(sha256, dhash, safe, category, score, model, reason, frames_checked, updated_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sha256) DO UPDATE SET
                dhash=excluded.dhash, safe=excluded.safe, category=excluded.category,
                score=excluded.score, model=excluded.model, reason=excluded.reason,
                frames_checked=excluded.frames_checked, updated_at=excluded.updated_at
            """,
            (sha256, dhash or "", 1 if safe else 0, category[:60], float(score), model[:80], reason[:240], int(frames_checked), time.time()),
        )
        await self.conn.commit()

    # ---- v3: Hybrid Vector + FTS5 Memory Index ----
    async def upsert_vec_item(
        self,
        *,
        chat_id: int,
        thread_id: int,
        kind: str,
        ref_id: int,
        ts: float,
        author: str,
        text: str,
        vec_blob: Optional[bytes],
        dim: int,
        commit: bool = True,
    ) -> int:
        if self.conn is None:
            return 0
        clean_author = author[:64]
        clean_text = text[:900]
        async with self._vec_lock:
            if self.conn is None:
                return 0
            # Tombstone guard: never resurrect a deleted chat message via a delayed background embedding task
            if kind == "msg":
                ex_cur = await self.conn.execute(
                    "SELECT 1 FROM messages WHERE chat_id = ? AND msg_id = ? LIMIT 1",
                    (int(chat_id), int(ref_id)),
                )
                if (await ex_cur.fetchone()) is None:
                    return 0
            cur = await self.conn.execute(
                """
                INSERT INTO vec_index(chat_id, thread_id, kind, ref_id, ts, author, text, vec, dim)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, kind, ref_id) DO UPDATE SET
                    thread_id=excluded.thread_id, ts=excluded.ts, author=excluded.author,
                    text=excluded.text,
                    vec=CASE
                        WHEN excluded.vec IS NOT NULL THEN excluded.vec
                        WHEN excluded.text != vec_index.text THEN NULL
                        ELSE vec_index.vec
                    END,
                    dim=CASE
                        WHEN excluded.dim > 0 THEN excluded.dim
                        WHEN excluded.text != vec_index.text THEN 0
                        ELSE vec_index.dim
                    END
                """,
                (int(chat_id), int(thread_id), kind, int(ref_id), float(ts), clean_author, clean_text, vec_blob, int(dim)),
            )
            row_cur = await self.conn.execute(
                "SELECT id FROM vec_index WHERE chat_id = ? AND kind = ? AND ref_id = ?",
                (int(chat_id), kind, int(ref_id)),
            )
            row = await row_cur.fetchone()
            vid = int(row["id"]) if row else int(cur.lastrowid or 0)
            await self.conn.execute("DELETE FROM vec_fts WHERE rowid = ?", (vid,))
            await self.conn.execute(
                "INSERT INTO vec_fts(rowid, text, author, vec_id, chat_id, kind) VALUES(?, ?, ?, ?, ?, ?)",
                (vid, clean_text, clean_author, vid, int(chat_id), kind),
            )
            if commit:
                await self.conn.commit()
            return vid

    async def list_unindexed_messages(self, chat_id: int, limit: int = 1500) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            """
            SELECT m.* FROM messages m
            LEFT JOIN vec_index v ON v.chat_id = m.chat_id AND v.kind = 'msg' AND v.ref_id = m.msg_id
            WHERE m.chat_id = ? AND (v.id IS NULL OR v.vec IS NULL)
              AND (length(trim(m.text)) >= 4 OR length(trim(m.media_desc)) >= 4)
            ORDER BY m.ts DESC LIMIT ?
            """,
            (int(chat_id), int(limit)),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def fts_search_vec(
        self,
        chat_id: int,
        fts_query: str,
        *,
        kinds: Optional[list[str]] = None,
        thread_id: Optional[int] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        sql = [
            "SELECT v.id, v.chat_id, v.thread_id, v.kind, v.ref_id, v.ts, v.author, v.text, bm25(vec_fts) AS rank",
            "FROM vec_fts JOIN vec_index v ON v.id = vec_fts.vec_id",
            "WHERE vec_fts MATCH ? AND v.chat_id = ?",
        ]
        params: list[Any] = [fts_query, int(chat_id)]
        if kinds:
            ph = ",".join("?" for _ in kinds)
            sql.append(f"AND v.kind IN ({ph})")
            params.extend(kinds)
        if thread_id is not None and int(thread_id) > 0:
            sql.append("AND (v.thread_id = ? OR v.kind IN ('lore', 'vault', 'experience'))")
            params.append(int(thread_id))
        if start_ts is not None:
            sql.append("AND v.ts >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            sql.append("AND v.ts < ?")
            params.append(float(end_ts))
        sql.append("ORDER BY rank ASC LIMIT ?")
        params.append(int(limit))
        try:
            cur = await self.conn.execute(" ".join(sql), params)
            return [dict(r) for r in await cur.fetchall()]
        except Exception:
            return []

    async def load_vec_candidates(
        self,
        chat_id: int,
        *,
        kinds: Optional[list[str]] = None,
        thread_id: Optional[int] = None,
        start_ts: Optional[float] = None,
        end_ts: Optional[float] = None,
        limit: int = 15000,
    ) -> list[dict[str, Any]]:
        sql = ["SELECT id, chat_id, thread_id, kind, ref_id, ts, author, text, vec FROM vec_index WHERE chat_id = ? AND vec IS NOT NULL"]
        params: list[Any] = [int(chat_id)]
        if kinds:
            ph = ",".join("?" for _ in kinds)
            sql.append(f"AND kind IN ({ph})")
            params.extend(kinds)
        if thread_id is not None and int(thread_id) > 0:
            sql.append("AND (thread_id = ? OR kind IN ('lore', 'vault', 'experience'))")
            params.append(int(thread_id))
        if start_ts is not None:
            sql.append("AND ts >= ?")
            params.append(float(start_ts))
        if end_ts is not None:
            sql.append("AND ts < ?")
            params.append(float(end_ts))
        sql.append("ORDER BY ts DESC LIMIT ?")
        params.append(int(limit))
        cur = await self.conn.execute(" ".join(sql), params)
        return [dict(r) for r in await cur.fetchall()]

    async def get_vector_stats(self) -> dict[str, Any]:
        cur = await self.conn.execute(
            "SELECT COUNT(*) AS total, SUM(CASE WHEN vec IS NOT NULL THEN 1 ELSE 0 END) AS with_vec, COUNT(DISTINCT chat_id) AS chats FROM vec_index"
        )
        r = dict(await cur.fetchone() or {})
        cur_sc = await self.conn.execute("SELECT COUNT(*) AS cnt FROM media_safety_cache")
        r["safety_cache"] = int((await cur_sc.fetchone())["cnt"])
        return r

    # ---- v3/v5.1: User Privacy Self-Service ("Славик, забудь меня") ----
    async def get_memory_epoch(self, chat_id: int, user_id: int) -> tuple[int, int]:
        """Return (global_epoch, chat_epoch) pair so a local forget_me is NEVER masked by a higher global_epoch."""
        cur = await self.conn.execute(
            "SELECT chat_id, epoch FROM memory_epochs WHERE user_id = ? AND chat_id IN (0, ?)",
            (int(user_id), int(chat_id)),
        )
        g_ep, c_ep = 0, 0
        for row in await cur.fetchall():
            cid_r = int(row[0] or 0)
            ep_r = int(row[1] or 0)
            if cid_r == 0:
                g_ep = ep_r
            else:
                c_ep = ep_r
        return (g_ep, c_ep)

    async def forget_user_in_chat(self, chat_id: int, user_id: int, *, all_chats: bool = False) -> dict[str, int]:
        now = time.time()
        async with self._write_lock:
            if all_chats:
                c1 = await self.conn.execute("DELETE FROM dossier_facts WHERE user_id = ?", (int(user_id),))
                await self.conn.execute("UPDATE user_dossiers SET facts_json = '[]' WHERE user_id = ?", (int(user_id),))
                await self.conn.execute("DELETE FROM person_portraits WHERE user_id = ?", (int(user_id),))
                await self.conn.execute(
                    """INSERT INTO memory_epochs(chat_id, user_id, epoch, updated_at) VALUES(0, ?, 1, ?)
                       ON CONFLICT(chat_id, user_id) DO UPDATE SET epoch = epoch + 1, updated_at = excluded.updated_at""",
                    (int(user_id), now),
                )
                await self.conn.commit()
                return {"facts_deleted": int(c1.rowcount or 0), "scope": 0}
            c1 = await self.conn.execute(
                "DELETE FROM dossier_facts WHERE user_id = ? AND chat_id = ?", (int(user_id), int(chat_id))
            )
            await self.conn.execute(
                "DELETE FROM person_portraits WHERE user_id = ? AND chat_id = ?", (int(user_id), int(chat_id))
            )
            await self.conn.execute(
                """INSERT INTO memory_epochs(chat_id, user_id, epoch, updated_at) VALUES(?, ?, 1, ?)
                   ON CONFLICT(chat_id, user_id) DO UPDATE SET epoch = epoch + 1, updated_at = excluded.updated_at""",
                (int(chat_id), int(user_id), now),
            )
            await self.conn.commit()
            return {"facts_deleted": int(c1.rowcount or 0), "scope": int(chat_id)}

    # ---- v3: Interactive Chat Games & Leaderboard ----
    async def create_game(self, chat_id: int, game_type: str, state: dict[str, Any]) -> int:
        now = time.time()
        cur = await self.conn.execute(
            "INSERT INTO game_sessions(chat_id, game_type, status, state_json, created_at, updated_at) VALUES(?, ?, 'active', ?, ?, ?)",
            (int(chat_id), game_type[:32], json.dumps(state, ensure_ascii=False), now, now),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def get_active_game(self, chat_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM game_sessions WHERE chat_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
            (int(chat_id),),
        )
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["state"] = json.loads(d.get("state_json") or "{}")
        except Exception:
            d["state"] = {}
        return d

    async def update_game_state(self, game_id: int, state: dict[str, Any]) -> None:
        await self.conn.execute(
            "UPDATE game_sessions SET state_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(state, ensure_ascii=False), time.time(), int(game_id)),
        )
        await self.conn.commit()

    async def finish_game(self, game_id: int, status: str = "finished") -> None:
        await self.conn.execute(
            "UPDATE game_sessions SET status = ?, updated_at = ? WHERE id = ?",
            (status[:24], time.time(), int(game_id)),
        )
        await self.conn.commit()

    async def add_game_score(self, chat_id: int, user_id: int, display_name: str, points: int, *, win: bool = False) -> int:
        now = time.time()
        await self.conn.execute(
            """
            INSERT INTO game_scores(chat_id, user_id, display_name, points, wins, updated_at)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE game_scores.display_name END,
                points = game_scores.points + excluded.points,
                wins = game_scores.wins + excluded.wins,
                updated_at = excluded.updated_at
            """,
            (int(chat_id), int(user_id), (display_name or "")[:64], int(points), 1 if win else 0, now),
        )
        await self.conn.commit()
        cur = await self.conn.execute(
            "SELECT points FROM game_scores WHERE chat_id = ? AND user_id = ?", (int(chat_id), int(user_id))
        )
        r = await cur.fetchone()
        return int(r["points"]) if r else int(points)

    async def get_game_leaderboard(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM game_scores WHERE chat_id = ? ORDER BY points DESC, wins DESC LIMIT ?",
            (int(chat_id), int(limit)),
        )
        return [dict(r) for r in await cur.fetchall()]

    # ---- v3: Turn Traces (Observability in Meta Astryx) ----
    async def save_turn_trace(
        self,
        *,
        chat_id: int,
        user_id: int,
        trigger_msg_id: int,
        model: str,
        steps: list[dict[str, Any]],
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        total_ms: int,
        error: str = "",
    ) -> int:
        cur = await self.conn.execute(
            """
            INSERT INTO turn_traces(ts, chat_id, user_id, trigger_msg_id, model, steps_json, prompt_tokens, cached_tokens, completion_tokens, total_ms, error)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                time.time(), int(chat_id), int(user_id), int(trigger_msg_id), (model or "")[:80],
                json.dumps(steps[:60], ensure_ascii=False),
                int(prompt_tokens), int(cached_tokens), int(completion_tokens), int(total_ms), (error or "")[:300],
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def list_turn_traces(self, limit: int = 40, chat_id: Optional[int] = None) -> list[dict[str, Any]]:
        if chat_id is not None:
            cur = await self.conn.execute(
                "SELECT * FROM turn_traces WHERE chat_id = ? ORDER BY id DESC LIMIT ?", (int(chat_id), int(limit))
            )
        else:
            cur = await self.conn.execute("SELECT * FROM turn_traces ORDER BY id DESC LIMIT ?", (int(limit),))
        out = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["steps"] = json.loads(d.get("steps_json") or "[]")
            except Exception:
                d["steps"] = []
            out.append(d)
        return out

    # ---- v3: Self-Growing Skill Drafts ----
    async def create_skill_draft(
        self,
        *,
        slug: str,
        title: str,
        description: str,
        markdown: str,
        source_chat_id: int = 0,
        proposed_by: int = 0,
    ) -> int:
        now = time.time()
        cur = await self.conn.execute(
            "INSERT INTO skill_drafts(slug, title, description, markdown, source_chat_id, proposed_by, status, created_at, updated_at) "
            "VALUES(?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (slug[:48], title[:120], description[:300], markdown[:12000], int(source_chat_id), int(proposed_by), now, now),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def get_skill_draft(self, draft_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM skill_drafts WHERE id = ?", (int(draft_id),))
        r = await cur.fetchone()
        return dict(r) if r else None

    async def list_skill_drafts(self, status: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
        if status:
            cur = await self.conn.execute(
                "SELECT * FROM skill_drafts WHERE status = ? ORDER BY id DESC LIMIT ?", (status, int(limit))
            )
        else:
            cur = await self.conn.execute("SELECT * FROM skill_drafts ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(r) for r in await cur.fetchall()]

    async def set_skill_draft_status(self, draft_id: int, status: str, markdown: Optional[str] = None) -> None:
        if markdown is not None:
            await self.conn.execute(
                "UPDATE skill_drafts SET status = ?, markdown = ?, updated_at = ? WHERE id = ?",
                (status[:24], markdown[:12000], time.time(), int(draft_id)),
            )
        else:
            await self.conn.execute(
                "UPDATE skill_drafts SET status = ?, updated_at = ? WHERE id = ?",
                (status[:24], time.time(), int(draft_id)),
            )
        await self.conn.commit()

    # ---- v5.0: Subjective Person Portraits & Relational Vectors ----
    async def get_person_portrait(
        self, chat_id: int, user_id: int, *, fallback_global: bool = False
    ) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute(
            "SELECT * FROM person_portraits WHERE chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
        )
        row = await cur.fetchone()
        if row:
            return dict(row)
        if fallback_global and int(chat_id) != 0:
            cur2 = await self.conn.execute(
                "SELECT * FROM person_portraits WHERE chat_id = 0 AND user_id = ?",
                (int(user_id),),
            )
            row2 = await cur2.fetchone()
            if row2:
                return dict(row2)
        return None

    async def get_chat_portraits(
        self, chat_id: int, user_ids: list[int], *, owner_id: int = 0
    ) -> dict[int, dict[str, Any]]:
        clean_ids = sorted({int(u) for u in (user_ids or []) if int(u or 0) > 0})
        if not clean_ids:
            return {}
        ph = ",".join("?" for _ in clean_ids)
        cur = await self.conn.execute(
            f"SELECT * FROM person_portraits WHERE chat_id = ? AND user_id IN ({ph})",
            [int(chat_id), *clean_ids],
        )
        out: dict[int, dict[str, Any]] = {int(r["user_id"]): dict(r) for r in await cur.fetchall()}
        # Owner portrait may live globally at chat_id=0 (cross-chat friendship with Owner)
        if owner_id and int(owner_id) in clean_ids and int(owner_id) not in out:
            own_p = await self.get_person_portrait(0, int(owner_id))
            if own_p:
                out[int(owner_id)] = own_p
        return out

    async def upsert_person_portrait(
        self,
        chat_id: int,
        user_id: int,
        *,
        display_name: str = "",
        username: str = "",
        portrait: str = "",
        debate_style: str = "",
        dynamic_note: str = "",
        respect: int = 0,
        trust: int = 0,
        friction: int = 0,
        reset_counter: bool = True,
    ) -> None:
        now = time.time()
        r = max(-10, min(10, int(respect or 0)))
        t = max(-10, min(10, int(trust or 0)))
        f = max(0, min(10, int(friction or 0)))
        async with self._write_lock:
            existing = await self.get_person_portrait(int(chat_id), int(user_id))
            if existing:
                new_ver = int(existing.get("version") or 1) + 1
                cnt_sql = "0" if reset_counter else "msg_count_since_update"
                await self.conn.execute(
                    f"""UPDATE person_portraits
                        SET display_name=?, username=?, portrait=?, debate_style=?, dynamic_note=?,
                            respect=?, trust=?, friction=?, msg_count_since_update={cnt_sql},
                            version=?, updated_at=?
                        WHERE chat_id=? AND user_id=?""",
                    (
                        (display_name or existing.get("display_name") or "")[:80],
                        (username or existing.get("username") or "").lstrip("@")[:48],
                        (portrait if portrait != "" else existing.get("portrait") or "")[:650],
                        (debate_style if debate_style != "" else existing.get("debate_style") or "")[:240],
                        (dynamic_note if dynamic_note != "" else existing.get("dynamic_note") or "")[:240],
                        r, t, f, new_ver, now, int(chat_id), int(user_id),
                    ),
                )
            else:
                await self.conn.execute(
                    """INSERT INTO person_portraits(
                           chat_id, user_id, display_name, username, portrait, debate_style, dynamic_note,
                           respect, trust, friction, msg_count_since_update, version, updated_at
                       ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, ?)""",
                    (
                        int(chat_id), int(user_id),
                        (display_name or "")[:80], (username or "").lstrip("@")[:48],
                        (portrait or "")[:650], (debate_style or "")[:240], (dynamic_note or "")[:240],
                        r, t, f, now,
                    ),
                )
            await self.conn.commit()

    async def bump_portrait_counter(self, chat_id: int, user_id: int, display_name: str = "", username: str = "") -> int:
        now = time.time()
        await self.conn.execute(
            """INSERT INTO person_portraits(chat_id, user_id, display_name, username, msg_count_since_update, updated_at)
               VALUES(?, ?, ?, ?, 1, ?)
               ON CONFLICT(chat_id, user_id) DO UPDATE SET
                   msg_count_since_update = msg_count_since_update + 1,
                   display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE person_portraits.display_name END,
                   username = CASE WHEN excluded.username != '' THEN excluded.username ELSE person_portraits.username END""",
            (int(chat_id), int(user_id), (display_name or "")[:80], (username or "").lstrip("@")[:48], now),
        )
        await self.conn.commit()
        cur = await self.conn.execute(
            "SELECT msg_count_since_update FROM person_portraits WHERE chat_id=? AND user_id=?",
            (int(chat_id), int(user_id)),
        )
        row = await cur.fetchone()
        return int(row[0] if row else 0)

    async def reset_portrait_counter(self, chat_id: int, user_id: int) -> None:
        await self.conn.execute(
            "UPDATE person_portraits SET msg_count_since_update = 0 WHERE chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
        )
        await self.conn.commit()

    async def update_portrait_dynamic_note(
        self,
        chat_id: int,
        user_id: int,
        *,
        display_name: str = "",
        username: str = "",
        dynamic_note: str = "",
        respect_delta: int = 0,
        trust_delta: int = 0,
        friction_delta: int = 0,
    ) -> None:
        now = time.time()
        rd = int(respect_delta or 0)
        td = int(trust_delta or 0)
        fd = int(friction_delta or 0)
        dn = (display_name or "")[:80]
        un = (username or "").lstrip("@")[:48]
        note = (dynamic_note or "")[:240]
        async with self._write_lock:
            await self.conn.execute(
                """INSERT INTO person_portraits(
                       chat_id, user_id, display_name, username, portrait, debate_style, dynamic_note,
                       respect, trust, friction, msg_count_since_update, version, updated_at
                   ) VALUES(
                       ?, ?, ?, ?, '', '', ?,
                       MAX(-10, MIN(10, ?)), MAX(-10, MIN(10, ?)), MAX(0, MIN(10, ?)),
                       0, 1, ?
                   )
                   ON CONFLICT(chat_id, user_id) DO UPDATE SET
                       display_name = CASE WHEN excluded.display_name != '' THEN excluded.display_name ELSE person_portraits.display_name END,
                       username = CASE WHEN excluded.username != '' THEN excluded.username ELSE person_portraits.username END,
                       dynamic_note = CASE WHEN excluded.dynamic_note != '' THEN excluded.dynamic_note ELSE person_portraits.dynamic_note END,
                       respect = MAX(-10, MIN(10, person_portraits.respect + ?)),
                       trust = MAX(-10, MIN(10, person_portraits.trust + ?)),
                       friction = MAX(0, MIN(10, person_portraits.friction + ?)),
                       version = person_portraits.version + 1,
                       updated_at = excluded.updated_at""",
                (int(chat_id), int(user_id), dn, un, note, rd, td, fd, now, rd, td, fd),
            )
            await self.conn.commit()

    async def list_all_portraits(self, chat_id: Optional[int] = None, limit: int = 120) -> list[dict[str, Any]]:
        if chat_id is not None:
            cur = await self.conn.execute(
                "SELECT * FROM person_portraits WHERE chat_id = ? AND (portrait != '' OR dynamic_note != '') ORDER BY updated_at DESC LIMIT ?",
                (int(chat_id), int(limit)),
            )
        else:
            cur = await self.conn.execute(
                "SELECT * FROM person_portraits WHERE portrait != '' OR dynamic_note != '' ORDER BY updated_at DESC LIMIT ?",
                (int(limit),),
            )
        return [dict(r) for r in await cur.fetchall()]

    async def delete_person_portrait(self, chat_id: int, user_id: int) -> None:
        await self.conn.execute(
            "DELETE FROM person_portraits WHERE chat_id = ? AND user_id = ?",
            (int(chat_id), int(user_id)),
        )
        await self.conn.commit()

    # ---- v5.0: Episodic Experience & Lessons Journal ----
    async def add_experience(
        self,
        *,
        chat_id: int,
        episode_type: str,
        situation: str,
        lesson: str,
        people: Optional[list[str]] = None,
        salience: int = 6,
    ) -> int:
        now = time.time()
        etype = (episode_type or "social").strip().lower()[:24]
        if etype not in ("correction", "clash", "mistake", "win", "insight", "social"):
            etype = "insight"
        sal = max(1, min(10, int(salience or 6)))
        cur = await self.conn.execute(
            """INSERT INTO experience_journal(
                   chat_id, episode_type, situation, lesson, people_json, salience,
                   times_recalled, active, created_at, last_used_at
               ) VALUES(?, ?, ?, ?, ?, ?, 0, 1, ?, 0)""",
            (
                int(chat_id),
                etype,
                (situation or "").strip()[:320],
                (lesson or "").strip()[:360],
                json.dumps([str(x)[:64] for x in (people or [])[:6]], ensure_ascii=False),
                sal,
                now,
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def list_active_experiences(
        self,
        *,
        chat_id: Optional[int] = None,
        include_global: bool = True,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if chat_id is None:
            cur = await self.conn.execute(
                "SELECT * FROM experience_journal WHERE active = 1 ORDER BY salience DESC, id DESC LIMIT ?",
                (int(limit),),
            )
        elif include_global and int(chat_id) != 0:
            cur = await self.conn.execute(
                "SELECT * FROM experience_journal WHERE active = 1 AND chat_id IN (0, ?) ORDER BY salience DESC, id DESC LIMIT ?",
                (int(chat_id), int(limit)),
            )
        else:
            cur = await self.conn.execute(
                "SELECT * FROM experience_journal WHERE active = 1 AND chat_id = ? ORDER BY salience DESC, id DESC LIMIT ?",
                (int(chat_id), int(limit)),
            )
        rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            try:
                r["people"] = json.loads(r.get("people_json") or "[]")
            except Exception:
                r["people"] = []
        return rows

    async def list_all_experiences(
        self, *, chat_id: Optional[int] = None, active_only: bool = False, limit: int = 120
    ) -> list[dict[str, Any]]:
        conds = []
        params: list[Any] = []
        if chat_id is not None:
            conds.append("chat_id = ?")
            params.append(int(chat_id))
        if active_only:
            conds.append("active = 1")
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        params.append(int(limit))
        cur = await self.conn.execute(
            f"SELECT * FROM experience_journal {where} ORDER BY active DESC, salience DESC, id DESC LIMIT ?",
            params,
        )
        rows = [dict(r) for r in await cur.fetchall()]
        for r in rows:
            try:
                r["people"] = json.loads(r.get("people_json") or "[]")
            except Exception:
                r["people"] = []
        return rows

    async def get_experience_by_id(self, exp_id: int) -> Optional[dict[str, Any]]:
        cur = await self.conn.execute("SELECT * FROM experience_journal WHERE id = ?", (int(exp_id),))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["people"] = json.loads(d.get("people_json") or "[]")
        except Exception:
            d["people"] = []
        return d

    async def touch_experience_recalled(self, exp_ids: list[int]) -> None:
        clean = [int(i) for i in (exp_ids or []) if int(i or 0) > 0]
        if not clean:
            return
        now = time.time()
        ph = ",".join("?" for _ in clean)
        await self.conn.execute(
            f"UPDATE experience_journal SET times_recalled = times_recalled + 1, last_used_at = ? WHERE id IN ({ph})",
            [now, *clean],
        )
        await self.conn.commit()

    async def deactivate_experience(self, exp_id: int) -> None:
        async with self._write_lock:
            await self.conn.execute("UPDATE experience_journal SET active = 0 WHERE id = ?", (int(exp_id),))
            await self._delete_vec_by_query("kind = 'experience' AND ref_id = ?", [int(exp_id)], commit=False)
            await self.conn.commit()

    async def delete_experience(self, exp_id: int) -> None:
        await self.conn.execute("DELETE FROM experience_journal WHERE id = ?", (int(exp_id),))
        await self._delete_vec_by_query("kind = 'experience' AND ref_id = ?", [int(exp_id)], commit=False)
        await self.conn.commit()

    async def get_user_dialog_exchanges_with_bot(
        self, chat_id: int, user_id: int, limit: int = 24
    ) -> list[dict[str, Any]]:
        """Return chronological messages where this user spoke or Slavik replied directly to them."""
        cur = await self.conn.execute(
            """SELECT m.msg_id, m.sender_id, m.sender_name, m.text, m.media_desc, m.is_bot, m.reply_to_msg_id, m.ts
               FROM messages m
               WHERE m.chat_id = ?
                 AND (
                   m.sender_id = ?
                   OR (
                     m.is_bot = 1
                     AND m.reply_to_msg_id IN (
                       SELECT msg_id FROM messages WHERE chat_id = ? AND sender_id = ? ORDER BY ts DESC LIMIT 80
                     )
                   )
                 )
               ORDER BY m.ts DESC LIMIT ?""",
            (int(chat_id), int(user_id), int(chat_id), int(user_id), int(limit)),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows
