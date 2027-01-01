"""Turn pipeline stage: turn_loop (extracted from SlavikUserbot._generate_and_send_reply)."""
from __future__ import annotations

from .turn_state import TurnState
from .tool_domains.schemas import WORK_PLAN
from .work_projection import context_work_facts
from .work_state import BATCH_METHODS
from .harness import TurnLedger
from .sandbox_repl import scope_for
from .tg_base import (
    Any,
    MAX_TOOL_STEPS,
    MAX_TURN_WALL_SEC,
    TOOL_SCHEMAS,
    ToolExecutor,
    asyncio,
    edit_draft,
    emit_event,
    format_post_tool_director_note,
    format_style_coach_tail_block,
    log,
    normalize_tool_signature,
    polish_keeps_answer,
    re,
    should_skip_post_tool_style,
    time,
)
from .background_tasks import TOOL_SCHEMA as BG_TASK_SCHEMA
from .turn_context import DELIVERY
from .analysis_jobs import JOB
from . import flight


def _main_suffix(ledger: TurnLedger, sent_ids=()) -> str:
    """Project the committed round plus confirmed receipt IDs across this turn."""
    if not ledger.rounds:
        return ""
    ids = set(sent_ids)
    ids.update(a["msg_id"] for a in ledger.artifacts)
    for batch in ledger.rounds:
        for fact in batch.calls:
            ids.update(fact.receipt_ids)
    return ledger.rounds[-1].format_suffix(ids)


def _is_duplicate(call):
    duplicate = getattr(call, "duplicate", None)
    return duplicate if duplicate is not None else "уже выполнен в этом ходе" in call.display


def _record_python_run(ts, call):
    timing = call.effects.get("sandbox_timing")
    if isinstance(timing, dict):
        ts.sandbox_boot_ms_total += max(0, int(timing.get("boot_ms") or 0))
    code = str(call.args.get("code") or "")
    if code.strip():
        ts.python_runs.append(dict(code=code[:4000], ok=call.ok, out_preview=call.display[:400]))


async def run_turn_loop(self, ts: TurnState) -> None:

    ts.final_text = ""
    ts.used_model = ts.model
    ts.total_pt, ts.total_cat, ts.total_ct, ts.total_rt, ts.total_ms = 0, 0, 0, 0, 0
    ts.llm_rounds, ts.total_tools_ms, ts.tool_errors_count, ts.duplicate_tool_calls = 0, 0, 0, 0
    seen_tool_sigs: set[str] = set()
    ts.unlinked_broken_cnt = 0
    ts.tool_names: list[str] = []
    ts.ok_tool_names: set[str] = set()
    ts.trace_steps: list[dict[str, Any]] = []
    ts.python_runs: list[dict[str, Any]] = []
    ts.reasoning_parts: list[str] = []
    tool_msg_handles: dict[int, str] = {}
    work_handles: set[str] = set()
    ts.err_txt = ""
    ts.suppressed_reason = ""
    ts.sent_receipts: list[dict[str, Any]] = []
    integrity_retries = 0

    turn_t0 = time.monotonic()
    ts.tctx.turn_t0 = turn_t0
    ts.tctx.max_turn_wall_sec = MAX_TURN_WALL_SEC
    ts.last_effort_chosen = str(ts.effort or "medium")
    ts.sandbox_boot_ms_total = 0
    ts.first_llm_started_ms = 0
    ts.sender_pacing_ms = 0
    _hidden_tools: set[str] = set()
    if not ts.sandbox_allowed:
        _hidden_tools.add("python_repl")
        _hidden_tools.add("video_director")
    # Keep `style_consult` available for its 4 intellectual advisor modes (`theory|world|creative|intent`)
    # even when voice StyleCoach (`style_coach_enabled=0`) is toggled off!
    turn_tools = (
        TOOL_SCHEMAS
        if not _hidden_tools
        else [t for t in TOOL_SCHEMAS if (t.get("function") or {}).get("name") not in _hidden_tools]
    )
    turn_tools = [*turn_tools, WORK_PLAN]
    if ts.tctx.memory_engine is not None:
        from .tool_domains.schemas import MANAGE_OPERATIONAL_SKILL
        turn_tools = [*turn_tools, MANAGE_OPERATIONAL_SKILL]
    from .tool_domains import browser, browser_agent
    if (not str(ts.trigger_reason or "").startswith("shadow_bench:")
            and not getattr(self, "_historical_shadow", False) and browser.available()):
        ts.tctx.browser_enabled = True
        from .tool_domains.schemas import REVERSE_IMAGE_SEARCH
        turn_tools = list(turn_tools) + [browser.TOOL_SCHEMA, browser_agent.TOOL_SCHEMA, REVERSE_IMAGE_SEARCH]
    # Chat-specific capability: the Toster show archive exists for the TosterScript fandom chats
    from .tool_domains import toster_archive as _ta
    _ta_extra_turn = str(await self.db.get_setting("toster_archive_chats", "") or "")
    if _ta.offered(self.settings, ts.chat_id, extra_chats=_ta_extra_turn):
        turn_tools = list(turn_tools) + [_ta.TOOL_SCHEMA]
    from . import music_studio as _ms
    if _ms.offered(self.settings, ts.chat):
        turn_tools = list(turn_tools) + [_ms.TOOL_SCHEMA]
    # Stable group-chat capability: include click_bot_button consistently in all group chats so
    # turn_tools NEVER flips mid-conversation (preserves 100% KV-cache prefix while keeping TOOL_SCHEMAS compact!)
    from . import bot_buttons as _bb
    if (not ts.is_dm) or _bb.should_offer_bot_button_tool(ts.recent, reply_block=ts.reply_block, trigger_text=ts.trigger_text):
        turn_tools = list(turn_tools) + [_bb.TOOL_SCHEMA]
    # v38.1.12: Conscious self-state/facet/scene_persona switching for Slavik personas (100% KV-cache stable, 0 bytes added to static TOOL_SCHEMAS!)
    if ts._is_slavik_persona:
        from .emotion_engine import SHIFT_STATE_SCHEMA
        turn_tools = list(turn_tools) + [SHIFT_STATE_SCHEMA]
    # v37.15 / v37.20: Stable per-mode DM/group dynamic tools (0 bytes added to static TOOL_SCHEMAS, KV-cache safe!)
    from .dm_bridge import SEND_DM_SCHEMA, SHARED_GROUP_MESSAGES_SCHEMA, augment_tools_for_dm
    if ts.is_dm and (ts.shared_groups or ts.eff_is_owner):
        turn_tools = augment_tools_for_dm(turn_tools) + [SHARED_GROUP_MESSAGES_SCHEMA]
    elif (
        not ts.is_dm
        and not str(ts.trigger_reason or "").startswith("shadow_bench:")
        and not getattr(self, "_historical_shadow", False)
    ):
        turn_tools = list(turn_tools) + [SEND_DM_SCHEMA]
    if ts.live_direct:
        extras = ([DELIVERY] if not ts.is_dm else []) + [JOB]
        if ts.bg_live and ts.tctx.bg_tasks is not None:
            ts.tctx.bg_turn_tools = list(turn_tools)
            from .tool_domains.schemas import PROJECT_CONTROL
            extras.append(PROJECT_CONTROL)
        turn_tools = list(turn_tools) + [t for t in extras if t["function"]["name"] not in _hidden_tools]
    if getattr(self, "_historical_shadow", False) and getattr(self, "_exam_cancel", False) and ts.live_direct:
        import copy
        cancel = copy.deepcopy(BG_TASK_SCHEMA)
        cancel["function"]["parameters"]["properties"]["action"]["enum"] = ["status", "cancel"]
        turn_tools = [*turn_tools, cancel]
    from contextlib import asynccontextmanager
    from .agent_loop import AgentLoop, LoopConfig, LoopHooks

    main_loop = AgentLoop(
        self.llm,
        ts.executor,
        ts.turn,
        ts.messages,
        ts.tctx,
        ts.chat,
        LoopConfig(
            parallel="runs",
            parallel_limit=6,
            dedupe_in_batch=True,
            isolate_cancel=True,
            first_tools=frozenset({"chat_update"}),
            store_over=2000,
            store_skip=frozenset({"get_tool_result"}),
            name_in_tool_message=False,
            assistant_message="raw",
        ),
    )
    cur_step = 0
    consec_dups = 0
    progress_nudged = False
    budget_time_nudged = False

    def _main_prepare(call) -> None:
        if call.error:
            return
        call.read_only = ToolExecutor.is_read_only_call(call.name, call.args)
        _is_archive_scan_poll = (
            call.name == "toster_archive"
            and str(call.args.get("action") or "").strip().lower() == "scan"
        )
        if (
            call.name not in ("browser", "browser_agent", "background_task", "project_control", "analysis_job")
            and not _is_archive_scan_poll
        ):
            call.signature = normalize_tool_signature(call.name, call.args)

    def _main_timeout(call) -> float:
        # Large Telegram videos need up to 115s for download before visual analysis.
        base_to = (210.0 if call.name == "inspect_video" else
                   600.0 if call.name == "video_director" else
                   420.0 if call.name == "python_repl" else 150.0)
        if call.name == "toster_archive" and str(call.args.get("action") or "").lower() in ("mashup", "scan"):
            base_to = 420.0      # words + build + ear check + send in one call; scan waits 240 s of its reading
        rem_wall = MAX_TURN_WALL_SEC - (time.monotonic() - turn_t0)
        return max(8.0, min(base_to, rem_wall + 12.0))

    def _main_execute(call):
        if not call.read_only:
            call.extra["sent_before"] = set(ts.tctx.sent_msg_ids_in_turn)
            call.extra["artifact_start"] = len(ts.tctx.ledger.artifacts)
        return ts.executor.execute_outcome(call.name, call.args, call_id=call.id)

    def _main_failure(call, exc: BaseException) -> str:
        if isinstance(exc, asyncio.TimeoutError):
            out_val = f"Ошибка инструмента {call.name}: превышен таймаут выполнения ({int(call.timeout_s)}с)."
            if call.name == "python_repl":
                _get_env_st = getattr(self.sandbox, "get_env_status_text", None)
                if callable(_get_env_st):
                    try:
                        _env_after = _get_env_st(
                            scope_for(ts.tctx),
                            is_owner=ts.eff_is_owner,
                            max_turn_sec=MAX_TURN_WALL_SEC,
                            chat=ts.chat,
                            settings=self.settings,
                            extra_archive_chats=_ta_extra_turn,
                            output_target=ts.tctx.output_target,
                        )
                        out_val += f"\n[СРЕДА КОНТЕЙНЕРА: ⚠️ контейнер перезапущен (переменные RAM сброшены, файлы /workspace сохранены) | {_env_after}]"
                    except Exception:
                        pass
            return out_val
        if isinstance(exc, Exception):
            log.warning("Tool %s unexpected crash: %s", call.name, exc)
            return f"Ошибка инструмента {call.name}: {type(exc).__name__}: {str(exc)[:200]}"
        return f"Ошибка инструмента {call.name}: {type(exc).__name__}: {str(exc)[:180]}"

    async def _main_on_done(call) -> None:
        finding = None
        if not call.read_only and "sent_before" in call.extra:
            sent = set(ts.tctx.sent_msg_ids_in_turn) - call.extra["sent_before"]
            artifacts = ts.tctx.ledger.artifacts[call.extra["artifact_start"]:]
            media = [a["msg_id"] for a in artifacts if a["msg_id"] > 0]
            if call.exc and media:
                call.effects.setdefault("sent_media_ids", []).extend(media)
            sent.update(media)
            call.extra["sent_ids"] = sorted(mid for mid in sent if mid > 0)
        if call.exc is None:
            finding = call.effects.get("finding")
            if not call.read_only:
                _fn_dst = str(call.name or "")
                _pa_dst = call.args if isinstance(call.args, dict) else {}
                if _fn_dst == "reply_to_message":
                    _exp_rep = call.effects.get("reply_parent") or _pa_dst.get("message_id")
                    _exp_rep = int(_exp_rep) if str(_exp_rep).isdigit() else None
                elif _fn_dst == "forward_messages":
                    _exp_rep = None
                elif _fn_dst in ("click_bot_button", "chat_update", "telegram_poll", "send_dice"):
                    _exp_rep = None
                elif "reply_to_msg_id" in _pa_dst:
                    _raw_rt = _pa_dst.get("reply_to_msg_id")
                    _exp_rep = int(_raw_rt) if str(_raw_rt or "").isdigit() and int(_raw_rt) > 0 else None
                else:
                    _exp_rep = ts.tctx.delivery_reply
                _exp_top = call.effects.get("target_topic_id") if _fn_dst in ("forward_messages", "reply_to_message") else ts.tctx.delivery_topic
                call.extra["destination"] = {"topic": int(_exp_top or 0) if _exp_top is not None else ts.tctx.delivery_topic, "reply": _exp_rep}
            if call.ok and hasattr(self, "meme_tracker"):
                _fn_m = str(call.name or "")
                _pa_m = call.args or {}
                if _fn_m == "send_saved_media" or (_fn_m == "media_vault" and str(_pa_m.get("action") or "").lower() == "send"):
                    _sent_mid_v = int(_pa_m.get("media_id") or 0)
                    if _sent_mid_v > 0:
                        self.meme_tracker.record_use(ts.chat_id, f"vault:{_sent_mid_v}")
        from .search_notebook import RESEARCH_TOOLS, research_step
        if ts.live_direct and call.name in RESEARCH_TOOLS and not getattr(self, "_historical_shadow", False):
            try:
                info = await research_step(ts.tctx, call.name, call.args, call.raw, call.status, finding=finding)
                call.display += "\n[" + info + "]"
            except Exception as err:
                log.debug("Research unavailable: %s", type(err).__name__)
        if call.read_only and call.name not in ("work_plan", "get_tool_result"):
            full = call.raw or call.display or ""
            ts.tctx.bg_turn_findings.append(dict(tool=call.name, args=str(call.raw_args)[:280],
                ok=bool(call.ok), handle=call.handle, content=full[:6000], full_len=len(full)))
        flight.record(
            "tool." + call.name,
            dict(
                step=cur_step + 1,
                args=call.args,
                status=call.status,
                sent_ids=call.extra.get("sent_ids", []),
                destination=call.extra.get("destination"),
                raw=call.raw,
                visible=call.display,
                parallel=call.parallel,
            ),
            ms=call.ms,
            ok=call.ok,
        )
        emit_event(
            "tool_exec",
            chat_id=ts.chat_id,
            user_id=ts.sender_id,
            msg_id=ts.msg_id,
            turn_id=ts.turn_id,
            ok=call.ok,
            ms=call.ms,
            max_str=2500,
            state={
                "sent_media": ts.tctx.sent_media_in_turn,
                "sent_voice": ts.tctx.sent_voice_in_turn,
                "sent_texts_cnt": len(ts.tctx.sent_texts_in_turn),
                "replied_in_turn": ts.tctx.replied_in_turn,
                "replied_to_other": ts.tctx.replied_to_other_in_turn,
                "parallel_batch": call.parallel,
                "verified_msg_ids_cnt": len(ts.tctx.verified_msg_ids),
            },
            data={
                "step": cur_step + 1,
                "tool": call.name,
                "args": call.args,
                "out_len": len(call.display),
                "raw_len": len(call.raw),
                "out_preview": call.display[:2000],
            },
        )

    @asynccontextmanager
    async def _main_typing_busy():
        _stop_step_bg = asyncio.Event()

        async def _typing_pulse() -> None:
            while not _stop_step_bg.is_set():
                try:
                    if self.client and self.connected:
                        async with self.client.action(ts.chat_id, "typing"):
                            try:
                                await asyncio.wait_for(_stop_step_bg.wait(), timeout=4.2)
                            except asyncio.TimeoutError:
                                pass
                    else:
                        break
                except Exception:
                    break

        _bg_typing_task = (
            asyncio.create_task(_typing_pulse())
            if (self.client and self.connected)
            else None
        )
        try:
            yield
        finally:
            _stop_step_bg.set()
            if _bg_typing_task is not None:
                _bg_typing_task.cancel()
                try:
                    await _bg_typing_task
                except (asyncio.CancelledError, Exception):
                    pass

    def _count_workspace_files() -> int:
        sb = getattr(ts.tctx, "sandbox", None)
        sessions = getattr(sb, "_sessions", None)
        if not isinstance(sessions, dict) or not sessions:
            return 0
        from .sandbox_repl import scope_for
        sc = scope_for(ts.tctx)
        sess = sessions.get(sc) or sessions.get((ts.chat_id, bool(ts.eff_is_owner))) or sessions.get((ts.chat_id, False))
        if sess is None:
            return 0
        ws_dir = getattr(sess, "workspace_dir", None)
        if ws_dir is not None:
            try:
                if ws_dir.is_dir():
                    cnt = 0
                    for p in ws_dir.iterdir():
                        if p.name.startswith("."):
                            continue
                        if p.is_file():
                            cnt += 1
                        elif p.is_dir():
                            cnt += sum(1 for sub in p.iterdir() if not sub.name.startswith(".") and sub.is_file())
                        if cnt >= 200:
                            break
                    return cnt
            except OSError:
                pass
        return len(getattr(sess, "last_files", ()) or ())

    def _step_suffix(calls) -> str:
        nonlocal progress_nudged, budget_time_nudged
        _elapsed_turn = time.monotonic() - turn_t0
        _rem_turn = MAX_TURN_WALL_SEC - _elapsed_turn
        step_tools_run = [c.name for c in calls]
        _ws_files_cnt = _count_workspace_files() if ("python_repl" in step_tools_run or _rem_turn <= 180) else 0
        _meta_suffix, progress_nudged, budget_time_nudged = self._build_step_turn_meta(
            step=cur_step,
            step_tools=step_tools_run,
            elapsed_sec=_elapsed_turn,
            remaining_sec=_rem_turn,
            allow_progress_updates=bool(int(ts.chat.get("allow_progress_updates", 1))),
            progress_sent=ts.tctx.progress_sent_in_turn,
            sent_media=ts.tctx.sent_media_in_turn,
            sent_texts=bool(ts.tctx.sent_texts_in_turn),
            progress_nudged=progress_nudged,
            budget_time_nudged=budget_time_nudged,
            workspace_files_count=_ws_files_cnt,
            bg_tasks_enabled=bool(getattr(ts.tctx, "bg_tasks_enabled", False)),
            started_bg_jobs=len(getattr(ts.tctx, "started_bg_job_ids", ()) or ()),
        )
        tail = _meta_suffix or ""
        tail += _main_suffix(ts.tctx.ledger, ts.tctx.sent_msg_ids_in_turn)
        work_facts = context_work_facts(ts.tctx)
        if work_facts:
            tail += "\n" + work_facts
        _search_tools_set = ("web_search", "web_image_search", "web_research", "chat_search", "chat_ant_search", "hybrid_search")
        _search_calls_so_far = sum(
            1 for st_s in ts.trace_steps if str(st_s.get("tool") or "") in _search_tools_set
        ) + sum(1 for c in calls if c.name in _search_tools_set)
        if _search_calls_so_far == 4 and _elapsed_turn >= 35.0:
            tail += f"\n[поиск: вызовов={_search_calls_so_far}, прошло {int(_elapsed_turn)}с]"
        return tail

    main_hooks = LoopHooks(
        prepare=_main_prepare,
        timeout=_main_timeout,
        failure=_main_failure,
        execute=_main_execute,
        on_done=_main_on_done,
        busy=_main_typing_busy,
        suffix=_step_suffix,
    )

    try:
        for step in range(MAX_TOOL_STEPS + 1):
            cur_step = step
            if ts.tctx.updates:
                changes = await ts.tctx.updates.consume(ts.tctx)
                if changes:
                    seen_now = ts.tctx.updates.new_ids
                    if seen_now:
                        ts.series_ids.extend(seen_now)
                        self._cover_series(ts.chat_id, seen_now, ts.turn_id)
                        ts.reply_anchor = seen_now[-1]
                        ts.tctx.updates.new_ids = []
                    ts.messages.append({"role": "user", "content": "Новые сообщения автора во время работы\n" + changes})
            last_step = (
                step == MAX_TOOL_STEPS
                or (step > 0 and (time.monotonic() - turn_t0) >= MAX_TURN_WALL_SEC)
                or consec_dups >= 5
            )
            if last_step and ts.tool_names:
                ts.messages.append({
                    "role": "user",
                    "content": "Инструменты на этом шаге отключены (лимит времени/шагов хода исчерпан). НЕ пиши никаких тегов вызова функций/XML/DSML и НЕ обещай «ща дожму / ща кину позже» (после этого ответа ход завершится). Коротко и честно ответь по тому, что реально успел сделать.",
                })
            main_loop.compact()

            from .llm_base import consume_step_effort
            _pre_turn_high = bool(
                step == 0
                and ts.trigger_kind == "direct"
                and (
                    bool(getattr(ts.affect, "tool_likely", False))
                    or str(getattr(ts.affect, "advisor_mode", "none") or "none") in ("theory", "world")
                    or bool(getattr(ts, "inline_images", None))
                    or bool((getattr(ts, "initial_row", None) or {}).get("media_type"))
                    or bool((getattr(ts, "tgt_for_recall", None) or {}).get("media_type"))
                    or len((ts.trigger_text or "").strip()) >= 120
                )
            )
            step_effort = consume_step_effort(
                ts.tctx, ts.effort, step, self.settings.default_reasoning_effort,
                allow_resume=True, has_tool_history=bool(ts.tool_names),
                pre_turn_high=_pre_turn_high,
            )
            ts.last_effort_chosen = step_effort
            # Join at the model boundary, independent of which tool ended the
            # batch, even when it already sent media or queued work.
            if step == 0 and ts._sc_generated and (
                (ts.style_coach_res.get("hint") and any(ts.style_coach_res["hint"] in str(m.get("content") or "") for m in ts.messages))
                or ts.style_coach_res.get("silent_recommend")
            ):
                ts._sc_delivery_stage = "step1"
            if not ts._sc_generated and ts._sc_bg_task is not None and ts._sc_bg_task.done() and not ts._sc_bg_task.cancelled():
                if ts._sc_bg_task.exception() is None:
                    ts.style_coach_res = ts._sc_bg_task.result()
                    if ts.style_coach_res.get("ok") and ts.style_coach_res.get("hint"):
                        ts._sc_generated = True
                        _sc_hint, _sc_grade = str(ts.style_coach_res["hint"]), ts.style_coach_res.get("intensity") or ts._sc_int
                        # Before the first answer it is the same whole advice as on time; later only the note on delivery is of use.
                        ts.style_coach_echo = ts.echo_for_turn(_sc_hint, intensity=_sc_grade) if step else format_style_coach_tail_block(
                            _sc_hint, intensity=_sc_grade, allow_nsfw=bool(ts.chat.get("allow_nsfw", 0)),
                            is_dm=ts.is_dm, allow_burst=(int(ts.chat.get("max_burst_override") or 0) != 1),
                        )
            if (
                not ts._helium_advisor_joined
                and ts._helium_advisor_task is not None
                and ts._helium_advisor_task.done()
                and not ts._helium_advisor_task.cancelled()
                and ts._helium_advisor_task.exception() is None
            ):
                _h_late = ts._helium_advisor_task.result()
                if isinstance(_h_late, dict) and _h_late.get("ok") and str(_h_late.get("idea") or "").strip():
                    ts._helium_advisor_joined = True
                    ts.tctx.pending_advisor_task = None
                    _h_mdl_lbl = str(_h_late.get("model") or "советник").strip()
                    _h_lim_late = 3200 if ts._helium_advisor_mode == "theory" else 1800
                    _h_late_blk = (
                        f"### МНЕНИЕ СОВЕТНИКА ({_h_mdl_lbl}, режим: {ts._helium_advisor_mode}; "
                        "не вывод инструмента — проверь факты самостоятельно)\n"
                        + str(_h_late["idea"]).strip()[:_h_lim_late]
                    )
                    # Always attach advisor commentary as a separate user block — NEVER contaminate role="tool"!
                    ts.messages.append({"role": "user", "content": _h_late_blk})
                    emit_event(
                        "helium_auto_advisor",
                        chat_id=ts.chat_id,
                        user_id=ts.sender_id,
                        msg_id=ts.msg_id,
                        turn_id=ts.turn_id,
                        ms=int(_h_late.get("latency_ms") or 0),
                        ok=True,
                        echo_info=False,
                        data={"mode": ts._helium_advisor_mode, "model": str(_h_late.get("model") or ""), "stage": "post_tool"},
                    )
            if ts.style_coach_echo and (step > 0 or not ts._sc_delivery_stage):
                # The advice was written before the tools ran. While Slavik has only read, its tone helps; once he has acted
                # it speaks about a request that is already answered (31.12: it made him cancel the picture he had just started).
                if any(o.ok and not o.read_only for o in ts.tctx.ledger.outcomes):
                    ts.style_coach_res = {**ts.style_coach_res, "stale": not ts._sc_delivery_stage}
                else:
                    # Always attach style_coach_echo as a separate user note — NEVER mix into role="tool" facts!
                    ts.messages.append({"role": "user", "content": ts.style_coach_echo.strip()})
                    if not ts._sc_delivery_stage:
                        ts._sc_delivery_stage = "step2_late_join" if step else "step1"
                ts.style_coach_echo = ""
            if getattr(self, "_historical_shadow", False):
                self._historical_voice.update(director_ok=bool(ts._sc_delivery_stage))
            if ts.llm_rounds == 0 and ts.first_llm_started_ms == 0:
                ts.first_llm_started_ms = max(0, int((time.monotonic() - ts._pre_t0) * 1000))
            step_tools = None if last_step else turn_tools
            res = await main_loop.complete(
                model=ts.model,
                tools=step_tools,
                tool_choice="auto",
                temperature=ts.temp,
                reasoning_effort=step_effort,
                max_tokens=10240,
                session_key=f"chat_{ts.chat_id}",
                allow_empty=ts.tctx.ledger.has_user_facing_action(
                    sent_voice=bool(ts.tctx.sent_voice_in_turn),
                    sent_media=bool(ts.tctx.sent_media_in_turn),
                    replied=bool(ts.tctx.replied_in_turn),
                    sent_texts=bool(ts.tctx.sent_texts_in_turn),
                    progress_art=bool(
                        ts.tctx.progress_sent_in_turn
                        and ("generate_art" in ts.ok_tool_names or "generate_sticker_set" in ts.ok_tool_names)
                    ),
                ),
            )
            ts.used_model = res.get("model") or ts.model
            if ts.llm_rounds == 0:
                self._spawn_bg(
                    self.diag.note_chat_model(wanted=ts.model, used=ts.used_model, alert_fn=self._send_owner_alert)
                )
            # Pin working model after a fallback so subsequent steps in this turn reuse it & its prompt cache!
            if ts.used_model and ts.used_model != ts.model:
                ts.model = ts.used_model
            ts.total_pt += res["prompt_tokens"]
            ts.total_cat += res.get("cached_tokens", 0)
            ts.total_ct += res["completion_tokens"]
            ts.total_rt += int(res.get("reasoning_tokens") or 0)
            ts.total_ms += res["latency_ms"]
            ts.llm_rounds += 1

            cache_metrics = ts.tctx.ledger.record_llm_step(ts.static_sys, step_tools, res)
            tcalls = res.get("tool_calls") or []
            step_reasoning = str(res.get("reasoning") or "").strip()
            if step_reasoning:
                ts.reasoning_parts.append(f"[s{step + 1}] {step_reasoning[:900]}")
            emit_event(
                "llm_call",
                chat_id=ts.chat_id,
                user_id=ts.sender_id,
                msg_id=ts.msg_id,
                turn_id=ts.turn_id,
                ms=int(res["latency_ms"]),
                max_str=2500,
                data={
                    "step": step + 1,
                    "model": ts.used_model,
                    "prompt_tokens": res["prompt_tokens"],
                    "cached_tokens": res.get("cached_tokens_opt") if res.get("cached_tokens_reported") else None,
                    "cached_tokens_reported": bool(res.get("cached_tokens_reported", False)),
                    "prefix_hash": ts.tctx.ledger.prefix_hash,
                    **cache_metrics,
                    "completion_tokens": res["completion_tokens"],
                    "finish_reason": str(res.get("finish_reason") or ""),
                    "tool_calls": [((tc.get("function") or {}).get("name", "")) for tc in tcalls],
                    "tool_calls_detail": [
                        {
                            "name": (tc.get("function") or {}).get("name", ""),
                            "args": str((tc.get("function") or {}).get("arguments", ""))[:400],
                        }
                        for tc in tcalls[:8]
                    ],
                    "content_len": len(res.get("content") or ""),
                    "draft_preview": (res.get("content") or "")[:600],
                    "reasoning_len": len(step_reasoning),
                    "reasoning_preview": step_reasoning[:1500],
                },
            )
            if not tcalls or last_step:
                draft_text = (res.get("content") or "").strip()
                integ = (
                    self._text_integrity_issue(draft_text, ts.trigger_text)
                    if (not tcalls and not last_step and integrity_retries < 1)
                    else ""
                )
                if integ:
                    integrity_retries += 1
                    emit_event(
                        "text_integrity_retry",
                        chat_id=ts.chat_id, user_id=ts.sender_id, msg_id=ts.msg_id, turn_id=ts.turn_id, ok=False,
                        data={"step": step + 1, "issue": integ, "draft_preview": draft_text[:180]},
                    )
                    ts.messages.append(res.get("raw_message") or {"role": "assistant", "content": draft_text})
                    ts.messages.append({"role": "user", "content": (
                        f"[ПРОВЕРКА ТЕКСТА]: в черновике битые символы ({integ}). Перепиши ту же реплику чистым русским текстом."
                    )})
                    continue
                if ts.tctx.updates and not last_step and await ts.tctx.updates.poll(ts.tctx):
                    continue
                # v38.1: Direct permissive 18+ voice delivery pass when AI Appraisal or Slavik's own `shift_state`
                # detects/activates live `horny_spark`/`lust`/`flirty` on a passive-tool conversational turn from a PG-13 primary model.
                _eff_affect = ts.tctx.affect_override or ts.affect
                _eff_spark_direct_voice = (
                    bool(ts.chat.get("allow_nsfw", 0))
                    and ts._is_slavik_persona
                    and getattr(_eff_affect, "spark_live", False)
                    and not _eff_affect.stop
                    and ts.trigger_kind not in ("bot_callback_prompt", "proactive", "spontaneous")
                    and not ts._eff_primary_now.strip().lower().startswith("custom/")
                    and not getattr(self, "_historical_shadow", False)
                )
                _spark_passive_tools = {
                    "send_sticker", "react_to_message", "delivery_target",
                    "shift_state", "style_consult",
                }
                _eff_turn_adv_mode = str(getattr(_eff_affect, "advisor_mode", "") or ts._helium_advisor_mode or "none").strip().lower()
                if (
                    _eff_spark_direct_voice
                    and _eff_turn_adv_mode not in ("theory", "world")
                    and not ts.tctx.used_factual_consult
                    and not ts.tctx.started_bg_job_ids
                    and draft_text
                    and draft_text.strip() != "[SILENT]"
                    and len(draft_text) <= 480
                    and "```" not in draft_text
                    and "[expand]" not in draft_text
                    and "http://" not in draft_text
                    and "https://" not in draft_text
                    and not ts.tctx.sent_media_in_turn
                    and not ts.tctx.sent_voice_in_turn
                    and all(str(tn) in _spark_passive_tools for tn in ts.tool_names)
                    and not str(ts.used_model or ts.model or "").strip().lower().startswith("custom/")
                    and (time.monotonic() - turn_t0) < (MAX_TURN_WALL_SEC - 10.0)
                ):
                    from .style_coach import deliver_nsfw_spark_voice
                    _sv_t0 = time.monotonic()
                    _sv_res: dict[str, Any] = {"ok": False, "text": "", "model": "", "error": ""}
                    _sv_accepted = False
                    try:
                        _sv_res = await deliver_nsfw_spark_voice(
                            self.llm,
                            chat_id=ts.chat_id,
                            chat_title=str(ts.chat.get("title") or ts.chat_id),
                            sender_name=ts.sender_name,
                            trigger_text=ts.trigger_text,
                            recent_msgs=ts.recent,
                            terra_draft=draft_text,
                            affect_anchor=_eff_affect.anchor,
                            preferred_model=ts._sc_chat_override,
                            allow_nsfw=True,
                            allow_burst=(int(ts.chat.get("max_burst_override") or 0) != 1),
                            is_dm=ts.is_dm,
                            is_owner=ts.eff_is_owner,
                            owner_id=int(self.settings.owner_id or 0),
                            reply_to_msg_id=int(ts.reply_to_id or 0),
                            extra_reply_targets=ts.extra_reply_targets,
                            timeout=11.0,
                        )
                        _sv_txt = str(_sv_res.get("text") or "").strip()
                        if _sv_res.get("ok") and _sv_txt and not self._text_integrity_issue(_sv_txt, ts.trigger_text):
                            # Preserve inline [sticker:...]/[gif:...]/[react:...] tags Terra added if voice didn't include them
                            _inline_tags = re.findall(r"\[(?:sticker|gif|react(?:\s+#\d+)?)\s*:[^\]]+\]", draft_text, re.I)
                            for _tg in _inline_tags:
                                if _tg not in _sv_txt:
                                    _sv_txt = f"{_sv_txt} {_tg}".strip()
                            draft_text = _sv_txt
                            _sv_accepted = True
                    except Exception as _sv_e:
                        log.debug("NSFW spark voice pass skipped: %s", _sv_e)
                    emit_event(
                        "nsfw_spark_voice",
                        chat_id=ts.chat_id,
                        user_id=ts.sender_id,
                        msg_id=ts.msg_id,
                        turn_id=ts.turn_id,
                        ms=int((time.monotonic() - _sv_t0) * 1000),
                        ok=_sv_accepted,
                        echo_info=False,
                        data={
                            "model": str(_sv_res.get("model") or ""),
                            "accepted": _sv_accepted,
                            "error": str(_sv_res.get("error") or "")[:120],
                        },
                    )
                # GLM sees everything the tools found and directs the wording; Terra writes it once more.
                if (
                    ts._sc_enabled and ts._is_slavik_persona and ts._sc_mode != "consult_only" and draft_text
                    and ts.trigger_kind != "bot_callback_prompt"
                    and (time.monotonic() - turn_t0) < (MAX_TURN_WALL_SEC - 14.0)
                    and not should_skip_post_tool_style(draft_text, ts.tool_names)
                    and str(await self.db.get_setting("style_post_tool_enabled", "0") or "0").strip() == "1"
                ):
                    _pt0 = time.monotonic()
                    _pt: dict[str, Any] = {"decision": "keep", "draft": draft_text}
                    try:
                        _pt = await edit_draft(
                            self.llm, chat_id=ts.chat_id, chat_title=str(ts.chat.get("title") or ts.chat_id),
                            sender_name=ts.sender_name, trigger_text=ts.trigger_text, recent_msgs=ts.recent,
                            tool_evidence=[f"{s['tool']}: {s['out']}" for s in ts.trace_steps
                                           if s.get("out") and s.get("tool") not in ("chat_update", "delivery_target")],
                            gpt_draft=draft_text, affect_card=_eff_affect.coach, model=ts._sc_mdl, intensity=ts._sc_int, custom_prompt=ts._sc_prm,
                            allow_nsfw=bool(ts.chat.get("allow_nsfw", 0)), is_owner=ts.eff_is_owner,
                            is_dm=ts.is_dm,
                            owner_id=int(self.settings.owner_id or 0), timeout=9.0,
                        )
                        if _pt["decision"] == "rewrite":
                            res_pol = await self.llm.chat_complete(
                                [*ts.messages, {"role": "assistant", "content": draft_text},
                                 {"role": "user", "content": format_post_tool_director_note(_pt["suggestion"], intensity=ts._sc_int)}],
                                model=ts.model, tools=None, temperature=ts.temp, reasoning_effort="low",
                                max_tokens=3072, session_key=f"chat_{ts.chat_id}", allow_empty=False,
                            )
                            ts.tctx.ledger.record_llm_step(ts.static_sys, None, res_pol)
                            ts.total_pt += int(res_pol.get("prompt_tokens") or 0)
                            ts.total_cat += int(res_pol.get("cached_tokens") or 0)
                            ts.total_ct += int(res_pol.get("completion_tokens") or 0)
                            ts.total_rt += int(res_pol.get("reasoning_tokens") or 0)
                            ts.total_ms += int(res_pol.get("latency_ms") or 0)
                            ts.llm_rounds += 1
                            pol_txt = (res_pol.get("content") or "").strip()
                            _pt["accepted"] = bool(polish_keeps_answer(draft_text, pol_txt)
                                                   and not self._text_integrity_issue(pol_txt, ts.trigger_text))
                            if _pt["accepted"]:
                                draft_text, res = pol_txt, res_pol
                    except Exception as _pt_e:
                        log.debug("Closing style pass skipped: %s", _pt_e)
                    flight.record("style.edit", dict(original=_pt["draft"], **_pt))
                    emit_event(
                        "style_coach_post_tool", chat_id=ts.chat_id, user_id=ts.sender_id, msg_id=ts.msg_id, turn_id=ts.turn_id,
                        ms=int((time.monotonic() - _pt0) * 1000), echo_info=False,
                        data={"decision": _pt["decision"], "accepted": _pt.get("accepted"), "tools": ts.tool_names[-8:],
                              "hint_preview": str(_pt.get("suggestion") or "")[:900]},
                    )
                flight.record("answer.choice", dict(
                    silent=draft_text.strip() == "[SILENT]", length=len(draft_text),
                    queued=any(o.status == "queued" for o in ts.tctx.ledger.outcomes),
                    progress=bool(ts.tctx.progress_sent_in_turn),
                    sent_ids=list(ts.tctx.sent_msg_ids_in_turn)))
                ts.final_text = draft_text
                ts.trace_steps.append({
                    "step": step + 1, "tool": "final_answer", "ms": res["latency_ms"],
                    "ok": bool(ts.final_text or ts.tctx.sent_media_in_turn or ts.tctx.sent_texts_in_turn), "out_len": len(ts.final_text),
                    "pt": int(res.get("prompt_tokens") or 0),
                    "cat": int(res.get("cached_tokens") or 0),
                    "ct": int(res.get("completion_tokens") or 0),
                    "rt": int(res.get("reasoning_tokens") or 0),
                })
                break

            calls = await main_loop.run_tools(step, res, main_hooks)
            ts.total_tools_ms = main_loop.result.tools_ms
            for call in calls:
                fn = call.name
                out_s = call.display
                raw_s = call.raw
                tc_ok = call.ok
                duplicate = _is_duplicate(call)
                if duplicate:
                    consec_dups += 1
                else:
                    consec_dups = 0
                ts.tool_names.append(fn)
                if tc_ok:
                    ts.ok_tool_names.add(fn)
                else:
                    ts.tool_errors_count += 1
                if duplicate:
                    ts.duplicate_tool_calls += 1
                # turn_traces feeds chat-wide recent actions and recall(my_trace).
                # Keep work payloads in the scoped store and the current turn only.
                private_trace = fn == "work_plan" or any(
                    rpc.get("method") in BATCH_METHODS for rpc in call.effects.get("sub_rpc_ledger", ())
                )
                if fn == "get_tool_result":
                    handle = str(call.args.get("handle") or call.args.get("ref_key") or "")
                    private_trace |= handle in work_handles
                if private_trace and call.handle:
                    work_handles.add(call.handle)
                if fn == "python_repl":
                    _record_python_run(ts, call)
                clean_out_tr = re.sub(r"⟦[^⟧]*⟧\s*", "", out_s or "").replace("\n", " ").strip()[:350]
                ts.trace_steps.append({
                    "step": step + 1,
                    "tool": fn,
                    "args": "" if private_trace else str(call.raw_args)[:600],
                    "args_obj": call.args if not private_trace and isinstance(call.args, dict) else {},
                    "out": "" if private_trace else clean_out_tr,
                    "ms": call.ms,
                    "ok": tc_ok,
                    "status": call.status,
                    "dup": duplicate,
                    "parallel_batch": call.parallel,
                    "skill_shown": call.effects.get("skill_shown", []),
                    "skill_applied": (call.effects.get("skill_version_ids", [])
                                      if tc_ok and fn != "manage_operational_skill"
                                      and call.effects.get("applied_parameters") else []),
                    "sent_ids": call.extra.get("sent_ids", []),
                    "operation_id": call.id,
                    "default_destination": call.extra.get("destination"),
                    "out_len": len(out_s),
                    "round_pt": int(res.get("prompt_tokens") or 0),
                    "round_ct": int(res.get("completion_tokens") or 0),
                })
                store_full = raw_s if len(raw_s) >= len(out_s) else out_s
                if call.handle:
                    flight.record("tool_result", dict(handle=call.handle, tool=fn, length=len(store_full)))
            # v4.9+: No robotic auto_heartbeat — Slavik writes live chat_update himself in his own voice.
        self.diag.record_ok()
    except Exception as e:
        ts.err_txt = str(e)[:300]
        log.warning("Reply generation failed chat=%s: %s", ts.chat_id, e)
        await self.diag.record_llm_error(ts.err_txt, alert_fn=self._send_owner_alert)
    finally:
        ts.turn.close()
        if ts._helium_advisor_task is not None and not ts._helium_advisor_task.done() and not ts.tctx.advisor_handed_off:
            ts._helium_advisor_task.cancel()
            try:
                await ts._helium_advisor_task
            except BaseException:
                pass
        if ts._sc_bg_task is not None:
            if not ts._sc_bg_task.done():
                ts._sc_bg_task.cancel()
            try:
                ts.style_coach_res = await ts._sc_bg_task
            except asyncio.CancelledError:
                _late_ms = int((time.monotonic() - ts._sc_started_t0) * 1000) if ts._sc_started_t0 > 0 else 0
                ts.style_coach_res = {
                    "ok": False,
                    "error_kind": "late_cancelled",
                    "latency_ms": _late_ms,
                    "model": ts._sc_mdl,
                    "intensity": ts._sc_int,
                }
            except Exception as exc:
                _err_ms = int((time.monotonic() - ts._sc_started_t0) * 1000) if ts._sc_started_t0 > 0 else 0
                ts.style_coach_res = {
                    "ok": False,
                    "error_kind": "error",
                    "error": type(exc).__name__,
                    "latency_ms": _err_ms,
                }
        ts._sc_generated = bool(ts.style_coach_res.get("ok") and ts.style_coach_res.get("hint"))
        _sc_kind = str(ts.style_coach_res.get("error_kind") or "")
        if _sc_kind in ("ok", "skip_coach", "empty_hint"):
            self._on_helper_state("director", True)
        elif _sc_kind in ("rate_limit_429", "http_error", "timeout", "error"):
            self._on_helper_state("director", False, str(ts.style_coach_res.get("error") or ""))
        if ts._sc_bg_task is not None or ts.style_coach_res.get("error_kind"):
            skipped = bool(ts.style_coach_res.get("skipped"))
            missed = ts._sc_generated and not ts._sc_delivery_stage
            emit_event(
                "style_coach", chat_id=ts.chat_id, user_id=ts.sender_id, msg_id=ts.msg_id, turn_id=ts.turn_id,
                ms=int(ts.style_coach_res.get("latency_ms") or 0), ok=bool(ts._sc_delivery_stage or skipped),
                echo_info=False, data={
                    "model": ts.style_coach_res.get("model") or ts._sc_mdl,
                    "requested_model": ts._sc_mdl,
                    "fallback_used": bool(ts.style_coach_res.get("fallback_used", False)),
                    "primary_error": str(ts.style_coach_res.get("primary_error") or "")[:140],
                    "intensity": ts.style_coach_res.get("intensity") or ts._sc_int,
                    "error": ts.style_coach_res.get("error") or ("missed_step1_window" if missed else ""),
                    "error_kind": "missed_step1" if missed else ts.style_coach_res.get("error_kind", ""),
                    "skipped": skipped, "generated": ts._sc_generated, "delivered": bool(ts._sc_delivery_stage),
                    "delivery_stage": ts._sc_delivery_stage or ("stale_after_action" if ts.style_coach_res.get("stale") else
                        "finished_after_step1" if missed else ("step1_skip" if skipped else "failed")),
                    "context_chars": ts._sc_ctx_chars, "profile": "peak8",
                    "hint_preview": str(ts.style_coach_res.get("hint") or "")[:1200],
                },
            )

    if ts.tctx.turn_album is not None:
        # Turn is over: no more pictures will join, the album leaves as soon as its arts are ready.
        self._spawn_bg(ts.tctx.turn_album.seal())
