"""Interactive Chat Games & Live Tabletop Host Engine for Slavik (v10.8).

Supports 6 full live multi-human game modes with Slavik as Host / Storyteller:
  1. `clocktower` («Башня» — Blood on the Clocktower: «Секты и Фиалки», 30 roles, Grimoire, DM Nights, Poll+Text Votes, Town Square PNG)
  2. `spy` («Шпион» — Lobby, real secret DM delivery with Spyfall location roles + 14-location sheet, live Poll/Text voting, Spy last-chance guess)
  3. `danetki` («Данетки» — Anti-repeat detective riddles, public Clue Board, assist & winner scoring)
  4. `quiz` («Викторина» — Anti-repeat progressive blitz, live round_scores, auto-advance & 🥇🥈🥉 podium)
  5. `crop_guess` («Угадай по кропу» — Smart detail-weighted crop, vault junk filter, automatic 100% reveal on win)
  6. `custom_show` («Авторское шоу» — Lobby, rounds, player statuses, live scoreboard, secret DM card dealer for Бункер/ЧГК)

Architectural guarantees (per AGENTS.md):
  - Group chat dynamic context NEVER receives hidden Spy/Grimoire secrets (anti-spoiler firewall).
  - Private DM bridge (`get_active_game_for_player`) unlocks scoped Storyteller DM turns even when `dm.enabled == 0`.
  - Infinite message quota while any game is live in the group or in a player's active game DM.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import random
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from PIL import Image, ImageFilter, ImageStat

from .clocktower import (
    DEFAULT_NIGHT_TIMEOUT_SEC,
    EXILE_OPT_YES,
    ROLES_BY_ID,
    VOTE_OPT_YES,
    add_player_to_lobby,
    advance_night_queue,
    apply_beggar_token_gift,
    apply_judge_verdict,
    apply_klutz_pick,
    apply_madness_execution,
    apply_sweetheart_drunk,
    build_player_dm_dossier,
    build_public_board,
    build_role_deal_dms,
    build_storyteller_grimoire,
    close_active_vote,
    create_nomination,
    end_day_dusk,
    find_player_by_query,
    format_script_reference_ru,
    get_current_awaited_dm_uid,
    get_player,
    new_lobby_state,
    open_nominations,
    prepare_whisper,
    record_juggler_guesses,
    record_vote_choice,
    remove_player_from_lobby,
    render_grimoire_reveal,
    render_town_square,
    setup_game,
    start_night_phase,
    submit_night_choice,
)
from .db import Database
from .game_content import (
    FALLBACK_DANETKI,
    FALLBACK_QUIZ,
    GAME_TYPE_ALIASES,
    SPY_LOCATIONS,
    _make_crop_stage,
    _norm_game_type,
    _riddle_hash,
    _smart_crop_anchor,
    make_progressive_crop,
)
from .llm import LLMClient

log = logging.getLogger("slavik.games")


class ChatGameManager:
    def __init__(self, db: Database, llm: LLMClient):
        self.db = db
        self.llm = llm
        self._lock = asyncio.Lock()
        # Optional live Telegram transport hooks bound by SlavikTelegramBot
        self._send_dm_fn: Optional[Callable[[int, str], Awaitable[tuple[bool, str]]]] = None
        self._send_group_text_fn: Optional[Callable[[int, str], Awaitable[int]]] = None
        self._send_group_photo_fn: Optional[Callable[[int, bytes, str, str], Awaitable[int]]] = None
        self._send_group_poll_fn: Optional[Callable[..., Awaitable[dict[str, Any]]]] = None
        self._night_timers: dict[int, asyncio.Task] = {}
        self._bot_username: str = "slavik_sweet"

    def bind_runtime(
        self,
        *,
        send_dm_fn: Callable[[int, str], Awaitable[tuple[bool, str]]],
        send_group_text_fn: Callable[..., Awaitable[int]],
        send_group_photo_fn: Callable[..., Awaitable[int]],
        send_group_poll_fn: Callable[..., Awaitable[dict[str, Any]]],
        bot_username: str = "",
    ) -> None:
        self._send_dm_fn = send_dm_fn
        self._send_group_text_fn = send_group_text_fn
        self._send_group_photo_fn = send_group_photo_fn
        self._send_group_poll_fn = send_group_poll_fn
        if bot_username:
            self._bot_username = bot_username.lstrip("@")

    def stop_timers(self) -> None:
        for t in list(self._night_timers.values()):
            t.cancel()
        self._night_timers.clear()

    async def resume_active_night_timers(self) -> int:
        """Restore in-memory AFK night watchdogs for active Clocktower night sessions after a restart."""
        resumed = 0
        try:
            for g in await self.db.list_active_games():
                if g.get("game_type") != "clocktower":
                    continue
                st = g.get("state") if isinstance(g.get("state"), dict) else {}
                if st.get("phase") in ("first_night", "other_night") and get_current_awaited_dm_uid(st) > 0:
                    self._schedule_night_timer(int(g["chat_id"]))
                    resumed += 1
        except Exception as e:
            log.debug("resume_active_night_timers skipped: %s", e)
        return resumed

    @staticmethod
    def _supports_kw(fn: Any, kw_name: str) -> bool:
        try:
            import inspect
            sig = inspect.signature(fn)
            return kw_name in sig.parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        except Exception:
            return False

    async def _game_thread_id(self, chat_id: int) -> int:
        try:
            g = await self.db.get_active_game(chat_id)
            if g and isinstance(g.get("state"), dict):
                return int(g["state"].get("thread_id") or 0)
        except Exception:
            pass
        return 0

    async def _deliver_dm(self, uid: int, text: str) -> tuple[bool, str]:
        if self._send_dm_fn is None:
            return True, "offline_test_transport"
        try:
            return await self._send_dm_fn(int(uid), text)
        except Exception as e:
            return False, str(e)[:120]

    async def _deliver_dms(self, dms: list[dict[str, Any]]) -> list[dict[str, Any]]:
        failed: list[dict[str, Any]] = []
        for item in dms:
            uid = int(item.get("uid") or 0)
            txt = str(item.get("text") or "").strip()
            if not uid or not txt:
                continue
            ok, err = await self._deliver_dm(uid, txt)
            if not ok:
                failed.append({"uid": uid, "error": err})
        return failed

    async def _post_group_text(self, chat_id: int, text: str, *, thread_id: Optional[int] = None) -> int:
        if self._send_group_text_fn is None or not text:
            return 0
        try:
            if self._supports_kw(self._send_group_text_fn, "thread_id"):
                tid = int(thread_id if thread_id is not None else await self._game_thread_id(chat_id))
                return int(await self._send_group_text_fn(int(chat_id), text, thread_id=tid) or 0)
            return int(await self._send_group_text_fn(int(chat_id), text) or 0)
        except Exception as e:
            log.debug("game group text failed: %s", e)
            return 0

    async def _post_group_photo(self, chat_id: int, data: bytes, filename: str, caption: str, *, thread_id: Optional[int] = None) -> int:
        if self._send_group_photo_fn is None or not data:
            return 0
        try:
            if self._supports_kw(self._send_group_photo_fn, "thread_id"):
                tid = int(thread_id if thread_id is not None else await self._game_thread_id(chat_id))
                return int(await self._send_group_photo_fn(int(chat_id), data, filename, caption, thread_id=tid) or 0)
            return int(await self._send_group_photo_fn(int(chat_id), data, filename, caption) or 0)
        except Exception as e:
            log.debug("game group photo failed: %s", e)
            return 0

    async def _post_group_poll(self, chat_id: int, question: str, options: list[str], *, thread_id: Optional[int] = None) -> dict[str, Any]:
        if self._send_group_poll_fn is None:
            return {}
        try:
            if self._supports_kw(self._send_group_poll_fn, "thread_id"):
                tid = int(thread_id if thread_id is not None else await self._game_thread_id(chat_id))
                return dict(await self._send_group_poll_fn(int(chat_id), question, options, thread_id=tid) or {})
            return dict(await self._send_group_poll_fn(int(chat_id), question, options) or {})
        except Exception as e:
            log.debug("game group poll failed: %s", e)
            return {}

    # ---------------- QUERIES & CROSS-CHAT DM BRIDGE ----------------

    async def get_active(self, chat_id: int) -> Optional[dict[str, Any]]:
        return await self.db.get_active_game(chat_id)

    async def get_active_game_for_player(self, user_id: int) -> Optional[dict[str, Any]]:
        """Find the active group game where `user_id` is a registered participant (for DM bridge & unlimited quota)."""
        uid = int(user_id or 0)
        if uid <= 0:
            return None
        active_list = await self.db.list_active_games()
        best: Optional[dict[str, Any]] = None
        for g in active_list:
            if int(g.get("chat_id") or 0) >= 0:
                continue
            st = g.get("state") if isinstance(g.get("state"), dict) else {}
            players = st.get("players") or []
            if not any(isinstance(p, dict) and int(p.get("uid") or 0) == uid for p in players):
                continue
            # Prioritize a game where this player is currently awaited in Night Queue!
            if g.get("game_type") == "clocktower" and get_current_awaited_dm_uid(st) == uid:
                return g
            if best is None:
                best = g
        return best

    async def is_active_game_turn(self, chat_id: int, sender_id: int, is_dm: bool) -> bool:
        """True if this turn belongs to a live (non-stale) game or an active player's game DM."""
        if is_dm:
            return (await self.get_active_game_for_player(sender_id)) is not None
        g = await self.get_active(chat_id)
        if not g:
            return False
        last_ts = float(g.get("updated_at") or g.get("created_at") or 0.0)
        if last_ts > 0 and (time.time() - last_ts) > 1200.0:
            return False
        st = g.get("state") if isinstance(g.get("state"), dict) else {}
        gt = str(g.get("game_type") or "")
        if gt in ("clocktower", "spy"):
            if st.get("phase") == "lobby":
                return False
            players = st.get("players") or []
            if players and sender_id > 0:
                return any(isinstance(p, dict) and int(p.get("uid") or 0) == int(sender_id) for p in players)
        return True

    async def stop_game(self, chat_id: int) -> dict[str, Any]:
        self._cancel_night_timer(chat_id)
        g = await self.db.get_active_game(chat_id)
        if not g:
            return {"ok": False, "message": "Активной игры в этом чате нет."}
        await self.db.finish_game(g["id"], status="stopped")
        st = g.get("state") or {}
        reveal = ""
        gt = g["game_type"]
        if gt == "danetki":
            reveal = f" Разгадка была: {st.get('answer', '')}"
        elif gt == "spy":
            spies = ", ".join(p["name"] for p in (st.get("players") or []) if isinstance(p, dict) and p.get("is_spy")) or st.get("spy", "?")
            reveal = f" Локация: {st.get('location', '?')}, Шпион: {spies}."
        elif gt == "quiz":
            qs = st.get("questions") or []
            idx = int(st.get("q_idx") or 0)
            if 0 <= idx < len(qs):
                reveal = f" Ответ на текущий вопрос: {qs[idx].get('a', '')}"
        elif gt == "crop_guess":
            reveal = f" На картинке было: {st.get('answer', '')}"
        elif gt == "clocktower" and st.get("phase") != "lobby":
            tid_s = int(st.get("thread_id") or 0)
            try:
                png = await asyncio.to_thread(render_grimoire_reveal, st)
                await self._post_group_photo(chat_id, png, "grimoire_reveal.png", "📜 Раскрытие Гримуара (партия остановлена)", thread_id=tid_s)
            except Exception:
                pass
            reveal = " Гримуар раскрыт!"
        return {"ok": True, "game_type": gt, "message": f"Игра «{gt}» завершена.{reveal}"}

    async def leaderboard(self, chat_id: int, limit: int = 10) -> list[dict[str, Any]]:
        return await self.db.get_game_leaderboard(chat_id, limit=limit)

    def _cancel_night_timer(self, chat_id: int) -> None:
        t = self._night_timers.pop(int(chat_id), None)
        if t and not t.done():
            t.cancel()

    def _schedule_night_timer(self, chat_id: int) -> None:
        self._cancel_night_timer(chat_id)
        cid = int(chat_id)

        async def _watchdog() -> None:
            try:
                while True:
                    await asyncio.sleep(15.0)
                    g = await self.db.get_active_game(cid)
                    if not g or g.get("game_type") != "clocktower":
                        return
                    st = g.get("state") or {}
                    if st.get("phase") not in ("first_night", "other_night"):
                        return
                    awaited_uid = get_current_awaited_dm_uid(st)
                    if not awaited_uid:
                        return
                    timeout_s = max(60, int(st.get("night_timeout_sec") or DEFAULT_NIGHT_TIMEOUT_SEC))
                    elapsed = time.time() - float(st.get("night_step_started_at") or time.time())
                    remind_at = max(30, timeout_s - 60)
                    if elapsed >= remind_at and not st.get("night_step_reminded"):
                        rem_s = max(15, int(timeout_s - elapsed))
                        should_remind = False
                        async with self._lock:
                            g_r = await self.db.get_active_game(cid)
                            if not g_r or g_r.get("game_type") != "clocktower":
                                return
                            st_r = dict(g_r.get("state") or {})
                            if get_current_awaited_dm_uid(st_r) == awaited_uid and not st_r.get("night_step_reminded"):
                                st_r["night_step_reminded"] = True
                                await self.db.update_game_state(g_r["id"], st_r)
                                should_remind = True
                        if should_remind:
                            await self._deliver_dm(
                                awaited_uid,
                                f"⏳ Напоминание по «Башне»: осталась примерно **{rem_s} сек** на твой ночной выбор, иначе сработает автопилот Рассказчика!",
                            )
                    elif elapsed >= timeout_s:
                        async with self._lock:
                            g2 = await self.db.get_active_game(cid)
                            if not g2 or g2.get("game_type") != "clocktower":
                                return
                            st2 = dict(g2.get("state") or {})
                            if get_current_awaited_dm_uid(st2) != awaited_uid:
                                continue
                            res = submit_night_choice(st2, awaited_uid, "", is_autopilot=True)
                            if not res.get("handled"):
                                # Defensive fallback: never loop forever spamming DM if a step cannot autopilot
                                st2["night_idx"] = int(st2.get("night_idx") or 0) + 1
                                extra_fb = advance_night_queue(st2)
                                res = {"ok": True, "handled": True, "reply_dm": "шаг пропущен автопилотом", "extra_dms": extra_fb, "night_finished": st2.get("phase") in ("day", "finished")}
                            await self.db.update_game_state(g2["id"], st2)
                        await self._deliver_dm(awaited_uid, f"⏱ Время вышло — сработал автопилот: {res.get('reply_dm') or 'ход выполнен'}")
                        if res.get("extra_dms"):
                            await self._deliver_dms(res["extra_dms"])
                        if res.get("night_finished"):
                            await self._announce_clocktower_dawn_or_win(cid, g2["id"], st2)
                            return
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.debug("clocktower night watchdog error: %s", e)

        try:
            self._night_timers[cid] = asyncio.get_running_loop().create_task(_watchdog())
        except RuntimeError:
            pass

    async def _announce_clocktower_dawn_or_win(self, chat_id: int, game_id: int, st: dict[str, Any]) -> None:
        self._cancel_night_timer(chat_id)
        if st.get("phase") == "finished" and st.get("winner"):
            await self._finalize_clocktower(chat_id, game_id, st)
            return
        deaths = st.get("last_dawn_deaths") or []
        if deaths:
            d_txt = ", ".join(d["name"] for d in deaths)
            cap = f"🌅 Рассвет! День {st['day_num']}. Ночью погибли: {d_txt}."
        else:
            cap = f"🌅 Рассвет! День {st['day_num']}. Ночь прошла без жертв..."
        if int(st.get("klutz_pending_uid") or 0) > 0:
            kp = get_player(st, int(st["klutz_pending_uid"]))
            cap += f"\n🍌 Внимание! Погиб Растяпа ({kp['name'] if kp else '?'}) — выбери публично одного живого игрока (`растяпа Имя`)."
        tid_d = int(st.get("thread_id") or 0)
        try:
            png = await asyncio.to_thread(render_town_square, st)
            await self._post_group_photo(chat_id, png, f"town_square_day{st['day_num']}.png", cap, thread_id=tid_d)
        except Exception:
            await self._post_group_text(chat_id, cap, thread_id=tid_d)

    async def _finalize_clocktower(self, chat_id: int, game_id: int, st: dict[str, Any]) -> None:
        self._cancel_night_timer(chat_id)
        await self.db.finish_game(game_id, status="finished")
        win = st.get("winner") or {}
        win_team = str(win.get("team") or "")
        tid_f = int(st.get("thread_id") or 0)
        for p in st.get("players") or []:
            won = (p.get("alignment") == win_team)
            pts = 300 if won else 50
            await self.db.add_game_score(chat_id, int(p["uid"]), p["name"], pts, win=won)
        cap = f"🏁 {'🔵 ПОБЕДА ДОБРА!' if win_team == 'good' else '🔴 ПОБЕДА ЗЛА!'}\n{win.get('reason', '')}"
        try:
            png = await asyncio.to_thread(render_grimoire_reveal, st)
            await self._post_group_photo(chat_id, png, "grimoire_reveal.png", cap, thread_id=tid_f)
        except Exception:
            await self._post_group_text(chat_id, cap, thread_id=tid_f)

    # ---------------- START GAME ----------------

    async def start_game(
        self,
        chat_id: int,
        game_type: str,
        *,
        starter_id: int = 0,
        starter_name: str = "",
        starter_username: str = "",
        topic: str = "",
        players: Optional[list[Any]] = None,
        aux_model: str = "",
        chat_title: str = "",
        night_timeout_sec: int = DEFAULT_NIGHT_TIMEOUT_SEC,
        image_path: str = "",
        secret_label: str = "",
        thread_id: int = 0,
    ) -> dict[str, Any]:
        gt = _norm_game_type(game_type)
        if gt not in ("danetki", "spy", "quiz", "crop_guess", "custom_show", "clocktower"):
            return {
                "ok": False,
                "message": "Поддерживаются игры: башня (clocktower), шпион (spy), данетки (danetki), викторина (quiz), кроп (crop_guess), шоу (custom_show).",
            }

        async with self._lock:
            self._cancel_night_timer(chat_id)
            prev = await self.db.get_active_game(chat_id)
            if prev:
                await self.db.finish_game(prev["id"], status="replaced")

            # ---- 1. CLOCKTOWER («Башня: Секты и Фиалки») ----
            if gt == "clocktower":
                st = new_lobby_state(
                    chat_id=chat_id,
                    chat_title=chat_title,
                    starter_id=starter_id,
                    starter_name=starter_name,
                    night_timeout_sec=night_timeout_sec,
                )
                st["thread_id"] = int(thread_id or 0)
                if starter_id:
                    add_player_to_lobby(st, uid=starter_id, name=starter_name or "Ведущий-старт", username=starter_username)
                if players:
                    for item in players:
                        if isinstance(item, dict) and item.get("uid"):
                            add_player_to_lobby(
                                st,
                                uid=int(item["uid"]),
                                name=str(item.get("name") or item.get("display_name") or ""),
                                username=str(item.get("username") or ""),
                            )
                gid = await self.db.create_game(chat_id, gt, st)
                p_list = ", ".join(f"#{p['seat']} {p['name']}" for p in st["players"]) or "пока никого"
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "phase": "lobby",
                    "public_prompt": (
                        f"🕰 Открыто лобби **«Башня: Секты и Фиалки»** (#{gid})!\n"
                        f"Я — ваш Рассказчик. Пишите `+` в чат (или `/слигра +`), чтобы занять место у Башни (нужно от 5 игроков, до 15 + Странники).\n"
                        f"Уже за столом ({len(st['players'])}): {p_list}\n"
                        f"Когда все соберутся — напишите `/слигра старт` (или «Славик, раздавай роли»)."
                    ),
                }

            # ---- 2. SPY («Шпион») ----
            if gt == "spy":
                st_spy: dict[str, Any] = {
                    "phase": "lobby",
                    "topic": (topic or "").strip(),
                    "players": [],  # list[{"uid", "name", "username", "is_spy", "role_on_loc", "dm_ready"}]
                    "location": "",
                    "candidate_locations": [],
                    "spy_uids": [],
                    "spy": "",  # backward-compatible display name
                    "votes": {},  # str(voter_uid) -> target_uid
                    "vote_poll_id": "",
                    "vote_poll_options": [],
                    "started_at": time.time(),
                    "starter_id": int(starter_id or 0),
                    "thread_id": int(thread_id or 0),
                }
                if starter_id:
                    st_spy["players"].append({
                        "uid": int(starter_id), "name": starter_name or "Игрок 1",
                        "username": starter_username.lstrip("@"), "is_spy": False, "role_on_loc": "", "dm_ready": True,
                    })
                if players:
                    for item in players:
                        if isinstance(item, dict) and item.get("uid"):
                            uid_i = int(item["uid"])
                            if not any(x["uid"] == uid_i for x in st_spy["players"]):
                                st_spy["players"].append({
                                    "uid": uid_i, "name": str(item.get("name") or f"Игрок {len(st_spy['players'])+1}"),
                                    "username": str(item.get("username") or "").lstrip("@"),
                                    "is_spy": False, "role_on_loc": "", "dm_ready": True,
                                })
                        elif isinstance(item, str) and item.strip():
                            # Legacy string list compatibility (tests/direct calls without uids)
                            st_spy["players"].append({
                                "uid": 0, "name": item.strip()[:48], "username": "",
                                "is_spy": False, "role_on_loc": "", "dm_ready": False,
                            })
                # If caller passed >=3 concrete players directly, deal immediately!
                if len(st_spy["players"]) >= 3 and players:
                    deal_res = await self._deal_spy(st_spy, aux_model=aux_model)
                    gid = await self.db.create_game(chat_id, gt, st_spy)
                    return {
                        "ok": True,
                        "game_id": gid,
                        "game_type": gt,
                        "phase": "playing",
                        "dm_failures": deal_res.get("dm_failures") or [],
                        "public_prompt": deal_res["public_prompt"],
                    }
                gid = await self.db.create_game(chat_id, gt, st_spy)
                p_list = ", ".join(p["name"] for p in st_spy["players"]) or "пока никого"
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "phase": "lobby",
                    "public_prompt": (
                        f"🕵️ Открыто лобби игры **«Шпион»** (#{gid})!\n"
                        f"Пишите `+` в чат (или `/слигра +`), чтобы войти (нужно от 3 до 12 игроков). "
                        f"Роли и секретную локацию я выдам каждому в личку.\n"
                        f"Сейчас в лобби ({len(st_spy['players'])}): {p_list}\n"
                        f"Когда все зайдут — `/слигра старт` (или «Славик, раздавай»)."
                    ),
                }

            # ---- 3. DANETKI («Данетки» with anti-repeat & Clue Board) ----
            if gt == "danetki":
                past = await self.db.list_recent_game_sessions(chat_id, "danetki", limit=40)
                seen_hashes = {
                    _riddle_hash(str((r.get("state") or {}).get("riddle") or ""))
                    for r in past
                }
                item = await self._gen_danetka(topic, aux_model, seen_hashes=seen_hashes)
                st = {
                    "riddle": item["riddle"],
                    "answer": item["answer"],
                    "hint": item["hint"],
                    "topic": topic,
                    "hints_given": 0,
                    "clues": [],  # list[{"q": str, "a": str}] public detective board!
                    "started_at": time.time(),
                    "starter_id": int(starter_id or 0),
                    "thread_id": int(thread_id or 0),
                }
                gid = await self.db.create_game(chat_id, gt, st)
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "public_prompt": (
                        f"🕵️ **Данетка #{gid}**\n\n{st['riddle']}\n\n"
                        "Задавайте вопросы прямо в чат — я отвечаю «Да», «Нет» или «Несущественно» и веду доску открытых улик! (`/слигра подсказка`)"
                    ),
                }

            # ---- 4. QUIZ («Викторина» with anti-repeat, live round_scores & podium) ----
            if gt == "quiz":
                past = await self.db.list_recent_game_sessions(chat_id, "quiz", limit=40)
                seen_qs: set[str] = set()
                for r in past:
                    for q_item in ((r.get("state") or {}).get("questions") or []):
                        if isinstance(q_item, dict) and q_item.get("q"):
                            seen_qs.add(_riddle_hash(str(q_item["q"])))
                qs = await self._gen_quiz(topic, aux_model, seen_qs=seen_qs)
                st = {
                    "topic": topic or "общая эрудиция",
                    "questions": qs,
                    "q_idx": 0,
                    "round_scores": {},  # str(uid) -> {"name": str, "points": int}
                    "started_at": time.time(),
                    "starter_id": int(starter_id or 0),
                    "thread_id": int(thread_id or 0),
                }
                gid = await self.db.create_game(chat_id, gt, st)
                q0 = qs[0]
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "public_prompt": (
                        f"🎯 **Викторина #{gid}** (тема: {st['topic']}, вопросов: {len(qs)})\n\n"
                        f"**Вопрос 1/{len(qs)}** ({q0['points']} очк.):\n{q0['q']}"
                    ),
                }

            # ---- 5. CROP GUESS («Угадай по кропу» with Smart Detail Crop & Junk Filter) ----
            if gt == "crop_guess":
                if image_path and Path(image_path).is_file():
                    fp_pick = Path(image_path)
                    with Image.open(fp_pick) as im_p:
                        anchor = await asyncio.to_thread(_smart_crop_anchor, im_p)
                    crop_b = await asyncio.to_thread(_make_crop_stage, fp_pick, 1, anchor)
                    st = {
                        "media_id": 0,
                        "file_path": str(fp_pick),
                        "answer": (secret_label or fp_pick.stem)[:120],
                        "tags": "",
                        "anchor": [round(anchor[0], 3), round(anchor[1], 3)],
                        "stage": 1,
                        "points": 300,
                        "started_at": time.time(),
                        "starter_id": int(starter_id or 0),
                        "thread_id": int(thread_id or 0),
                    }
                    gid = await self.db.create_game(chat_id, gt, st)
                    return {
                        "ok": True,
                        "game_id": gid,
                        "game_type": gt,
                        "crop_bytes": crop_b,
                        "public_prompt": f"🔍 **Угадай картинку по кропу #{gid}** — Этап 1/4 (300 очков)!\nЧто изображено? (`/слигра дальше` — расширить кроп)",
                    }
                items = await self.db.list_chat_media_only(chat_id, limit=80)
                past_crops = await self.db.list_recent_game_sessions(chat_id, "crop_guess", limit=20)
                seen_crop_ids: set[int] = set()
                for rg in past_crops:
                    if isinstance(rg.get("state"), dict):
                        mid_r = int(rg["state"].get("media_id") or 0)
                        if mid_r > 0:
                            seen_crop_ids.add(mid_r)
                valid_photos: list[dict[str, Any]] = []
                for x in items:
                    if x.get("media_kind") != "photo" or not x.get("file_path"):
                        continue
                    fp = Path(str(x["file_path"]))
                    if not fp.is_file():
                        continue
                    try:
                        with Image.open(fp) as im_chk:
                            if im_chk.width < 320 or im_chk.height < 320:
                                continue
                            # Skip flat blank screenshots (low luminance variance)
                            if ImageStat.Stat(im_chk.convert("L")).stddev[0] < 14.0:
                                continue
                    except Exception:
                        continue
                    valid_photos.append(x)
                if not valid_photos:
                    return {"ok": False, "message": "В сейфе этого чата пока нет подходящих картинок (нужны фото ≥320px). Сохрани пару картинок через /слсейф!"}
                labeled_photos = [
                    x for x in valid_photos
                    if (
                        (str(x.get("title") or "").strip() and not str(x.get("title") or "").strip().lower().startswith(("фото от", "картинка от", "мем от")))
                        or len(str(x.get("vision_desc") or "").strip()) >= 8
                    )
                ]
                cand_pool = labeled_photos or valid_photos
                fresh_pool = [x for x in cand_pool if int(x.get("id") or 0) not in seen_crop_ids]
                pick = random.choice(fresh_pool or cand_pool)
                fp_pick = Path(str(pick["file_path"]))
                with Image.open(fp_pick) as im_p:
                    anchor = await asyncio.to_thread(_smart_crop_anchor, im_p)
                crop_b = await asyncio.to_thread(_make_crop_stage, fp_pick, 1, anchor)
                raw_title = str(pick.get("title") or "").strip()
                if not raw_title or raw_title.lower().startswith(("фото от", "картинка от", "мем от")):
                    ans_lbl = str(pick.get("vision_desc") or pick.get("tags") or raw_title or "Загаданная картинка")[:120]
                else:
                    ans_lbl = raw_title[:120]
                st = {
                    "media_id": pick["id"],
                    "file_path": str(fp_pick),
                    "answer": ans_lbl,
                    "tags": pick.get("tags") or "",
                    "anchor": [round(anchor[0], 3), round(anchor[1], 3)],
                    "stage": 1,
                    "points": 300,
                    "started_at": time.time(),
                    "starter_id": int(starter_id or 0),
                    "thread_id": int(thread_id or 0),
                }
                gid = await self.db.create_game(chat_id, gt, st)
                return {
                    "ok": True,
                    "game_id": gid,
                    "game_type": gt,
                    "crop_bytes": crop_b,
                    "public_prompt": f"🔍 **Угадай картинку по кропу #{gid}** — Этап 1/4 (300 очков)!\nЧто изображено? (`/слигра дальше` — расширить кроп)",
                }

            # ---- 6. CUSTOM SHOW («Авторское шоу» — Бункер / Слабое звено / ЧГК / Прожарка / Авторская угадайка) ----
            secret_clean = str(secret_label or "").strip()[:800]
            st_show = {
                "phase": "playing" if secret_clean else "lobby",
                "topic": (topic or "Авторское шоу Славика").strip(),
                "round": 1,
                "players": [],
                "round_scores": {},
                "cards": {},  # str(uid) -> secret card text
                "secret": secret_clean,
                "clues": [],
                "notes": [],
                "started_at": time.time(),
                "starter_id": int(starter_id or 0),
                "thread_id": int(thread_id or 0),
            }
            if starter_id:
                st_show["players"].append({"uid": int(starter_id), "name": starter_name or "Игрок 1", "username": starter_username.lstrip("@"), "status": "alive"})
            if players:
                for item in players:
                    if isinstance(item, dict) and item.get("uid"):
                        st_show["players"].append({"uid": int(item["uid"]), "name": str(item.get("name") or ""), "username": str(item.get("username") or "").lstrip("@"), "status": "alive"})
                    elif isinstance(item, str) and item.strip():
                        st_show["players"].append({"uid": 0, "name": item.strip()[:48], "username": "", "status": "alive"})
            gid = await self.db.create_game(chat_id, gt, st_show)
            pub_msg = (
                f"🎯 **Угадайка «{st_show['topic']}»** (#{gid}) запущена! Секретный ответ зафиксирован — кидайте версии прямо в чат."
                if secret_clean
                else (
                    f"🎬 **Шоу «{st_show['topic']}»** (#{gid}) запущено!\n"
                    "Пишите `+` чтобы зайти в состав участников. Я веду раунды, счёт, могу раздать секретные карточки в ЛС и запускать голосования!"
                )
            )
            return {
                "ok": True,
                "game_id": gid,
                "game_type": gt,
                "public_prompt": pub_msg,
            }

    async def _deal_spy(self, st: dict[str, Any], *, aux_model: str = "") -> dict[str, Any]:
        """Deal Spyfall location, per-player roles on location, Spy(ies), and deliver secret DMs."""
        players = st.get("players") or []
        custom_topic = (st.get("topic") or "").strip()
        all_locs = list(SPY_LOCATIONS.keys())
        if custom_topic and custom_topic in SPY_LOCATIONS:
            loc = custom_topic
        elif custom_topic and len(custom_topic) >= 3:
            loc = custom_topic
            if loc not in all_locs:
                all_locs.append(loc)
        else:
            loc = random.choice(all_locs)

        # Build 14-location candidate list including true location (so Spy can bluff & guess!)
        others = [x for x in all_locs if x != loc]
        random.shuffle(others)
        cand_locs = sorted([loc] + others[:13])
        st["location"] = loc
        st["candidate_locations"] = cand_locs

        n_spies = 2 if len(players) >= 8 else 1
        spy_indices = set(random.sample(range(len(players)), min(n_spies, len(players))))
        roles_pool = list(SPY_LOCATIONS.get(loc, ("Посетитель", "Местный", "Охранник", "Руководитель", "Новичок", "Специалист", "Гость", "Свидетель")))
        random.shuffle(roles_pool)

        spy_uids: list[int] = []
        spy_names: list[str] = []
        dms: list[dict[str, Any]] = []
        locs_text = ", ".join(cand_locs)

        for idx, p in enumerate(players):
            is_spy = idx in spy_indices
            p["is_spy"] = is_spy
            if is_spy:
                p["role_on_loc"] = "Шпион"
                if p.get("uid"):
                    spy_uids.append(int(p["uid"]))
                spy_names.append(p["name"])
            else:
                p["role_on_loc"] = roles_pool[idx % len(roles_pool)]

        for p in players:
            uid = int(p.get("uid") or 0)
            if not uid:
                continue
            if p["is_spy"]:
                partner_note = ""
                if len(spy_names) > 1:
                    other_s = [n for n in spy_names if n != p["name"]]
                    partner_note = f"\nТвой напарник-шпион: **{', '.join(other_s)}**."
                txt = (
                    f"🕵️ **ШПИОН — ТЫ ШПИОН!**{partner_note}\n"
                    f"Ты не знаешь локацию. Задавай осторожные вопросы, слушай ответы и постарайся угадать место!\n"
                    f"В любой момент можешь пойти ва-банк в чате: `локация: название` (или `шпион: название`).\n\n"
                    f"📍 Возможные локации партии ({len(cand_locs)}):\n{locs_text}"
                )
            else:
                txt = (
                    f"🌍 **ШПИОН — ТЫ МИРНЫЙ!**\n"
                    f"Секретная локация: **{loc}**\n"
                    f"Твоя роль на локации: **{p['role_on_loc']}**\n"
                    f"Не спали локацию слишком прямым ответом, вычисли Шпиона!\n\n"
                    f"📍 Список возможных локаций стола:\n{locs_text}"
                )
            dms.append({"uid": uid, "text": txt})

        st["spy_uids"] = spy_uids
        st["spy"] = ", ".join(spy_names)
        st["phase"] = "playing"
        st["votes"] = {}
        first_asker = random.choice(players)["name"] if players else "первый игрок"
        dm_fails = await self._deliver_dms(dms)
        warn_dm = ""
        if dm_fails:
            fail_names = []
            for f in dm_fails:
                fp = next((x for x in players if int(x.get("uid") or 0) == int(f["uid"])), None)
                if fp:
                    fp["dm_ready"] = False
                    fail_names.append(f"@{fp['username']}" if fp.get("username") else fp["name"])
            if fail_names:
                warn_dm = f"\n⚠️ Не смог написать в ЛС ({', '.join(fail_names)}) — напишите мне любое слово в ЛС @{self._bot_username} и я повторю роль!"

        pub = (
            f"🕵️ **Шпион начался!** Игроков: {len(players)} (шпионов: {n_spies}).\n"
            f"Секретные локации и роли разосланы в ЛС!{warn_dm}\n"
            f"📍 Возможные локации стола: {locs_text}\n\n"
            f"Первый вопрос задаёт **{first_asker}**! Когда созреете для обвинения — `/слигра голосование` (или «Славик, запускай голосование»)."
        )
        return {"ok": True, "public_prompt": pub, "dm_failures": dm_fails}

    # ---------------- ADVANCING GAME ACTIONS ----------------

    async def advance_action(
        self,
        chat_id: int,
        action: str,
        *,
        user_id: int = 0,
        user_name: str = "",
        username: str = "",
        points: int = 0,
        target: str = "",
        role: str = "",
        data: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """Unified action dispatcher across all 6 game modes."""
        act = (action or "").strip().lower()
        payload = data if isinstance(data, dict) else {}

        async with self._lock:
            g = await self.db.get_active_game(chat_id)
            if not g:
                return {"ok": False, "message": "Активной игры в этом чате нет."}
            st = dict(g["state"])
            gt = g["game_type"]

            if act in ("finish", "stop", "end", "close", "отмена", "стоп", "завершить"):
                self._cancel_night_timer(chat_id)
                await self.db.finish_game(g["id"], status="finished")
                return {"ok": True, "finished": True, "message": f"Игра «{gt}» завершена."}

            # =============== CLOCKTOWER («Башня: Секты и Фиалки») ===============
            if gt == "clocktower":
                return await self._handle_clocktower_action(
                    chat_id, g["id"], st, act,
                    user_id=user_id, user_name=user_name, username=username,
                    target=target, role=role, payload=payload,
                )

            # =============== SPY («Шпион») ===============
            if gt == "spy":
                return await self._handle_spy_action(
                    chat_id, g["id"], st, act,
                    user_id=user_id, user_name=user_name, username=username,
                    points=points, target=target, payload=payload,
                )

            # =============== DANETKI («Данетки») ===============
            if gt == "danetki":
                if act == "hint":
                    st["hints_given"] = int(st.get("hints_given") or 0) + 1
                    await self.db.update_game_state(g["id"], st)
                    return {"ok": True, "hint": st.get("hint") or "Подумай нестандартно!"}
                if act in ("add_clue", "clue"):
                    clue_q = str(payload.get("q") or target or "").strip()[:160]
                    clue_a = str(payload.get("a") or role or "Да").strip()[:40]
                    if clue_q:
                        st.setdefault("clues", []).append({"q": clue_q, "a": clue_a})
                        st["clues"] = st["clues"][-15:]
                        await self.db.update_game_state(g["id"], st)
                        return {"ok": True, "clues_count": len(st["clues"]), "message": f"Улика добавлена: {clue_q} → {clue_a}"}
                    return {"ok": False, "message": "Укажи текст улики в target или data.q."}
                if act == "assist" and user_id:
                    pts = points if points > 0 else 50
                    tot = await self.db.add_game_score(chat_id, user_id, user_name, pts, win=False)
                    return {"ok": True, "awarded": pts, "total_points": tot, "winner": user_name}
                if act in ("award", "award_points", "score", "points", "give_points"):
                    pts = points if points > 0 else 200
                    tot = await self.db.add_game_score(chat_id, user_id, user_name, pts, win=True) if user_id else pts
                    await self.db.finish_game(g["id"], status="finished")
                    return {"ok": True, "awarded": pts, "total_points": tot, "winner": user_name, "answer": st.get("answer", ""), "finished": True}
                return {"ok": False, "message": f"Неизвестное действие '{act}' для danetki. Доступные move: add_clue, assist, award, hint, finish."}

            # =============== QUIZ («Викторина») ===============
            if gt == "quiz":
                qs = st.get("questions") or []
                idx = int(st.get("q_idx") or 0)
                if act in ("award", "award_points", "score", "points", "give_points"):
                    cur_q = qs[idx] if 0 <= idx < len(qs) else {}
                    pts = points if points > 0 else int(cur_q.get("points") or 100)
                    tot = await self.db.add_game_score(chat_id, user_id, user_name, pts, win=False) if user_id else pts
                    if user_id:
                        rs = st.setdefault("round_scores", {})
                        rec = rs.get(str(user_id)) or {"name": user_name or f"id={user_id}", "points": 0}
                        rec["name"] = user_name or rec["name"]
                        rec["points"] = int(rec["points"]) + pts
                        rs[str(user_id)] = rec
                    # Auto-advance to next question immediately so Host doesn't need an extra turn!
                    prev_ans = cur_q.get("a", "")
                    nxt = idx + 1
                    if nxt >= len(qs):
                        podium_txt, mvp = await self._finalize_quiz_podium(chat_id, g["id"], st)
                        return {
                            "ok": True, "awarded": pts, "total_points": tot, "winner": user_name,
                            "prev_answer": prev_ans, "finished": True, "podium": podium_txt, "mvp": mvp,
                        }
                    st["q_idx"] = nxt
                    await self.db.update_game_state(g["id"], st)
                    nq = qs[nxt]
                    return {
                        "ok": True, "awarded": pts, "total_points": tot, "winner": user_name,
                        "prev_answer": prev_ans, "q_idx": nxt + 1, "total_q": len(qs),
                        "next_question": f"**Вопрос {nxt + 1}/{len(qs)}** ({nq['points']} очк.):\n{nq['q']}",
                    }
                if act == "next_question":
                    prev_ans = qs[idx].get("a", "") if 0 <= idx < len(qs) else ""
                    nxt = idx + 1
                    if nxt >= len(qs):
                        podium_txt, mvp = await self._finalize_quiz_podium(chat_id, g["id"], st)
                        return {"ok": True, "finished": True, "prev_answer": prev_ans, "podium": podium_txt, "mvp": mvp}
                    st["q_idx"] = nxt
                    await self.db.update_game_state(g["id"], st)
                    nq = qs[nxt]
                    return {
                        "ok": True, "prev_answer": prev_ans, "q_idx": nxt + 1, "total_q": len(qs),
                        "next_question": f"**Вопрос {nxt + 1}/{len(qs)}** ({nq['points']} очк.):\n{nq['q']}",
                    }
                if act == "hint":
                    cur_a = str((qs[idx] if 0 <= idx < len(qs) else {}).get("a") or "")
                    h_txt = f"Начинается на «{cur_a[:2]}…» (длина {len(cur_a)} симв.)" if len(cur_a) >= 3 else "Ответ очень короткий!"
                    return {"ok": True, "hint": h_txt}
                return {"ok": False, "message": f"Неизвестное действие '{act}' для quiz. Доступные move: award, next_question, hint, finish."}

            # =============== CROP GUESS («Угадай по кропу») ===============
            if gt == "crop_guess":
                anchor_raw = st.get("anchor") or [0.5, 0.5]
                anchor = (float(anchor_raw[0]), float(anchor_raw[1]))
                fp = Path(str(st["file_path"]))
                if act == "next_crop":
                    nst = min(4, int(st.get("stage") or 1) + 1)
                    pts_map = {1: 300, 2: 200, 3: 100, 4: 0}
                    st["stage"] = nst
                    st["points"] = pts_map.get(nst, 0)
                    crop_b = await asyncio.to_thread(_make_crop_stage, fp, nst, anchor)
                    if nst >= 4:
                        await self.db.finish_game(g["id"], status="finished")
                        return {"ok": True, "stage": nst, "crop_bytes": crop_b, "revealed": True, "answer": st.get("answer", "")}
                    await self.db.update_game_state(g["id"], st)
                    return {"ok": True, "stage": nst, "points": st["points"], "crop_bytes": crop_b}
                if act in ("award", "award_points", "score", "points", "give_points"):
                    pts = points if points > 0 else int(st.get("points") or 150)
                    tot = await self.db.add_game_score(chat_id, user_id, user_name, pts, win=True) if user_id else pts
                    await self.db.finish_game(g["id"], status="finished")
                    # Always return full 100% original image on win so the chat sees the reveal!
                    full_b = await asyncio.to_thread(_make_crop_stage, fp, 4, anchor) if fp.is_file() else None
                    return {
                        "ok": True, "awarded": pts, "total_points": tot, "winner": user_name,
                        "answer": st.get("answer", ""), "crop_bytes": full_b, "revealed": True, "finished": True,
                    }
                if act == "hint":
                    return {"ok": True, "hint": f"Теги/тема: {st.get('tags') or 'смотри детали на краях кадра!'}"}
                return {"ok": False, "message": f"Неизвестное действие '{act}' для crop_guess. Доступные move: award, next_crop, hint, finish."}

            # =============== CUSTOM SHOW («Авторское шоу») ===============
            if gt == "custom_show":
                if act == "join":
                    if user_id and not any(int(p.get("uid") or 0) == int(user_id) for p in st.get("players") or []):
                        st.setdefault("players", []).append({"uid": int(user_id), "name": user_name or f"id={user_id}", "username": username.lstrip("@"), "status": "alive"})
                        await self.db.update_game_state(g["id"], st)
                    return {"ok": True, "players_count": len(st.get("players") or []), "message": f"{user_name} в составе шоу!"}
                if act == "leave":
                    if st.get("phase") == "lobby":
                        st["players"] = [p for p in (st.get("players") or []) if int(p.get("uid") or 0) != int(user_id)]
                        await self.db.update_game_state(g["id"], st)
                        return {"ok": True, "players_count": len(st["players"]), "message": f"{user_name} вышел из состава шоу."}
                    for p in st.get("players") or []:
                        if int(p.get("uid") or 0) == int(user_id):
                            p["status"] = "left"
                            await self.db.update_game_state(g["id"], st)
                            return {"ok": True, "player": p["name"], "status": "left", "message": f"{p['name']} покинул шоу (выбыл из раунда)."}
                    return {"ok": False, "message": "Ты не числишься среди участников шоу."}
                if act in ("deal", "start", "start_round"):
                    pls = st.get("players") or []
                    if len(pls) < 2:
                        return {"ok": False, "message": f"Для старта шоу нужно минимум 2 участника (сейчас {len(pls)})."}
                    st["phase"] = "playing"
                    st["round"] = max(1, int(st.get("round") or 1))
                    await self.db.update_game_state(g["id"], st)
                    names_s = ", ".join(p["name"] for p in pls)
                    return {
                        "ok": True,
                        "phase": "playing",
                        "round": st["round"],
                        "players_count": len(pls),
                        "public_prompt": f"🎬 **Шоу «{st['topic']}» — Раунд {st['round']} стартовал!**\nУчастники ({len(pls)}): {names_s}.\nПоехали! Если нужны секретные карточки ролей в ЛС — скажите мне, и я раздам.",
                    }
                if act == "next_round":
                    st["phase"] = "playing"
                    st["round"] = int(st.get("round") or 1) + 1
                    await self.db.update_game_state(g["id"], st)
                    return {"ok": True, "round": st["round"], "message": f"Раунд {st['round']} начался!"}
                if act == "set_status":
                    new_st = str(payload.get("status") or role or "eliminated").strip()[:32]
                    for p in st.get("players") or []:
                        if (user_id and int(p.get("uid") or 0) == int(user_id)) or (target and target.lower() in str(p.get("name") or "").lower()):
                            p["status"] = new_st
                            await self.db.update_game_state(g["id"], st)
                            return {"ok": True, "player": p["name"], "status": new_st}
                    return {"ok": False, "message": "Участник не найден в шоу."}
                if act == "deal_cards":
                    # Secretly DM custom cards (e.g., Bunker traits) to each player (exact uid/name or fuzzy prefix/username match)
                    cards_map = payload.get("cards") if isinstance(payload.get("cards"), dict) else {}
                    if not cards_map and payload:
                        # Tolerate top-level dict data={"Алиса": "текст", ...}
                        cards_map = {str(k): str(v) for k, v in payload.items() if k not in ("chat_id", "cards") and isinstance(v, (str, int, float)) and str(v).strip()}
                    if not cards_map:
                        p_hint = ", ".join(f"'{p['name']}': 'роль/карточка'" for p in (st.get("players") or [])[:4])
                        return {
                            "ok": False,
                            "dealt": 0,
                            "message": f"Передай словарь секретных карточек в data={{'cards': {{{p_hint}}}}}, чтобы я отправил их игрокам в ЛС!",
                        }
                    low_map = {str(k).strip().lstrip("@").lower(): str(v) for k, v in cards_map.items() if str(k).strip()}
                    dms = []
                    for p in st.get("players") or []:
                        uid_p = int(p.get("uid") or 0)
                        pname_l = str(p.get("name") or "").strip().lower()
                        pun_l = str(p.get("username") or "").strip().lstrip("@").lower()
                        first_tok = pname_l.split()[0] if pname_l else ""
                        c_txt = (
                            cards_map.get(str(uid_p))
                            or cards_map.get(p["name"])
                            or low_map.get(pname_l)
                            or (low_map.get(pun_l) if pun_l else None)
                            or (low_map.get(first_tok) if first_tok else None)
                            or next((v for k_l, v in low_map.items() if len(k_l) >= 3 and (k_l in pname_l or pname_l.startswith(k_l) or (first_tok and k_l[:4] == first_tok[:4]))), None)
                        )
                        if uid_p and c_txt:
                            st.setdefault("cards", {})[str(uid_p)] = str(c_txt)
                            dms.append({"uid": uid_p, "text": f"🎬 **Шоу «{st['topic']}» — Твоя секретная карточка:**\n{c_txt}"})
                    st["phase"] = "playing"
                    await self.db.update_game_state(g["id"], st)
                    fails = await self._deliver_dms(dms)
                    return {"ok": True, "dealt": len(dms) - len(fails), "dm_failures": fails}
                if act == "set_secret":
                    new_sec = str(payload.get("secret") or payload.get("answer") or target or role or "").strip()[:800]
                    if not new_sec:
                        return {"ok": False, "message": "Передай секретный ответ в data={'secret': '...'} или target."}
                    st["secret"] = new_sec
                    st["phase"] = "playing"
                    if payload.get("reset_clues"):
                        st["clues"] = []
                    await self.db.update_game_state(g["id"], st)
                    return {"ok": True, "secret_saved": True, "round": st.get("round", 1)}
                if act in ("add_clue", "clue", "hint"):
                    clue_txt = str(payload.get("clue") or payload.get("hint") or target or role or "").strip()[:240]
                    if not clue_txt:
                        return {"ok": False, "message": "Передай текст подсказки/улики в target или data={'clue': '...'}."}
                    clues_l = list(st.get("clues") or [])
                    if clue_txt not in clues_l:
                        clues_l.append(clue_txt)
                    st["clues"] = clues_l[-20:]
                    await self.db.update_game_state(g["id"], st)
                    return {"ok": True, "clues_count": len(st["clues"]), "clue": clue_txt}
                if act in ("award", "award_points", "score", "points", "give_points"):
                    pts = points if points > 0 else 100
                    tot = await self.db.add_game_score(chat_id, user_id, user_name, pts, win=bool(payload.get("win"))) if user_id else pts
                    if user_id:
                        rs = st.setdefault("round_scores", {})
                        rec = rs.get(str(user_id)) or {"name": user_name, "points": 0}
                        rec["name"] = user_name or rec["name"]
                        rec["points"] = int(rec["points"]) + pts
                        rs[str(user_id)] = rec
                        await self.db.update_game_state(g["id"], st)
                    return {"ok": True, "awarded": pts, "total_points": tot, "winner": user_name}
                return {"ok": False, "message": f"Неизвестное действие '{act}' для custom_show. Доступные move: join, leave, deal, deal_cards, set_secret, add_clue, next_round, set_status, award, finish."}

            return {"ok": False, "message": f"Неизвестный тип игры {gt}."}

    async def _finalize_quiz_podium(self, chat_id: int, game_id: int, st: dict[str, Any]) -> tuple[str, str]:
        rs = st.get("round_scores") or {}
        ranked = sorted(rs.items(), key=lambda kv: -int(kv[1].get("points") or 0))
        mvp_name = ""
        lines = ["🏆 **Итоги викторины:**"]
        medals = ("🥇", "🥈", "🥉")
        for i, (uid_s, rec) in enumerate(ranked[:5]):
            m = medals[i] if i < 3 else f"{i + 1}."
            lines.append(f"{m} **{rec['name']}** — {rec['points']} очк.")
            if i == 0 and uid_s.isdigit():
                mvp_name = rec["name"]
                await self.db.add_game_score(chat_id, int(uid_s), mvp_name, 0, win=True)
        if not ranked:
            lines.append("Никто не набрал очков в этой партии — реванш?")
        await self.db.finish_game(game_id, status="finished")
        return "\n".join(lines), mvp_name

    # ---------------- SPY ACTION ENGINE ----------------

    async def _handle_spy_action(
        self, chat_id: int, game_id: int, st: dict[str, Any], act: str,
        *, user_id: int, user_name: str, username: str, points: int, target: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        players = st.setdefault("players", [])
        if act == "join":
            if st.get("phase") != "lobby":
                return {"ok": False, "message": "Партия «Шпион» уже идёт — жди следующий раунд!"}
            if user_id and not any(int(p.get("uid") or 0) == int(user_id) for p in players):
                players.append({"uid": int(user_id), "name": user_name or f"Игрок {len(players)+1}", "username": username.lstrip("@"), "is_spy": False, "role_on_loc": "", "dm_ready": True})
                await self.db.update_game_state(game_id, st)
            return {"ok": True, "players_count": len(players), "players": [p["name"] for p in players], "message": f"{user_name} в лобби «Шпиона» ({len(players)} чел.)."}

        if act == "leave":
            if st.get("phase") != "lobby":
                return {"ok": False, "message": "Партия уже идёт."}
            players[:] = [p for p in players if int(p.get("uid") or 0) != int(user_id)]
            await self.db.update_game_state(game_id, st)
            return {"ok": True, "players_count": len(players), "message": f"{user_name} вышел из лобби."}

        if act in ("deal", "start_round", "start"):
            if len(players) < 3:
                return {"ok": False, "message": f"Для «Шпиона» нужно минимум 3 игрока (сейчас {len(players)})."}
            res = await self._deal_spy(st)
            await self.db.update_game_state(game_id, st)
            return res

        if act == "start_vote":
            if st.get("phase") != "playing":
                return {"ok": False, "message": "Сначала раздайте роли!"}
            opts = [p["name"][:95] for p in players[:10]]
            poll_res = await self._post_group_poll(chat_id, "🕵️ Кто Шпион? (голосование за обвинение)", opts)
            st["votes"] = {}
            st["vote_poll_id"] = str(poll_res.get("poll_id") or "")
            st["vote_poll_options"] = opts
            await self.db.update_game_state(game_id, st)
            return {"ok": True, "poll": poll_res, "options": opts, "message": "Голосование «Кто Шпион?» открыто (можно голосовать в опросе или текстом `голос Имя` / `голосую за Имя`)."}

        if act == "vote":
            tgt_q = (target or str(payload.get("target") or "")).strip().lower()
            tp = next((p for p in players if tgt_q and (tgt_q in p["name"].lower() or (p.get("username") and tgt_q == p["username"].lower()))), None)
            if not tp:
                return {"ok": False, "message": f"Игрок «{target}» не найден в партии."}
            st.setdefault("votes", {})[str(user_id or user_name)] = tp["name"]
            await self.db.update_game_state(game_id, st)
            tally: dict[str, int] = {}
            for v in st["votes"].values():
                tally[v] = tally.get(v, 0) + 1
            return {"ok": True, "voted_for": tp["name"], "tally": tally}

        if act == "resolve_vote":
            tally: dict[str, int] = {}
            for v in (st.get("votes") or {}).values():
                tally[v] = tally.get(v, 0) + 1
            if not tally:
                return {"ok": False, "message": "Пока никто не проголосовал!"}
            top_cnt = max(tally.values())
            top_tied = [k for k, v in tally.items() if v == top_cnt]
            if len(top_tied) > 1:
                st["votes"] = {}
                await self.db.update_game_state(game_id, st)
                return {
                    "ok": True,
                    "tie": True,
                    "finished": False,
                    "tied_players": top_tied,
                    "votes": top_cnt,
                    "message": f"⚖️ Ничья в голосовании ({top_cnt} гол.): {', '.join(top_tied)}! Голоса сброшены — переголосуйте!",
                }
            top_name = top_tied[0]
            accused = next((p for p in players if p["name"] == top_name), None)
            if not accused:
                return {"ok": False, "message": "Обвиняемый не найден."}
            loc = st.get("location", "?")
            spies = [p for p in players if p.get("is_spy")]
            if accused.get("is_spy"):
                for p in players:
                    if not p.get("is_spy") and p.get("uid"):
                        await self.db.add_game_score(chat_id, int(p["uid"]), p["name"], 250, win=True)
                await self.db.finish_game(game_id, status="finished")
                return {
                    "ok": True, "winner_team": "civilians", "accused": top_name, "votes": top_cnt,
                    "location": loc, "spies": [p["name"] for p in spies], "finished": True,
                    "message": f"🎯 Поймали! **{top_name}** действительно был Шпионом! Локация: **{loc}**. Мирным +250 очк.!",
                }
            for sp in spies:
                if sp.get("uid"):
                    await self.db.add_game_score(chat_id, int(sp["uid"]), sp["name"], 350, win=True)
            await self.db.finish_game(game_id, status="finished")
            return {
                "ok": True, "winner_team": "spy", "accused": top_name, "votes": top_cnt,
                "location": loc, "spies": [p["name"] for p in spies], "finished": True,
                "message": f"🕵️ Промах! **{top_name}** был мирным ({accused.get('role_on_loc', '')})! Победил Шпион: **{st.get('spy')}**! Локация: **{loc}**.",
            }

        if act == "spy_guess":
            guess = (target or str(payload.get("location") or "")).strip()
            true_loc = str(st.get("location") or "")
            spies = [p for p in players if p.get("is_spy")]
            g_norm = re.sub(r"[^a-zа-яё0-9\s]", "", guess.lower().replace("ё", "е")).strip()
            t_norm = re.sub(r"[^a-zа-яё0-9\s]", "", true_loc.lower().replace("ё", "е")).strip()
            if len(g_norm) < 3:
                return {"ok": False, "message": "Назови полное название локации (минимум 3 буквы)."}
            g_words = set(w for w in g_norm.split() if len(w) >= 3)
            t_words = set(w for w in t_norm.split() if len(w) >= 3)
            hit = bool(
                g_norm == t_norm
                or (len(g_norm) >= 4 and (g_norm in t_norm or t_norm in g_norm) and (bool(g_words & t_words) or len(g_norm) >= len(t_norm) * 0.6))
            )
            await self.db.finish_game(game_id, status="finished")
            if hit:
                for sp in spies:
                    if sp.get("uid"):
                        await self.db.add_game_score(chat_id, int(sp["uid"]), sp["name"], 400, win=True)
                return {
                    "ok": True, "winner_team": "spy", "guess": guess, "location": true_loc, "finished": True,
                    "message": f"🕵️ Шпион ({st.get('spy')}) угадал локацию **{true_loc}** и забирает победу (+400 очк.)!",
                }
            for p in players:
                if not p.get("is_spy") and p.get("uid"):
                    await self.db.add_game_score(chat_id, int(p["uid"]), p["name"], 250, win=True)
            return {
                "ok": True, "winner_team": "civilians", "guess": guess, "location": true_loc, "finished": True,
                "message": f"💥 Шпион ({st.get('spy')}) назвал «{guess}» и промахнулся! Настоящая локация: **{true_loc}**. Победа мирных!",
            }

        if act in ("award", "award_points", "score", "points", "give_points"):
            pts = points if points > 0 else 250
            tot = await self.db.add_game_score(chat_id, user_id, user_name, pts, win=True) if user_id else pts
            await self.db.finish_game(game_id, status="finished")
            return {"ok": True, "awarded": pts, "total_points": tot, "winner": user_name, "location": st.get("location"), "spy": st.get("spy"), "finished": True}

        if act == "hint":
            return {"ok": True, "hint": "Спрашивайте про детали, ощущения и привычки на локации, но не называйте её прямо!"}

        return {"ok": False, "message": f"Неизвестное действие '{act}' для spy. Доступные move: join, leave, deal, start_vote, vote, resolve_vote, spy_guess, hint, finish."}

    # ---------------- CLOCKTOWER («Башня: Секты и Фиалки») ACTION ENGINE ----------------

    async def _handle_clocktower_action(
        self, chat_id: int, game_id: int, st: dict[str, Any], act: str,
        *, user_id: int, user_name: str, username: str, target: str, role: str, payload: dict[str, Any],
    ) -> dict[str, Any]:
        if act == "join":
            is_tr = bool(payload.get("traveller")) or (st.get("phase") != "lobby")
            ok, msg, entry = add_player_to_lobby(
                st,
                uid=user_id,
                name=user_name,
                username=username,
                is_traveller=is_tr,
                traveller_role_id=str(payload.get("role") or role or ""),
                traveller_alignment=str(payload.get("alignment") or "good"),
            )
            if ok:
                await self.db.update_game_state(game_id, st)
                # Silently ping DM if traveller joined mid-game so they immediately know their alignment
                if is_tr and entry and st.get("phase") != "lobby":
                    spec = ROLES_BY_ID.get(entry["role_id"])
                    al_ru = "🔵 ДОБРО" if entry["alignment"] == "good" else "🔴 ЗЛО"
                    await self._deliver_dm(
                        entry["uid"],
                        f"🟣 Ты вошёл в «Башню» как Странник **{spec.name_ru if spec else entry['role_id']}**!\n"
                        f"Твоя секретная команда: **{al_ru}**\nСпособность: {spec.ability_ru if spec else ''}",
                    )
            return {"ok": ok, "message": msg, "players_count": len(st.get("players") or [])}

        if act == "leave":
            ok, msg = remove_player_from_lobby(st, user_id)
            if ok:
                await self.db.update_game_state(game_id, st)
            return {"ok": ok, "message": msg, "players_count": len(st.get("players") or [])}

        if act in ("set_timeout", "timer"):
            sec = max(60, min(600, int(payload.get("seconds") or payload.get("night_timeout_sec") or 180)))
            st["night_timeout_sec"] = sec
            await self.db.update_game_state(game_id, st)
            return {"ok": True, "night_timeout_sec": sec, "message": f"Тайм-аут ночного хода в ЛС установлен: {sec} сек."}

        if act in ("deal", "start_round", "start"):
            if st.get("phase") != "lobby":
                return {"ok": False, "message": "Партия уже запущена!"}
            ok, msg = setup_game(
                st,
                demon_id=str(payload.get("demon") or role or ""),
                force_roles=payload.get("roles") if isinstance(payload.get("roles"), list) else None,
            )
            if not ok:
                return {"ok": False, "message": msg}
            role_dms = build_role_deal_dms(st)
            night_dms = start_night_phase(st, is_first_night=True)
            await self.db.update_game_state(game_id, st)
            dm_fails = await self._deliver_dms(role_dms + night_dms)
            tid_deal = int(st.get("thread_id") or 0)
            if st.get("phase") in ("first_night", "other_night"):
                self._schedule_night_timer(chat_id)
                try:
                    png = await asyncio.to_thread(render_town_square, st)
                    await self._post_group_photo(chat_id, png, "town_square_night1.png", f"🌙 Первая ночь в Башне! {msg}", thread_id=tid_deal)
                except Exception:
                    pass
                phase_msg = "Роли выданы в ЛС, Первая ночь началась!"
            else:
                await self._announce_clocktower_dawn_or_win(chat_id, game_id, st)
                phase_msg = f"Роли выданы в ЛС, Первая ночь прошла мгновенно — наступил День {st.get('day_num', 1)}!"
            fail_mentions = []
            for f in dm_fails:
                fp = get_player(st, int(f["uid"]))
                if fp:
                    fp["dm_ready"] = False
                    fail_mentions.append(f"@{fp['username']}" if fp.get("username") else fp["name"])
            if fail_mentions:
                await self.db.update_game_state(game_id, st)
            warn_s = f" ⚠️ Закрыта личка у: {', '.join(fail_mentions)} — напишите мне в ЛС @{self._bot_username}!" if fail_mentions else ""
            return {"ok": True, "phase": st["phase"], "dm_failures": dm_fails, "message": f"{msg} {phase_msg}{warn_s}"}

        if act == "town_square":
            try:
                png = await asyncio.to_thread(render_town_square, st)
                await self._post_group_photo(chat_id, png, "town_square.png", f"🕰 Площадь Башни — День {st.get('day_num', 0)}")
                return {"ok": True, "message": "Карта Площади Башни отправлена в чат."}
            except Exception as e_ts:
                return {"ok": False, "message": f"Не удалось отрисовать Площадь Башни: {str(e_ts)[:120]}"}

        if act == "night_choice":
            raw_choice = str(payload.get("choice") or f"{target} {role}".strip()).strip()
            actor_u = int(payload.get("actor_uid") or user_id or get_current_awaited_dm_uid(st))
            res = submit_night_choice(st, actor_u, raw_choice, is_autopilot=bool(payload.get("autopilot")))
            await self.db.update_game_state(game_id, st)
            if res.get("reply_dm") and actor_u:
                await self._deliver_dm(actor_u, res["reply_dm"])
            if res.get("extra_dms"):
                await self._deliver_dms(res["extra_dms"])
            if res.get("night_finished"):
                await self._announce_clocktower_dawn_or_win(chat_id, game_id, st)
            elif st.get("phase") in ("first_night", "other_night"):
                self._schedule_night_timer(chat_id)
            return res

        if act == "open_nominations":
            ok, msg = open_nominations(st)
            if ok:
                await self.db.update_game_state(game_id, st)
            return {"ok": ok, "message": msg}

        if act in ("nominate", "exile"):
            res = create_nomination(st, user_id, target or str(payload.get("target") or ""), is_exile=(act == "exile"))
            if not res.get("ok"):
                return res
            if res.get("winner"):
                await self.db.update_game_state(game_id, st)
                await self._finalize_clocktower(chat_id, game_id, st)
                return res
            # Primary voting channel = Native Non-Anonymous Telegram Poll (+ text voting works in parallel!)
            if res.get("poll_question") and res.get("poll_options"):
                poll_res = await self._post_group_poll(chat_id, res["poll_question"], res["poll_options"])
                if st.get("active_vote") and poll_res.get("poll_id"):
                    st["active_vote"]["poll_id"] = str(poll_res["poll_id"])
                    st["active_vote"]["poll_msg_id"] = int(poll_res.get("msg_id") or 0)
                    res["poll"] = poll_res
            await self.db.update_game_state(game_id, st)
            return res

        if act == "vote":
            yes = bool(payload.get("yes", True)) if "yes" in payload else (str(target or "+").strip().lower() not in ("-", "нет", "против", "no"))
            res = record_vote_choice(st, user_id, yes, retract=bool(payload.get("retract")))
            if res.get("ok"):
                await self.db.update_game_state(game_id, st)
            return res

        if act == "close_vote":
            res = close_active_vote(st)
            await self.db.update_game_state(game_id, st)
            if res.get("winner"):
                await self._finalize_clocktower(chat_id, game_id, st)
            return res

        if act == "beggar_gift":
            res = apply_beggar_token_gift(st, user_id, target or str(payload.get("beggar") or ""))
            if res.get("ok"):
                await self.db.update_game_state(game_id, st)
                if res.get("dm_to_beggar"):
                    await self._deliver_dms([res["dm_to_beggar"]])
            return res

        if act == "judge":
            res = apply_judge_verdict(st, user_id, role or target or str(payload.get("verdict") or "execute"))
            await self.db.update_game_state(game_id, st)
            if res.get("winner"):
                await self._finalize_clocktower(chat_id, game_id, st)
            return res

        if act == "juggle":
            res = record_juggler_guesses(st, user_id, target or str(payload.get("guesses") or ""))
            if res.get("ok"):
                await self.db.update_game_state(game_id, st)
            return res

        if act == "klutz_pick":
            kp_uid = int(st.get("klutz_pending_uid") or user_id)
            tp = find_player_by_query(st, target or str(payload.get("target") or ""))
            if not tp:
                return {"ok": False, "message": "Не найден живой игрок для выбора Растяпы."}
            res = apply_klutz_pick(st, kp_uid, int(tp["uid"]))
            await self.db.update_game_state(game_id, st)
            if res.get("winner"):
                await self._finalize_clocktower(chat_id, game_id, st)
            return res

        if act == "madness_execute":
            tp = find_player_by_query(st, target or user_name or str(user_id))
            if not tp:
                return {"ok": False, "message": "Игрок для казни за безумие не найден."}
            res = apply_madness_execution(st, int(tp["uid"]), reason=str(payload.get("reason") or "нарушение безумия"))
            await self.db.update_game_state(game_id, st)
            if res.get("winner"):
                await self._finalize_clocktower(chat_id, game_id, st)
            return res

        if act == "sweetheart_drunk":
            tp = find_player_by_query(st, target or user_name or str(user_id))
            if not tp:
                return {"ok": False, "message": "Игрок для пьянства Милашки не найден."}
            ok, msg = apply_sweetheart_drunk(st, int(tp["uid"]))
            if ok:
                await self.db.update_game_state(game_id, st)
            return {"ok": ok, "message": msg}

        if act == "savant_done":
            uid_s = str(int(payload.get("uid") or user_id or 0))
            if uid_s != "0":
                st.setdefault("savant_used_day", {})[uid_s] = int(st.get("day_num") or 1)
                await self.db.update_game_state(game_id, st)
            return {"ok": True, "message": "Дневная сводка Саванта отмечена как выданная."}

        if act == "artist_done":
            uid_a = int(payload.get("uid") or user_id or 0)
            if uid_a and uid_a not in st.setdefault("artist_used_uids", []):
                st["artist_used_uids"].append(uid_a)
                await self.db.update_game_state(game_id, st)
            return {"ok": True, "message": "Вопрос Художника отмечен как использованный."}

        if act == "whisper":
            res = prepare_whisper(st, user_id, target or str(payload.get("target") or ""), str(payload.get("text") or role or ""))
            if res.get("ok"):
                await self._deliver_dms([res["dm_to_target"]])
                await self._post_group_text(chat_id, res["group_notice"])
            return res

        if act in ("dusk", "end_day", "start_night", "next_night"):
            res = end_day_dusk(st)
            if not res.get("ok"):
                return res
            if res.get("winner"):
                await self.db.update_game_state(game_id, st)
                await self._finalize_clocktower(chat_id, game_id, st)
                return res
            if res.get("klutz_pending"):
                await self.db.update_game_state(game_id, st)
                return res
            if res.get("go_to_night"):
                night_dms = start_night_phase(st, is_first_night=False)
                await self.db.update_game_state(game_id, st)
                await self._deliver_dms(night_dms)
                ex_info = res.get("executed")
                ex_prefix = f"{ex_info.get('msg')}\n" if isinstance(ex_info, dict) and ex_info.get("msg") else ""
                if st.get("phase") == "other_night":
                    self._schedule_night_timer(chat_id)
                    return {"ok": True, "phase": "other_night", "night_num": st["night_num"], "executed": ex_info, "message": f"{ex_prefix}🌙 Закат! Наступила Ночь {st['night_num']}. Город засыпает, активные роли получают запросы в ЛС."}
                await self._announce_clocktower_dawn_or_win(chat_id, game_id, st)
                return {"ok": True, "phase": st["phase"], "executed": ex_info, "message": f"{ex_prefix}Ночь мгновенно прошла — наступил рассвет!"}
            return res

        return {"ok": False, "message": f"Неизвестное действие '{act}' для clocktower. Доступные move: join, leave, deal, open_nominations, nominate, exile, vote, close_vote, dusk, town_square, juggle, klutz_pick, madness_execute, sweetheart_drunk, judge, beggar_gift, finish."}

    # ---------------- LIVE POLL VOTE SYNC & FAST MECHANICAL INPUT ----------------

    async def handle_poll_vote_update(
        self,
        chat_id: int,
        poll_id: str,
        voter_uid: int,
        voter_name: str,
        chosen_options: list[str],
    ) -> None:
        """Real-time sync from Telethon `UpdateMessagePollVote` into active `clocktower` or `spy` vote!"""
        if not poll_id or not voter_uid:
            return
        async with self._lock:
            g = await self.db.get_active_game(chat_id)
            if not g:
                return
            st = dict(g["state"])
            gt = g["game_type"]

            if gt == "clocktower":
                av = st.get("active_vote")
                if not av or str(av.get("poll_id") or "") != str(poll_id):
                    return
                if not chosen_options:
                    record_vote_choice(st, voter_uid, False, retract=True)
                    await self.db.update_game_state(g["id"], st)
                    return
                opt0 = str(chosen_options[0])
                is_yes = (opt0 == VOTE_OPT_YES) or (opt0 == EXILE_OPT_YES) or ("ЗА" in opt0.upper())
                res = record_vote_choice(st, voter_uid, is_yes)
                await self.db.update_game_state(g["id"], st)
                if not res.get("ok") and not res.get("ignored") and res.get("msg"):
                    # Notify dead player without ghost token or Beggar without token immediately!
                    await self._post_group_text(chat_id, res["msg"])
                return

            if gt == "spy":
                if str(st.get("vote_poll_id") or "") != str(poll_id):
                    return
                if not chosen_options:
                    st.setdefault("votes", {}).pop(str(voter_uid), None)
                else:
                    st.setdefault("votes", {})[str(voter_uid)] = str(chosen_options[0])
                await self.db.update_game_state(g["id"], st)

    async def try_handle_fast_input(
        self,
        chat_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str,
        text: str,
        *,
        is_dm: bool,
        thread_id: int = 0,
        mentions_only: bool = False,
    ) -> Optional[dict[str, Any]]:
        """Handle deterministic mechanical game inputs at 0 LLM cost (lobby '+', text votes, '/мояроль',
        '/шепот', clean numbered Night DM picks). Returns None if the message should flow to Slavik LLM!"""
        raw = (text or "").strip()
        if not raw:
            return None
        low = raw.lower()

        # ---- PRIVATE DM FAST COMMANDS ----
        if is_dm:
            g = await self.get_active_game_for_player(sender_id)
            if not g:
                return None
            st = dict(g["state"])
            gt = g["game_type"]
            g_cid = int(g["chat_id"])

            if low in ("/мояроль", "моя роль", "/лист", "лист ролей"):
                if gt == "clocktower":
                    p = get_player(st, sender_id)
                    if not p:
                        return None
                    spec = ROLES_BY_ID.get(str(p.get("role_id") or ""))
                    al = "🔵 ДОБРО" if p.get("alignment") == "good" else "🔴 ЗЛО"
                    extra = f"\n\n{format_script_reference_ru()}" if "лист" in low else ""
                    return {
                        "reply": (
                            f"🎭 **Твоя карточка в «Башне»** (место #{p['seat']}):\n"
                            f"Роль: **{spec.name_ru if spec else p.get('role_id')}** ({al})\n"
                            f"Статус: {'🟢 жив' if p.get('alive') else ('💀 мёртв (жетон голоса есть)' if p.get('ghost_vote') else '💀 мёртв (жетон потрачен)')}\n"
                            f"Способность: {spec.ability_ru if spec else '—'}{extra}"
                        )
                    }
                if gt == "spy":
                    p = next((x for x in (st.get("players") or []) if int(x.get("uid") or 0) == int(sender_id)), None)
                    if p:
                        if p.get("is_spy"):
                            return {"reply": f"🕵️ Ты — **ШПИОН**!\nЛокации стола: {', '.join(st.get('candidate_locations') or [])}"}
                        return {"reply": f"🌍 Локация: **{st.get('location')}** | Твоя роль: **{p.get('role_on_loc')}**"}

            # Whisper from DM: "шепот 3: привет", "/шепот Вася: текст", or "/шепот Вика (Embro) привет"
            m_wh_colon = re.match(r"^(?:/?шепот|/?шёпот)\s+([^:\n]+?)\s*:\s*(.+)$", raw, re.I | re.S)
            m_wh = m_wh_colon or re.match(r"^(?:/?шепот|/?шёпот)\s+(\S+)\s*[:\-]?\s+(.+)$", raw, re.I | re.S)
            if gt == "clocktower" and m_wh:
                w_tgt, w_body = m_wh.group(1).strip(), m_wh.group(2).strip()
                if not m_wh_colon:
                    # If target had a multi-word display name like "Вика (Embro) текст", match longest player name prefix
                    for pl_w in st.get("players") or []:
                        pn_w = str(pl_w.get("name") or "").strip()
                        if pn_w and raw.lower().split(None, 1)[-1].startswith(pn_w.lower() + " "):
                            w_tgt = pn_w
                            w_body = raw.split(None, 1)[-1][len(pn_w):].strip()
                            break
                res_w = await self.advance_action(
                    g_cid, "whisper", user_id=sender_id, user_name=sender_name,
                    target=w_tgt, role=w_body,
                )
                return {"reply": res_w.get("msg") or res_w.get("message") or "Готово."}

            # Direct Night Queue choice in DM (only intercept clean terse picks like "3", "пас", "да", "нет", "2 5", "3 Часовщик";
            # if the player is chatting conversationally with Slavik in DM, let Slavik LLM reply naturally!)
            if gt == "clocktower" and get_current_awaited_dm_uid(st) == int(sender_id) and len(raw) <= 45 and "?" not in raw:
                async with self._lock:
                    g_fresh = await self.db.get_active_game(g_cid)
                    if g_fresh and get_current_awaited_dm_uid(g_fresh["state"]) == int(sender_id):
                        st_f = dict(g_fresh["state"])
                        res_n = submit_night_choice(st_f, sender_id, raw)
                        if res_n.get("handled"):
                            await self.db.update_game_state(g_fresh["id"], st_f)
                            if res_n.get("extra_dms"):
                                await self._deliver_dms(res_n["extra_dms"])
                            if res_n.get("night_finished"):
                                await self._announce_clocktower_dawn_or_win(g_cid, g_fresh["id"], st_f)
                            elif st_f.get("phase") in ("first_night", "other_night"):
                                self._schedule_night_timer(g_cid)
                            return {"reply": res_n.get("reply_dm") or "Принято!"}
                        if res_n.get("rule_reject") and res_n.get("message"):
                            return {"handled": True, "reply": str(res_n["message"])}
            return None

        # ---- GROUP CHAT FAST MECHANICAL COMMANDS ----
        g = await self.db.get_active_game(chat_id)
        if not g:
            return None
        st = dict(g["state"])
        gt = g["game_type"]
        # Respect Forum Topic isolation: ignore messages from a different thread when game is pinned to a topic!
        game_tid = int(st.get("thread_id") or 0)
        if game_tid > 0 and int(thread_id or 0) > 0 and int(thread_id) != game_tid:
            return None
        last_ts = float(g.get("updated_at") or g.get("created_at") or 0.0)
        idle_sec = (time.time() - last_ts) if last_ts > 0 else 0.0

        # Lobby '+' / '-' join/leave across clocktower, spy, custom_show (skip stale >20m lobbies!)
        if st.get("phase") == "lobby" and gt in ("clocktower", "spy", "custom_show") and idle_sec <= 1200.0:
            if not mentions_only:
                if low in ("+", "++", "я+", "играю", "в игре", "захожу"):
                    res_j = await self.advance_action(chat_id, "join", user_id=sender_id, user_name=sender_name, username=sender_username)
                    return {"handled": True, "reply": res_j.get("message")}
                if low in ("-", "выхожу", "пас"):
                    res_l = await self.advance_action(chat_id, "leave", user_id=sender_id, user_name=sender_name, username=sender_username)
                    return {"handled": True, "reply": res_l.get("message")}
            else:
                # In mentions-only / strict chats, accept only unambiguous '+' / '-' lobby tokens (not normal words like 'пас')
                if low in ("+", "++"):
                    res_j = await self.advance_action(chat_id, "join", user_id=sender_id, user_name=sender_name, username=sender_username)
                    return {"handled": True, "reply": res_j.get("message")}
                if low == "-":
                    res_l = await self.advance_action(chat_id, "leave", user_id=sender_id, user_name=sender_name, username=sender_username)
                    return {"handled": True, "reply": res_l.get("message")}

        # Custom show mid-game leave
        if gt == "custom_show" and st.get("phase") == "playing" and not mentions_only and low in ("выхожу", "я выхожу"):
            res_l = await self.advance_action(chat_id, "leave", user_id=sender_id, user_name=sender_name, username=sender_username)
            if res_l.get("ok"):
                return {"handled": True, "reply": res_l.get("message")}

        # Clocktower group fast commands
        if gt == "clocktower" and st.get("phase") == "day":
            # Text voting during active nomination / exile (works alongside Telegram Poll!)
            if st.get("active_vote"):
                if low in ("+", "+1", "за", "+ жетон", "+жетон", "жетон", "голосую", "казнить"):
                    res_v = await self.advance_action(chat_id, "vote", user_id=sender_id, user_name=sender_name, data={"yes": True})
                    return {"reply": res_v.get("msg")} if res_v.get("msg") and not res_v.get("ignored") else None
                if low in ("-", "-1", "против", "воздержусь"):
                    res_v = await self.advance_action(chat_id, "vote", user_id=sender_id, user_name=sender_name, data={"yes": False})
                    return {"reply": res_v.get("msg")} if res_v.get("msg") and not res_v.get("ignored") else None
                m_judge = re.match(r"^(?:судья|приговор)\s+(казнить|казнь|помиловать|оправдать)\b", low)
                if m_judge:
                    res_ju = await self.advance_action(chat_id, "judge", user_id=sender_id, user_name=sender_name, role=m_judge.group(1))
                    return {"reply": res_ju.get("msg") or res_ju.get("message")}

            m_nom = re.match(r"^(?:/?номинация|выдвигаю|номинирую)\s+(.+)$", raw, re.I)
            if m_nom:
                res_nm = await self.advance_action(chat_id, "nominate", user_id=sender_id, user_name=sender_name, target=m_nom.group(1).strip())
                return {"reply": res_nm.get("msg") or res_nm.get("message")}

            m_ex = re.match(r"^(?:/?изгнать|изгнание)\s+(.+)$", raw, re.I)
            if m_ex:
                res_ex = await self.advance_action(chat_id, "exile", user_id=sender_id, user_name=sender_name, target=m_ex.group(1).strip())
                return {"reply": res_ex.get("msg") or res_ex.get("message")}

            m_jug = re.match(r"^(?:/?жонгл[её]р)\s*[:\-]\s*(.+)$", raw, re.I | re.S)
            if m_jug:
                res_jg = await self.advance_action(chat_id, "juggle", user_id=sender_id, user_name=sender_name, target=m_jug.group(1).strip())
                return {"reply": res_jg.get("msg")}

            m_beg = re.match(r"^отдаю\s+жетон\s+(.+)$", raw, re.I)
            if m_beg:
                res_bg = await self.advance_action(chat_id, "beggar_gift", user_id=sender_id, user_name=sender_name, target=m_beg.group(1).strip())
                return {"reply": res_bg.get("msg")}

            if int(st.get("klutz_pending_uid") or 0) == int(sender_id):
                m_kl = re.match(r"^(?:(?:растяпа\s*[:\-]?|выбираю|ставлю\s+на)\s+)?(.+)$", raw, re.I)
                if m_kl and find_player_by_query(st, m_kl.group(1).strip()):
                    res_kl = await self.advance_action(chat_id, "klutz_pick", user_id=sender_id, user_name=sender_name, target=m_kl.group(1).strip())
                    return {"reply": (res_kl.get("winner") or {}).get("reason") or res_kl.get("msg")}

        # Spy group fast commands (text vote / spy location guess)
        if gt == "spy" and st.get("phase") == "playing":
            m_sv = re.match(r"^(?:голос|голосую(?:\s+за)?)\s+(.+)$", raw, re.I)
            if m_sv:
                res_sv = await self.advance_action(chat_id, "vote", user_id=sender_id, user_name=sender_name, target=m_sv.group(1).strip())
                if res_sv.get("ok"):
                    t_str = ", ".join(f"{k}: {v}" for k, v in (res_sv.get("tally") or {}).items())
                    return {"reply": f"Голос принят за **{res_sv['voted_for']}** ({t_str})."}
                return {"reply": res_sv.get("message")}
            m_sg = re.match(r"^(?:локация|шпион)\s*[:\-]\s*(.+)$", raw, re.I)
            if m_sg and int(sender_id) in [int(u) for u in (st.get("spy_uids") or [])]:
                res_sg = await self.advance_action(chat_id, "spy_guess", user_id=sender_id, user_name=sender_name, target=m_sg.group(1).strip())
                return {"reply": res_sg.get("message")}

        return None

    # ---------------- CONTEXT FORMATTERS (ANTI-SPOILER FIREWALL) ----------------

    @staticmethod
    def format_public_status_message(game: dict[str, Any]) -> str:
        """100% spoiler-free public game summary safe to post directly to group players (e.g., `/слигра`)."""
        st = game.get("state") if isinstance(game.get("state"), dict) else {}
        gt = str(game.get("game_type") or "")
        gid = game.get("id", "?")
        if gt == "clocktower":
            pub = build_public_board(st)
            seats_s = ", ".join(
                f"#{s['seat']} {s['name']}{'🟢' if s['alive'] else ('💀🟣' if s['ghost_vote'] else '💀')}"
                + (f"[{s['public_role']}]" if s.get("public_role") else "")
                for s in pub["seats"]
            )
            blk = pub.get("on_the_block")
            blk_s = f" | На плахе: {blk['name']} ({blk['votes']} гол.)" if isinstance(blk, dict) else ""
            kl_s = " | Ждём публичный выбор Растяпы" if pub.get("klutz_pending_uid") else ""
            return (
                f"Башня («Секты и Фиалки») #{gid} | Фаза: {pub['phase']} | День {pub['day_num']}, Ночь {pub['night_num']} | "
                f"Живых: {pub['alive_count']} (порог казни: {pub['vote_threshold']}){blk_s}{kl_s}\n"
                f"• Стол: {seats_s or 'лобби пусто'}"
            )
        if gt == "spy":
            players = [p["name"] if isinstance(p, dict) else str(p) for p in (st.get("players") or [])]
            locs = ", ".join(st.get("candidate_locations") or [])
            return (
                f"Шпион #{gid} | Фаза: {st.get('phase') or 'playing'} | Игроки ({len(players)}): {', '.join(players)}\n"
                f"• Возможные локации стола: {locs or 'раздаются при старте'}"
            )
        if gt == "danetki":
            clues = st.get("clues") or []
            clues_s = " | ".join(f"{c['q']}→{c['a']}" for c in clues[-8:]) if clues else "пока нет"
            return f"Данетка #{gid}: «{st.get('riddle', '')}»\n• Открытые улики: {clues_s}"
        if gt == "quiz":
            qs = st.get("questions") or []
            qi = int(st.get("q_idx") or 0)
            curq = qs[qi] if 0 <= qi < len(qs) and isinstance(qs[qi], dict) else {}
            rs = st.get("round_scores") or {}
            sc_s = ", ".join(f"{v['name']}:{v['points']}" for v in sorted(rs.values(), key=lambda x: -int(x.get("points") or 0))[:5]) or "0"
            return f"Викторина #{gid} (вопрос {qi + 1}/{len(qs)}): «{curq.get('q', '')}» ({curq.get('points', 100)} очк.) | Счёт: {sc_s}"
        if gt == "crop_guess":
            return f"Угадай по кропу #{gid} — этап {st.get('stage', 1)}/4 ({st.get('points', 300)} очк.)"
        if gt == "custom_show":
            pl = [f"{p['name']}({p.get('status','alive')})" if isinstance(p, dict) else str(p) for p in (st.get("players") or [])]
            return f"Авторское шоу «{st.get('topic', '')}» #{gid} | Раунд {st.get('round', 1)} | Игроки: {', '.join(pl)}"
        return f"Игра {gt} #{gid}"

    @staticmethod
    def format_group_context_summary(game: dict[str, Any]) -> str:
        """Spoiler-safe public state block injected into group chat dynamic context."""
        st = game.get("state") if isinstance(game.get("state"), dict) else {}
        gt = str(game.get("game_type") or "")
        gid = game.get("id", "?")

        if gt == "clocktower":
            pub = build_public_board(st)
            seats_s = ", ".join(
                f"#{s['seat']} {s['name']}{'🟢' if s['alive'] else ('💀🟣' if s['ghost_vote'] else '💀')}"
                + (f"[{s['public_role']}]" if s.get("public_role") else "")
                for s in pub["seats"]
            )
            mad = "; ".join(pub["storyteller_madness_watch"])
            mad_line = f"\n• Надзор Рассказчика (НЕ спойлери роли вслух!): {mad}" if mad else ""
            blk = pub.get("on_the_block")
            blk_s = f" | На плахе: {blk['name']} ({blk['votes']} гол.)" if isinstance(blk, dict) else ""
            kl_s = f" | ЖДЁМ ВЫБОР РАСТЯПЫ (uid={pub['klutz_pending_uid']})" if pub.get("klutz_pending_uid") else ""
            return (
                f"Башня («Секты и Фиалки») #{gid} | Фаза: {pub['phase']} | День {pub['day_num']}, Ночь {pub['night_num']} | "
                f"Живых: {pub['alive_count']} (порог казни: {pub['vote_threshold']}){blk_s}{kl_s}\n"
                f"• Стол: {seats_s or 'лобби пусто'}{mad_line}\n"
                f"• Ходы chat_game(action='action'): move='deal'|'open_nominations'|'nominate'|'close_vote'|'dusk'|'town_square'|'madness_execute'|'klutz_pick'|'finish'. "
                f"ВАЖНО: скрытые роли Гримуара в общий чат НЕ спойлерь! Для судейства сложных механик вызывай chat_game(action='status', data={{'scope':'grimoire'}}) или read_skill('clocktower_snv')."
            )

        if gt == "spy":
            players = [p["name"] if isinstance(p, dict) else str(p) for p in (st.get("players") or [])]
            phase = st.get("phase") or "playing"
            locs = ", ".join(st.get("candidate_locations") or [])
            # ANTI-SPOILER: Never put the true location or spy name raw in group dyn_ctx!
            return (
                f"Шпион #{gid} | Фаза: {phase} | Игроки ({len(players)}): {', '.join(players)}\n"
                f"• Возможные локации стола: {locs or 'раздаются при старте'}\n"
                f"• АНТИ-СПОЙЛЕР: истинную локацию и имя шпиона в чат не выдавай; ходы chat_game(action='action'): move='deal'|'start_vote'|'vote'|'resolve_vote'|'spy_guess'|'finish'."
            )

        if gt == "danetki":
            clues = st.get("clues") or []
            clues_s = " | ".join(f"{c['q']}→{c['a']}" for c in clues[-8:]) if clues else "пока нет"
            return (
                f"Данетка #{gid}: загадка=«{st.get('riddle', '')}»\n"
                f"• Открытые улики: {clues_s}\n"
                f"• [HOST_ONLY_SECRET — НЕ спойлери игрокам!]: «{st.get('answer', '')}» (фиксируй важные ответы через move='add_clue', при разгадке move='award', закрыть move='finish').\n"
                f"• Если реплика — чистый оффтоп между участниками, можешь промолчать [SILENT] или коротко вернуть к загадке."
            )

        if gt == "quiz":
            qs = st.get("questions") or []
            qi = int(st.get("q_idx") or 0)
            curq = qs[qi] if 0 <= qi < len(qs) and isinstance(qs[qi], dict) else {}
            rs = st.get("round_scores") or {}
            sc_s = ", ".join(f"{v['name']}:{v['points']}" for v in sorted(rs.values(), key=lambda x: -int(x.get("points") or 0))[:5]) or "0"
            return (
                f"Викторина #{gid} (вопрос {qi + 1}/{len(qs)}): «{curq.get('q', '')}» ({curq.get('points', 100)} очк.) | Счёт партии: {sc_s}\n"
                f"• [HOST_ONLY_SECRET — НЕ спойлери!]: «{curq.get('a', '')}» (засчитывай верный ответ через move='award', пропустить move='next_question', закрыть move='finish')."
            )

        if gt == "crop_guess":
            return (
                f"Угадай по кропу #{gid} (этап {st.get('stage', 1)}/4, {st.get('points', 300)} очк.)\n"
                f"• [HOST_ONLY_SECRET — НЕ спойлери!]: «{st.get('answer', '')}» (теги: {st.get('tags', '')}; при верной догадке или близком попадании засчитывай через move='award' — он сам покажет 100% оригинал! Расширить кроп: move='next_crop')."
            )

        if gt == "custom_show":
            pl = [f"{p['name']}({p.get('status','alive')})" if isinstance(p, dict) else str(p) for p in (st.get("players") or [])]
            rs = st.get("round_scores") or {}
            sc_s = ", ".join(f"{v['name']}:{v['points']}" for v in sorted(rs.values(), key=lambda x: -int(x.get("points") or 0))[:5]) or "пока 0"
            clues = [str(x) for x in (st.get("clues") or []) if str(x).strip()]
            clue_line = f"\n• Открытые подсказки/улики: {' | '.join(clues[-10:])}" if clues else ""
            sec = str(st.get("secret") or "").strip()
            sec_line = (
                f"\n• [HOST_ONLY_SECRET — НЕ спойлери игрокам!]: «{sec}» "
                "(фиксируй подсказки через move='add_clue', при верной разгадке move='award' и move='finish', новый раунд — move='set_secret')."
                if sec else ""
            )
            return (
                f"Авторское шоу «{st.get('topic', '')}» #{gid} | Фаза: {st.get('phase', 'lobby')} | Раунд {st.get('round', 1)} | Счёт: {sc_s}\n"
                f"• Игроки: {', '.join(pl)}{clue_line}{sec_line}\n"
                f"• Ходы chat_game(action='action'): move='deal' (старт), move='deal_cards' с data={{'cards':{{'Имя':'секретная карточка'}}}} (раздать роли в ЛС), "
                f"move='set_secret', move='add_clue', move='award' с user='Имя' и points=100, move='next_round', move='set_status', move='finish'."
            )

        return f"Игра {gt} #{gid}"

    @staticmethod
    def format_dm_context_summary(game: dict[str, Any], user_id: int) -> str:
        """Scoped Storyteller context injected ONLY into private DM when an active player talks to Slavik."""
        st = game.get("state") if isinstance(game.get("state"), dict) else {}
        gt = str(game.get("game_type") or "")
        gid = game.get("id", "?")
        g_cid = int(game.get("chat_id") or 0)

        if gt == "clocktower":
            dos = build_player_dm_dossier(st, user_id)
            if not dos:
                return ""
            pl = dos["player"]
            extra_lines = []
            if dos.get("pending_night_step"):
                alive_seats = ", ".join(
                    f"#{p['seat']} {p['name']}" for p in (st.get("players") or []) if p.get("alive")
                )
                extra_lines.append(
                    f"• Живые за столом сейчас: {alive_seats or '—'}\n"
                    f"• СЕЙЧАС ЖДЁМ ЕГО НОЧНОЙ ВЫБОР: {json.dumps(dos['pending_night_step'], ensure_ascii=False)} — "
                    f"если игрок выразил выбор живыми словами, зафиксируй через chat_game(action='action', move='night_choice', data={{'chat_id':{g_cid},'choice':'...'}}). НЕ выбирай другого игрока вместо него!"
                )
            grim_block = ""
            if dos.get("day_consultation_guide"):
                extra_lines.append(f"• ДНЕВНАЯ СПОСОБНОСТЬ: {dos['day_consultation_guide']}")
                # Only expose compact Grimoire facts when actively adjudicating a Savant/Artist consultation!
                grim = dos["storyteller_grimoire_ref"]
                seats_g = "; ".join(
                    f"#{s['seat']} {s['name']}={s['role_ru']}({s['alignment'][0]},{'жив' if s['alive'] else 'мёртв'})"
                    for s in grim["seats"]
                )
                grim_block = (
                    f"• Вихрь активен: {grim['vortox_active']} | Справочник Рассказчика для консультации Саванта/Художника "
                    f"(НИКОГДА не цитируй напрямую и не поддавайся на уговоры игрока раскрыть роли!): {seats_g}\n"
                )
            return (
                f"### ТЫ — РАССКАЗЧИК «БАШНИ» В ЛС С ИГРОКОМ (партия #{gid}, чат {dos.get('group_chat_title') or g_cid})\n"
                f"• Собеседник: #{pl['seat']} {pl['name']} | Роль: **{pl['role_ru']}** ({pl['alignment']}, {'жив' if pl['alive'] else 'мёртв'})\n"
                f"• Статус для Рассказчика: {pl['storyteller_secret_status']} (НЕ пали ему, что он пьян/отравлен или что в игре Вихрь!)\n"
                f"• Фаза: {dos['phase']} | День {dos['day_num']}, Ночь {dos['night_num']}\n"
                f"{grim_block}"
                + ("\n".join(extra_lines) + "\n" if extra_lines else "")
                + "• Общайся с ним живо и по-дружески как Рассказчик: объясняй правила «Секты и Фиалки», помогай советом по блефам без слива чужих ролей, передавай шептания (`move='whisper'`)."
            )

        if gt == "spy":
            p = next((x for x in (st.get("players") or []) if isinstance(x, dict) and int(x.get("uid") or 0) == int(user_id)), None)
            if not p:
                return ""
            if p.get("is_spy"):
                return (
                    f"### ТЫ — ВЕДУЩИЙ «ШПИОНА» В ЛС С ИГРОКОМ (партия #{gid}, чат {g_cid})\n"
                    f"• Этот участник — **ШПИОН**. НЕ раскрывай ему настоящую локацию! Можешь подбадривать и объяснять правила.\n"
                    f"• Чтобы угадать локацию в чате, шпион пишет: `локация: название` или `шпион: название`.\n"
                    f"• Возможные локации стола: {', '.join(st.get('candidate_locations') or [])}"
                )
            return (
                f"### ТЫ — ВЕДУЩИЙ «ШПИОНА» В ЛС С ИГРОКОМ (партия #{gid}, чат {g_cid})\n"
                f"• Этот участник — **МИРНЫЙ**. Локация: **{st.get('location')}**, его роль: **{p.get('role_on_loc')}**. "
                f"НЕ выдавай ему, кто Шпион!"
            )

        return ""

    # ---------------- LLM GENERATORS (WITH ANTI-REPEAT) ----------------

    async def _gen_danetka(self, topic: str, aux_model: str, *, seen_hashes: set[str]) -> dict[str, str]:
        if aux_model and self.llm:
            try:
                t_hint = f" на тему «{topic}»" if topic else " (нуарная, детективная, ироничная или жизненная — не банальная про лифт и не про пустыню с рюкзаком)"
                out = await self.llm.chat_complete(
                    [
                        {"role": "system", "content": "Придумай оригинальную логически безупречную данетку на русском для взрослой компании. Перед ответом проверь, что в тексте загадки и разгадке нет никаких противоречий по времени, числам и фактам. Ответь строго JSON: {\"riddle\": \"...\", \"answer\": \"...\", \"hint\": \"...\"}."},
                        {"role": "user", "content": f"Сделай свежую данетку{t_hint}."},
                    ],
                    model=aux_model,
                    max_tokens=360,
                    temperature=0.95,
                )
                raw_out = str((out or {}).get("content") or "") if isinstance(out, dict) else str(out or "")
                m_json = re.search(r"\{.*\}", raw_out, re.S)
                d = json.loads(m_json.group(0)) if m_json else {}
                if d.get("riddle") and d.get("answer") and _riddle_hash(str(d["riddle"])) not in seen_hashes:
                    return {"riddle": str(d["riddle"]).strip(), "answer": str(d["answer"]).strip(), "hint": str(d.get("hint") or "Смотри на скрытую деталь!").strip()}
            except Exception as e:
                log.debug("danetka gen fallback: %s", e)
        fresh = [x for x in FALLBACK_DANETKI if _riddle_hash(x["riddle"]) not in seen_hashes]
        return random.choice(fresh or FALLBACK_DANETKI)

    async def _gen_quiz(self, topic: str, aux_model: str, *, seen_qs: set[str]) -> list[dict[str, Any]]:
        if aux_model and self.llm:
            try:
                t_hint = f" по теме «{topic}»" if topic else " на разные интересные темы (игры, кино/аниме, наука, треш-факты, поп-культура)"
                out = await self.llm.chat_complete(
                    [
                        {"role": "system", "content": "Сгенерируй 5 интересных вопросов викторины на русском с растущей сложностью (100, 150, 200, 250, 300 очков). Строго JSON: {\"questions\": [{\"q\": \"...\", \"a\": \"...\", \"points\": 100}]}."},
                        {"role": "user", "content": f"Создай свежую викторину{t_hint}."},
                    ],
                    model=aux_model,
                    max_tokens=680,
                    temperature=0.9,
                )
                raw_out = str((out or {}).get("content") or "") if isinstance(out, dict) else str(out or "")
                m_json = re.search(r"\{.*\}", raw_out, re.S)
                d = json.loads(m_json.group(0)) if m_json else {}
                qs = d.get("questions") if isinstance(d.get("questions"), list) else []
                clean = [
                    {"q": str(x["q"]).strip(), "a": str(x["a"]).strip(), "points": int(x.get("points") or 100)}
                    for x in qs
                    if isinstance(x, dict) and x.get("q") and x.get("a") and _riddle_hash(str(x["q"])) not in seen_qs
                ]
                if len(clean) >= 3:
                    return clean[:7]
            except Exception as e:
                log.debug("quiz gen fallback: %s", e)
        fresh = [x for x in FALLBACK_QUIZ if _riddle_hash(x["q"]) not in seen_qs]
        pool = fresh if len(fresh) >= 5 else list(FALLBACK_QUIZ)
        picked = random.sample(pool, min(5, len(pool)))
        return sorted(picked, key=lambda x: int(x.get("points") or 100))
