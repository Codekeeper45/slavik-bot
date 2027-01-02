"""SlavikUserbot facade — lifecycle, handlers, ingress, and turn orchestration.

Shared helpers live in tg_base.py; domain layers live in tg_core..tg_triggers;
turn stages live in turn_state.py + turn_prelude..turn_epilogue.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from .tg_base import *  # noqa: F401,F403 — preserve every facade import
from .tg_base import (
    _ECHO_PREFIX_RE,
    _FB_FUNNY_RE,
    _FB_NEG_RE,
    _FB_POS_RE,
    _classify_feedback_sentiment,
    _is_silent_token,
    _permissions_allow_send,
    _safe_display_name,
    _scope_turn,
    _track_turn,
)
from .tg_media import TgMedia
from .tg_reactions import TgReactions
from .tg_series import TgSeries
from .tg_sync import TgSync
from .tg_triggers import TgTriggers


def _in_active_hours(spec: str) -> bool:
    """Return True if local time (UTC+5) is inside 'HH-HH' or 'HH:MM-HH:MM' window (supports overnight like 12-02)."""
    s = (spec or "").strip()
    if not s or "-" not in s:
        return True
    try:
        a, b = s.split("-", 1)

        def _parse_hm(tok: str) -> tuple[int, int]:
            parts = tok.strip().split(":")
            if len(parts) == 1:
                h, m = int(parts[0]), 0
            elif len(parts) == 2:
                h, m = int(parts[0]), int(parts[1])
            else:
                raise ValueError("bad time token")
            if not (0 <= h <= 24 and 0 <= m <= 59) or (h == 24 and m != 0):
                raise ValueError("time out of range")
            return h, m

        ah, am = _parse_hm(a)
        bh, bm = _parse_hm(b)
        now = datetime.now(TZ_LOCAL)
        cur = now.hour * 60 + now.minute
        start = ah * 60 + am
        end = bh * 60 + bm
        if end == 0 and start > 0:
            end = 24 * 60
        if start <= end:
            return start <= cur <= end
        return cur >= start or cur <= end
    except Exception:
        return True


class SlavikUserbot(TgSeries, TgMedia, TgSync, TgReactions, TgTriggers):
    def __init__(self, settings: Settings, db: Database, llm: LLMClient):
        self.settings = settings
        self.db = db
        self.llm = llm
        if hasattr(self.llm, "set_usage_callback"):
            self.llm.set_usage_callback(self._on_llm_usage)
        if hasattr(self.llm, "set_helper_callback"):
            self.llm.set_helper_callback(self._on_helper_state)
        self.vec_mem = HybridVectorMemory(db, llm, enable_micro_batch=True, batch_delay_sec=30.0)
        self.memory_engine = MemoryEngine(db, vec_mem=self.vec_mem)
        setattr(db, "memory_engine", self.memory_engine)
        self.associations = AssociationEngine()
        from .personality_engine import MemeLifecycleTracker, OpenLoopCallbackTracker
        self.meme_tracker = MemeLifecycleTracker()
        self.loop_tracker = OpenLoopCallbackTracker()
        self.ref_engine = RefEngine(db, llm, self.memory_engine)
        self.memory = MemoryManager(db, llm, vec_mem=self.vec_mem, memory_engine=self.memory_engine)
        from .memory_engine.outcome_window import OutcomeWindow
        self.outcome_window = OutcomeWindow(self.memory_engine, self.memory)
        self.quotas = QuotaManager(db, settings.owner_id)
        self.sender = AntiBanSender(
            max_msgs_per_min=settings.global_max_msgs_per_min,
            min_cross_chat_gap_sec=settings.min_cross_chat_gap_sec,
        )
        self.media_gate = MediaEgressGate(db, llm)
        self.enrichment = ContextEnrichmentEngine(db, llm, settings)
        self.games = ChatGameManager(db, llm)
        from .clocktower.tg_bridge import bind_bot_game_runtime
        bind_bot_game_runtime(self)
        self.skills_forge = SkillsForge(db, Path(__file__).resolve().parent.parent / "skills", llm=llm)
        self.sticker_pack = SlavikStickerPackManager(db)
        from .stream_moments import StreamMoments
        from .music_studio import MusicStudio
        from .tool_domains.browser_agent import BrowserAgentManager
        from .background_tasks import BackgroundTaskManager
        from .operation_registry import OperationRegistry

        self.ops = OperationRegistry()
        self.db.operation_registry = self.ops
        self._recent_ingress: OrderedDict[tuple[int, int, int], deque[IngressReceipt]] = OrderedDict()
        self.db.recent_ingress = self._recent_ingress
        self.stream_moments = StreamMoments(settings, db, llm)
        self.music = MusicStudio(settings, db, llm)
        self.browser_agent = BrowserAgentManager(self)
        self.bg_tasks = BackgroundTaskManager(self)
        self.diag = DiagnosticsMonitor(db, settings.owner_id)
        self.art = ArtPipeline(
            settings, db, llm, self.sender,
            media_gate=self.media_gate, sticker_pack=self.sticker_pack, vec_mem=self.vec_mem, quotas=self.quotas,
            memory_engine=self.memory_engine, ops=self.ops,
        )
        self.fish = FishVoiceCatalog(settings.fish_audio_api_key)
        self.sandbox = SandboxManager(settings.db_path.parent, Path(__file__).resolve().parent / "sandbox_worker.py")
        self.bg_tasks.governor = self.sandbox.governor
        self.living = LivingEngine(
            db, llm, settings.db_path.parent, settings.default_aux_model,
            tavily_api_key=settings.tavily_api_key,
        )
        self.started_at = time.time()
        self.commands = CommandHandler(
            db,
            llm,
            self.memory,
            self.quotas,
            self.sender,
            self.art,
            self.fish,
            settings,
            self.started_at,
            on_chat_enabled=self._on_chat_enabled_cb,
            games=self.games,
            media_gate=self.media_gate,
            sticker_pack=self.sticker_pack,
        )

        self.client: Optional[TelegramClient] = None
        self.me: Optional[User] = None
        self.connected = False
        self.authorized = False
        self._auth_phone_hash: Optional[str] = None
        self._auth_phone: Optional[str] = None
        self._chat_locks: dict[int, asyncio.Lock] = {}
        # (chat_id, sender_id) -> (cmd_msg_id, raw_cmd_lower, mono_ts) for mutually exclusive burst/command routing
        self._last_cmd_handled: dict[tuple[int, int], tuple[int, str, float]] = {}
        self._active_turns_count: int = 0
        self._last_turn_activity_ts: float = time.monotonic()
        self._pending_sleep_chats: set[int] = set()
        self._bg_tasks: set[asyncio.Task] = set()
        # Turns in flight per person: (chat_id, user_id) -> {"ids": message ids holding a turn, "dropped": int}
        self._user_inflight: dict[tuple[int, int], dict[str, Any]] = {}
        # Messages one answer already covered as part of a series: (chat_id, msg_id) -> {"turn", "done", "ts"}
        self._series_cover: dict[tuple[int, int], dict[str, Any]] = {}
        # Active Telegram typing pings: (chat_id, user_id) -> (monotonic_ts, is_typing)
        self._typing_state: dict[tuple[int, int], tuple[float, bool]] = {}
        # Telegram media album coalescing buffer: (chat_id, grouped_id) -> {"items": [...]}
        self._album_buf: dict[tuple[int, int], dict[str, Any]] = {}
        # Incoming message de-dup against Telethon reconnect replays
        self._seen_msg_ids: "OrderedDict[tuple[int, int], float]" = OrderedDict()
        # Reaction de-dup: UpdateMessageReactions re-sends the whole recent list on every change
        self._seen_reactions: "OrderedDict[tuple[int, int, int, str], float]" = OrderedDict()
        self._last_proactive: dict[int, float] = {}
        from .marinara_craft import LoreTimingTracker, ProactivePacingTracker
        self.proactive_pacing = ProactivePacingTracker()
        # Reference lore is only sticky: people may ask about the same show for an hour. The cooldown is for stories about himself.
        self._lore_timing = LoreTimingTracker(sticky_turns=2, cooldown_turns=0)
        self._self_lore_timing = LoreTimingTracker(sticky_turns=2, cooldown_turns=5)
        self._last_ctx_decision_ts: dict[int, float] = {}
        self._ctx_decision_inflight: set[int] = set()
        # Maps (chat_id, msg_id) -> trigger kind ('direct' | 'spontaneous' | 'context_ai')
        self._trigger_kinds: "OrderedDict[tuple[int, int], str]" = OrderedDict()
        # Maps (chat_id, msg_id) -> {"reason", "decision_score", "decision_threshold", "decision_log_id"}
        self._trigger_meta: "OrderedDict[tuple[int, int], dict[str, Any]]" = OrderedDict()
        # Maps (chat_id, bot_msg_id) -> {"turn_id", "trigger_kind", "ts", "trigger_msg_id", "thread_id"}
        self._recent_bot_turns: "OrderedDict[tuple[int, int], dict[str, Any]]" = OrderedDict()
        # (chat_id, sender_id, thread_id, reply_to_id, media_sig) -> [(normalized text, msg_id, ts)]
        self._recent_trigger_texts: "OrderedDict[tuple[int, int, int, int, str], list[tuple[str, int, float]]]" = OrderedDict()
        self._last_initiative_check_ts: float = 0.0
        # Maps (chat_id, thread_id) -> latest autonomous ('context_ai'|'spontaneous') turn for 180s follow-up correlation
        self._latest_autonomous_by_chat: dict[tuple[int, int], dict[str, Any]] = {}
        self._last_gallery_ts: dict[int, float] = {}
        self._msg_since_compress: dict[int, int] = {}
        self._last_sleep_day: str = ''
        self._sleep_days_mem: dict[int, str] = {}
        self._sleep_inflight: set[tuple[int, str]] = set()
        self._kick_alerted: set[int] = set()
        # chat_id -> unix ts until which Telegram forbids Slavik to write (mute/restriction); turns are skipped meanwhile
        self._write_blocked_until: dict[int, float] = {}
        self._gallery_dir = settings.db_path.parent / "media_vault"
        self._gallery_dir.mkdir(parents=True, exist_ok=True)

    async def _event_loop_lag_watchdog(self, interval_sec: float = 0.5, warn_ms: float = 250.0) -> None:
        """Detect main asyncio event-loop freezes (>250ms) so GIL/sync offenders are logged immediately."""
        loop = asyncio.get_running_loop()
        while True:
            t0 = loop.time()
            try:
                await asyncio.sleep(interval_sec)
            except asyncio.CancelledError:
                return
            lag_ms = (loop.time() - t0 - interval_sec) * 1000.0
            if lag_ms >= warn_ms:
                log.warning("Event loop lag %.0fms (threshold=%.0fms)", lag_ms, warn_ms)

    def _on_chat_enabled_cb(self, cid: int) -> None:
        self._kick_alerted.discard(int(cid))
        self._write_blocked_until.pop(int(cid), None)
        self._spawn_bg(self.db.set_setting(f"write_blocked_until:{int(cid)}", ""))
        emit_event("state_change", chat_id=int(cid), state={"enabled": True})
        self._spawn_bg(self.backfill_chat_history(int(cid), limit=150))
        self._spawn_bg(self.heal_recent_history(int(cid)))
        try:
            from .chat_learner import maybe_auto_onboard_chat
            self._spawn_bg(maybe_auto_onboard_chat(self, int(cid), delay_sec=15.0), name=f"onboard_{cid}")
        except Exception:
            pass

    async def finalize_completed_work(self, **kwargs: Any) -> str:
        """Slavik's own finishing turn over completed background work (analysis_job, background_task, browser_agent)."""
        from .background_tasks import slavik_finalize_work_reply

        return await slavik_finalize_work_reply(self, **kwargs)

    async def bootstrap_defaults(self) -> None:
        for p in DEFAULT_PERSONAS:
            existing_p = await self.db.get_persona(p["id"])
            code_hash = hashlib.sha256(p["system_prompt"].encode("utf-8")).hexdigest()[:16]
            hash_key = f"default_persona_hash_{p['id']}"
            prev_hash = await self.db.get_setting(hash_key, "")
            if not existing_p:
                await self.db.upsert_persona(
                    p["id"], p["name"], p["description"], p["system_prompt"],
                    p["burst_enabled"], p["max_burst"], p["temperature"], p["is_default"],
                    voice_id=str(p.get("voice_id") or ""),
                    tts_provider=str(p.get("tts_provider") or ""),
                )
                await self.db.set_setting(hash_key, code_hash)
            elif p["id"] in STOCK_SLAVIK_PERSONA_IDS:
                cur_db_hash = hashlib.sha256(str(existing_p.get("system_prompt") or "").encode("utf-8")).hexdigest()[:16]
                legacy_hashes = LEGACY_STOCK_PERSONA_HASHES.get(p["id"], ())
                if cur_db_hash == code_hash:
                    if prev_hash != code_hash:
                        await self.db.set_setting(hash_key, code_hash)
                elif (prev_hash and cur_db_hash == prev_hash) or (cur_db_hash in legacy_hashes):
                    await self.db.upsert_persona(
                        p["id"], p["name"], p["description"], p["system_prompt"],
                        p["burst_enabled"], p["max_burst"], p["temperature"], p["is_default"],
                        voice_id=str(existing_p.get("voice_id") or p.get("voice_id") or ""),
                        tts_provider=str(existing_p.get("tts_provider") or p.get("tts_provider") or ""),
                    )
                    await self.db.set_setting(hash_key, code_hash)
                    log.info("Auto-synced stock persona %s (%s)", p["id"], code_hash)
        existing_lore_rows = await self.db.list_lore(raw=True)
        existing_lore_by_slug = {str(r["slug"]): r for r in existing_lore_rows}
        for item in DEFAULT_LORE:
            if item["slug"] not in existing_lore_by_slug:
                await self.db.upsert_lore(item["slug"], item["title"], item["aliases"], item["content"], "", item["scope"])
        # Slavik's canon lives in code: sync stock `self_*` entries without clobbering manual Web Panel edits.
        # His own later self-notes (`self_note_*`) are data and are never touched here.
        canon_hash = hashlib.sha256(json.dumps(SELF_LORE, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:16]
        if await self.db.get_setting("self_lore_hash", "") != canon_hash:
            try:
                prev_item_hashes = json.loads(await self.db.get_setting("self_lore_item_hashes", "{}") or "{}")
                if not isinstance(prev_item_hashes, dict):
                    prev_item_hashes = {}
            except Exception:
                prev_item_hashes = {}
            new_item_hashes: dict[str, str] = {}
            synced_n = 0
            for item in SELF_LORE:
                sl = item["slug"]
                code_h = hashlib.sha256(f"{item['title']}\n{item['aliases']}\n{item['content']}".encode()).hexdigest()[:16]
                new_item_hashes[sl] = code_h
                cur_row = existing_lore_by_slug.get(sl)
                if cur_row is None:
                    await self.db.upsert_lore(sl, item["title"], item["aliases"], item["content"], "", "global")
                    synced_n += 1
                    continue
                cur_h = hashlib.sha256(
                    f"{cur_row.get('title') or ''}\n{cur_row.get('aliases') or ''}\n{cur_row.get('content') or ''}".encode()
                ).hexdigest()[:16]
                prev_stock_h = str(prev_item_hashes.get(sl) or "")
                # Keep unknown and hand-edited stock rows intact.
                if (not prev_stock_h and self.db.v35_mode == "off") or cur_h == prev_stock_h or cur_h == code_h:
                    if cur_h != code_h:
                        await self.db.upsert_lore(sl, item["title"], item["aliases"], item["content"], "", "global")
                        synced_n += 1
            await self.db.set_setting("self_lore_hash", canon_hash)
            await self.db.set_setting("self_lore_item_hashes", json.dumps(new_item_hashes, ensure_ascii=False, sort_keys=True))
            if not await self.db.get_setting("self_memory_since", ""):
                await self.db.set_setting("self_memory_since", str(int(time.time())))
            log.info("Synced Slavik canon lore (%d/%d updated, %s)", synced_n, len(SELF_LORE), canon_hash)
        try:
            from .knowledge_base import sync_lore_vector_index, sync_stock_culture_lore
            await sync_stock_culture_lore(self.db)
            if getattr(self, "vec_mem", None) is not None:
                self._spawn_bg(sync_lore_vector_index(self.db, self.vec_mem), name="sync_lore_vec")
        except Exception as _kb_e:
            log.warning("sync_stock_culture_lore skipped: %s", _kb_e)
        try:
            from .solution_kb import sync_stock_solution_cards
            await sync_stock_solution_cards(self.db)
        except Exception as _sk_e:
            log.warning("sync_stock_solution_cards skipped: %s", _sk_e)

        defaults = {
            "chat_model": self.settings.default_chat_model,
            "aux_model": self.settings.default_aux_model,
            "image_model": self.settings.default_image_model,
            "art_repair_model": "",
            "tts_provider": self.settings.default_tts_provider,
            "tts_voice": self.settings.default_tts_voice,
            "reasoning_effort": self.settings.default_reasoning_effort or "auto",
            "trigger_aliases": ", ".join(self.settings.default_aliases),
            "art_style_prefix": "",
            "visual_qa_enabled": "1",
            "web_refs_enabled": "1",
        }
        for k, v in defaults.items():
            if await self.db.get_setting(k, "__MISSING__") == "__MISSING__":
                await self.db.set_setting(k, v)
        await self.quotas.load_tier_specs()

    async def start(self) -> None:
        await self.bootstrap_defaults()
        # Hydrate persisted write-forbidden backoffs so restarts never re-trigger muted chats
        try:
            cur_wb = await self.db.ro_conn.execute(
                "SELECT key, value FROM settings WHERE key LIKE 'write_blocked_until:%' AND value != ''"
            )
            now_wb = time.time()
            for r_wb in await cur_wb.fetchall():
                try:
                    c_wb = int(str(r_wb["key"]).split(":", 1)[1])
                    u_wb = float(r_wb["value"])
                    if u_wb > now_wb:
                        self._write_blocked_until[c_wb] = u_wb
                    else:
                        await self.db.set_setting(str(r_wb["key"]), "")
                except Exception:
                    pass
        except Exception:
            pass
        try:
            await self.memory_engine.ensure_schema()
            await self.outcome_window.restore()
            self.memory_engine._prefer_bg_cold_dense = True
            self._spawn_bg(self.memory_engine.warm_active_chats(limit=8))
        except Exception as e:
            log.warning("Memory 3.0 ensure_schema failed: %s", e)
        try:
            from .knowledge_base import warmup_lore_cache
            self._spawn_bg(warmup_lore_cache(self.db))
        except Exception as e:
            log.debug("Lore warmup skipped: %s", e)
        if hasattr(self.db, "warm_read_caches"):
            self._spawn_bg(self.db.warm_read_caches())
        if hasattr(self.llm, "refresh_custom_model_status"):
            async def _custom_status_poller() -> None:
                while not getattr(self, "_draining", False):
                    try:
                        await self.llm.refresh_custom_model_status(timeout=5.0)
                    except asyncio.CancelledError:
                        raise
                    except Exception as _st_e:
                        log.debug("Custom provider status poll skipped: %s", _st_e)
                    try:
                        await asyncio.sleep(60.0)
                    except asyncio.CancelledError:
                        raise
            self._spawn_bg(_custom_status_poller())
        try:
            pruned = await self.db.prune_old_records()
            if any(pruned.values()):
                log.info("Startup DB prune: %s", pruned)
        except Exception:
            pass
        if not self.settings.telegram_api_id or not self.settings.telegram_api_hash:
            log.warning("Telegram API credentials missing — running in panel-only mode.")
            return

        self.settings.session_path.parent.mkdir(parents=True, exist_ok=True)
        self.client = TelegramClient(
            str(self.settings.session_path),
            self.settings.telegram_api_id,
            self.settings.telegram_api_hash,
            device_model=self.settings.telegram_device_model,
            system_version="Linux ARM64",
            app_version="1.1.0",
        )
        await self.client.connect()
        self.connected = True
        if await self.client.is_user_authorized():
            await self._on_authorized()
        else:
            self.authorized = False
            log.info("Telegram session not authorized yet — authorize via Web Panel or scripts/auth_telegram.py")

    async def _on_authorized(self) -> None:
        self.me = await self.client.get_me()
        self.authorized = True
        log.info("Telegram authorized as %s (@%s, id=%s)", self.me.first_name, self.me.username, self.me.id)
        self._register_handlers()
        if not getattr(self, "_agenda_started", False):
            self._agenda_started = True
            self._spawn_bg(self._agenda_ticker())
            self._spawn_bg(self._event_loop_lag_watchdog(), name="loop_lag_watchdog")
            from .media_outbox import run_outbox_ticker
            self._spawn_bg(run_outbox_ticker(self))
            from .analysis_jobs import worker
            self._spawn_bg(worker(self))
        # Sandbox hygiene: kill containers orphaned by a previous crash/restart and start the idle reaper
        try:
            await self.sandbox.cleanup_orphans()
        except Exception as e:
            log.debug("Sandbox orphan cleanup skipped: %s", e)
        await self.sandbox.governor.reconcile(self.sandbox)
        if not getattr(self, "_historical_shadow", False) and not getattr(self, "_project_recovery", None):
            self._project_recovery = asyncio.create_task(self.bg_tasks.recovery_loop(), name="project_recovery")
        self.sandbox.start_reaper()
        # v9.6 Speed Engine: pre-warm 1 standby Docker container (with numpy/matplotlib/PIL pre-imported)
        try:
            self.sandbox.start_warm_pool(1)
        except Exception as e:
            log.debug("Sandbox warm pool startup skipped: %s", e)
        if not getattr(self, "_idle_sleep_started", False):
            self._idle_sleep_started = True
            self._spawn_bg(self._idle_sleep_scheduler())
        if not getattr(self, "_history_heal_started", False):
            self._history_heal_started = True
            self._spawn_bg(self.heal_recent_history_all(initial_delay_sec=20.0))
        try:
            await self.sync_dialogs()
        except Exception as e:
            log.warning("Initial sync_dialogs failed: %s", e)
        try:
            fed_res = await self.memory_engine.recompute_chat_federation(bot_self_id=int(getattr(self.me, "id", 0) or 0))
            log.info("Startup cross-chat federation scan: %s", fed_res)
        except Exception as e:
            log.debug("Startup cross-chat federation skipped: %s", e)
        try:
            from .memory_engine.evolution import (
                migrate_self_evolution_to_memory_items,
                migrate_self_notes_to_evolution,
            )
            mig_evo = await migrate_self_evolution_to_memory_items(self.db)
            if mig_evo.get("migrated"):
                log.info("Unified legacy self_evolution into memory_items(family='self'): %s", mig_evo)
            mig_res = await migrate_self_notes_to_evolution(self.db)
            if mig_res.get("migrated"):
                log.info("Unified legacy self_notes into memory_items(family='self'): %s", mig_res)
        except Exception as e:
            log.debug("self_evolution/self_notes migration skipped: %s", e)
        await self._warm_active_channels()
        try:
            if self.client and self.authorized:
                await self.art.resume_interrupted_jobs(self.client)
        except Exception as e:
            log.warning("Resume interrupted art jobs skipped: %s", e)
        if not getattr(self, "_pts_keepalive_started", False):
            self._pts_keepalive_started = True
            self._spawn_bg(self._channel_pts_keepalive())
        self._spawn_bg(self.sync_self_profile())
        self._spawn_bg(self.sync_account_stickers(describe_with_vision=False))
        from .clocktower.tg_bridge import warm_startup_caches_for_bot
        self._spawn_bg(warm_startup_caches_for_bot(self))

    async def _warm_active_channels(self) -> None:
        """Immediately prime Telethon global state & channel pts for enabled supergroups
        so commands/messages arrive with zero delay right after startup/reconnect."""
        if not self.client or not self.authorized:
            return
        try:
            await self.client(GetStateRequest())
        except Exception as e:
            log.debug("GetStateRequest prime skipped: %s", e)
        try:
            chats = await self.db.list_chats()
            for c in chats:
                cid = int(c["chat_id"])
                if c.get("enabled") and cid < 0:
                    try:
                        await self.client.get_messages(cid, limit=1)
                    except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                        await self._handle_chat_access_error(cid, str(c.get("title") or ""), ae)
                    except Exception:
                        pass
        except Exception as e:
            log.debug("Channel pts prime skipped: %s", e)

    async def _idle_sleep_scheduler(self) -> None:
        from .proactive_scheduler import run_idle_sleep_scheduler
        await run_idle_sleep_scheduler(self)

    async def _channel_pts_keepalive(self) -> None:
        """Keep active supergroup update streams warm so Telegram never stalls updates into 60-90s Got difference gaps."""
        while True:
            try:
                await asyncio.sleep(55.0)
                if not self.client or not self.authorized or not self.client.is_connected():
                    continue
                await self._warm_active_channels()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.debug("pts keepalive error: %s", e)

    async def stop(self) -> None:
        self._draining = True
        if window := getattr(self, "outcome_window", None):
            await window.close()
        pending = set(getattr(self, "_turn_tasks", ())) - {asyncio.current_task()}
        if pending:
            _, late = await asyncio.wait(pending, timeout=18)
            for turn in late:
                turn.cancel()
            if late:
                log.warning("Turn drain timeout: %d", len(late))
                await asyncio.wait(late, timeout=2)
        # 1. Gracefully drain active art/sticker jobs while Telegram client & LLM are still live!
        if hasattr(self.art, "drain_active_jobs"):
            try:
                await self.art.drain_active_jobs(timeout=25.0)
            except Exception as e:
                log.warning("Art drain on stop failed: %s", e)
        if hasattr(self.vec_mem, "flush_pending_embeds"):
            try:
                await asyncio.wait_for(self.vec_mem.flush_pending_embeds(), timeout=6.0)
            except Exception:
                pass
        if getattr(self, "_project_recovery", None):
            self._project_recovery.cancel()
            await asyncio.gather(self._project_recovery, return_exceptions=True)
            self._project_recovery = None
        if hasattr(self, "bg_tasks") and self.bg_tasks is not None:
            try:
                await self.bg_tasks.shutdown()
            except Exception:
                pass
        all_tasks = (
            list(self._bg_tasks)
            + list(getattr(self.commands, "_auto_del_tasks", set()))
            + list(getattr(self.art, "_tasks", set()))
            + list(getattr(getattr(self, "enrichment", None), "_bg_tasks", set()))
            + list(getattr(getattr(self, "stream_moments", None), "_tasks", {}).values())
        )
        for t in all_tasks:
            t.cancel()
        if all_tasks:
            try:
                await asyncio.wait(all_tasks, timeout=5.0)
            except Exception:
                pass
        self.games.stop_timers()
        try:
            await asyncio.wait_for(self.sandbox.stop_all(), timeout=15.0)
        except Exception as e:
            log.warning("Sandbox stop_all timeout/error on shutdown: %s", e)
        if getattr(self, "fish", None) and hasattr(self.fish, "aclose"):
            try:
                await asyncio.wait_for(self.fish.aclose(), timeout=4.0)
            except Exception:
                pass
        if self.client and self.connected:
            try:
                await asyncio.wait_for(self.client.disconnect(), timeout=8.0)
            except Exception as e:
                log.warning("Telegram client disconnect timeout/error on shutdown: %s", e)
            self.connected = False

    # ---- Interactive Web-Panel Auth Helpers ----
    async def auth_send_code(self, phone: Optional[str] = None) -> dict[str, Any]:
        if not self.client:
            raise RuntimeError("Telegram client not initialized")
        ph = (phone or self.settings.telegram_phone or "").strip()
        if not ph:
            raise ValueError("Укажи номер телефона")
        res = await self.client.send_code_request(ph)
        self._auth_phone = ph
        self._auth_phone_hash = res.phone_code_hash
        return {"status": "code_sent", "phone": ph}

    async def auth_verify_code(self, code: str, password: str = "") -> dict[str, Any]:
        if not self.client or not self._auth_phone or not self._auth_phone_hash:
            raise ValueError("Сначала запроси код авторизации")
        clean_code = re.sub(r"\D+", "", code or "")
        try:
            await self.client.sign_in(
                phone=self._auth_phone, code=clean_code, phone_code_hash=self._auth_phone_hash
            )
        except SessionPasswordNeededError:
            if not password:
                return {"status": "password_required"}
            await self.client.sign_in(password=password)
        await self._on_authorized()
        return {
            "status": "authorized",
            "user": {"id": self.me.id, "first_name": self.me.first_name, "username": self.me.username},
        }

    async def auth_verify_password(self, password: str) -> dict[str, Any]:
        if not self.client:
            raise RuntimeError("Telegram client not initialized")
        await self.client.sign_in(password=password)
        await self._on_authorized()
        return {
            "status": "authorized",
            "user": {"id": self.me.id, "first_name": self.me.first_name, "username": self.me.username},
        }

    # ---- Telegram Incoming Event Loop ----
    def _register_handlers(self) -> None:
        if getattr(self.client, "_slavik_handlers_registered", False):
            return
        self.client._slavik_handlers_registered = True

        @self.client.on(events.NewMessage(incoming=True))
        async def on_new_message(event):
            try:
                with telemetry_scope(turn_id=uuid.uuid4().hex[:16], chat_id=int(event.chat_id or 0), msg_id=event.id):
                    await self._handle_incoming(event)
            except Exception:
                log.exception("Unhandled error in on_new_message")

        @self.client.on(events.NewMessage(outgoing=True))
        async def on_own_account_message(event):
            try:
                await self._handle_outgoing_from_account(event)
            except Exception:
                log.debug("outgoing handler failed", exc_info=True)

        # These handlers existed as methods but were never subscribed -> deletion/reaction awareness was dead code
        @self.client.on(events.ChatAction())
        async def on_chat_action(event):
            try:
                if not self.me or not event.chat_id:
                    return
                # v9.7: Always capture GroupCall (voice chat/stream) & PinMessage service events!
                try:
                    await self.enrichment.handle_service_action(self.client, event)
                except Exception as sa_e:
                    log.debug("service action enrichment skipped: %s", sa_e)
                users_list = list(await event.get_users() or [])
                uids = [int(u.id) for u in users_list]
                cid = int(event.chat_id)
                # Real event subscriptions for other participants (join / rejoin / leave)
                if self.me.id not in uids and users_list:
                    is_join = bool(getattr(event, "user_added", False) or getattr(event, "user_joined", False))
                    is_leave = bool(getattr(event, "user_left", False) or getattr(event, "user_kicked", False))
                    if is_join or is_leave:
                        subs = await self.db.list_event_subscriptions(cid, status="active")
                        if subs:
                            ev_msg_id = int(getattr(getattr(event, "action_message", None), "id", 0) or getattr(event, "id", 0) or 0)
                            for u_obj in users_list:
                                uid_other = int(getattr(u_obj, "id", 0) or 0)
                                if not uid_other or uid_other == self.me.id or getattr(u_obj, "bot", False):
                                    continue
                                has_hist = await self.db.has_user_history_in_chat(cid, uid_other)
                                kind_ev = ("member_rejoin" if has_hist else "member_join") if is_join else "member_leave"
                                uname_o = str(getattr(u_obj, "username", "") or "").strip()
                                dname_o = " ".join(p for p in (getattr(u_obj, "first_name", ""), getattr(u_obj, "last_name", "")) if p).strip() or uname_o or f"id={uid_other}"
                                for sub in subs:
                                    sev = str(sub.get("event_type") or "member_join")
                                    if sev != kind_ev and not (sev == "member_join" and kind_ev == "member_join"):
                                        continue
                                    if not await self.db.record_event_subscription_run(int(sub["id"]), cid, uid_other, ev_msg_id):
                                        continue
                                    about_ev = (
                                        f"[СОБЫТИЕ {kind_ev}] Участник: {dname_o}"
                                        + (f" (@{uname_o})" if uname_o else "")
                                        + f" (id={uid_other}, впервые_в_истории={'нет' if has_hist else 'да'}"
                                        + (f", msg_id=#{ev_msg_id}" if ev_msg_id else "")
                                        + f"). Поручение подписки #{sub['id']}: {sub['instruction']}"
                                    )
                                    await self.db.create_agenda_item(
                                        cid,
                                        f"@{uname_o}" if uname_o else dname_o,
                                        about_ev[:480],
                                        time.time(),
                                        created_by=int(sub.get("created_by") or 0),
                                        thread_id=int(sub.get("thread_id") or 0),
                                        source_event_id=ev_msg_id,
                                    )
                    return
                if self.me.id not in uids:
                    return
                if event.user_kicked or event.user_left:
                    chat_row = await self.db.get_chat(cid) or {}
                    title = str(chat_row.get("title") or cid)
                    await self.db.update_chat(cid, enabled=0)
                    kind_s = "user_kicked" if event.user_kicked else "user_left"
                    await self.db.log_audit("chat_removed", chat_id=cid, summary=f"Auto-disabled on ChatAction({kind_s})")
                    emit_event("state_change", chat_id=cid, state={"enabled": False, "reason": kind_s})
                    if cid not in self._kick_alerted:
                        self._kick_alerted.add(cid)
                        await self._send_owner_alert(
                            f"⚠️ Славика удалили из чата «{title}» (`{cid}`, `{kind_s}`). Автоматически выключил этот чат."
                        )
                    return
                if not (event.user_added or event.created):
                    return
                added_by = getattr(event, "added_by", None)
                adder_id = getattr(added_by, "id", None) if added_by else getattr(getattr(event, "action_message", None), "sender_id", None)
                if adder_id == self.settings.owner_id:
                    chat_ent = await event.get_chat()
                    title = getattr(chat_ent, "title", None) or str(cid)
                    uname = getattr(chat_ent, "username", "") or ""
                    await self.db.upsert_chat(cid, title=title, username=uname, chat_type="group")
                    await self.db.update_chat(
                        cid,
                        enabled=1,
                        allow_spontaneous=0,
                        spontaneous_chance=0.0,
                        allow_user_save_stickers=1,
                        human_typos=1,
                        allow_deletion_react=0,
                        allow_proactive=0,
                        dynamic_limits_enabled=1,
                    )
                    self._kick_alerted.discard(cid)
                    emit_event("state_change", chat_id=cid, state={"enabled": True, "reason": "owner_added"})
                    log.info("Auto-enabled chat %s (%s) because owner added Slavik", cid, title)
                    self._spawn_bg(self.backfill_chat_history(cid, limit=150))
            except Exception:
                log.exception("Unhandled error in on_chat_action")

        @self.client.on(events.MessageDeleted())
        async def on_deleted(event):
            try:
                await self._handle_deleted(event)
            except Exception:
                log.exception("Unhandled error in on_deleted")

        @self.client.on(events.MessageEdited(incoming=True))
        async def on_edited(event):
            try:
                if event.chat_id and event.id:
                    cid_e, mid_e = int(event.chat_id), int(event.id)
                    new_txt = extract_text_with_entity_urls(event.message)
                    row_before = await self.db.get_message_by_id(cid_e, mid_e)
                    old_txt = str((row_before or {}).get("text") or "")
                    from .bot_buttons import extract_buttons_from_message, serialize_buttons_json
                    stamp = getattr(event.message, "edit_date", None)
                    updated = await self.db.update_message_text(
                        cid_e, mid_e, new_txt,
                        buttons_json=serialize_buttons_json(extract_buttons_from_message(event.message)),
                        edit_ts=stamp.timestamp() if stamp else None,
                    )
                    if not updated:
                        return
                    if row_before and not row_before.get("is_bot") and is_meaningful_edit(old_txt, new_txt):
                        if hasattr(self.db, "record_message_edit"):
                            try:
                                await self.db.record_message_edit(
                                    chat_id=cid_e,
                                    msg_id=mid_e,
                                    sender_id=int(row_before.get("sender_id") or 0),
                                    sender_name=str(row_before.get("sender_name") or ""),
                                    old_text=old_txt,
                                    new_text=new_txt,
                                )
                            except Exception:
                                pass
                    row_e = await self.db.get_message_by_id(cid_e, mid_e)
                    if row_e and not row_e.get("is_bot") and old_txt != new_txt:
                        await self.outcome_window.observe(cid_e, mid_e, row_e["sender_id"],
                            row_e.get("thread_id") or 0, row_e["text"], row_e["content_rev"], edited=True)
                    if row_e and (new_txt.strip() or (row_e.get("media_desc") or "").strip()):
                        self._spawn_bg(
                            self.vec_mem.index_single_message(
                                chat_id=cid_e,
                                msg_id=mid_e,
                                author=str(row_e.get("sender_name") or ""),
                                text=new_txt,
                                media_desc=str(row_e.get("media_desc") or ""),
                                thread_id=int(row_e.get("thread_id") or 0),
                            )
                        )
            except Exception as e:
                log.debug("edit sync failed: %s", e)

        @self.client.on(events.Raw(types=(UpdateUserTyping, UpdateChatUserTyping, UpdateChannelUserTyping)))
        async def on_user_typing(upd):
            try:
                self._record_typing_update(upd)
            except Exception:
                pass

        @self.client.on(events.Raw(types=UpdateMessageReactions))
        async def on_reactions(upd):
            try:
                await self._handle_reaction_update(upd)
            except Exception:
                log.exception("Unhandled error in on_reactions")

        @self.client.on(events.Raw(types=UpdateMessagePoll))
        async def on_poll_update(upd):
            try:
                await self.enrichment.handle_poll_update(upd)
            except Exception as pe:
                log.debug("on_poll_update skipped: %s", pe)

        @self.client.on(events.Raw(types=UpdateMessagePollVote))
        async def on_poll_vote_update(upd):
            try:
                await self.enrichment.handle_poll_vote_update(upd)
                from .clocktower.tg_bridge import sync_poll_vote_to_games
                await sync_poll_vote_to_games(self, upd)
            except Exception as pve:
                log.debug("on_poll_vote_update skipped: %s", pve)

    async def _run_proactive_agenda_turn(
        self, chat: dict[str, Any], item: dict[str, Any], *, is_explicit: bool,
    ) -> tuple[str, bool]:
        from .proactive_scheduler import run_proactive_agenda_turn
        return await run_proactive_agenda_turn(self, chat, item, is_explicit=is_explicit)

    async def _agenda_ticker(self) -> None:
        from .proactive_scheduler import run_agenda_ticker
        await run_agenda_ticker(self)

    async def _handle_incoming(self, event) -> None:
        if getattr(self, "_draining", False):
            return
        if not self.me:
            return
        _ev_received_mono = time.monotonic()
        chat_id = event.chat_id
        msg_dedup_key = (int(chat_id or 0), int(getattr(event, "id", 0) or 0))
        if msg_dedup_key[0] and msg_dedup_key[1]:
            if msg_dedup_key in self._seen_msg_ids:
                return
            self._seen_msg_ids[msg_dedup_key] = time.time()
            while len(self._seen_msg_ids) > 5000:
                self._seen_msg_ids.popitem(last=False)

        is_dm = bool(event.is_private)
        chat_entity = await event.get_chat()
        sender = await event.get_sender()
        from_id = getattr(event.message, "from_id", None)
        post_author = str(getattr(event.message, "post_author", None) or "").strip()[:48]
        is_anon_admin = (sender is None) and (not is_dm)
        if not sender and not is_anon_admin:
            return
        if sender is not None and getattr(sender, "id", None) == self.me.id:
            return
        is_other_bot = bool(sender is not None and getattr(sender, "bot", False))

        chat_title = getattr(chat_entity, "title", None) or (
            f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip() if sender else str(chat_id)
        )
        chat_uname = getattr(chat_entity, "username", "") or ""
        ctype = "dm" if is_dm else ("channel" if (getattr(event, "is_channel", False) and not getattr(event, "is_group", False)) else "group")
        existing_chat = await self.db.get_chat(chat_id)
        if (
            existing_chat
            and existing_chat.get("title") == chat_title
            and existing_chat.get("username") == chat_uname
            and existing_chat.get("chat_type") == ctype
        ):
            chat = existing_chat
        else:
            chat = await self.db.upsert_chat(chat_id, title=chat_title, username=chat_uname, chat_type=ctype)

        is_peer_chan = isinstance(from_id, PeerChannel) or isinstance(sender, Channel)
        abs_chat = abs(int(chat_id or 0))
        from_chan_id = int(getattr(from_id, "channel_id", 0) or 0) if isinstance(from_id, PeerChannel) else (
            int(getattr(sender, "id", 0) or 0) if isinstance(sender, Channel) else 0
        )
        is_self_chat_admin = is_anon_admin or (
            from_chan_id > 0 and (abs_chat == from_chan_id or str(abs_chat).endswith(str(from_chan_id)))
        )

        if is_self_chat_admin:
            sender_id = int(chat_id)
            is_owner = False
            sender_username = ""
            sender_name = f"Админ чата ({post_author})" if post_author else f"Админ чата ({chat_title[:42]})"
        elif is_peer_chan:
            raw_cid = int(getattr(sender, "id", 0) or from_chan_id or 0)
            sender_id = -int(f"100{raw_cid}") if raw_cid > 0 else raw_cid
            is_owner = False
            sender_username = getattr(sender, "username", "") or ""
            ch_t = (getattr(sender, "title", "") or chat_title or "Канал")[:44]
            sender_name = f"{ch_t} ({post_author}) [канал/админ]" if post_author else f"{ch_t} [канал/админ]"
        else:
            sender_id = int(sender.id)
            is_owner = isinstance(sender, User) and int(sender_id) == int(self.settings.owner_id)
            sender_username = getattr(sender, "username", "") or ""
            # Ignore list = "never reply", not "never remember": the message is stored as chat context,
            # _classify_trigger refuses to start a turn for it.
            sender_name = (
                "Embro"
                if is_owner
                else (
                    f"{getattr(sender, 'first_name', '') or ''} {getattr(sender, 'last_name', '') or ''}".strip()
                    or getattr(sender, "title", "")
                    or str(sender_id)
                )
            )
        text = extract_text_with_entity_urls(event.message)

        thread_id = self._extract_thread_id(event.message)
        # In Telegram Forum supergroups, forum_topic=True with reply_to_top_id=None means "message in topic", NOT reply!
        reply_to_id = real_reply_to_msg_id(event)

        if is_other_bot:
            if not chat.get("enabled") or is_dm:
                return
            from .bot_buttons import extract_buttons_from_message, format_buttons_tag, serialize_buttons_json
            bot_disp = f"{sender_name} [бот]" if "[бот]" not in sender_name else sender_name
            stored_bot_txt = self._format_forwarded_text(event.message, text)
            b_ml, b_mc = self._media_label(event.message) if event.media else ("", "")
            b_btns = extract_buttons_from_message(event.message)
            b_btns_json = serialize_buttons_json(b_btns)
            await self.db.save_message(
                chat_id=chat_id,
                msg_id=event.id,
                sender_id=sender_id,
                sender_name=bot_disp,
                sender_username=sender_username,
                reply_to_msg_id=reply_to_id,
                text=stored_bot_txt,
                media_type=b_ml,
                media_desc=b_mc,
                is_bot=False,
                max_keep=self.settings.max_stored_msgs_per_chat,
                thread_id=thread_id,
                buttons_json=b_btns_json,
            )
            if stored_bot_txt.strip() or b_mc.strip():
                self._spawn_bg(
                    self.vec_mem.index_single_message(
                        chat_id=chat_id, msg_id=event.id, author=bot_disp,
                        text=stored_bot_txt, media_desc=b_mc, thread_id=thread_id,
                    )
                )
            # Safe interactive wake-up: if this bot posted INTERACTIVE buttons (callback/reply/game)
            # AND either replied directly to Slavik's recent message (<=180s) OR explicitly mentioned Slavik
            # (e.g. human typed "дуэль @slavik" and Iris replied to the human tagging Slavik with [Принять | Отказаться]),
            # let Slavik decide to click or stay [SILENT]! Strictly bounded against bot-to-bot loops (max 3/180s, >=10s cd).
            _has_interactive_btns = any(
                str(b.get("kind") or "") in ("callback", "reply", "game") for b in (b_btns or ())
            )
            if _has_interactive_btns and not self._is_write_blocked(chat_id):
                try:
                    _now_b = time.time()
                    _wake_ok = False
                    if reply_to_id:
                        _rep_row = await self.db.get_message_by_id(chat_id, int(reply_to_id))
                        if (
                            _rep_row
                            and _rep_row.get("is_bot")
                            and (_now_b - float(_rep_row.get("ts") or 0.0)) <= 180.0
                        ):
                            _wake_ok = True
                    if not _wake_ok and self.me is not None:
                        _me_id = int(getattr(self.me, "id", 0) or 0)
                        _me_un = str(getattr(self.me, "username", "") or "").strip().lower()
                        _bot_txt_low = (stored_bot_txt or "").lower()
                        if _me_un and f"@{_me_un}" in _bot_txt_low:
                            _wake_ok = True
                        if not _wake_ok and _me_id > 0:
                            for _ent in (getattr(event.message, "entities", None) or ()):
                                if int(getattr(_ent, "user_id", 0) or 0) == _me_id:
                                    _wake_ok = True
                                    break
                        if not _wake_ok:
                            _bname_l = str(getattr(self.settings, "bot_name", "Славик") or "Славик").strip().lower()
                            if _bname_l and len(_bname_l) >= 4 and re.search(rf"(?<!\w){re.escape(_bname_l)}(?!\w)", _bot_txt_low):
                                _wake_ok = True
                    if _wake_ok:
                        _b_hist = getattr(self, "_bot_button_wake_hist", None)
                        if _b_hist is None:
                            _b_hist = self._bot_button_wake_hist = {}
                        _ts_list = [t_v for t_v in _b_hist.get(int(chat_id), []) if _now_b - t_v <= 180.0]
                        if len(_ts_list) < 3 and (not _ts_list or (_now_b - _ts_list[-1]) >= 10.0):
                            _ts_list.append(_now_b)
                            _b_hist[int(chat_id)] = _ts_list
                            _b_trig = f"{stored_bot_txt} {format_buttons_tag(b_btns)}".strip()
                            async def _run_bot_btn_wake() -> None:
                                async with self._chat_lock(chat_id):
                                    await self._generate_and_send_reply(
                                        chat=chat,
                                        chat_id=chat_id,
                                        msg_id=int(event.id),
                                        sender_id=sender_id,
                                        sender_name=bot_disp,
                                        sender_username=sender_username,
                                        trigger_text=_b_trig,
                                        is_dm=False,
                                        is_owner=False,
                                        reply_to_id=int(reply_to_id or 0),
                                        quote_text="",
                                        thread_id=thread_id,
                                        trigger_kind="bot_callback_prompt",
                                        trigger_reason="bot_replied_with_buttons",
                                    )
                            self._spawn_bg(_run_bot_btn_wake(), name=f"bot_btn_wake_{chat_id}_{event.id}")
                except Exception as _bw_e:
                    log.debug("bot_button wake-up skipped: %s", _bw_e)
            return

        is_ignored_sender = bool(
            sender_id
            and not is_owner
            and await self.db.is_user_ignored(sender_id, sender_username)
        )
        is_scoped_game_dm = False
        if is_dm and not is_owner:
            if is_ignored_sender:
                return
            from .dm_bridge import check_dm_incoming_access, ensure_dm_chat_provisioned
            dm_ok, dm_reason = await check_dm_incoming_access(
                self.client,
                self.db,
                self.games,
                sender_id,
                chat,
                is_owner=False,
                is_bot_sender=bool(getattr(sender, "bot", False)),
            )
            if not dm_ok:
                return
            is_scoped_game_dm = (dm_reason == "game_dm")
            if dm_reason in ("dm_shared_group", "dm_bot_initiated") and not chat.get("enabled"):
                chat = await ensure_dm_chat_provisioned(
                    self.db, chat_id, title=sender_name, username=sender_username
                )
        if not is_ignored_sender and (is_owner or not self._is_write_blocked(chat_id)):
            try:
                if await self.commands.try_handle(
                    self.client, event, text, sender_id, sender_name, is_dm, is_owner=is_owner
                ):
                    self._last_cmd_handled[(int(chat_id), int(sender_id))] = (
                        int(event.id),
                        (text or "").strip().lower().lstrip("/.").split()[0] if (text or "").strip() else "",
                        time.monotonic(),
                    )
                    return
            except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                await self._handle_chat_access_error(chat_id, chat_title, ae)
                return

        if not is_dm and not chat.get("enabled"):
            return

        from . import flight
        # Incoming updates each run in a separate Telethon task.
        if not is_ignored_sender:
            with flight.bind(self.db, thread_id):
                flight.record("incoming", dict(author=sender_name, text=text, reply=reply_to_id, media=bool(event.media)))
        # Telemetry strictly AFTER chat-enabled privacy gate so disabled/private chats are NEVER logged!
        emit_event(
            "incoming_msg",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=event.id,
            data={
                "sender": sender_name[:60],
                "is_owner": is_owner,
                "is_dm": is_dm,
                "thread_id": thread_id,
                "reply_to": reply_to_id,
                "has_media": bool(event.media),
                "preview": text[:160],
            },
            echo_info=False,
        )

        quote_text = (getattr(event.reply_to, "quote_text", None) or "").strip() if event.reply_to else ""
        stored_text = (
            await self.enrichment.format_forwarded_text_rich(self.client, event.message, text)
            if getattr(event.message, "fwd_from", None)
            else text
        )
        m_label, m_cheap = self._media_label(event.message) if event.media else ("", "")
        if m_label == "стикер":
            try:
                _sp_lbl = await self.enrichment.resolve_sticker_pack_label(self.client, event.message)
                if _sp_lbl:
                    m_cheap = _sp_lbl
            except Exception:
                pass
            # Passive O(1) sticker-pack discovery for idle Sticker Pack Harvester (v35.9)
            if bool(chat.get("allow_stickers", 1)) and hasattr(self.db, "record_discovered_sticker_pack"):
                try:
                    _st_doc = (
                        event.message.media.document
                        if (isinstance(getattr(event.message, "media", None), MessageMediaDocument) and event.message.media.document)
                        else None
                    )
                    if _st_doc is not None:
                        _st_attr = next(
                            (a for a in (_st_doc.attributes or []) if isinstance(a, DocumentAttributeSticker)),
                            None,
                        )
                        _ss = getattr(_st_attr, "stickerset", None) if _st_attr else None
                        _sid = int(getattr(_ss, "id", 0) or 0)
                        _shash = int(getattr(_ss, "access_hash", 0) or 0)
                        _sn = str(getattr(_ss, "short_name", "") or "").strip()
                        if (_sid and _shash) or (_sn and not _sn.isdigit()):
                            self._spawn_bg(
                                self.db.record_discovered_sticker_pack(
                                    set_id=_sid,
                                    set_access_hash=_shash,
                                    short_name=_sn,
                                    chat_id=chat_id,
                                    sender_id=sender_id,
                                    allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                                    is_owner=bool(is_owner),
                                    is_link=False,
                                )
                            )
                except Exception:
                    pass
        elif m_label == "опрос" and hasattr(self.db, "upsert_chat_poll"):
            try:
                _psnap = extract_poll_snapshot(event.message, chat_id, thread_id)
                if _psnap:
                    await self.db.upsert_chat_poll(**_psnap)
            except Exception:
                pass
        _ce_hint = extract_custom_emojis_hint(event.message)
        if _ce_hint:
            m_cheap = f"{m_cheap} {_ce_hint}".strip() if m_cheap else _ce_hint
        from .bot_buttons import extract_buttons_from_message, serialize_buttons_json
        _msg_btns_json = serialize_buttons_json(extract_buttons_from_message(event.message))
        receipt = await self.db.ingest_live_message(
            ts=event.message.date.timestamp() if event.message.date else None,
            chat_id=chat_id,
            msg_id=event.id,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            reply_to_msg_id=reply_to_id,
            text=stored_text,
            media_type=m_label,
            media_desc=m_cheap,
            is_bot=False,
            max_keep=self.settings.max_stored_msgs_per_chat,
            thread_id=thread_id,
            buttons_json=_msg_btns_json,
        )
        self._remember_ingress(receipt)
        if not is_scoped_game_dm and (window := getattr(self, "outcome_window", None)):
            try:
                await window.ingress(receipt, stored_text, reply_to_id)
            except Exception as exc:
                log.debug("outcome_window.ingress skipped chat=%s msg=%s: %s", chat_id, event.id, exc)
        if stored_text and hasattr(self, "associations") and not is_scoped_game_dm:
            try:
                self.associations.observe_message(chat_id, stored_text, sender_name=sender_name)
            except Exception:
                pass
        if (
            stored_text
            and "addstickers/" in stored_text.lower()
            and bool(chat.get("allow_stickers", 1))
            and hasattr(self.db, "record_discovered_sticker_pack")
        ):
            for _m_sp in list(re.finditer(r"t\.me/addstickers/([A-Za-z0-9_]{3,64})", stored_text, re.I))[:3]:
                self._spawn_bg(
                    self.db.record_discovered_sticker_pack(
                        short_name=_m_sp.group(1),
                        chat_id=chat_id,
                        sender_id=sender_id,
                        allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                        is_owner=bool(is_owner),
                        is_link=True,
                    )
                )
        if sender_id > 0 and not is_self_chat_admin and not is_peer_chan and not is_scoped_game_dm:
            if not is_dm and hasattr(self.db, "touch_chat_member_activity"):
                self._spawn_bg(self.db.touch_chat_member_activity(chat_id, sender_id, seen_ts=time.time()))
            if sender_id not in getattr(self.sender, "_virtual_dm_inbox", {}):
                self.enrichment.schedule_user_enrichment(
                    self.client,
                    user_id=sender_id,
                    sender_entity=sender,
                    display_name=sender_name,
                    username=sender_username,
                    chat_allow_nsfw=bool(chat.get("allow_nsfw", 0)),
                )
        # Correlate human replies to Slavik and post-autonomous follow-ups back to turn_id (skip ignored users!)
        if not is_ignored_sender:
            try:
                await self._correlate_incoming_followup(
                    chat_id=chat_id,
                    thread_id=thread_id,
                    msg_id=int(event.id),
                    reply_to_id=reply_to_id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    text=stored_text,
                )
            except Exception as e_fb:
                log.debug("incoming followup correlation skipped: %s", e_fb)
        if not is_ignored_sender:
            from .clocktower.tg_bridge import try_send_fast_game_reply
            if await try_send_fast_game_reply(
                self, event, chat, chat_id=chat_id, thread_id=thread_id,
                sender_id=sender_id, sender_name=sender_name, sender_username=sender_username,
                text=text, is_dm=is_dm,
            ):
                return

        with flight.bind(self.db,thread_id):
            triggered = await self._is_triggered(event, text, chat, is_dm)
            if not is_ignored_sender:
                flight.record("triggered" if triggered else "no_trigger")
        _trig_completed_mono = time.monotonic()
        trigger_kind = self._trigger_kinds.pop((chat_id, int(event.id)), "direct") if triggered else ""
        tmeta = self._pop_trigger_meta(chat_id, int(event.id))
        trigger_reason = str(tmeta.get("reason") or "")
        decision_score = tmeta.get("decision_score")
        decision_log_id = tmeta.get("decision_log_id")
        # Skip premature pre-vision indexing when a triggered media message will be described & indexed right below
        if not is_scoped_game_dm and (stored_text.strip() or m_cheap.strip()) and not (triggered and getattr(event, "media", None)):
            self._spawn_bg(
                self.vec_mem.index_single_message(
                    chat_id=chat_id, msg_id=event.id, author=sender_name,
                    text=stored_text, media_desc=m_cheap, thread_id=thread_id,
                )
            )
        if sender_id > 0 and not is_scoped_game_dm:
            msg_cnt = self.memory.bump_user_cadence(chat_id, sender_id)
            if msg_cnt == 1 or msg_cnt >= 15:
                self._spawn_bg(self.memory.maybe_update_user_facts(chat_id, sender_id, sender_name, sender_username))
            if receipt.inserted and receipt.msg_seq - receipt.portrait_cursor >= self.memory._portrait_cadence:
                self._spawn_bg(
                    self.memory.maybe_update_person_portrait(
                        chat_id, sender_id, sender_name, sender_username, owner_id=self.settings.owner_id
                    )
                )
        if not is_scoped_game_dm:
            _cc = self._msg_since_compress.get(chat_id, 0) + 1
            if _cc >= 15:
                self._msg_since_compress[chat_id] = 0
                self._spawn_bg(self.memory.maybe_compress_history(chat_id))
            else:
                self._msg_since_compress[chat_id] = _cc
        emit_event(
            "trigger_eval",
            chat_id=chat_id,
            user_id=sender_id,
            msg_id=event.id,
            state={
                "triggered": bool(triggered),
                "trigger_kind": trigger_kind,
                "reason": trigger_reason,
                "decision_score": decision_score,
                "decision_threshold": tmeta.get("decision_threshold"),
                "enabled": bool(chat.get("enabled")),
                "is_dm": is_dm,
                "thread_id": thread_id,
            },
            data={"sender": sender_name[:50], "preview": text[:160]},
            echo_info=bool(triggered),
        )

        # Telegram Media Album (grouped_id) coalescing: collect all photos/videos in one album (~1.25s)
        # so multi-photo albums NEVER lose their caption, double-trigger, or hit anti-flood!
        album_events: list[Any] = [event]
        gid = getattr(event.message, "grouped_id", None)
        if gid:
            akey = (int(chat_id), int(gid))
            a_item = {
                "event": event,
                "msg_id": int(event.id),
                "text": text,
                "stored_text": stored_text,
                "reply_to_id": reply_to_id,
                "quote_text": quote_text,
                "triggered": bool(triggered),
                "trigger_kind": trigger_kind,
                "m_label": m_label,
            }
            existing_a = self._album_buf.get(akey)
            if existing_a is not None:
                existing_a["items"].append(a_item)
                return
            self._album_buf[akey] = {"items": [a_item]}
            await asyncio.sleep(1.25)
            done_a = self._album_buf.pop(akey, None)
            items_a = sorted((done_a or {}).get("items") or [a_item], key=lambda it: int(it["msg_id"]))
            triggered = any(it["triggered"] for it in items_a)
            if triggered:
                if any(it.get("trigger_kind") == "direct" for it in items_a if it["triggered"]):
                    trigger_kind = "direct"
                else:
                    trigger_kind = next((it.get("trigger_kind") or "direct" for it in items_a if it["triggered"]), "direct")
            if not triggered:
                for it in items_a:
                    ev_i = it["event"]
                    ml_i = it["m_label"]
                    if ev_i.media and ml_i in ("голосовое", "кружок"):
                        self._spawn_bg(
                            self._auto_transcribe_incoming(
                                ev_i.message,
                                chat_id=chat_id, chat=chat, thread_id=thread_id,
                                sender_id=sender_id, sender_name=sender_name, sender_username=sender_username,
                                reply_to_id=it["reply_to_id"], stored_text=it["stored_text"], media_label=ml_i,
                            )
                        )
                    elif ev_i.media and ml_i in ("фото", "картинка-файл", "стикер", "гифка"):
                        self._spawn_bg(
                            self._auto_archive_chat_media(
                                ev_i.message,
                                chat_id=chat_id, chat=chat,
                                sender_id=sender_id, sender_name=sender_name,
                                media_label=ml_i, caption=it["stored_text"],
                            )
                        )
                return
            if len(items_a) >= 2:
                primary_a = next((it for it in items_a if (it["stored_text"] or "").strip()), None) or next((it for it in items_a if it["triggered"]), items_a[0])
                event = primary_a["event"]
                reply_to_id = primary_a["reply_to_id"] or next((it["reply_to_id"] for it in items_a if it["reply_to_id"]), None)
                quote_text = primary_a["quote_text"] or next((it["quote_text"] for it in items_a if it["quote_text"]), "")
                caps = [it["stored_text"].strip() for it in items_a if (it["stored_text"] or "").strip()]
                ids_lbl = ", ".join(f"{idx_a}-й: #{it['msg_id']}" for idx_a, it in enumerate(items_a[:10], 1))
                base_cap = " | ".join(dict.fromkeys(caps))
                stored_text = f"{base_cap} [Альбом из {len(items_a)} медиа: {ids_lbl}]".strip()
                album_events = [it["event"] for it in items_a]
                emit_event(
                    "album_coalesced", chat_id=chat_id, user_id=sender_id, msg_id=int(event.id),
                    data={"grouped_id": int(gid), "count": len(items_a), "msg_ids": [it["msg_id"] for it in items_a[:10]]},
                )
        elif not triggered:
            if event.media and m_label in ("голосовое", "кружок"):
                self._spawn_bg(
                    self._auto_transcribe_incoming(
                        event.message,
                        chat_id=chat_id,
                        chat=chat,
                        thread_id=thread_id,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        sender_username=sender_username,
                        reply_to_id=reply_to_id,
                        stored_text=stored_text,
                        media_label=m_label,
                    )
                )
            elif event.media and m_label in ("фото", "картинка-файл", "стикер", "гифка"):
                self._spawn_bg(
                    self._auto_archive_chat_media(
                        event.message,
                        chat_id=chat_id,
                        chat=chat,
                        sender_id=sender_id,
                        sender_name=sender_name,
                        media_label=m_label,
                        caption=stored_text,
                    )
                )
            return

        # Anti-flood: one person holds at most one running and one queued turn per chat (Embro: four in all). A message over
        # that limit starts no turn of its own, the queued one sees it in the history and answers everything at once.
        # A message another turn already took into its series holds no slot (see `_series_followups`).
        # The in-flight slot is claimed synchronously (no await between check and set) so two messages
        # arriving at the same time can't both slip through.
        is_unsolicited_trigger = (trigger_kind in ("context_ai", "spontaneous"))
        ukey = (chat_id, sender_id)
        st_inf = self._user_inflight.get(ukey)
        if st_inf is not None:
            _max_inf = 4 if int(sender_id) == int(self.settings.owner_id) else 2
            _live_inf = self._live_inflight(chat_id, st_inf)
            if _live_inf >= _max_inf:
                st_inf["dropped"] = st_inf.get("dropped", 0) + 1
                emit_event(
                    "quota_check",
                    chat_id=chat_id,
                    user_id=sender_id,
                    msg_id=event.id,
                    ok=False,
                    state={"reason": "inflight_flood", "active": _live_inf, "dropped": st_inf["dropped"]},
                    data={"reason": "inflight_flood", "active": _live_inf, "dropped": st_inf["dropped"]},
                )
                return
            st_inf["ids"].add(int(event.id))
        else:
            st_inf = {"ids": {int(event.id)}, "dropped": 0}
            self._user_inflight[ukey] = st_inf

        try:
            if not is_unsolicited_trigger:
                _burst_wait_ms = await self._wait_for_burst_completion(
                    chat_id, sender_id, int(event.id), stored_text,
                    has_media=bool(event.media), thread_id=thread_id,
                )
                if _burst_wait_ms > 0:
                    emit_event(
                        "typing_burst_wait", chat_id=chat_id, user_id=sender_id, msg_id=event.id,
                        ms=_burst_wait_ms, ok=True, echo_info=False,
                        data={"waited_ms": _burst_wait_ms, "text_len": len(stored_text)},
                    )
            is_game_turn = bool(self.games and await self.games.is_active_game_turn(chat_id, sender_id, is_dm))
            # Spontaneous & Gemini Decision-1 (`context_ai`) triggers are billed to the owner (Embro),
            # NEVER deducted from the triggering user's personal daily / 5h limits!
            quota_uid = (
                int(self.settings.owner_id)
                if (is_unsolicited_trigger and int(self.settings.owner_id or 0) > 0)
                else sender_id
            )
            async with self._chat_lock(chat_id):
                _lock_acquired_mono = time.monotonic()
                # Re-read chat config after waiting for lock so /слвыкл or settings edits apply immediately!
                fresh_chat = await self.db.get_chat(chat_id)
                if fresh_chat:
                    chat = fresh_chat
                if is_dm and not is_owner and int(chat.get("dm_opt_out") or 0) == 1:
                    emit_event("state_change", chat_id=chat_id, msg_id=event.id, state={"aborted": "dm_opt_out"})
                    return
                if not chat.get("enabled") and not (is_dm and (is_owner or is_game_turn)):
                    emit_event("state_change", chat_id=chat_id, msg_id=event.id, state={"aborted": "chat_disabled_during_wait"})
                    return
                if self._series_answered(chat_id, int(event.id)):
                    # Slavik already answered this message together with the ones before it: no turn, no quota spent.
                    _sc = self._series_map().get((int(chat_id), int(event.id))) or {}
                    emit_event(
                        "series_merged", chat_id=chat_id, user_id=sender_id, msg_id=event.id,
                        data={"answered_by_turn": str(_sc.get("turn") or ""), "trigger_kind": trigger_kind or "direct"},
                    )
                    return
                _lch = self._last_cmd_handled.get((int(chat_id), int(sender_id)))
                if _lch and _lch[0] > int(event.id) and (time.monotonic() - _lch[2]) < 15.0:
                    _bare_self = (stored_text or "").strip().lower().lstrip("/.").rstrip("!?")
                    if _bare_self and _lch[1] and _bare_self == _lch[1]:
                        emit_event(
                            "state_change", chat_id=chat_id, user_id=sender_id, msg_id=event.id,
                            state={"aborted": "superseded_by_command", "cmd_msg_id": _lch[0], "cmd": _lch[1]},
                        )
                        return
                if getattr(self, "_draining", False) or self._is_write_blocked(chat_id):
                    return
                # Do NOT let `context_ai` bypass a user's exhausted personal 5h/daily request limit!
                if (
                    is_unsolicited_trigger
                    and sender_id > 0
                    and sender_id != int(self.settings.owner_id or 0)
                    and hasattr(self.quotas, "is_user_quota_exhausted")
                ):
                    _u_ex, _u_rsn = await self.quotas.is_user_quota_exhausted(chat_id, sender_id, is_dm=is_dm)
                    if _u_ex:
                        emit_event(
                            "quota_check",
                            chat_id=chat_id,
                            user_id=sender_id,
                            msg_id=event.id,
                            ok=False,
                            data={"kind": "msg", "allowed": False, "reason": f"ctx_ai_blocked:{_u_rsn}", "trigger_kind": trigger_kind},
                        )
                        return
                try:
                    q = await self.quotas.check_and_consume(
                        chat_id, quota_uid, kind="msg", is_dm=is_dm,
                        active_game_unlimited=is_game_turn, display_name=sender_name,
                    )
                except TypeError:
                    q = await self.quotas.check_and_consume(
                        chat_id, quota_uid, kind="msg", is_dm=is_dm, active_game_unlimited=is_game_turn
                    )
                _q_payload = {
                    "kind": "msg",
                    "allowed": bool(q.allowed),
                    "reason": str(getattr(q, "reason", "") or ""),
                    "tier": str(getattr(q, "tier", "") or ""),
                    "trigger_kind": trigger_kind or "direct",
                    "billed_owner": bool(is_unsolicited_trigger and quota_uid == int(self.settings.owner_id or 0)),
                }
                emit_event(
                    "quota_check",
                    chat_id=chat_id,
                    user_id=quota_uid,
                    msg_id=event.id,
                    ok=bool(q.allowed),
                    state=_q_payload,
                    data=_q_payload,
                    echo_info=(not q.allowed),
                )
                if not q.allowed:
                    if (not is_unsolicited_trigger) and q.should_warn and q.warning_text:
                        try:
                            _sent_qw = await self.sender.send_burst(
                                self.client, chat_id, q.warning_text, reply_to=event.id, burst_enabled=False,
                                allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                                thread_id=thread_id,
                            )
                            if _sent_qw:
                                await self._save_bot_message(
                                    chat_id,
                                    int(_sent_qw[-1]),
                                    q.warning_text,
                                    event.id,
                                    thread_id=thread_id,
                                    media_type="system_quota_notice",
                                    media_desc="Системное уведомление о лимите (отправлено автоматически кодом, не твоя реплика)",
                                )
                                if not is_dm:
                                    self._schedule_auto_delete(
                                        chat_id,
                                        [int(mid_q) for mid_q in _sent_qw if int(mid_q or 0) > 0],
                                        delay_sec=30.0,
                                    )
                        except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
                            await self._handle_chat_access_error(chat_id, chat_title, ae)
                    return
                if not is_dm and sender_id > 0:
                    self._record_sender_turn_pace(chat_id, sender_id)
                media_evs = sorted(
                    [ev_a for ev_a in album_events if getattr(ev_a, "media", None)],
                    key=lambda ev_a: int(getattr(ev_a, "id", 0) or 0),
                )[:4]
                if media_evs:
                    descs_list = await asyncio.gather(
                        *(self._describe_incoming_media(ev_a.message, chat) for ev_a in media_evs),
                        return_exceptions=True,
                    )
                    total_album_media = len(album_events)
                    for album_pos, (ev_a, d_res) in enumerate(zip(media_evs, descs_list), 1):
                        if isinstance(d_res, BaseException):
                            continue
                        m_type, m_desc = d_res
                        if ev_a.id == event.id:
                            ev_txt = stored_text
                        elif getattr(ev_a.message, "fwd_from", None):
                            ev_raw = extract_text_with_entity_urls(ev_a.message)
                            ev_txt = await self.enrichment.format_forwarded_text_rich(self.client, ev_a.message, ev_raw)
                        else:
                            ev_txt = extract_text_with_entity_urls(ev_a.message)
                        ev_rt = real_reply_to_msg_id(ev_a) if getattr(ev_a, "reply_to", None) else reply_to_id
                        ev_ce = extract_custom_emojis_hint(ev_a.message)
                        if m_desc and ev_ce and ev_ce not in m_desc:
                            m_desc = f"{m_desc} {ev_ce}".strip()
                        if m_desc and total_album_media >= 2:
                            m_desc = f"[альбом: {album_pos}-й из {total_album_media}] {m_desc}"
                        if m_desc:
                            await self.db.save_message(
                                chat_id=chat_id, msg_id=ev_a.id, sender_id=sender_id,
                                sender_name=sender_name, sender_username=sender_username,
                                reply_to_msg_id=ev_rt, text=ev_txt,
                                media_type=m_type, media_desc=m_desc, is_bot=False,
                                thread_id=thread_id, prune=False,
                            )
                            self._spawn_bg(
                                self.vec_mem.index_single_message(
                                    chat_id=chat_id, msg_id=ev_a.id, author=sender_name,
                                    text=ev_txt, media_desc=m_desc, thread_id=thread_id,
                                )
                            )
                        if m_type in ("фото", "картинка-файл", "стикер", "гифка"):
                            self._spawn_bg(
                                self._auto_archive_chat_media(
                                    ev_a.message,
                                    chat_id=chat_id,
                                    chat=chat,
                                    sender_id=sender_id,
                                    sender_name=sender_name,
                                    media_label=m_type,
                                    caption=ev_txt or stored_text,
                                    existing_desc=m_desc,
                                )
                            )
                if has_real_reply(event) and reply_to_id:
                    await self._ensure_reply_target_cached(event, chat_id, chat)
                repeat_note = ""
                if not is_unsolicited_trigger:
                    try:
                        _rep_media_sig = f"{m_label}:{m_cheap[:40]}" if (m_label or m_cheap) else ""
                        repeat_note = await self._repeat_request_note(
                            chat_id,
                            sender_id,
                            int(event.id),
                            stored_text,
                            thread_id=thread_id,
                            reply_to_id=int(reply_to_id or 0),
                            media_sig=_rep_media_sig,
                        )
                    except Exception as _rp_e:
                        log.debug("repeat note skipped chat=%s msg=%s: %s", chat_id, event.id, _rp_e)

                await self._generate_and_send_reply(
                    chat=chat,
                    chat_id=chat_id,
                    msg_id=event.id,
                    sender_id=sender_id,
                    sender_name=sender_name,
                    sender_username=sender_username,
                    trigger_text=stored_text,
                    is_dm=is_dm,
                    is_owner=is_owner,
                    reply_to_id=reply_to_id,
                    quote_text=quote_text,
                    thread_id=thread_id,
                    trigger_kind=(trigger_kind or "direct"),
                    decision_score=decision_score,
                    decision_log_id=decision_log_id,
                    trigger_reason=trigger_reason,
                    repeat_note=repeat_note,
                    message_charge=q if quota_uid == sender_id else None,
                    forwarded=bool(getattr(event.message, "fwd_from", None)),
                    event_received_mono=_ev_received_mono,
                    trigger_completed_mono=_trig_completed_mono,
                    chat_lock_acquired_mono=_lock_acquired_mono,
                )
        finally:
            cur_inf = self._user_inflight.get(ukey)
            if cur_inf is not None:
                cur_inf["ids"].discard(int(event.id))
                if not cur_inf["ids"]:
                    self._user_inflight.pop(ukey, None)

    @staticmethod
    def _is_placeholder_media_desc(desc: str) -> bool:
        """True when media_desc is empty or a bare python_repl filename stub (without real Vision text)."""
        d = (desc or "").strip()
        if not d:
            return True
        return bool(re.fullmatch(r"Создано в python_repl\s*\([^)]*\)\.?", d))

    async def _cache_single_message(self, msg, chat_id: int, chat: dict[str, Any], describe_media: bool = True, commit: bool = True) -> None:
        cached = await self.db.get_message_by_id(chat_id, msg.id)
        need_desc = describe_media and bool(msg.media) and self._is_placeholder_media_desc((cached or {}).get("media_desc") or "")
        if cached and not need_desc:
            return
        rt, rd = self._media_label(msg) if msg.media else ("", "")
        # Vision verifies the original message in SQLite. Cache a missing source first.
        describe_after_save = need_desc and commit and rt in ("фото", "картинка-файл", "стикер")
        if need_desc and not describe_after_save:
            rt, rd = await self._describe_incoming_media(msg, chat)
        r_sender = await msg.get_sender()
        rn = (
            f"{getattr(r_sender, 'first_name', '') or ''} {getattr(r_sender, 'last_name', '') or ''}".strip()
            or getattr(r_sender, "title", "") or str(msg.sender_id or 0)
        )
        ru = getattr(r_sender, "username", "") or ""
        txt = self._format_forwarded_text(msg, extract_text_with_entity_urls(msg))
        await self.db.save_message(
            chat_id=chat_id, msg_id=msg.id, sender_id=msg.sender_id or 0,
            sender_name=rn, sender_username=ru,
            reply_to_msg_id=real_reply_to_msg_id(msg),
            text=txt, media_type=rt, media_desc=rd,
            is_bot=bool(self.me and msg.sender_id == self.me.id),
            ts=msg.date.timestamp() if msg.date else None,
            commit=commit, prune=False,
            thread_id=self._extract_thread_id(msg),
        )
        if describe_after_save:
            _, desc = await self._describe_incoming_media(msg, chat)
            if desc:
                await self.db.update_message_media_desc(chat_id, msg.id, desc)
        if commit and getattr(msg, "reactions", None) and hasattr(self.db, "upsert_message_reactions"):
            try:
                c_map: dict[str, int] = {}
                for rc in (getattr(msg.reactions, "results", None) or [])[:10]:
                    cv = int(getattr(rc, "count", 0) or 0)
                    if cv > 0:
                        ck = str(getattr(getattr(rc, "reaction", None), "emoticon", None) or "custom")
                        c_map[ck] = c_map.get(ck, 0) + cv
                p_lst = []
                for pr in (getattr(msg.reactions, "recent_reactions", None) or [])[:10]:
                    p_u = int(getattr(getattr(pr, "peer_id", None), "user_id", 0) or 0)
                    p_e = getattr(getattr(pr, "reaction", None), "emoticon", "") or ""
                    if p_u and p_e:
                        p_lst.append({
                            "uid": p_u,
                            "name": await self._resolve_reactor_name(chat_id, p_u),
                            "emoji": p_e,
                            "is_bot_self": bool(self.me and p_u == int(self.me.id)),
                        })
                if c_map or p_lst:
                    await self.db.upsert_message_reactions(chat_id=chat_id, msg_id=int(msg.id), counts=c_map, peers=p_lst)
            except Exception:
                pass

    async def _ensure_reply_target_cached(self, event, chat_id: int, chat: dict[str, Any]) -> None:
        """Cache the replied message AND (if it replies to an older thread parent) 1 extra hop up."""
        try:
            rep = await event.get_reply_message()
        except Exception:
            return
        if not rep:
            return
        await self._cache_single_message(rep, chat_id, chat, describe_media=True)
        # 2nd hop for 3-person debate threads: cache parent of the replied message too (cheap label only)
        parent_id = real_reply_to_msg_id(rep)
        if parent_id and not await self.db.get_message_by_id(chat_id, int(parent_id)):
            try:
                gp = await self.client.get_messages(chat_id, ids=int(parent_id))
                if gp:
                    await self._cache_single_message(gp, chat_id, chat, describe_media=False)
            except Exception:
                pass

    async def _build_self_capabilities_fact(
        self,
        *,
        chat: dict[str, Any],
        sender_id: int,
        is_dm: bool,
        is_owner: bool,
        sandbox_allowed: bool,
        shared_groups: Sequence[dict[str, Any]] = (),
        consult_only_advisors: bool = False,
    ) -> str:
        """Objective live capability & DM-policy facts for the current sender/chat (never hardcoded lore)."""
        bits: list[str] = []
        if is_dm:
            bits.append("ЛС с Embro: открыты" if is_owner else "ЛС: открыты (отдельный лимит запросов/артов от групп, зависит от тарифа)")
            if shared_groups:
                g_items = ", ".join(
                    f"«{str(g.get('title') or g.get('chat_id'))[:40]}» (chat_id={int(g['chat_id'])})"
                    for g in list(shared_groups)[:30]
                )
                bits.append(
                    f"общие активные группы с этим собеседником ({len(shared_groups)} шт.; полный доступ в ЛС через "
                    "chat_id / chat_ids / source_chat_id в chat_search, chat_read_history, chat_read_context, chat_sql, "
                    "chat_analytics, chat_topics, hybrid_search, chat_inspect_image, inspect_video, inspect_attachment, "
                    "find_chat_references, media_vault, generate_art, forward_messages и shared_group_messages): "
                    f"{g_items}"
                )
            elif not is_owner:
                bits.append("общих активных групп с этим собеседником нет (чужие группы недоступны)")
        else:
            if is_owner:
                bits.append("ЛС с Embro: открыты")
            elif sender_id > 0 and self.db is not None and hasattr(self.db, "get_chat"):
                try:
                    dm_row = await self.db.get_chat(int(sender_id))
                    if dm_row and int(dm_row.get("dm_opt_out") or 0) == 1:
                        bits.append("ЛС с этим собеседником: отключены вручную")
                    else:
                        bits.append("ЛС с участниками общих активных групп: открыты (отдельный лимит от групп)")
                except Exception:
                    pass
            bits.append("инструмент send_dm: можно написать участнику этой группы первым в ЛС, если это нужно/уместно")
        if sandbox_allowed:
            bits.append("песочница python_repl (/workspace): доступна" + (" (+ /chat_workspace ro)" if is_owner else ""))
        else:
            bits.append("песочница python_repl: недоступна для этого отправителя")
        if consult_only_advisors:
            bits.append(
                "советники style_consult (по твоему выбору, без навязчивых автоподсказок): "
                "Helium (intent/world/creative/theory — смысл, логика, факты и медиа) и GLM (style — дерзость, острый панч, характер); "
                "в тонком или остром моменте лучше позвать подходящего советника, а когда всё просто — решай сам"
            )
        if bool(chat.get("allow_art", 1)):
            bits.append("арты: вкл")
        if bool(chat.get("allow_voice", 1)):
            bits.append("голос: вкл")
        if bool(chat.get("allow_stickers", 1)):
            bits.append("стикеры/GIF: вкл")
        return "; ".join(bits)

    @_track_turn
    @_scope_turn
    async def _generate_and_send_reply(
        self,
        chat: dict[str, Any],
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str,
        trigger_text: str,
        is_dm: bool,
        reply_to_id: Optional[int] = None,
        quote_text: str = "",
        thread_id: int = 0,
        is_owner: Optional[bool] = None,
        trigger_kind: str = "direct",
        decision_score: Optional[float] = None,
        decision_log_id: Optional[int] = None,
        trigger_reason: str = "",
        repeat_note: str = "",
        forwarded: bool = False,
        message_charge=None,
        event_received_mono: float = 0.0,
        trigger_completed_mono: float = 0.0,
        chat_lock_acquired_mono: float = 0.0,
    ) -> None:
        from .turn_state import TurnState
        from .turn_prelude import run_turn_prelude
        from .turn_gather import run_turn_gather
        from .turn_recall import run_turn_recall
        from .turn_prompt import run_turn_prompt
        from .turn_loop import run_turn_loop
        from .turn_delivery import run_turn_delivery
        from .turn_epilogue import run_turn_epilogue

        ts = TurnState(
            chat=chat,
            chat_id=chat_id,
            msg_id=msg_id,
            sender_id=sender_id,
            sender_name=sender_name,
            sender_username=sender_username,
            trigger_text=trigger_text,
            is_dm=is_dm,
            reply_to_id=reply_to_id,
            quote_text=quote_text,
            thread_id=thread_id,
            is_owner=is_owner,
            trigger_kind=trigger_kind,
            decision_score=decision_score,
            decision_log_id=decision_log_id,
            trigger_reason=trigger_reason,
            repeat_note=repeat_note,
            forwarded=forwarded,
            message_charge=message_charge,
            event_received_mono=event_received_mono,
            trigger_completed_mono=trigger_completed_mono,
            chat_lock_acquired_mono=chat_lock_acquired_mono,
        )
        try:
            await run_turn_prelude(self, ts)
            await run_turn_gather(self, ts)
            await run_turn_recall(self, ts)
            await run_turn_prompt(self, ts)
            await run_turn_loop(self, ts)
            await run_turn_delivery(self, ts)
            await run_turn_epilogue(self, ts)
        finally:
            ts.cancel_pre_turn_tasks()
            if getattr(ts, "turn", None) is not None:
                try:
                    ts.turn.close()
                except Exception:
                    pass

