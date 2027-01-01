"""Database layer: DbCore."""
from __future__ import annotations

from collections import deque

from .db_base import (
    Any,
    MIGRATIONS,
    Optional,
    Path,
    SCHEMA_SQL,
    Sequence,
    _RollbackSafeWriteLock,
    aiosqlite,
    asyncio,
    logging,
    time,
)


def open_connection(database: Any, **kwargs: Any) -> aiosqlite.Connection:
    """aiosqlite starts an ordinary thread per connection, and Python waits for ordinary threads before it exits. A script
    that failed before close() stayed in memory for good, and so would the bot if connect() raised at startup."""
    conn = aiosqlite.connect(database, **kwargs)
    conn._thread.daemon = True
    return conn


def _count_jobs(conn: aiosqlite.Connection) -> None:
    """Keep `conn.jobs` as long as the work given to this reader, the running query included: aiosqlite's own queue is
    already empty while a slow query runs, so a busy reader looked free and short reads lined up behind it."""
    jobs: deque[None] = deque()
    queue_job = conn._execute

    async def execute(fn: Any, *args: Any, **kwargs: Any) -> Any:
        def job() -> Any:
            try:
                return fn(*args, **kwargs)
            finally:
                jobs.pop()
        jobs.append(None)
        return await queue_job(job)

    conn.jobs, conn._execute = jobs, execute


def _least_busy(pool: list[aiosqlite.Connection], start: int) -> aiosqlite.Connection:
    return min(pool[start:] + pool[:start], key=lambda conn: len(conn.jobs))


class DbCore:
    RO_POOL_SIZE = 6
    BG_RO_POOL_SIZE = 3

    def __init__(self, path: Path):
        self.path = Path(path)
        self.conn: Optional[aiosqlite.Connection] = None
        self._ro_conn: Optional[aiosqlite.Connection] = None
        self._ro_pool: list[aiosqlite.Connection] = []
        self._ro_rr: int = 0
        self._bg_ro_pool: list[aiosqlite.Connection] = []
        self._bg_ro_rr: int = 0
        self._extra_conns: list[aiosqlite.Connection] = []
        self._vec_lock = asyncio.Lock()
        self._write_lock = _RollbackSafeWriteLock(self)
        self.v35_mode = "off"
        self.scene_heat = {}
        self.scene_personas = {}
        self._lore_cache_ver = 0
        self._lore_load_lock = asyncio.Lock()
        self._lore_cache: Optional[list[dict[str, Any]]] = None
        self._sticker_cache_lock = asyncio.Lock()
        self._sticker_cache: dict[tuple[bool, Optional[int], bool], tuple[float, list[dict[str, Any]]]] = {}
        self._saved_gifs_cache_lock = asyncio.Lock()
        self._saved_gifs_cache: dict[tuple[bool, Optional[int], bool], tuple[float, list[dict[str, Any]]]] = {}
        # v38.5 (P1.1): RAM cache for `settings` (eliminates multi-second WAL stalls on 6x SELECT settings/turn)
        self._settings_cache: dict[str, str] = {}
        self._settings_cache_ts: float = 0.0
        self._settings_loaded_all: bool = False
        # v38.5 (P1.1): Revision counters for in-RAM vec_index matrix cache invalidation
        self._vec_global_rev: int = 0
        self._vec_chat_revs: dict[int, int] = {}

    def _invalidate_sticker_cache(self) -> None:
        self._sticker_cache.clear()

    def _invalidate_saved_gifs_cache(self) -> None:
        self._saved_gifs_cache.clear()

    @property
    def ro_conn(self) -> aiosqlite.Connection:
        """Least-busy + round-robin pool of read-only WAL connections so parallel pre-turn reads never queue behind a slow query."""
        if self._ro_pool:
            self._ro_rr = (self._ro_rr + 1) % len(self._ro_pool)
            return _least_busy(self._ro_pool, self._ro_rr)
        return self._ro_conn if self._ro_conn is not None else self.conn  # type: ignore[return-value]

    @property
    def bg_ro_conn(self) -> aiosqlite.Connection:
        """Isolated read-only WAL pool for heavy background readers (analysis_jobs, S2, dreams) so live chat turns never queue behind them."""
        if self._bg_ro_pool:
            self._bg_ro_rr = (self._bg_ro_rr + 1) % len(self._bg_ro_pool)
            return _least_busy(self._bg_ro_pool, self._bg_ro_rr)
        return self.ro_conn

    async def run_isolated_read_with_timeout(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_sec: float = 8.0,
    ) -> list[dict[str, Any]]:
        """Execute an ad-hoc/heavy read query on a dedicated RO connection and safely call SQLite interrupt() on timeout.
        NEVER calls interrupt() on shared pool connections!"""
        if str(self.path) == ":memory:" or not self.path.exists():
            async with self.ro_conn.execute(sql, tuple(params)) as cur:
                return [dict(r) for r in await asyncio.wait_for(cur.fetchall(), timeout=timeout_sec)]
        uri = f"{self.path.resolve().as_uri()}?mode=ro"
        iso = await open_connection(uri, uri=True, timeout=min(10.0, timeout_sec))
        iso.row_factory = aiosqlite.Row
        try:
            await iso.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
            await iso.execute("PRAGMA query_only = ON")
            await iso.execute("PRAGMA busy_timeout = 5000")
            await iso.execute("PRAGMA temp_store = MEMORY")
            async def _exec() -> list[dict[str, Any]]:
                async with iso.execute(sql, tuple(params)) as cur:
                    return [dict(r) for r in await cur.fetchall()]
            try:
                return await asyncio.wait_for(_exec(), timeout=timeout_sec)
            except asyncio.TimeoutError:
                raw_conn = getattr(iso, "_conn", None)
                if raw_conn is not None and hasattr(raw_conn, "interrupt"):
                    try:
                        raw_conn.interrupt()
                    except Exception:
                        pass
                raise
        finally:
            try:
                await iso.close()
            except Exception:
                pass

    def register_extra_conn(self, conn: aiosqlite.Connection) -> None:
        if conn is not None and conn not in self._extra_conns:
            self._extra_conns.append(conn)

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = await open_connection(self.path, timeout=30.0)
        self.conn.row_factory = aiosqlite.Row
        # SQLite's built-in lower() is ASCII-only; override with full Unicode lower() for Cyrillic queries.
        await self.conn.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
        await self.conn.execute("PRAGMA busy_timeout = 30000")
        from .analysis_jobs import SCHEMA as analysis_schema
        from .flight import SCHEMA as flight_schema
        from .work_store import SCHEMA as work_schema
        from .work_sources import SCHEMA as source_schema
        await self.conn.executescript(SCHEMA_SQL + analysis_schema + flight_schema + work_schema + source_schema)
        await self.conn.execute("PRAGMA busy_timeout = 30000")
        await self._apply_migrations()
        mode = await self.get_setting("slavik_v35_mode")
        self.v35_mode = mode if mode in ("coach", "hybrid") else "off"
        from .flight import bootstrap
        await bootstrap(self)
        await self._sync_vec_fts_rowids()
        await self.conn.commit()
        if str(self.path) != ":memory:" and self.path.exists():
            uri = f"{self.path.resolve().as_uri()}?mode=ro"
            pool: list[aiosqlite.Connection] = []
            for _ in range(self.RO_POOL_SIZE):
                ro = None
                try:
                    ro = await open_connection(uri, uri=True, timeout=15.0)
                    ro.row_factory = aiosqlite.Row
                    await ro.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
                    await ro.execute("PRAGMA query_only = ON")
                    await ro.execute("PRAGMA busy_timeout = 15000")
                    await ro.execute("PRAGMA temp_store = MEMORY")
                    await ro.execute("PRAGMA cache_size = -4000")
                    _count_jobs(ro)
                    pool.append(ro)
                except (Exception, asyncio.CancelledError) as exc:
                    if ro is not None:
                        await ro.close()
                    if isinstance(exc, asyncio.CancelledError):
                        for reader in pool:
                            await reader.close()
                        raise
                    logging.getLogger(__name__).warning("RO pool reduced to %d readers: %s", len(pool), exc)
                    break
            self._ro_pool = pool
            self._ro_rr = 0
            self._ro_conn = pool[0] if pool else None
            bg_pool: list[aiosqlite.Connection] = []
            for _ in range(self.BG_RO_POOL_SIZE):
                bro = None
                try:
                    bro = await open_connection(uri, uri=True, timeout=15.0)
                    bro.row_factory = aiosqlite.Row
                    await bro.create_function("lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
                    await bro.execute("PRAGMA query_only = ON")
                    await bro.execute("PRAGMA busy_timeout = 15000")
                    await bro.execute("PRAGMA temp_store = MEMORY")
                    await bro.execute("PRAGMA cache_size = -2000")
                    _count_jobs(bro)
                    bg_pool.append(bro)
                except (Exception, asyncio.CancelledError) as exc:
                    if bro is not None:
                        await bro.close()
                    if isinstance(exc, asyncio.CancelledError):
                        for reader in bg_pool:
                            await reader.close()
                        raise
                    logging.getLogger(__name__).warning("BG RO pool reduced to %d readers: %s", len(bg_pool), exc)
                    break
            self._bg_ro_pool = bg_pool
            self._bg_ro_rr = 0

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
        from .memory_engine.schema import ensure_source_schema
        await ensure_source_schema(self.conn)
        cols_cache: dict[str, set[str]] = {}
        for table, col, ddl in MIGRATIONS:
            if table not in cols_cache:
                cur = await self.conn.execute(f"PRAGMA table_info({table})")
                cols_cache[table] = {r["name"] for r in await cur.fetchall()}
            if col not in cols_cache[table]:
                await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                cols_cache[table].add(col)
        await self.conn.execute("CREATE INDEX IF NOT EXISTS idx_turn_traces_turn_id ON turn_traces(turn_id)")
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_chat_thread_ts ON messages(chat_id, thread_id, ts DESC)"
        )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_sender_ts ON messages(sender_id, ts DESC)"
        )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_chat_media_ts ON messages(chat_id, media_type, ts DESC)"
        )
        await self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_messages_chat_reactions ON messages(chat_id, msg_id DESC) WHERE reactions_json != ''"
        )
        # Backfill structured source_kind='generated' for pre-v8.3 legacy generated vault rows
        try:
            await self.conn.execute(
                """
                UPDATE media_vault SET source_kind = 'generated'
                WHERE COALESCE(source_kind, 'manual') != 'generated'
                  AND (
                    note LIKE 'Создано Славиком%'
                    OR vision_desc LIKE 'Сгенерированный арт%'
                    OR vision_desc LIKE 'Сгенерированный стикер%'
                  )
                """
            )
        except Exception:
            pass

    async def close(self) -> None:
        if hasattr(self, "flight"):
            await self.flight.flush()
        for ec in list(self._extra_conns):
            try:
                await ec.close()
            except Exception:
                pass
        self._extra_conns.clear()
        closed_ids: set[int] = set()
        for ro in list(self._ro_pool) + list(self._bg_ro_pool):
            closed_ids.add(id(ro))
            try:
                await ro.close()
            except Exception:
                pass
        self._ro_pool.clear()
        self._bg_ro_pool.clear()
        if self._ro_conn is not None and id(self._ro_conn) not in closed_ids:
            try:
                await self._ro_conn.close()
            except Exception:
                pass
        self._ro_conn = None
        if self.conn:
            await self.conn.close()
            self.conn = None

    # ---- Settings (v38.5: RAM-cached with 15s TTL + immediate write-through invalidation) ----
    async def get_setting(self, key: str, default: str = "") -> str:
        now_m = time.monotonic()
        if self._settings_loaded_all and (now_m - self._settings_cache_ts) < 15.0:
            return self._settings_cache.get(key, default)
        if self._ro_pool or self._ro_conn is not None or self.conn is not None:
            try:
                cur = await self.ro_conn.execute("SELECT key, value FROM settings")
                rows_s = await cur.fetchall()
                self._settings_cache = {str(r["key"]): str(r["value"]) for r in rows_s}
                self._settings_cache_ts = time.monotonic()
                self._settings_loaded_all = True
                return self._settings_cache.get(key, default)
            except Exception:
                pass
        cur = await self.ro_conn.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cur.fetchone()
        return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        async with self._write_lock:
            switch = key == "slavik_v35_mode" and self.v35_mode != value
            if switch:
                from .personality_facets import validate_v35_pins
                if value not in ("off", "coach", "hybrid"):
                    raise ValueError("Неизвестный профиль Славика")
                if value != "off":
                    async with self.conn.execute("SELECT chat_id,persona_facets,allow_nsfw FROM chats WHERE persona_facets != ''") as cur:
                        for cid, pins, adult in await cur.fetchall():
                            validate_v35_pins(pins, cid, allow_nsfw=bool(adult))
                await self.conn.execute("UPDATE emotion_state SET revision=revision+1,state_json='{}'")
            await self.conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, str(value), time.time()),
            )
            await self.conn.commit()
            self._settings_cache[str(key)] = str(value)
            if self._settings_loaded_all:
                self._settings_cache_ts = time.monotonic()
            if switch:
                self.v35_mode = value
                self.scene_heat.clear()
                self.scene_personas.clear()

    async def reset_emotion(self, chat_id, user_id):
        async with self._write_lock:
            await self.conn.execute("""INSERT INTO emotion_state VALUES(?,?,1,0,0,0,'{}')
                ON CONFLICT(chat_id,user_id) DO UPDATE SET revision=revision+1,state_json='{}'""", (chat_id,user_id))
            await self.conn.commit()
            self.scene_heat.pop((chat_id,user_id), None)
            self.scene_personas.pop((chat_id, user_id), None)

    async def get_all_settings(self) -> dict[str, str]:
        cur = await self.ro_conn.execute("SELECT key, value FROM settings")
        return {r["key"]: r["value"] for r in await cur.fetchall()}
