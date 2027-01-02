"""Turn pipeline stage: turn_gather (extracted from SlavikUserbot._generate_and_send_reply)."""
from __future__ import annotations

from .turn_state import TurnState
from .tg_base import (
    Any,
    MAX_TURN_WALL_SEC,
    Optional,
    asyncio,
    build_static_system_prompt,
    format_style_coach_post_tool_echo,
    is_slavik_family_persona,
    json,
    log,
    re,
    self_core_for,
    time,
    visual_identity,
    without_bot_name,
)


async def run_turn_gather(self, ts: TurnState) -> None:
    # Run independent read-only pre-turn DB queries together to cut round-trip overhead
    async def _empty_list() -> list[Any]:
        return []

    async def _empty_dict() -> dict[str, Any]:
        return {}

    lore_q = ts.trigger_text + " " + " ".join(ts.tail_hist_lines[-6:])
    _cd_self_slugs = (
        self.associations.get_cooldown_self_slugs(ts.chat_id)
        if hasattr(self, "associations")
        else set()
    )
    lore_source = "ok"

    async def _search_community_lore() -> list[dict[str, Any]]:
        nonlocal lore_source
        from .knowledge_base import search_lore_in_time
        rows, lore_source = await search_lore_in_time(
            self.db,
            getattr(self, "vec_mem", None),
            budget_sec=4.5,
            query=lore_q,
            focus_text=ts.trigger_text,
            chat_id=ts.chat_id,
            limit=5,
            kind="community",
            use_remote_embed=(ts.trigger_kind == "direct"),
        )
        return rows

    # Stickers/GIFs by meaning: started here, beside the reads below, awaited only when the context is built
    # (20.12: done serially it was the largest pre-turn step, ~2.3 s median).
    _media_task: Optional[asyncio.Task] = None
    if ts.chat.get("allow_stickers", 1):
        from .sticker_gif_engine import search_gifs_hybrid, search_stickers_hybrid

        # Search by MEANING of what Slavik is answering: the words, or what is pictured when a person sent only a sticker/photo.
        _trig_row_st = next((m for m in reversed(ts.recent or ()) if int(m.get("msg_id") or 0) == int(ts.msg_id or 0)), None)
        st_q = " ".join(filter(None, [
            (ts.trigger_text or "").strip(),
            str((_trig_row_st or {}).get("media_desc") or "").strip()[:160],
            ts.quote_text,
            str((ts.tgt_for_recall or {}).get("text") or (ts.tgt_for_recall or {}).get("media_desc") or "").strip()[:160],
        ])).strip()[:240] or ts.recall_query[:220]

        async def _match_media() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            _m_deadline = time.monotonic() + 2.0
            best: list[tuple[list[dict[str, Any]], list[dict[str, Any]]]] = [([], [])]

            async def _run_match() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
                fav_st_ids: set[int] = set()
                try:
                    from .memory_engine.visual_memory import list_favorite_sticker_doc_ids
                    if self.memory_engine is not None:
                        fav_st_ids = await asyncio.wait_for(
                            list_favorite_sticker_doc_ids(self.memory_engine, ts.chat_id),
                            timeout=max(0.15, min(0.35, _m_deadline - time.monotonic() - 0.15)),
                        )
                except Exception:
                    fav_st_ids = set()

                async def _find_media(use_vector: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
                    _allow_nsfw_m = bool(ts.chat.get("allow_nsfw", 0))
                    (st_hits, _), (gf_hits, _) = await asyncio.gather(
                        search_stickers_hybrid(
                            self.db, self.vec_mem, query=st_q, chat_id=ts.chat_id, limit=8,
                            favorite_doc_ids=fav_st_ids, use_vector=use_vector,
                        ),
                        search_gifs_hybrid(
                            self.db, self.vec_mem, query=st_q, chat_id=ts.chat_id, limit=3,
                            use_vector=use_vector, allow_cross_chat_safe=True, allow_nsfw=_allow_nsfw_m,
                        )
                        if hasattr(self.db, "search_saved_gifs") else asyncio.sleep(0, result=([], 0.0)),
                    )
                    return st_hits, gf_hits

                found = await _find_media(False)
                best[0] = found
                # Leave a 0.15s margin inside the outer 2.0s cap so lexical hits are NEVER discarded on vector timeout!
                _rem_v = _m_deadline - time.monotonic() - 0.15
                if ts.trigger_kind == "direct" and (len(found[0]) < 3 or len(found[1]) < 2) and len(st_q) >= 4 and _rem_v > 0.15:
                    try:
                        found = await asyncio.wait_for(_find_media(True), timeout=_rem_v)
                        best[0] = found
                    except asyncio.TimeoutError:
                        pass
                return best[0]

            try:
                return await asyncio.wait_for(_run_match(), timeout=2.0)
            except Exception:
                return best[0]

        _media_task = asyncio.create_task(_match_media())
    # v37.18 / v38.5 (P1.1): Compute _reply_media_cue + _sem_focus_q ONCE BEFORE warmup so
    # `_vec_warm_task`, `recall_system1`, and media/lore share the EXACT same cached query embedding key!
    ts._reply_media_cue = ""
    if ts.reply_to_id:
        _rm_src = ts.tgt_for_recall
        if _rm_src is None:
            for _rm_s1 in (ts.recent or ()):
                if int(_rm_s1.get("msg_id") or 0) == int(ts.reply_to_id):
                    _rm_src = _rm_s1
                    break
        if _rm_src is not None:
            _rm_mt = str(_rm_src.get("media_type") or "").strip()
            _rm_md = str(_rm_src.get("media_desc") or "").strip()[:140]
            _rm_tx = str(_rm_src.get("text") or "").strip()[:120]
            if _rm_md:
                ts._reply_media_cue = f"[{_rm_mt or 'медиа'}: {_rm_md}]"
            elif _rm_tx:
                ts._reply_media_cue = _rm_tx
    ts._sem_focus_q = " ".join(filter(None, [(ts.trigger_text or "").strip(), (ts.quote_text or "").strip(), ts._reply_media_cue]))[:280]
    ts._vec_warm_task: Optional[asyncio.Task] = None
    if (
        self.vec_mem is not None
        and hasattr(self.vec_mem, "_get_query_vector")
        and len(ts._sem_focus_q) >= 8
        and not str(ts.trigger_reason or "").startswith("shadow_bench:")
        and not getattr(self, "_historical_shadow", False)
        and not getattr(self.memory_engine, "_disable_vec_semantic", False)
    ):
        async def _warm_sem_q() -> Any:
            try:
                return await asyncio.wait_for(self.vec_mem._get_query_vector(ts._sem_focus_q), timeout=0.65)
            except Exception:
                return None
        ts._vec_warm_task = asyncio.create_task(_warm_sem_q())
    ts.gather_branch_ms: dict[str, int] = {}
    ts.gather_branch_status: dict[str, str] = {}

    async def _timed_gather_branch(
        bname: str,
        coro: Any,
        *,
        default: Any,
        timeout_sec: Optional[float] = None,
    ) -> Any:
        bt0 = time.monotonic()
        if timeout_sec is None:
            try:
                val = await coro
                ts.gather_branch_status[bname] = "ok"
                return val
            except asyncio.CancelledError:
                raise
            except Exception as _g_exc:
                ts.gather_branch_status[bname] = f"error:{type(_g_exc).__name__}"
                log.debug("Pre-turn gather branch '%s' failed (chat=%s): %s", bname, ts.chat_id, _g_exc)
                return default() if callable(default) else default
            finally:
                ts.gather_branch_ms[bname] = int((time.monotonic() - bt0) * 1000)

        # IMPORTANT (v43): Do NOT use `asyncio.wait_for(coro, timeout)` directly on aiosqlite reads!
        # When `wait_for` cancels `async with reader.execute(...)`, `cur.close()` inside `__aexit__`
        # queues behind the stalled SQLite worker thread, blocking `wait_for` for 23s+ on a 1.8s timeout!
        # Detaching via `asyncio.wait` enforces a true hard wall-clock deadline while cancelling in background.
        task = asyncio.create_task(coro, name=f"gather_{bname}")

        def _swallow_late(t: asyncio.Task) -> None:
            if t.cancelled():
                return
            try:
                t.exception()
            except Exception:
                pass

        try:
            done, pending = await asyncio.wait({task}, timeout=float(timeout_sec))
            if task in pending:
                task.add_done_callback(_swallow_late)
                task.cancel()
                ts.gather_branch_status[bname] = "timeout"
                log.warning("Pre-turn gather branch '%s' timed out after %.1fs (chat=%s)", bname, float(timeout_sec), ts.chat_id)
                return default() if callable(default) else default
            val = task.result()
            ts.gather_branch_status[bname] = "ok"
            return val
        except asyncio.CancelledError:
            task.add_done_callback(_swallow_late)
            task.cancel()
            raise
        except Exception as _g_exc:
            ts.gather_branch_status[bname] = f"error:{type(_g_exc).__name__}"
            log.debug("Pre-turn gather branch '%s' failed (chat=%s): %s", bname, ts.chat_id, _g_exc)
            return default() if callable(default) else default
        finally:
            ts.gather_branch_ms[bname] = int((time.monotonic() - bt0) * 1000)

    # The coach uses pins, edits and recent traces already in hand. Terra always joins the full enrichment.
    ts._traces_task = asyncio.create_task(
        _timed_gather_branch("turn_traces", self.db.list_turn_traces(limit=25, chat_id=ts.chat_id), default=list, timeout_sec=2.5)
    )
    from .dm_bridge import is_native_vision_enabled, resolve_verified_shared_groups
    _use_native_vis = is_native_vision_enabled(ts.chat)
    ts.shadow_turn = bool(getattr(self, "_historical_shadow", False) or str(ts.trigger_reason or "").startswith("shadow_bench:"))
    ts._native_vis_task = asyncio.create_task(
        _timed_gather_branch(
            "native_vision",
            self._prepare_turn_inline_images(ts.chat_id, ts.msg_id, ts.reply_to_id, ts.recent, ts.tgt_for_recall, shadow=ts.shadow_turn)
            if _use_native_vis
            else _empty_list(),
            default=list,
            timeout_sec=3.5,
        )
    )
    ts.shared_groups: list[dict[str, Any]] = []
    if ts.is_dm and not getattr(self, "_historical_shadow", False):
        try:
            if ts.eff_is_owner:
                _all_ch = await self.db.list_chats()
                ts.shared_groups = [
                    {
                        "chat_id": int(c["chat_id"]),
                        "title": str(c.get("title") or c["chat_id"]).strip()[:64],
                        "username": str(c.get("username") or "").strip(),
                    }
                    for c in _all_ch
                    if int(c.get("chat_id") or 0) < 0
                    and int(c.get("enabled") or 0) == 1
                    and str(c.get("chat_type") or "group") != "dm"
                ]
            else:
                ts.shared_groups = await asyncio.wait_for(
                    resolve_verified_shared_groups(
                        self.client,
                        self.db,
                        ts.sender_id,
                        require_user_messages=True,
                        include_source_chat_id=int(ts.chat.get("dm_source_chat_id") or 0),
                    ),
                    timeout=2.5,
                )
        except Exception as _sg_exc:
            log.debug("Verified shared groups lookup failed user=%s: %s", ts.sender_id, _sg_exc)
            ts.shared_groups = []
    ts._terra_inputs = asyncio.gather(
        _timed_gather_branch("active_game", (self.games.get_active_game_for_player(ts.sender_id) if ts.is_dm else self.games.get_active(ts.chat_id)), default=None, timeout_sec=1.8),
        ts._traces_task,
        _timed_gather_branch("recent_music", self.db.list_recent_music_tracks(ts.chat_id, limit=3) if hasattr(self.db, "list_recent_music_tracks") else _empty_list(), default=list, timeout_sec=1.8),
    )
    ts._enrichment = asyncio.create_task(
        _timed_gather_branch(
            "enrichment",
            self.enrichment.fetch_turn_enrichment(
                client=self.client,
                chat_id=ts.chat_id,
                thread_id=ts.thread_id,
                focused_uids=ts.focused_uids,
                is_dm=ts.is_dm,
                allow_bg_refresh=(not str(ts.trigger_reason or "").startswith("shadow_bench:")),
            ) if hasattr(self, "enrichment") else _empty_dict(),
            default=dict,
            timeout_sec=3.0,
        ),
    )
    ts._is_slavik_persona = is_slavik_family_persona(ts.persona)
    ts.live_direct = ts.trigger_kind == "direct" and (
        not str(ts.trigger_reason or "").startswith("shadow_bench:")
        or getattr(self, "_historical_shadow", False)
    )
    ts.live_tail_ids = {int(m.get("msg_id") or 0) for m in ts.recent if m.get("msg_id")}
    visible_bot_lines = sum(1 for m in ts.recent if m.get("is_bot"))

    async def _load_self_entries() -> list[dict[str, Any]]:
        if not ts._is_slavik_persona:
            return []
        from .memory_engine.evolution import search_self_entries
        return await search_self_entries(self.db, ts.chat_id, ts.trigger_text)

    async def _load_visual_focus() -> str:
        return await visual_identity.focus(self.db, ts.chat_id, ts.sender_id, ts.trigger_text)

    async def _load_pending_brief() -> str:
        if not ts.live_direct:
            return ""
        from .analysis_jobs import pending_brief
        return await pending_brief(self.db, ts.chat_id, ts.sender_id)

    async def _load_series_followups() -> list[Any]:
        if not ts.live_direct:
            return []
        return await self._series_followups(ts.chat_id, ts.sender_id, ts.msg_id, ts.thread_id)

    async def _load_recent_bot_turns() -> list[dict[str, Any]]:
        if visible_bot_lines >= 3:
            return []
        return await self.db.get_recent_bot_interactions(
            ts.chat_id, limit=8, thread_id=(ts.thread_id or None)
        )

    async def _load_domain_brief() -> str:
        cur_dom = await self.db.ro_conn.execute(
            """SELECT statement FROM memory_items
               WHERE scope_chat_id = ? AND family = 'culture' AND kind = 'domain'
                 AND status = 'active' AND superseded_by_id IS NULL
               ORDER BY id DESC LIMIT 1""",
            (int(ts.chat_id),),
        )
        row_dom = await cur_dom.fetchone()
        return str(row_dom["statement"] or "").strip() if row_dom else ""

    from .emotion_engine import Appraisal, TurnAffect
    from .style_coach import post_tool_echo_v35

    # v37.28: Zero-token Telegram display-name signal capture (`[she/it]`, `#tags`, clean short aliases)
    if ts.sender_id > 0 and ts.sender_name and any(ch in ts.sender_name for ch in ("[", "#", "(")):
        _nick_cache = getattr(self, "_nick_sig_seen", None)
        if _nick_cache is None:
            _nick_cache = set()
            self._nick_sig_seen = _nick_cache
        _nkey = (int(ts.chat_id), int(ts.sender_id), str(ts.sender_name)[:120])
        if _nkey not in _nick_cache:
            if len(_nick_cache) > 600:
                _nick_cache.clear()
            _nick_cache.add(_nkey)
            from .memory_engine.dossiers import sync_person_nick_signals
            self._spawn_bg(sync_person_nick_signals(self.memory_engine, ts.chat_id, ts.sender_id, ts.sender_name, ts.sender_username))

    ts.mode = getattr(self.db, "v35_mode", "off")
    ts.self_core = self_core_for(self.db)
    ts.automatic = ts.mode != "off" and ts._is_slavik_persona
    ts.echo_for_turn = post_tool_echo_v35 if ts.automatic else format_style_coach_post_tool_echo
    relation = asyncio.create_task(_timed_gather_branch(
        "rel_brief",
        self.memory_engine.get_relationship_brief(
            ts.chat_id, ts.sender_id, owner_id=int(self.settings.owner_id or 0), limit=4, query=ts.rel_query
        ) if hasattr(self.memory_engine, "get_relationship_brief") else asyncio.sleep(0, result=""),
        default="",
        timeout_sec=2.5,
    ))
    ts.appraisal = None
    if ts.automatic and ts.sender_id > 0 and ts.msg_id > 0 and ts.trigger_kind not in ("bot_callback_prompt", "proactive", "spontaneous"):
        ts.appraisal = Appraisal(self.db, self.llm, ts.chat, ts.sender_id, ts.msg_id, ts.thread_id, ts.recent,
                              ts.trigger_text or "", relation, self.living.get_cached_daily_life().get("vibe", ""), ts.reply_to_id)
        self._bg_tasks.add(ts.appraisal.task)
        ts.appraisal.task.add_done_callback(self._bg_tasks.discard)
    (
        ts.lore_hits,
        ts.self_lore_hits,
        stickers,
        meme_hits_raw,
        v_recent,
        ts.recent_art_gens,
        ts.recent_react_rows,
        ts.golden_replies,
        ts.rel_brief,
        _self_entries_hits,
        ts._visual_focus_note,
        ts._pending_brief_str,
        ts.prior,
        _raw_bt,
        ts._domain_brief,
    ) = await asyncio.gather(
        _timed_gather_branch("lore_community", _search_community_lore(), default=list, timeout_sec=4.5),
        _timed_gather_branch("lore_self", self.db.search_lore(lore_q, limit=2, chat_id=ts.chat_id, kind="self", focus_text=ts.trigger_text, cooldown_slugs=_cd_self_slugs), default=list, timeout_sec=1.8),
        _timed_gather_branch("stickers", self.db.list_stickers(approved_only=True, chat_id=ts.chat_id) if ts.chat.get("allow_stickers", 1) else _empty_list(), default=list, timeout_sec=1.8),
        _timed_gather_branch("meme_hits", self.db.search_media_vault(ts.meme_q[:260], limit=8, chat_id=ts.chat_id, exclude_generated=False) if ts.meme_q else _empty_list(), default=list, timeout_sec=1.8),
        _timed_gather_branch("v_recent", self.db.list_chat_media_only(ts.chat_id, limit=18, exclude_generated=False), default=list, timeout_sec=1.8),
        _timed_gather_branch("recent_art_gens", self.db.list_recent_art_generations(ts.chat_id, limit=20) if hasattr(self.db, "list_recent_art_generations") else _empty_list(), default=list, timeout_sec=1.8),
        _timed_gather_branch("recent_reactions", self.db.list_recent_chat_reactions(ts.chat_id, limit=12) if hasattr(self.db, "list_recent_chat_reactions") else _empty_list(), default=list, timeout_sec=1.8),
        _timed_gather_branch("golden_replies", self.db.get_top_liked_bot_replies(ts.chat_id, limit=3) if hasattr(self.db, "get_top_liked_bot_replies") else _empty_list(), default=list, timeout_sec=1.8),
        relation,
        _timed_gather_branch("self_entries", _load_self_entries(), default=list, timeout_sec=1.8),
        _timed_gather_branch("visual_focus", _load_visual_focus(), default="", timeout_sec=1.8),
        _timed_gather_branch("pending_brief", _load_pending_brief(), default="", timeout_sec=1.8),
        _timed_gather_branch("series_followups", _load_series_followups(), default=list, timeout_sec=1.8),
        _timed_gather_branch("recent_bot_turns", _load_recent_bot_turns(), default=list, timeout_sec=1.8),
        _timed_gather_branch("domain_brief", _load_domain_brief(), default="", timeout_sec=1.8),
    )
    if lore_source != "ok" and ts.gather_branch_status.get("lore_community") == "ok":
        ts.gather_branch_status["lore_community"] = lore_source
    _lc_status = str(ts.gather_branch_status.get("lore_community") or "ok")
    if _lc_status == "ok":
        self._on_helper_state("lore", True)
    else:
        self._on_helper_state("lore", False, f"lore_community={_lc_status}")
    ts._pre_marks.append(("gather", time.monotonic()))
    # Keep the compact version map in the visible conversation. Only enrich the latest three.
    visible_ids = {m.get("msg_id") for m in ts.recent if not m.get("_other_topic")}
    ts.art_versions = [g for g in ts.recent_art_gens if g.get("msg_id") in visible_ids]
    ts.recent_art_gens = ts.recent_art_gens[-3:]
    ts._art_orig_task: Optional[asyncio.Task] = None
    if ts.recent_art_gens and hasattr(self.db, "attach_art_originals"):
        async def _attach_art_origs() -> None:
            try:
                await self.db.attach_art_originals(ts.chat_id, ts.recent_art_gens)
            except Exception as exc:
                log.debug("art originals unavailable: %s", exc)
        ts._art_orig_task = asyncio.create_task(_attach_art_origs())
    ts.sticker_packs_summary = ""
    ts._pre_marks.append(("art_originals", time.monotonic()))
    if ts.chat.get("allow_stickers", 1) and stickers:
        from .sticker_gif_engine import format_all_sticker_packs_summary
        ts.sticker_packs_summary = format_all_sticker_packs_summary(stickers, max_chars=480)
    ts.self_prof = getattr(self, "_self_profile_cache", None)
    if not isinstance(ts.self_prof, dict):
        try:
            _sp_raw = await self.db.get_setting("bot_self_profile_json", "")
            ts.self_prof = json.loads(_sp_raw) if _sp_raw else None
            if isinstance(ts.self_prof, dict):
                self._self_profile_cache = ts.self_prof
        except Exception:
            ts.self_prof = None
    # Per-chat visual gallery & topic-matched local memes: keep originals prioritized AND preserve recent bot-generated items
    # (labeled clearly as [твой прошлый арт] in persona._vault_line) so Slavik is never blind to his own arts!
    from .db import is_bot_generated_media_item
    from .sticker_gif_engine import is_meme_vault_candidate

    ts.meme_hits = [
        vi for vi in meme_hits_raw
        if int(vi.get("chat_id") or 0) in (int(ts.chat_id), 0)
        and not is_bot_generated_media_item(vi)
        and is_meme_vault_candidate(vi)
    ][:3]
    seen_v: set[int] = set()
    orig_vault: list[dict[str, Any]] = []
    gen_vault: list[dict[str, Any]] = []
    for vi in meme_hits_raw + v_recent:
        ts.vid = int(vi["id"])
        if ts.vid not in seen_v and int(vi.get("chat_id") or 0) in (int(ts.chat_id), 0):
            seen_v.add(ts.vid)
            if is_bot_generated_media_item(vi):
                if len(gen_vault) < 3:
                    gen_vault.append(vi)
            else:
                if len(orig_vault) < 9:
                    orig_vault.append(vi)
    ts.vault_items: list[dict[str, Any]] = (orig_vault + gen_vault)[:12]
    # Non-blocking daily life: NEVER freeze a live reply waiting 10-15s for Tavily + aux LLM!
    _get_cached_dl = getattr(self.living, "get_cached_daily_life", None)
    if callable(_get_cached_dl):
        ts.dl = _get_cached_dl()
        if not (ts.dl or {}).get("blocks") or (ts.dl or {}).get("_is_fallback"):
            self._spawn_bg(self.living.get_or_generate_daily_life())
        ts.dl_hint = self.living.format_daily_life_hint(ts.dl) if (ts.dl or {}).get("blocks") else ""
    else:
        ts.dl = await self.living.get_or_generate_daily_life()
        ts.dl_hint = self.living.format_daily_life_hint(ts.dl)

    ts._pre_marks.append(("gallery_and_life", time.monotonic()))
    # Never double-inject Slavik turns that are ALREADY in the live multi-turn assistant tail!
    ts.recent_bot_turns: list[dict[str, Any]] = [
        bt for bt in (_raw_bt or ()) if int(bt.get("msg_id") or 0) not in ts.live_tail_ids
    ][:6]

    ts._pre_marks.append(("recent_bot_turns", time.monotonic()))
    # v9.6 Speed Engine: defer Daily Sleep Cycle to idle scheduler (never fight live turns for DB/LLM!)
    # Shadow benchmark runs also stay 100% deterministic with zero surprise background consolidation storms.
    if not str(ts.trigger_reason or "").startswith("shadow_bench:"):
        if hasattr(self, "_pending_sleep_chats"):
            self._pending_sleep_chats.add(int(ts.chat_id))
    # Cache-optimized split: static system prompt uses ONLY account-wide stickers (KV-stable across chats!)
    account_stickers = [s for s in stickers if int(s.get("chat_scope") or 0) == 0]
    from .memory_sources import origins
    ts.origins = origins
    ts.voice_sources = []
    if getattr(self, "_historical_shadow", False):
        self._historical_voice = {"profile": ts.mode if ts.automatic else "peak8"}
    ts.static_sys = build_static_system_prompt(persona=ts.persona, chat=ts.chat, stickers=account_stickers)
    ts.sandbox_allowed = bool(ts.chat.get("allow_sandbox", 1)) and (
        ts.eff_is_owner or not bool(ts.chat.get("sandbox_owner_only", 0))
    )
    ts.sbx_status = ""
    if ts.sandbox_allowed:
        _get_env_st = getattr(self.sandbox, "get_env_status_text", None)
        if callable(_get_env_st):
            try:
                _ta_extra_sbx = ""
                if getattr(self, "db", None) is not None and hasattr(self.db, "get_setting"):
                    _ta_extra_sbx = str(await self.db.get_setting("toster_archive_chats", "") or "")
                ts.sbx_status = _get_env_st(
                    ts.chat_id,
                    is_owner=ts.eff_is_owner,
                    max_turn_sec=MAX_TURN_WALL_SEC,
                    chat=ts.chat,
                    settings=self.settings,
                    extra_archive_chats=_ta_extra_sbx,
                )
            except TypeError:
                try:
                    ts.sbx_status = _get_env_st(ts.chat_id, is_owner=ts.eff_is_owner, max_turn_sec=MAX_TURN_WALL_SEC)
                except Exception:
                    ts.sbx_status = ""
            except Exception:
                ts.sbx_status = ""
    if ts._is_slavik_persona and _self_entries_hits:
        existing = {item.get("content") for item in ts.self_lore_hits or ()}
        ts.self_lore_hits = list(ts.self_lore_hits or ()) + [m for m in _self_entries_hits if m["content"] not in existing]
    # Marinara v35.4: Catalog Knowledge Router: a model call before the answer, so only when the search found nothing
    if (
        ts.trigger_kind == "direct" and not ts.lore_hits and not getattr(self, "_historical_shadow", False)
        and not str(ts.trigger_reason or "").startswith("shadow_bench:")
    ):
        try:
            from .marinara_craft import route_lore_catalog
            _chat_lore_pool = [
                r for r in (await self.db.list_lore_for_chat(ts.chat_id))
                if not str(r.get("slug") or "").startswith("self_")
            ]
            if len(_chat_lore_pool) >= 6:
                _routed = await route_lore_catalog(
                    self.llm,
                    _chat_lore_pool,
                    query=without_bot_name(ts.trigger_text or ""),
                    recent_lines=lore_q[:400],
                    limit=3,
                    timeout=1.6,
                )
                if _routed:
                    _seen_ls = {str(r.get("slug") or "") for r in (ts.lore_hits or ())}
                    ts.lore_hits = list(ts.lore_hits or ()) + [r for r in _routed if str(r.get("slug") or "") not in _seen_ls]
        except Exception as _kr_e:
            log.debug("Knowledge router skipped: %s", _kr_e)
    # Marinara v35.4: Sticky + Cooldown timing on community lore and self_lore (prevents broken-record repeats)
    if hasattr(self, "_lore_timing"):
        ts.lore_hits = self._lore_timing.apply(ts.chat_id, ts.lore_hits or (), trigger_text=ts.trigger_text, limit=5, thread_id=ts.thread_id)
    if ts._is_slavik_persona and hasattr(self, "_self_lore_timing"):
        ts.self_lore_hits = self._self_lore_timing.apply(ts.chat_id, ts.self_lore_hits or (), trigger_text=ts.trigger_text, limit=4, thread_id=ts.thread_id)
    if hasattr(self, "proactive_pacing") and ts.sender_id and (not self.me or ts.sender_id != getattr(self.me, "id", 0)):
        self.proactive_pacing.record_user_message(ts.chat_id)
    ts._pre_marks.append(("self_lore", time.monotonic()))
    ts.matched_stickers: list[dict[str, Any]] = []
    ts.matched_gifs: list[dict[str, Any]] = []
    ts.recent_media_note = ""
    ts._s1_bg_task: Optional[asyncio.Task] = None
    if _media_task is not None:
        try:
            ts.matched_stickers, ts.matched_gifs = await _media_task
        except BaseException as _me:
            if not isinstance(_me, Exception):
                ts.cancel_pre_turn_tasks()
                raise
            ts.matched_stickers, ts.matched_gifs = [], []
        if not stickers:
            ts.matched_stickers = []
        ts.matched_stickers, ts.matched_gifs = list(ts.matched_stickers), list(ts.matched_gifs)
        ts._pre_marks.append(("media_match", time.monotonic()))
        from .sticker_gif_engine import (
            get_recent_sent_docs,
            is_blind_sticker_desc,
            is_junk_sticker,
            is_nsfw_media_row,
            pick_expressive_reaction_pool,
        )

        _recent_sent_m = get_recent_sent_docs(ts.chat_id)
        _allow_nsfw_m = bool(ts.chat.get("allow_nsfw", 0))
        ts.matched_stickers = [
            s for s in ts.matched_stickers
            if not is_junk_sticker(s)
            and not is_blind_sticker_desc(s)
            and int(s.get("doc_id") or 0) not in _recent_sent_m
            and (_allow_nsfw_m or not is_nsfw_media_row(s))
        ][:6]
        ts.matched_gifs = [
            g for g in ts.matched_gifs
            if int(g.get("doc_id") or 0) not in _recent_sent_m
            and int(g.get("vision_done") or 0) == 1
            and len(str(g.get("description") or "").strip()) >= 12
            and (_allow_nsfw_m or not is_nsfw_media_row(g))
        ][:3]
        # v37.18 (S1): If short/vague replies ('Красава', 'Балдёж', user GIF) yield sparse semantic hits,
        # supplement from RAM-cached vetted reaction stickers & GIFs so Terra always sees live IDs.
        if (len(ts.matched_stickers) < 3 and stickers) or (len(ts.matched_gifs) < 2 and hasattr(self.db, "list_saved_gifs")):
            _all_gifs_pool: list[dict[str, Any]] = []
            if len(ts.matched_gifs) < 2 and hasattr(self.db, "list_saved_gifs"):
                try:
                    _all_gifs_pool = await self.db.list_saved_gifs(
                        approved_only=True,
                        chat_id=ts.chat_id,
                        include_public_groups=True,
                        exclude_cooled=True,
                    )
                except Exception:
                    _all_gifs_pool = []
            ts.matched_stickers, ts.matched_gifs = pick_expressive_reaction_pool(
                stickers,
                _all_gifs_pool,
                existing_stickers=ts.matched_stickers,
                existing_gifs=ts.matched_gifs,
                exclude_doc_ids=_recent_sent_m,
                allow_nsfw=_allow_nsfw_m,
                target_stickers=4,
                target_gifs=2,
                seed_key=f"{ts.chat_id}:{ts.msg_id}:{(ts.trigger_text or '')[:40]}",
            )
        # A fact, not a rule: which stickers/GIFs he has already sent here lately.
        _sent_media_facts: list[str] = []
        _bot_steps = 0
        for _rm_m in reversed(ts.recent or ()):
            if not _rm_m.get("is_bot"):
                continue
            _mt_low = str(_rm_m.get("media_type") or "").strip().lower()
            if _mt_low in ("sticker", "стикер", "gif", "гифка"):
                _md_low = re.sub(r"\s+", " ", str(_rm_m.get("media_desc") or "")).strip()[:56]
                _sent_media_facts.append(
                    ("стикер" if _mt_low in ("sticker", "стикер") else "GIF")
                    + (f" «{_md_low}»" if _md_low else "")
                    + (f" ({_bot_steps} твоих реплик назад)" if _bot_steps else " (последним сообщением)")
                )
                if len(_sent_media_facts) >= 3:
                    break
            _bot_steps += 1
        if _sent_media_facts:
            ts.recent_media_note = "Недавно здесь уже кидал: " + "; ".join(_sent_media_facts)
