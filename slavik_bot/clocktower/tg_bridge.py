"""Telegram Runtime Bridge for Slavik Chat Games & «Башня» (DM roles, Town Square PNG, Native Polls, Fast Input).

Keeps `tg_client.py` modular and under monolith budgets while giving `ChatGameManager` native
Telethon userbot delivery for secret role DMs, non-anonymous polls, and zero-LLM mechanical game input.
"""
from __future__ import annotations

import base64
import inspect
import io
import logging
import time
from typing import Any, Optional

log = logging.getLogger("slavik.games.bridge")


async def warm_startup_caches_for_bot(bot: Any) -> None:
    """v10.8 Background startup warmup of pins/admins AND local dense matrices + null maxima."""
    import asyncio
    try:
        chats = await bot.db.list_chats()
        for c in chats:
            cid = int(c["chat_id"])
            if not (c.get("enabled") and cid < 0):
                continue
            try:
                await bot.memory_engine._ensure_local_dense_built(cid)
                await bot.memory_engine._get_or_build_null_maxima(cid, "dense", scope_chat_ids=[cid])
            except Exception:
                pass
            if bot.client and bot.authorized:
                try:
                    await bot.enrichment.refresh_chat_pins(bot.client, cid, 0)
                    await bot.enrichment.refresh_chat_admins(bot.client, cid)
                except Exception:
                    pass
            await asyncio.sleep(0.15)
        if getattr(bot, "games", None) is not None and hasattr(bot.games, "resume_active_night_timers"):
            try:
                resumed = await bot.games.resume_active_night_timers()
                if resumed:
                    log.info("Resumed %d active Clocktower night watchdog timer(s)", resumed)
            except Exception:
                pass
    except Exception as e:
        log.debug("Startup cache warmup skipped: %s", e)


async def is_active_game_dm_player(games: Any, snd_id: int) -> bool:
    if games is None or snd_id <= 0:
        return False
    try:
        return bool(await games.get_active_game_for_player(snd_id))
    except Exception:
        return False


def bind_bot_game_runtime(bot: Any) -> None:
    """Bind live Telethon DM / group text / photo / non-anonymous poll hooks onto `bot.games`."""
    async def _send_dm(user_id: int, text: str) -> tuple[bool, str]:
        if not bot.client or not bot.authorized:
            return False, "client_not_ready"
        try:
            await bot.sender.send_burst(
                bot.client, int(user_id), text, burst_enabled=False, allow_tg_links=True,
            )
            return True, ""
        except Exception as e:
            return False, str(e)[:120]

    async def _send_group_text(chat_id: int, text: str, *, thread_id: int = 0) -> int:
        if not bot.client or not bot.authorized or not text:
            return 0
        try:
            ch = await bot.db.get_chat(chat_id) or {}
            tid_i = int(thread_id or 0)
            ids = await bot.sender.send_burst(
                bot.client, int(chat_id), text, burst_enabled=False,
                allow_tg_links=bool(ch.get("allow_tg_links", 1)), thread_id=tid_i,
            )
            mid = int(ids[-1]) if ids else 0
            if mid and hasattr(bot, "_save_bot_message"):
                try:
                    await bot._save_bot_message(int(chat_id), mid, text, None, thread_id=tid_i)
                except Exception:
                    pass
            return mid
        except Exception:
            return 0

    async def _send_group_photo(chat_id: int, data: bytes, filename: str, caption: str, *, thread_id: int = 0) -> int:
        if not bot.client or not bot.authorized or not data:
            return 0
        try:
            ch = await bot.db.get_chat(chat_id) or {}
            tid_i = int(thread_id or 0)
            bio = io.BytesIO(data)
            bio.name = filename or "board.png"
            mid = await bot.sender.send_file_safe(
                bot.client, int(chat_id), bio, caption=(caption or "")[:950], action="photo",
                allow_tg_links=bool(ch.get("allow_tg_links", 1)), thread_id=tid_i,
            )
            mid_i = int(mid or 0)
            if mid_i and hasattr(bot, "_save_bot_message"):
                try:
                    await bot._save_bot_message(
                        int(chat_id), mid_i, (caption or f"[photo: {filename or 'board.png'}]")[:950],
                        None, thread_id=tid_i,
                    )
                except Exception:
                    pass
            if mid_i and getattr(bot.sender, "_sim_capture_chat_id", 0) == int(chat_id):
                bot.sender._sim_capture_out.append({
                    "kind": "photo",
                    "msg_id": mid_i,
                    "filename": filename or "board.png",
                    "text": (caption or "")[:950],
                    "thread_id": tid_i,
                })
            return mid_i
        except Exception:
            return 0

    async def _send_group_poll(chat_id: int, question: str, options: list[str], *, thread_id: int = 0) -> dict[str, Any]:
        if not bot.client or not bot.authorized:
            return {}
        try:
            from telethon.tl.types import InputMediaPoll, Poll, PollAnswer, TextWithEntities
            from ..context_enrichment import extract_poll_snapshot

            def _twe(s: str) -> Any:
                try:
                    return TextWithEntities(text=s, entities=[])
                except Exception:
                    return s

            clean_opts = [str(o).strip()[:98] for o in options[:10] if str(o).strip()]
            if len(clean_opts) < 2:
                return {}
            answers = [PollAnswer(text=_twe(o), option=str(i).encode("ascii")) for i, o in enumerate(clean_opts)]
            p_kw: dict[str, Any] = {
                "id": int(time.time() * 1000) & 0x7FFFFFFF,
                "question": _twe(str(question)[:250]),
                "answers": answers,
                "public_voters": True,
                "multiple_choice": False,
                "quiz": False,
            }
            if "hash" in inspect.signature(Poll.__init__).parameters:
                p_kw["hash"] = 0
            media_poll = InputMediaPoll(poll=Poll(**p_kw))
            tid_i = int(thread_id or 0)
            sent = await bot.sender.run_action_safe(
                int(chat_id),
                lambda: bot.client.send_file(int(chat_id), media_poll, reply_to=(tid_i if tid_i > 0 else None)),
            )
            mid = int(getattr(sent, "id", 0) or 0)
            pid = ""
            psnap = extract_poll_snapshot(sent, int(chat_id), tid_i)
            if psnap:
                pid = str(psnap.get("poll_id") or "")
                if hasattr(bot.db, "upsert_chat_poll"):
                    await bot.db.upsert_chat_poll(**psnap)
            if mid and getattr(bot.sender, "_sim_capture_chat_id", 0) == int(chat_id):
                bot.sender._sim_capture_out.append({
                    "kind": "poll",
                    "msg_id": mid,
                    "poll_id": pid,
                    "question": str(question)[:250],
                    "options": clean_opts,
                    "thread_id": tid_i,
                })
            return {"poll_id": pid, "msg_id": mid}
        except Exception as e:
            log.debug("_send_group_poll failed: %s", e)
            return {}

    bot.games.bind_runtime(
        send_dm_fn=_send_dm,
        send_group_text_fn=_send_group_text,
        send_group_photo_fn=_send_group_photo,
        send_group_poll_fn=_send_group_poll,
        bot_username=str(getattr(getattr(bot, "me", None), "username", "") or ""),
    )


async def sync_poll_vote_to_games(bot: Any, upd: Any) -> None:
    """Forward non-anonymous Telegram Poll votes directly into active `clocktower` / `spy` games."""
    pid_g = str(getattr(upd, "poll_id", "") or "")
    if not pid_g or getattr(bot, "games", None) is None:
        return
    prev_p = await bot.db.get_chat_poll_by_id(pid_g)
    if not prev_p:
        return
    g_cid = int(prev_p.get("chat_id") or 0)
    peer_g = getattr(upd, "peer", None)
    v_uid = int(getattr(peer_g, "user_id", 0) or getattr(upd, "user_id", 0) or 0)
    if not g_cid or v_uid <= 0:
        return
    ch_raw = [bytes(o) for o in (getattr(upd, "options", None) or [])]
    om = {str(o.get("option_b64") or ""): str(o.get("text") or "") for o in (prev_p.get("options") or [])}
    ch_txts = [om.get(base64.b64encode(b).decode("ascii"), "") for b in ch_raw]
    v_nm = await bot.db.resolve_known_user_name(g_cid, v_uid) if hasattr(bot.db, "resolve_known_user_name") else f"id={v_uid}"
    await bot.games.handle_poll_vote_update(g_cid, pid_g, v_uid, v_nm or f"id={v_uid}", ch_txts)


async def classify_group_game_trigger(
    games: Any,
    chat: dict[str, Any],
    cid: int,
    snd_id: int,
    low: str,
    *,
    thread_id: int = 0,
    is_reply_to_other_human: bool = False,
) -> tuple[Optional[str], str]:
    """Return (trigger_kind, reason) when an active group game wants Slavik to hear guesses or madness.
    Strictly respects mentions-only / strict_hard_limits chats, forum topics, replies to humans, and stale games!"""
    s = (low or "").strip()
    if games is None or len(s) < 3 or s.startswith("@") or is_reply_to_other_human:
        return None, ""
    if not any(ch.isalnum() for ch in s):
        return None, ""
    try:
        ag = await games.get_active(cid)
        if not ag:
            return None, ""
        # Never wake autonomously on an idle game (>20 min since last activity)
        last_ts = float(ag.get("updated_at") or ag.get("created_at") or 0.0)
        if last_ts > 0 and (time.time() - last_ts) > 1200.0:
            return None, ""
        gt_a = str(ag.get("game_type") or "")
        st_a = ag.get("state") if isinstance(ag.get("state"), dict) else {}
        game_tid = int(st_a.get("thread_id") or 0)
        if game_tid > 0 and int(thread_id or 0) > 0 and int(thread_id) != game_tid:
            return None, ""
        mentions_only = bool(chat.get("strict_hard_limits")) or (
            not bool(chat.get("allow_spontaneous")) and not bool(chat.get("allow_context_ai"))
        )

        if gt_a == "clocktower" and st_a.get("phase") == "day" and snd_id > 0:
            if int(st_a.get("klutz_pending_uid") or 0) == snd_id:
                return "direct", "active_game:clocktower_klutz"
            if not mentions_only and int(st_a.get("cerenovus_mad_uid") or 0) == snd_id and len(s) >= 12:
                return "context_ai", "active_game:clocktower_madness"
            return None, ""

        if gt_a in ("danetki", "quiz", "crop_guess"):
            # In mentions-only / strict chats (e.g. Toster chat), NEVER hijack arbitrary chatter!
            # Players reply to Slavik's prompt, mention him, or prefix explicitly with 'ответ:' / 'версия:' (colon required).
            if mentions_only:
                if s.startswith(("ответ:", "версия:")):
                    return "direct", f"active_game_explicit:{gt_a}"
                return None, ""
            return "direct", f"active_game:{gt_a}"
    except Exception:
        pass
    return None, ""


async def try_send_fast_game_reply(
    bot: Any,
    event: Any,
    chat: dict[str, Any],
    *,
    chat_id: int,
    thread_id: int,
    sender_id: int,
    sender_name: str,
    sender_username: str,
    text: str,
    is_dm: bool,
) -> bool:
    """Process deterministic zero-LLM mechanical game input (lobby '+', text votes, '/мояроль', '/шепот', night DM picks)."""
    if getattr(bot, "games", None) is None or not text.strip() or not (is_dm or bool(chat.get("enabled"))):
        return False
    if not is_dm:
        if hasattr(bot, "_is_write_blocked") and bot._is_write_blocked(chat_id):
            return False
        from ..proactive_scheduler import _in_active_hours
        if not _in_active_hours(str(chat.get("active_hours") or "")):
            return False
    mentions_only = (not is_dm) and (
        bool(chat.get("strict_hard_limits"))
        or (not bool(chat.get("allow_spontaneous")) and not bool(chat.get("allow_context_ai")))
    )
    try:
        fast_g = await bot.games.try_handle_fast_input(
            chat_id, sender_id, sender_name, sender_username, text,
            is_dm=is_dm, thread_id=thread_id, mentions_only=mentions_only,
        )
        if fast_g and (fast_g.get("reply") or fast_g.get("handled")):
            rep_s = str(fast_g.get("reply") or "").strip()
            if rep_s:
                sent_fg = await bot.sender.send_burst(
                    bot.client,
                    chat_id,
                    rep_s,
                    reply_to=event.id,
                    burst_enabled=False,
                    allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                    thread_id=thread_id,
                )
                if sent_fg:
                    await bot._save_bot_message(chat_id, int(sent_fg[-1]), rep_s, event.id, thread_id=thread_id)
            return True
    except Exception as fg_e:
        log.debug("fast game input skipped: %s", fg_e)
    return False
