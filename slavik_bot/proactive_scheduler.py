"""Proactive agenda runner, Memory/Life Phase-5 initiative & idle-gated daily sleep/dream scheduler.

Extracted cleanly from `tg_client.py` to preserve modularity and Constitution monolith budgets while
keeping 100% behavioral parity via thin delegate methods on `SlavikTelegramBot`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from telethon.errors import ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError

from .time_parser import compute_next_recurrence
from .memory_engine.associations import extract_focus_terms
from .memory_engine.dream import run_chat_dream
from .persona import DEFAULT_PERSONAS, build_static_system_prompt, is_slavik_family_persona, self_core_for
from .memory import format_history_lines
from .telemetry import emit_event
from .tools import TOOL_SCHEMAS, ToolContext, ToolExecutor

log = logging.getLogger("slavik.proactive")

TZ_LOCAL = timezone(timedelta(hours=5))
AGENDA_STALE_SEC = 18 * 3600.0
PROACTIVE_MIN_GAP_SEC = 4 * 3600.0
_ECHO_PREFIX_RE = re.compile(r"^\s*\[?\s*(?:славик|slavik|ассистент|бот)\s*\]?\s*:\s*", re.I)


def _in_active_hours(active_hours: str) -> bool:
    s = (active_hours or "").strip()
    if not s or "-" not in s:
        return True
    try:
        a, b = s.split("-", 1)
        h1, m1 = [int(x) for x in a.strip().split(":")]
        h2, m2 = [int(x) for x in b.strip().split(":")]
        now = datetime.now(TZ_LOCAL)
        cur = now.hour * 60 + now.minute
        s1, s2 = h1 * 60 + m1, h2 * 60 + m2
        return (s1 <= cur <= s2) if s1 <= s2 else (cur >= s1 or cur <= s2)
    except Exception:
        return True


async def run_idle_sleep_scheduler(bot: Any) -> None:
    """v9.6 Idle-Gated Daily Sleep Cycle: runs System-2 consolidation and nightly Dream ONLY when no
    live turns have been active for >=90s, eliminating live-turn SQLite/CliProxy contention."""
    while True:
        try:
            await asyncio.sleep(45.0)
            if bot._active_turns_count > 0:
                continue
            if (time.monotonic() - bot._last_turn_activity_ts) < 90.0:
                continue
            _last_st_ts = getattr(bot, "_last_sticker_sync_ts", None)
            if bot.client and bot.authorized and (_last_st_ts is None or (time.monotonic() - float(_last_st_ts)) > 21600.0):
                bot._last_sticker_sync_ts = time.monotonic()
                try:
                    await bot.sync_account_stickers(describe_with_vision=True)
                except Exception as st_e:
                    log.debug("Idle sync_account_stickers skipped: %s", st_e)
            from .marinara_craft import logical_day_key, run_card_evolution_auditor, update_chat_day_week_arcs
            today_s = logical_day_key(rollover_hour=4)
            candidates = [0] + sorted(bot._pending_sleep_chats)
            for _sc in candidates:
                if bot._active_turns_count > 0:
                    break
                if bot._sleep_days_mem.get(_sc) == today_s:
                    bot._pending_sleep_chats.discard(_sc)
                    continue
                _db_key = f"sleep_done_{_sc}"
                _persisted = await bot.db.get_setting(_db_key, "")
                if _persisted == today_s:
                    bot._sleep_days_mem[_sc] = today_s
                    bot._pending_sleep_chats.discard(_sc)
                    continue
                try:
                    await bot.memory.consolidate_experiences(_sc)
                    if _sc != 0:
                        await bot.memory_engine.consolidate_chat_system2(_sc)
                    else:
                        await bot.memory_engine.recompute_chat_federation(
                            bot_self_id=int(getattr(bot.me, "id", 0) or 0)
                        )
                    await bot.db.set_setting(_db_key, today_s)
                    bot._sleep_days_mem[_sc] = today_s
                    bot._pending_sleep_chats.discard(_sc)
                except Exception as se:
                    log.warning("Idle daily sleep cycle failed scope=%s: %s", _sc, se)
            # Idle-only quality & learning loops (strictly gated on Embro's switches in DB):
            # 1) Nightly art review -> live art_lessons (only when art_lessons_enabled=1, once/day)
            if bot._active_turns_count == 0:
                try:
                    from .art_lessons import nightly_art_review
                    al_res = await nightly_art_review(bot.db, bot.llm)
                    if al_res.get("ok") and not al_res.get("skipped") and int(al_res.get("added") or 0) > 0:
                        log.info("Nightly art review completed: arts=%s added=%s", al_res.get("arts"), al_res.get("added"))
                except Exception as ale:
                    log.debug("Nightly art review skipped: %s", ale)
            # 1b (v35.9): Idle-only Background Sticker Pack Harvester (at most 1 pack per idle tick, <=3/day)
            if bot._active_turns_count == 0 and bot.client and bot.authorized:
                try:
                    from .sticker_gif_engine import harvest_discovered_sticker_packs
                    hv_res = await harvest_discovered_sticker_packs(
                        bot.client,
                        bot.db,
                        bot.llm,
                        bot.settings,
                        vec_mem=bot.vec_mem,
                        max_packs_per_tick=1,
                        max_packs_per_day=3,
                        max_stickers_per_pack=60,
                        is_busy=lambda: int(getattr(bot, "_active_turns_count", 0) or 0) > 0,
                    )
                    if hv_res.get("packs_synced"):
                        log.info(
                            "Idle StickerPackHarvester synced %d pack(s), +%d stickers",
                            hv_res.get("packs_synced", 0), hv_res.get("stickers_added", 0),
                        )
                except Exception as hve:
                    log.debug("Idle StickerPackHarvester skipped: %s", hve)
            # 1c (v35.9): Idle-only Passive Chat Observer (at most 1 active chat per idle tick, <=24/day global)
            if bot._active_turns_count == 0:
                try:
                    from .memory_engine.bg_observer import run_passive_chat_observer
                    all_chats_obs = await bot.db.list_chats()
                    if all_chats_obs:
                        _obs_start = int(getattr(bot, "_bg_obs_next", 0) or 0) % len(all_chats_obs)
                        ordered_obs = all_chats_obs[_obs_start:] + all_chats_obs[:_obs_start]
                        for pos_o, ch_o in enumerate(ordered_obs):
                            bot._bg_obs_next = _obs_start + pos_o + 1
                            if bot._active_turns_count > 0:
                                break
                            cid_o = int(ch_o["chat_id"])
                            if not int(ch_o.get("enabled") or 0):
                                continue
                            try:
                                obs_res = await run_passive_chat_observer(
                                    bot.db, bot.memory_engine, bot.llm, cid_o
                                )
                                if obs_res.get("ok") and not obs_res.get("skipped"):
                                    log.info(
                                        "Idle PassiveChatObserver chat=%s applied=%s",
                                        cid_o, obs_res.get("applied"),
                                    )
                                    break
                            except Exception as obse:
                                log.debug("Idle PassiveChatObserver failed chat=%s: %s", cid_o, obse)
                except Exception as obs_loop_e:
                    log.debug("Idle PassiveChatObserver scan skipped: %s", obs_loop_e)
            # 2) «Послевкусие» (afterthought) strictly for enabled chats with afterthought_enabled=1 (at most 1 chat per idle tick)
            try:
                from .memory_engine.afterthought import run_chat_afterthought
                all_chats_af = await bot.db.list_chats()
                for ch_af in all_chats_af:
                    if bot._active_turns_count > 0:
                        break
                    cid_af = int(ch_af["chat_id"])
                    if not int(ch_af.get("enabled") or 0) or not int(ch_af.get("afterthought_enabled") or 0):
                        continue
                    try:
                        af_res = await run_chat_afterthought(bot.db, bot.memory_engine, bot.llm, cid_af)
                        if af_res.get("ok") and not af_res.get("skipped"):
                            log.info("Idle afterthought completed chat=%s applied=%s", cid_af, af_res.get("applied"))
                            break
                    except Exception as afe:
                        log.debug("Idle afterthought failed chat=%s: %s", cid_af, afe)
            except Exception as af_loop_e:
                log.debug("Idle afterthought scan skipped: %s", af_loop_e)
            # Phase 3: Nightly «Сон» strictly for enabled chats with dream_enabled=1 (once/day, idle-only)
            try:
                all_chats = await bot.db.list_chats()
                for ch_d in all_chats:
                    if bot._active_turns_count > 0:
                        break
                    cid_d = int(ch_d["chat_id"])
                    if not int(ch_d.get("enabled") or 0) or not int(ch_d.get("dream_enabled") or 0):
                        continue
                    if await bot.db.get_setting(f"dream_done_{cid_d}", "") == today_s:
                        continue
                    try:
                        d_res = await run_chat_dream(bot.db, bot.memory_engine, bot.llm, cid_d)
                        if d_res.get("ok") and not d_res.get("skipped"):
                            log.info(
                                "Nightly dream completed chat=%s cost=$%.5f applied=%s",
                                cid_d, float(d_res.get("cost_usd") or 0.0), d_res.get("applied"),
                            )
                    except Exception as de:
                        log.warning("Nightly dream failed chat=%s: %s", cid_d, de)
            except Exception as d_loop_e:
                log.debug("Nightly dream scan skipped: %s", d_loop_e)
            # Phase 3b (v35.4 Marinara): Two-layer Day -> Week arcs (4 AM rollover + key_details) & Card Evolution Auditor
            try:
                all_chats_dw = await bot.db.list_chats()
                aux_dw = str(await bot.db.get_setting("aux_model", bot.settings.default_aux_model) or bot.settings.default_aux_model)
                for ch_dw in all_chats_dw:
                    if bot._active_turns_count > 0:
                        break
                    cid_dw = int(ch_dw["chat_id"])
                    if not int(ch_dw.get("enabled") or 0):
                        continue
                    if await bot.db.get_setting(f"day_week_done_{cid_dw}", "") == today_s:
                        continue
                    try:
                        dw_res = await update_chat_day_week_arcs(
                            bot.db, bot.llm, cid_dw, aux_model=aux_dw, rollover_hour=4
                        )
                        await bot.db.set_setting(f"day_week_done_{cid_dw}", today_s)
                        if dw_res.get("new_days") or dw_res.get("new_weeks"):
                            log.info("Idle day->week arcs updated chat=%s res=%s", cid_dw, dw_res)
                        break  # at most 1 chat per idle tick
                    except Exception as dwe:
                        log.warning("Idle day->week arcs failed chat=%s: %s", cid_dw, dwe)
                if bot._active_turns_count == 0 and await bot.db.get_setting("evolution_audit_done", "") != today_s:
                    try:
                        ev_res = await run_card_evolution_auditor(bot.db, bot.llm, aux_model=aux_dw)
                        await bot.db.set_setting("evolution_audit_done", today_s)
                        if ev_res.get("added"):
                            log.info("Card evolution auditor queued %s proposal(s) for Embro", ev_res.get("added"))
                    except Exception as eve:
                        log.warning("Card evolution auditor skipped: %s", eve)
            except Exception as dw_loop_e:
                log.debug("Idle Marinara sleep pass skipped: %s", dw_loop_e)
            # v13.4: Idle-gated periodic Live-Status refresh (every 72h or >=10 new channel/admin posts after 12h)
            # and Active Curiosity external research pass (every 48h max per enabled chat)
            try:
                from .chat_learner import run_chat_curiosity_pass, study_chat_domain
                now_kb = time.time()
                all_chats_kb = await bot.db.list_chats()
                if all_chats_kb:
                    start = getattr(bot, "_kb_next", 0) % len(all_chats_kb)
                    all_chats_kb = all_chats_kb[start:] + all_chats_kb[:start]
                for pos, ch_kb in enumerate(all_chats_kb):
                    bot._kb_next = start + pos + 1
                    if bot._active_turns_count > 0:
                        break
                    cid_kb = int(ch_kb["chat_id"])
                    if not int(ch_kb.get("enabled") or 0) or cid_kb > 0:
                        continue
                    try:
                        meta_kb = json.loads(await bot.db.get_setting(f"chat_study_meta_{cid_kb}", "{}") or "{}")
                        if not isinstance(meta_kb, dict):
                            meta_kb = {}
                    except Exception:
                        meta_kb = {}
                    last_live = float(meta_kb.get("last_live_refresh_at") or meta_kb.get("last_studied_at") or 0.0)
                    last_mid = int(meta_kb.get("last_msg_id") or 0)
                    need_live = (now_kb - last_live) >= (72 * 3600.0)
                    if not need_live and (now_kb - last_live) >= (12 * 3600.0) and last_mid > 0:
                        try:
                            cur_nc = await bot.db.ro_conn.execute(
                                "SELECT COUNT(*) FROM messages WHERE chat_id = ? AND sender_id < 0 AND msg_id > ?",
                                (cid_kb, last_mid),
                            )
                            new_ch_posts = int((await cur_nc.fetchone())[0] or 0)
                            if new_ch_posts >= 10:
                                need_live = True
                        except Exception:
                            pass
                    if need_live:
                        try:
                            lr = await study_chat_domain(
                                bot.db,
                                bot.memory_engine,
                                bot.llm,
                                cid_kb,
                                mode="refresh_live",
                                tg_client=getattr(bot, "client", None),
                                vec_mem=getattr(bot, "vec_mem", None),
                            )
                            if lr.get("ok") and not lr.get("skipped"):
                                log.info("Idle live-status refresh chat=%s applied=%s", cid_kb, lr.get("applied"))
                        except Exception as lre:
                            log.debug("Idle live-status refresh failed chat=%s: %s", cid_kb, lre)
                        break  # at most 1 chat study per idle tick to keep background footprint light

                    try:
                        cmeta = json.loads(await bot.db.get_setting(f"chat_curiosity_meta_{cid_kb}", "{}") or "{}")
                        if not isinstance(cmeta, dict):
                            cmeta = {}
                    except Exception:
                        cmeta = {}
                    last_cur = float(cmeta.get("last_run_at") or 0.0)
                    last_harv = float(cmeta.get("last_harvest_at") or last_cur or 0.0)
                    if (now_kb - last_cur) >= (36 * 3600.0):
                        try:
                            cr_res = await run_chat_curiosity_pass(
                                bot.db,
                                bot.memory_engine,
                                bot.llm,
                                cid_kb,
                                settings=getattr(bot, "settings", None),
                                vec_mem=getattr(bot, "vec_mem", None),
                                max_queries=2,
                            )
                            if cr_res.get("ok") and cr_res.get("learned"):
                                log.info("Idle curiosity learned chat=%s items=%s", cid_kb, cr_res.get("learned"))
                        except Exception as cre:
                            log.debug("Idle curiosity pass failed chat=%s: %s", cid_kb, cre)
                        break  # at most 1 curiosity pass per idle tick
                    elif (now_kb - last_harv) >= (12 * 3600.0):
                        try:
                            from .solution_kb import harvest_chat_solutions
                            recent_for_harv = await bot.db.get_recent_messages(cid_kb, limit=45)
                            latest = max((int(r["msg_id"]) for r in recent_for_harv), default=0)
                            if len(recent_for_harv) >= 6 and latest > int(cmeta.get("harvest_msg_id") or 0):
                                aux_h = (
                                    str(ch_kb.get("aux_model_override") or "").strip()
                                    or str(await bot.db.get_setting("aux_model", bot.settings.default_aux_model) or "").strip()
                                    or bot.settings.default_aux_model
                                )
                                hr_res = await harvest_chat_solutions(
                                    bot.db,
                                    bot.llm,
                                    chat_id=cid_kb,
                                    recent_msgs=recent_for_harv,
                                    aux_model=aux_h,
                                )
                                cmeta["harvest_msg_id"] = latest
                                if hr_res.get("added") or hr_res.get("outdated") or hr_res.get("confirmed"):
                                    log.info("Idle solution harvest chat=%s res=%s", cid_kb, hr_res)
                            cmeta["last_harvest_at"] = now_kb
                            await bot.db.set_setting(f"chat_curiosity_meta_{cid_kb}", json.dumps(cmeta, ensure_ascii=False))
                        except Exception as hre:
                            log.debug("Idle solution harvest failed chat=%s: %s", cid_kb, hre)
                        break  # at most 1 harvest pass per idle tick
            except Exception as kb_loop_e:
                log.debug("Idle KB maintenance skipped: %s", kb_loop_e)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.debug("Idle sleep scheduler error: %s", e)


async def run_proactive_agenda_turn(
    bot: Any,
    chat: dict[str, Any],
    item: dict[str, Any],
    *,
    is_explicit: bool,
) -> tuple[str, bool]:
    """Run a full Slavik-voiced, memory-aware, tool-capable turn for reminders & proactive initiatives."""
    from .llm import ihkdev_safety_scope

    cid = int(chat["chat_id"])
    with ihkdev_safety_scope(allow_nsfw=bool(chat.get("allow_nsfw", 0)), chat_id=cid):
        return await _run_proactive_agenda_turn_scoped(bot, chat, item, is_explicit=is_explicit)


async def _run_proactive_agenda_turn_scoped(
    bot: Any,
    chat: dict[str, Any],
    item: dict[str, Any],
    *,
    is_explicit: bool,
) -> tuple[str, bool]:
    cid = int(chat["chat_id"])
    tid = int(item.get("thread_id") or 0)
    about = str(item.get("about") or "").strip()
    target = str(item.get("target_user") or "чат").strip()
    is_dm = cid > 0
    mdl = chat.get("model_override") or await bot.db.get_setting("chat_model", bot.settings.default_chat_model)
    persona = await bot.db.get_persona(chat.get("persona_id") or "slavik") or DEFAULT_PERSONAS[0]
    allow_stickers = bool(chat.get("allow_stickers", 1))
    if allow_stickers:
        try:
            stickers = await bot.db.list_stickers(approved_only=True, chat_id=cid)
        except TypeError:
            stickers = await bot.db.list_stickers(approved_only=True)
    else:
        stickers = []
    recent = await bot.db.get_recent_messages(cid, limit=18, thread_id=(tid or None))
    summary_row = await bot.db.get_summary(cid)
    dl = bot.living.get_cached_daily_life() if hasattr(bot, "living") else {}
    dl_hint = bot.living.format_daily_life_hint(dl) if (dl and (dl.get("blocks") or dl.get("topics"))) else ""
    s1_dyn = ""
    stable_world = ""
    if getattr(bot, "memory_engine", None) is not None:
        try:
            s1 = await bot.memory_engine.recall_system1(
                chat_id=cid,
                query=about or target,
                sender_id=0,
                thread_id=tid,
                owner_id=int(bot.settings.owner_id or 0),
            )
            s1_dyn = s1.rendered_dynamic_block or ""
            stable_world = s1.stable_world_block or ""
        except Exception:
            pass
    if is_slavik_family_persona(persona):
        core = self_core_for(bot.db)
        stable_world = (core + "\n\n" + stable_world) if stable_world.strip() else core
    static_sys = build_static_system_prompt(persona=persona, chat=chat, stickers=stickers)
    hist_lines = format_history_lines(recent, char_budget=6000, owner_id=int(bot.settings.owner_id or 0))
    ctx_parts: list[str] = []
    if stable_world.strip():
        ctx_parts.append(stable_world.strip())
    if summary_row.get("rolling_summary"):
        ctx_parts.append("### ПАМЯТЬ ЧАТА\n" + str(summary_row["rolling_summary"])[:900])
    try:
        from .marinara_craft import format_day_week_memory_block
        dw_blk = await format_day_week_memory_block(bot.db, cid)
        if dw_blk:
            ctx_parts.append(dw_blk)
    except Exception:
        pass
    if s1_dyn.strip():
        ctx_parts.append(s1_dyn.strip()[:1400])
    if dl_hint.strip():
        ctx_parts.append("### ТВОЙ НАСТРОЙ ДНЯ\n" + dl_hint.strip()[:600])

    # v11.1 P1-3: Give the model the FULL original episode/loop (author, action, reaction, unresolved_note)
    # alongside subsequent chat messages so it accurately judges whether the topic/promise is truly closed!
    src_ev_id = int(item.get("source_event_id") or 0)
    src_lp_id = int(item.get("source_loop_id") or 0)
    src_evidence_lines: list[str] = []
    if src_ev_id > 0 and getattr(bot, "memory_engine", None) is not None and hasattr(bot.memory_engine, "get_relationship_event"):
        try:
            ev_row = await bot.memory_engine.get_relationship_event(cid, src_ev_id)
            if ev_row:
                ev_mid = int(ev_row.get("msg_id") or 0)
                mid_s = f" #{ev_mid}" if ev_mid > 0 else ""
                src_evidence_lines.append(f"• Автор / адресат: {target} (user_id={int(ev_row.get('user_id') or 0)}){mid_s}")
                if ev_row.get("summary"):
                    src_evidence_lines.append(f"• Исходный эпизод: {str(ev_row['summary'])[:240]}")
                if ev_row.get("slavik_action"):
                    src_evidence_lines.append(f"• Действие Славика: {str(ev_row['slavik_action'])[:200]}")
                if ev_row.get("human_reaction"):
                    src_evidence_lines.append(f"• Реакция собеседника: {str(ev_row['human_reaction'])[:200]}")
                if ev_row.get("unresolved_note"):
                    src_evidence_lines.append(f"• Незакрытое обещание: {str(ev_row['unresolved_note'])[:220]}")
        except Exception:
            pass
    elif src_lp_id > 0 and getattr(bot, "memory_engine", None) is not None and hasattr(bot.memory_engine, "ro_conn"):
        try:
            cur_lp = await bot.memory_engine.ro_conn.execute(
                """SELECT m.id, m.statement, m.subject_user_id,
                          (SELECT e.msg_id FROM memory_evidence e
                           WHERE e.item_version_id = m.id AND e.msg_id > 0 ORDER BY e.id LIMIT 1) AS source_msg_id
                   FROM memory_items m WHERE m.scope_chat_id = ? AND m.id = ? LIMIT 1""",
                (cid, src_lp_id),
            )
            lp_row = await cur_lp.fetchone()
            if lp_row:
                lp_d = dict(lp_row)
                lp_mid = int(lp_d.get("source_msg_id") or 0)
                mid_s = f" #{lp_mid}" if lp_mid > 0 else ""
                src_evidence_lines.append(f"• Автор / адресат: {target} (user_id={int(lp_d.get('subject_user_id') or 0)}){mid_s}")
                src_evidence_lines.append(f"• Открытая тема (open_loop M-{src_lp_id}): {str(lp_d.get('statement') or '')[:240]}")
        except Exception as lp_e:
            log.warning("open_loop M-%s context unavailable: %s", src_lp_id, lp_e)
    if src_evidence_lines:
        ctx_parts.append("### ИСХОДНЫЙ ЭПИЗОД И АВТОР\n" + "\n".join(src_evidence_lines))

    if hist_lines:
        ctx_parts.append("### ПОСЛЕДНИЕ СООБЩЕНИЯ ЧАТА\n" + "\n".join(hist_lines[-14:]))
    if is_explicit:
        task_note = (
            f"Наступило время запланированного напоминания для {target}: «{about}». "
            "СНАЧАЛА проверь блок `ПОСЛЕДНИЕ СООБЩЕНИЯ ЧАТА`: если это напоминание или отложенный заказ "
            "УЖЕ выполнен/запущен только что в чате — ответь строго `[SILENT]`, не дублируй! "
            "НИКОГДА не копируй в чат сырые служебные пометки или внутренние TODO-подсказки из текста напоминания "
            "(например «нужно найти референс...», «проверить дубликат...») — это твоя внутренняя инструкция, а не текст для людей. "
            "Если напоминание про отложенный арт/задачу и доступные инструменты позволяют выполнить его сейчас "
            "(например `find_chat_references` + `generate_art`) — сразу запусти выполнение, а не пиши пустое «напоминаю»! "
            "Если нужно просто позвать человека — явно обратись к нему по имени/`@username` (при указании времени всегда пиши часовой пояс UTC+5) "
            "живым голосом Славика."
        )
    else:
        task_note = (
            f"Ты сам решил проявить живую инициативу в чате (повод для {target}: «{about}»). "
            "СНАЧАЛА сравни блок `ИСХОДНЫЙ ЭПИЗОД И АВТОР` с последующими сообщениями в чате выше: "
            "если повод ТОЧНО закрыт, тема исчерпана или собеседник уже получил результат — ответь строго `[SILENT]`. "
            "ВНИМАНИЕ на отрицания: если человек написал «ещё не разобрался», «пока не получилось», «вопрос не закрыт» — "
            "тема НЕ закрыта, помощь/возврат всё ещё актуальны! "
            "Если повод живой — выйди естественно, как свой участник чата, без ассистентских приветствий и без «кстати, хочу напомнить». "
            "Можешь принести обещанный результат, спросить про событие, вспомнить историю, кинуть стикер (`send_sticker`) или мем (`media_vault`)."
        )
    ctx_parts.append(f"### ЗАДАЧА ВЫХОДА\n{task_note}")
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": static_sys},
        {"role": "user", "content": "\n\n".join(ctx_parts)},
    ]
    # Safe proactive tool subset strictly respecting chat permissions
    allowed_tool_names: set[str] = {
        "chat_search", "chat_read_context", "recall", "memory_open", "web_search",
        "chat_sql", "chat_analytics", "telegram_poll",
    }
    if allow_stickers:
        allowed_tool_names.update({"send_sticker", "media_vault"})
    if bool(chat.get("allow_art", 1)):
        allowed_tool_names.update({"generate_art", "find_chat_references", "chat_inspect_image"})
    if bool(chat.get("allow_sandbox", 1)) and not bool(chat.get("sandbox_owner_only", 0)):
        allowed_tool_names.add("python_repl")
    proactive_tools = [t for t in TOOL_SCHEMAS if (t.get("function") or {}).get("name") in allowed_tool_names]

    turn_id = f"ag_{uuid.uuid4().hex[:8]}"
    exp_sender_id = int(item.get("created_by") or 0) if is_explicit else 0
    tctx = ToolContext(
        client=bot.client,
        db=bot.db,
        llm=bot.llm,
        memory=bot.memory,
        quotas=bot.quotas,
        sender=bot.sender,
        art=bot.art,
        fish=bot.fish,
        sandbox=bot.sandbox,
        settings=bot.settings,
        chat=chat,
        chat_id=cid,
        msg_id=int(tid or 0),
        sender_id=exp_sender_id,
        sender_name=target,
        sender_username="",
        is_dm=is_dm,
        media_gate=bot.media_gate,
        vec_mem=bot.vec_mem,
        memory_engine=bot.memory_engine,
        ref_engine=bot.ref_engine,
        games=bot.games,
        skills_forge=bot.skills_forge,
        sticker_pack=bot.sticker_pack,
        stream_moments=getattr(bot, "stream_moments", None),
        owner_alert_fn=bot._send_owner_alert,
        on_write_forbidden=lambda exc: bot._handle_chat_access_error(cid, str(chat.get("title") or cid), exc),
        thread_id=tid,
        reply_to_id=None,
        trigger_text=about,
        persona=persona,
        turn_id=turn_id,
        trigger_kind="proactive",
        is_owner_verified=(is_explicit and exp_sender_id > 0 and exp_sender_id == int(bot.settings.owner_id or 0)),
    )
    executor = ToolExecutor(tctx)
    final_txt = ""
    t_start = time.monotonic()
    try:
        for step_p in range(4):
            last_p = (step_p == 3) or ((time.monotonic() - t_start) > 35.0)
            res = await asyncio.wait_for(
                bot.llm.chat_complete(
                    messages,
                    model=mdl,
                    tools=(None if last_p else proactive_tools),
                    tool_choice="auto",
                    temperature=float(persona.get("temperature") or 0.9),
                    reasoning_effort="none",
                    max_tokens=900,
                    session_key=f"agenda_{cid}",
                    allow_empty=bool(tctx.sent_media_in_turn or tctx.sent_texts_in_turn),
                ),
                timeout=25.0,
            )
            tcalls = res.get("tool_calls") or []
            if not tcalls or last_p:
                final_txt = _ECHO_PREFIX_RE.sub("", (res.get("content") or "").strip())
                break
            messages.append(res.get("raw_message") or {"role": "assistant", "content": res.get("content") or "", "tool_calls": tcalls})
            for tc in tcalls[:3]:
                fn = (tc.get("function") or {}).get("name", "")
                raw_a = (tc.get("function") or {}).get("arguments", "{}")
                try:
                    p_args = json.loads(raw_a) if isinstance(raw_a, str) and raw_a.strip() else (raw_a or {})
                    if not isinstance(p_args, dict):
                        p_args = {}
                except Exception:
                    p_args = {}
                if fn not in allowed_tool_names:
                    out_p = f"Инструмент {fn} недоступен в проактивном выходе."
                else:
                    try:
                        out_p, _, _ = await asyncio.wait_for(executor.execute_detailed(fn, p_args), timeout=20.0)
                    except Exception as te_p:
                        out_p = f"Ошибка {fn}: {str(te_p)[:140]}"
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": str(out_p)[:2000]})
    finally:
        # CRITICAL: Seal any TurnAlbum created by background `generate_art` so images actually deliver!
        if tctx.turn_album is not None:
            bot._spawn_bg(tctx.turn_album.seal())
    if re.fullmatch(r"\s*\[?\s*SILENT\s*\]?\s*\.?\s*", final_txt or "", flags=re.I):
        # Preserve deliberate `[SILENT]` opt-out (e.g. duplicate reminder already started in chat)
        return "[SILENT]", bool(tctx.sent_media_in_turn or tctx.sent_texts_in_turn or tctx.sent_voice_in_turn or tctx.turn_album is not None)
    sent_via_tools = bool(tctx.sent_media_in_turn or tctx.sent_texts_in_turn or tctx.sent_voice_in_turn or tctx.turn_album is not None)
    return bot._clean_final_text(final_txt), sent_via_tools


_GENERAL_CLOSURE_RE = re.compile(
    r"(?:вопрос\s+закрыт|тема\s+закрыта|уже\s+не\s+актуально|проехали|отбой)",
    re.I,
)
_TOPIC_RESOLVED_RE = re.compile(
    r"(?:вс[её]\s+решил[иа]?|разобрал(?:ся|ась|ись)|забей|починил[иа]?\s+уже|уже\s+починил[иа]?|уже\s+решил[иа]?|сам(?:а|и)?\s+сделал[иа]?)",
    re.I,
)
_NEGATION_IN_PREFIX_RE = re.compile(
    r"(?:^|[\s,;:.!?—-])(?:не|ни|без|вряд\s+ли|едва\s+ли)\b",
    re.I,
)
_CONTRASTIVE_SPLIT_RE = re.compile(r"(?:,\s*|\s+—\s+)(?:но|зато|однако|а\s+потом)\b", re.I)


def _is_topic_already_exhausted(recent_msgs: list[dict[str, Any]], candidate_text: str) -> bool:
    """Return True ONLY when recent messages contain an unambiguous, NON-NEGATED, non-question closure.

    Negations like «Я ещё не разобрался с переводом», «ещё не до конца разобрался», «вопрос пока не закрыт»,
    and questions like «ты уже разобрался с переводом?» MUST return False!
    """
    if not recent_msgs:
        return False
    cand_stems = set(extract_focus_terms(candidate_text or "", max_terms=16))
    tail_msgs = list(recent_msgs[-5:])
    for m in reversed(tail_msgs):
        txt = str(m.get("text") or "").strip()
        if not txt:
            continue
        tail_stems = set(extract_focus_terms(txt, max_terms=24))
        topic_overlaps = (not cand_stems) or bool(cand_stems & tail_stems)
        # Split sentences while retaining trailing punctuation so questions ("...?") are skipped
        for sent in re.findall(r"[^.!?\n;]+[.!?\n;]?", txt):
            s_clean = sent.strip()
            if not s_clean or s_clean.endswith("?"):
                continue
            # Split contrastive subclauses ("сначала не получалось, но потом разобрался")
            for sub in _CONTRASTIVE_SPLIT_RE.split(s_clean):
                sub_c = sub.strip()
                if not sub_c:
                    continue
                for is_general, rx in ((True, _GENERAL_CLOSURE_RE), (False, _TOPIC_RESOLVED_RE)):
                    for match in rx.finditer(sub_c):
                        prefix = sub_c[max(0, match.start() - 48) : match.start()]
                        if _NEGATION_IN_PREFIX_RE.search(prefix):
                            # Explicitly negated (e.g. «ещё не разобрался», «не до конца разобрался», «пока не закрыт») -> OPEN!
                            continue
                        if is_general or topic_overlaps:
                            return True
    return False


async def evaluate_proactive_candidate(
    bot: Any,
    chat: dict[str, Any],
    *,
    now: Optional[float] = None,
    allow_daily_spark: bool = True,
    min_quiet_sec: float = 3 * 3600.0,
    min_loop_age_sec: float = 12 * 3600.0,
    bypass_pacing: bool = False,
) -> Optional[dict[str, Any]]:
    """Inspect a single `allow_proactive=1` chat and return the highest-priority genuine proactive reason (or None).

    Priority order:
    1. `promised_return`: unresolved promise/commitment in `relationship_events.unresolved_note` (e.g. Slavik promised to come back with a result).
    2. `awaited_event`: ripe `open_loop` in `memory_items` (e.g. human was waiting for an exam/release/trip/important event).
    3. `daily_spark` (optional, only if `allow_daily_spark=True` and recent tail isn't exhausted): spontaneous LivingEngine topic.
    """
    cid = int(chat["chat_id"])
    cur_ts = float(now if now is not None else time.time())
    if (
        not int(chat.get("enabled") or 0)
        or not int(chat.get("allow_context_ai") or 0)
        or not int(chat.get("allow_proactive") or 0)
        or int(chat.get("strict_hard_limits") or 0)
    ):
        return None
    if hasattr(bot, "_is_write_blocked") and bot._is_write_blocked(cid):
        return None
    recent_i = await bot.db.get_recent_messages(cid, limit=6)
    if not recent_i:
        return None
    last_ts_i = float(recent_i[-1].get("ts") or 0.0)
    age_i = cur_ts - last_ts_i
    if age_i > 7 * 86400.0:
        return None
    # Marinara-style schedule-aware pacing & un-needy exponential backoff (`1x -> 2x -> 4x` + 0.34x lone reaction gate)
    from .marinara_craft import PROACTIVE_INTENT_HINTS, resolve_proactive_intent
    cur_h = datetime.fromtimestamp(cur_ts, TZ_LOCAL).hour
    blk_status, liv_plan = (
        bot.living.get_current_block_status(hour=cur_h)
        if hasattr(bot, "living") and hasattr(bot.living, "get_current_block_status")
        else ("online", {})
    )
    pacing = getattr(bot, "proactive_pacing", None)
    if pacing is not None:
        await pacing.sync_from_db(bot.db, cid)
    if pacing is not None and not bypass_pacing and not getattr(bot, "_bypass_proactive_pacing", False):
        allowed_p, p_reason = pacing.evaluate_gate(
            cid,
            block_status=blk_status,
            base_quiet_sec=float(min_quiet_sec),
            last_msg_ts=last_ts_i,
            now=cur_ts,
        )
        if not allowed_p:
            return None
    else:
        if age_i < float(min_quiet_sec):
            return None
    last_was_user = not bool(recent_i[-1].get("is_bot"))
    intent_id = resolve_proactive_intent(
        liv_plan,
        hour=cur_h,
        quiet_sec=age_i,
        had_unanswered_user_msg=last_was_user,
    )
    if pacing is not None and pacing.is_intent_on_cooldown(cid, intent_id, now=cur_ts):
        intent_id = "check_in"
    intent_hint = PROACTIVE_INTENT_HINTS.get(intent_id, "")

    # Priority 1: Slavik's own unresolved promise / pending return (`relationship_events.unresolved_note`)
    if getattr(bot, "memory_engine", None) is not None and hasattr(bot.memory_engine, "list_unresolved_relationship_notes"):
        try:
            unres = await bot.memory_engine.list_unresolved_relationship_notes(
                cid, min_age_sec=0.0, max_age_sec=7 * 86400.0, limit=3
            )
        except Exception:
            unres = []
        for ev in unres:
            ev_id = int(ev["id"])
            if hasattr(bot.db, "has_active_agenda_for_source") and await bot.db.has_active_agenda_for_source(cid, source_event_id=ev_id):
                continue
            note_u = str(ev.get("unresolved_note") or "").strip()[:180]
            if not note_u:
                continue
            if _is_topic_already_exhausted(recent_i, note_u):
                continue
            sub_u = int(ev.get("user_id") or 0)
            target_lbl = "чат"
            if sub_u > 0:
                pt_u = await bot.memory_engine.get_user_portrait(cid, sub_u)
                if pt_u and pt_u.get("display_name"):
                    target_lbl = str(pt_u["display_name"])[:40]
            return {
                "kind": "promised_return",
                "intent": intent_id,
                "event_id": ev_id,
                "target_user": target_lbl,
                "about": f"Вернуться с обещанным результатом: {note_u}",
                "source_text": note_u,
            }

    # Priority 2: Ripe `open_loop` (human awaited an important event / outcome)
    if getattr(bot, "memory_engine", None) is not None:
        ripe_loops = await bot.memory_engine.list_ripe_open_loops(
            cid, min_age_sec=float(min_loop_age_sec), max_age_sec=7 * 86400.0, limit=3
        )
        for loop_it in ripe_loops:
            lp_id = int(loop_it["id"])
            if hasattr(bot.db, "has_active_agenda_for_source") and await bot.db.has_active_agenda_for_source(cid, source_loop_id=lp_id):
                continue
            stmt_l = str(loop_it.get("statement") or "").strip()[:180]
            if not stmt_l:
                continue
            if _is_topic_already_exhausted(recent_i, stmt_l):
                continue
            sub_u = int(loop_it.get("subject_user_id") or 0)
            target_lbl = "чат"
            if sub_u > 0:
                pt_u = await bot.memory_engine.get_user_portrait(cid, sub_u)
                if pt_u and pt_u.get("display_name"):
                    target_lbl = str(pt_u["display_name"])[:40]
            return {
                "kind": "open_loop",
                "intent": intent_id,
                "loop_id": lp_id,
                "target_user": target_lbl,
                "about": f"Ненавязчиво поинтересоваться, чем закончилось: {stmt_l}",
                "source_text": stmt_l,
            }

    # Priority 3: Optional spontaneous daily spark ONLY when recent topic wasn't explicitly closed/exhausted
    if allow_daily_spark and not _is_topic_already_exhausted(recent_i, ""):
        living = getattr(bot, "living", None)
        if hasattr(living, "get_spark_seeds"):
            seeds = await living.get_spark_seeds()
        else:
            dl_cur = living.get_cached_daily_life() if living is not None else {}
            seeds = [str(x).strip() for x in [*(dl_cur.get("topics") or []), dl_cur.get("creative_itch")] if str(x or "").strip()]
        # Different chats and different days take different seeds.
        spark_seed = seeds[(abs(cid) + int(cur_ts // 86400)) % len(seeds)][:180].strip() if seeds else ""
        if spark_seed:
            return {
                "kind": "daily_spark",
                "intent": intent_id,
                "target_user": "чат",
                "about": f"Живой спонтанный вброс ({intent_hint}): {spark_seed}",
                "source_text": spark_seed,
            }
    return None


async def run_proactive_sweep_once(
    bot: Any,
    *,
    now: Optional[float] = None,
    bypass_time_gates: bool = False,
    allow_daily_spark: bool = True,
    min_quiet_sec: float = 3 * 3600.0,
    min_loop_age_sec: float = 12 * 3600.0,
) -> list[dict[str, Any]]:
    """Run one deterministic proactive initiative sweep (used by `run_agenda_ticker` and isolated tests)."""
    cur_ts = float(now if now is not None else time.time())
    today_init = datetime.fromtimestamp(cur_ts, TZ_LOCAL).strftime("%Y-%m-%d")
    scheduled: list[dict[str, Any]] = []
    for ch_i in await bot.db.list_chats():
        cid_i = int(ch_i["chat_id"])
        if not bypass_time_gates:
            if not _in_active_hours(ch_i.get("active_hours", "")):
                continue
            if (cur_ts - bot._last_proactive.get(cid_i, 0.0)) < max(PROACTIVE_MIN_GAP_SEC, 6 * 3600.0):
                continue
            if await bot.db.get_setting(f"initiative_done_{cid_i}", "") == today_init:
                continue
        cand = await evaluate_proactive_candidate(
            bot,
            ch_i,
            now=cur_ts,
            allow_daily_spark=allow_daily_spark,
            min_quiet_sec=min_quiet_sec,
            min_loop_age_sec=min_loop_age_sec,
            bypass_pacing=bypass_time_gates,
        )
        if not cand:
            continue
        src_ev_id = int(cand.get("event_id") or 0) if cand["kind"] == "promised_return" else 0
        src_lp_id = int(cand.get("loop_id") or 0) if cand["kind"] == "open_loop" else 0
        aid = await bot.db.create_agenda_item(
            chat_id=cid_i,
            target_user=str(cand["target_user"]),
            about=str(cand["about"]),
            ping_at=cur_ts + 60.0,
            created_by=0,
            source_event_id=src_ev_id,
            source_loop_id=src_lp_id,
            intent=str(cand.get("intent") or ""),
        )
        await bot.db.set_setting(f"initiative_done_{cid_i}", today_init)
        # IMPORTANT (v11.1): Do NOT close `unresolved_note` or cool down `open_loop` at scheduling time!
        # They stay linked to agenda item `aid` (`source_event_id` / `source_loop_id`) and are closed ONLY
        # after confirmed delivery (or deliberate model [SILENT] opt-out) in `deliver_due_agenda_item()`.
        emit_event(
            "memory_initiative_scheduled",
            chat_id=cid_i,
            ok=True,
            data={
                "kind": cand["kind"],
                "intent": str(cand.get("intent") or ""),
                "agenda_id": aid,
                "source_event_id": src_ev_id,
                "source_loop_id": src_lp_id,
                "target": cand["target_user"],
                "about": cand["about"][:180],
            },
        )
        scheduled.append({"chat_id": cid_i, "agenda_id": aid, "source_event_id": src_ev_id, "source_loop_id": src_lp_id, **cand})
        if not bypass_time_gates:
            break
    return scheduled


async def deliver_due_agenda_item(
    bot: Any,
    item: dict[str, Any],
    *,
    now: Optional[float] = None,
    hour: Optional[int] = None,
    bypass_time_gates: bool = False,
) -> dict[str, Any]:
    """Deliver one due agenda item and close linked `source_event_id` / `source_loop_id` ONLY on confirmed outcome.

    If delivery fails (exception / Telegram error), the linked promise (`unresolved_note`) or `open_loop`
    remains OPEN so it is NEVER lost silently.
    """
    cur_ts = float(now if now is not None else time.time())
    cur_hour = int(hour if hour is not None else datetime.fromtimestamp(cur_ts, TZ_LOCAL).hour)
    iid = int(item["id"])
    cid = int(item["chat_id"])
    is_explicit = int(item.get("created_by") or 0) > 0
    rec = str(item.get("recurrence") or "").strip()
    tid = int(item.get("thread_id") or 0)
    src_ev_id = int(item.get("source_event_id") or 0)
    src_lp_id = int(item.get("source_loop_id") or 0)

    chat = await bot.db.get_chat(cid)
    if not chat or not chat.get("enabled"):
        await bot.db.mark_agenda_status(iid, "skipped")
        await bot.memory_engine.archive_slot(cid, f"agenda_{iid}")
        return {"ok": False, "status": "skipped", "reason": "chat_disabled"}
    if hasattr(bot, "_is_write_blocked") and bot._is_write_blocked(cid):
        await bot.db.reschedule_agenda(iid, cur_ts + 30 * 60)
        return {"ok": False, "status": "rescheduled", "reason": "write_blocked"}
    if not is_explicit and (not chat.get("allow_proactive", 0) or bool(chat.get("strict_hard_limits"))):
        await bot.db.mark_agenda_status(iid, "skipped")
        await bot.memory_engine.archive_slot(cid, f"agenda_{iid}")
        return {"ok": False, "status": "skipped", "reason": "proactive_disabled"}
    if not bypass_time_gates and not is_explicit and 1 <= cur_hour < 9:
        await bot.db.reschedule_agenda(iid, cur_ts + max(30, (9 - cur_hour) * 60) * 60)
        return {"ok": False, "status": "rescheduled", "reason": "night_quiet"}
    if cur_ts - float(item["ping_at"]) > AGENDA_STALE_SEC:
        nxt = compute_next_recurrence(float(item["ping_at"]), rec) if rec else None
        if nxt:
            await bot.db.reschedule_agenda(iid, nxt)
        else:
            await bot.db.mark_agenda_status(iid, "expired")
            await bot.memory_engine.archive_slot(cid, f"agenda_{iid}")
        return {"ok": False, "status": "expired", "reason": "stale"}
    if not bypass_time_gates and not is_explicit and (
        not _in_active_hours(chat.get("active_hours", ""))
        or (cur_ts - bot._last_proactive.get(cid, 0.0) < PROACTIVE_MIN_GAP_SEC)
    ):
        await bot.db.reschedule_agenda(iid, cur_ts + 30 * 60)
        return {"ok": False, "status": "rescheduled", "reason": "active_hours_or_gap"}

    await bot.db.mark_agenda_status(iid, "sending")
    try:
        source_event = (await bot.memory_engine.get_relationship_event(cid, src_ev_id)
                        if src_ev_id and hasattr(bot.memory_engine, "get_relationship_event") else None)
        txt, sent_via_tools = await bot._run_proactive_agenda_turn(chat, item, is_explicit=is_explicit)
        explicit_silent = bool(re.fullmatch(r"\s*\[?\s*SILENT\s*\]?\s*\.?\s*", txt or "", flags=re.I))
        if explicit_silent:
            txt = ""
        elif not txt and not sent_via_tools and is_explicit:
            txt = f"⏰ {item['target_user']}, напоминаю про запланированное дело."
        sent_ids: list[int] = []
        if txt:
            sent_ids = list(
                await bot.sender.send_burst(
                    bot.client, cid, txt,
                    reply_to=(tid if tid > 0 else None),
                    burst_enabled=False,
                    human_typos=bool(chat.get("human_typos", 0)),
                    allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                )
                or []
            )
            if sent_ids:
                await bot._save_bot_message(cid, sent_ids[-1], txt, tid if tid > 0 else None, thread_id=tid)
            else:
                # Non-empty text was generated, but send_burst returned NO sent message IDs -> unconfirmed delivery!
                raise RuntimeError("proactive send_burst returned empty sent_ids (delivery unconfirmed)")
        confirmed_sent = bool(sent_ids or sent_via_tools)
        deliberate_silent = (not txt and not sent_via_tools and not is_explicit)
        if not is_explicit and confirmed_sent:
            bot._last_proactive[cid] = time.time()
            if getattr(bot, "proactive_pacing", None) is not None:
                bot.proactive_pacing.record_proactive_sent(cid, str(item.get("intent") or "check_in"))

        # Close linked promise / open_loop ONLY on confirmed delivery or deliberate [SILENT] opt-out!
        if confirmed_sent or deliberate_silent:
            if src_ev_id > 0 and getattr(bot, "memory_engine", None) is not None and hasattr(bot.memory_engine, "resolve_relationship_unresolved_note"):
                if source_event and source_event.get("unresolved_note"):
                    await bot.memory_engine.resolve_relationship_unresolved_note(
                        chat_id=cid, event_id=src_ev_id, expected_note_revision=source_event["note_revision"],
                        resolved_by_msg_id=sent_ids[-1] if sent_ids else 0)
            if src_lp_id > 0 and getattr(bot, "memory_engine", None) is not None:
                await bot.memory_engine.cool_down_item(
                    chat_id=cid,
                    item_id=src_lp_id,
                    reason=("initiative_delivered" if confirmed_sent else "initiative_silent_resolved"),
                )

        nxt = compute_next_recurrence(float(item["ping_at"]), rec) if rec else None
        if nxt:
            await bot.db.reschedule_agenda(iid, nxt)
            await bot.db.mark_agenda_status(iid, "pending")
        else:
            await bot.db.mark_agenda_status(iid, "sent" if confirmed_sent else "silent")
            await bot.memory_engine.archive_slot(cid, f"agenda_{iid}")
        return {
            "ok": True,
            "status": "sent" if confirmed_sent else "silent",
            "sent_ids": sent_ids,
            "sent_via_tools": bool(sent_via_tools),
            "closed_source": bool(src_ev_id or src_lp_id),
        }
    except (ChannelPrivateError, ChatWriteForbiddenError, UserBannedInChannelError) as ae:
        await bot._handle_chat_access_error(cid, str(chat.get("title") or ""), ae)
        await bot.db.mark_agenda_status(iid, "skipped")
        await bot.memory_engine.archive_slot(cid, f"agenda_{iid}")
        return {"ok": False, "status": "skipped", "error": str(ae)[:140]}
    except Exception as e:
        log.warning("agenda item %s failed (linked promise/loop preserved): %s", iid, e)
        await bot.db.mark_agenda_status(iid, "failed")
        return {"ok": False, "status": "failed", "error": str(e)[:180], "closed_source": False}


async def run_agenda_ticker(bot: Any) -> None:
    """Periodic reminder delivery + Phase 5 Memory/Life initiative (strictly respecting chat permissions)."""
    recovered_once = False
    while True:
        try:
            await asyncio.sleep(60)
            if not bot.client or not bot.authorized:
                continue
            # Recover any agenda items orphaned in `status='sending'` by an unclean crash/restart
            if not recovered_once and hasattr(bot.db, "recover_stuck_sending_agenda"):
                recovered_once = True
                try:
                    rec_cnt = await bot.db.recover_stuck_sending_agenda(older_than_sec=300.0)
                    if rec_cnt:
                        log.info("Recovered %d agenda item(s) stuck in 'sending'", rec_cnt)
                except Exception:
                    pass
            # One-time idempotent backfill of relationship_events from existing vivid chat events/memes
            if getattr(bot, "memory_engine", None) is not None and not getattr(bot, "_rel_backfill_checked", False):
                bot._rel_backfill_checked = True
                try:
                    if await bot.db.get_setting("rel_events_backfilled_v1", "") != "1":
                        bf_res = await bot.memory_engine.backfill_relationship_events(max_per_chat=80)
                        await bot.db.set_setting("rel_events_backfilled_v1", "1")
                        log.info("Relationship events backfill completed: %s", bf_res)
                except Exception as _bfe:
                    log.debug("Relationship events backfill skipped: %s", _bfe)
            _, hour, _ = bot.living._today_local()
            now = time.time()
            due = await bot.db.list_due_agenda(now, limit=8)
            for item in due:
                await deliver_due_agenda_item(bot, item, now=now, hour=hour)

            # Phase 5: Memory- & Life-driven initiative (STRICTLY Decision-1 allow_context_ai=1 AND allow_proactive=1
            # AND NOT strict_hard_limits! Daily cap <= 1 per chat, daytime active hours, quiet chat gap >= 3h).
            if not (1 <= hour < 9) and (now - bot._last_initiative_check_ts) >= 600.0 and bot._active_turns_count == 0:
                bot._last_initiative_check_ts = now
                try:
                    if (bot.living.get_cached_daily_life() or {}).get("_is_fallback"):
                        await bot.living.get_or_generate_daily_life()  # quiet chats must not live by the stub day
                    await run_proactive_sweep_once(bot, now=now)
                except Exception as init_e:
                    log.debug("Memory initiative sweep skipped: %s", init_e)
        except asyncio.CancelledError:
            break
        except Exception as e:
            log.debug("agenda_ticker error: %s", e)
