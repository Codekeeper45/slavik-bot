"""Database layer: DbSocial."""
from __future__ import annotations

from .db_base import Any, Optional, Sequence, json, time
from .db_art_music import DbArtMusic


class DbSocial(DbArtMusic):
    async def upsert_message_reactions(
        self,
        *,
        chat_id: int,
        msg_id: int,
        counts: Optional[dict[str, int]] = None,
        peers: Optional[Sequence[dict[str, Any]]] = None,
        replace_peers: bool = False,
    ) -> dict[str, Any]:
        """Persist message reactions into `message_reactions` and `messages.reactions_json`."""
        cid = int(chat_id)
        mid = int(msg_id or 0)
        if mid <= 0:
            return {"counts": {}, "peers": []}
        now = time.time()
        async with self._write_lock:
            if counts is not None and not counts and not list(peers or ()):
                await self.conn.execute(
                    "DELETE FROM message_reactions WHERE chat_id = ? AND msg_id = ?",
                    (cid, mid),
                )
                await self.conn.execute(
                    "UPDATE messages SET reactions_json = '' WHERE chat_id = ? AND msg_id = ?",
                    (cid, mid),
                )
                await self.conn.commit()
                return {"counts": {}, "peers": []}
            incoming_peers = list(peers or ())[:20]
            has_incoming_bot_self = any(bool(p.get("is_bot_self")) for p in incoming_peers)
            removed_bot_emojis: list[str] = []
            if counts is None and has_incoming_bot_self:
                # Changing Slavik's single reaction replaces prior is_bot_self=1 row(s) cleanly
                bcur = await self.conn.execute(
                    "SELECT emoji FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 1",
                    (cid, mid),
                )
                removed_bot_emojis = [str(r["emoji"] or "") for r in await bcur.fetchall() if str(r["emoji"] or "")]
                await self.conn.execute(
                    "DELETE FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 1",
                    (cid, mid),
                )
            if replace_peers and peers is not None:
                # Replace non-bot peer entries when Telegram sends a fresh recent_reactions snapshot
                await self.conn.execute(
                    "DELETE FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 0",
                    (cid, mid),
                )
                if has_incoming_bot_self:
                    await self.conn.execute(
                        "DELETE FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 1",
                        (cid, mid),
                    )
                elif counts is not None:
                    # Prune stale is_bot_self=1 rows whose emoji no longer exists in Telegram's authoritative counts
                    live_ems = {str(k).strip()[:16] for k, v in counts.items() if str(k).strip() and int(v or 0) > 0}
                    if not live_ems:
                        await self.conn.execute(
                            "DELETE FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 1",
                            (cid, mid),
                        )
                    else:
                        ph_em = ",".join("?" for _ in live_ems)
                        await self.conn.execute(
                            f"DELETE FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 1 AND emoji NOT IN ({ph_em})",
                            [cid, mid, *live_ems],
                        )
            for idx_p, p in enumerate(incoming_peers):
                uid = int(p.get("uid") or p.get("user_id") or 0)
                em = str(p.get("emoji") or "").strip()[:16]
                if not em:
                    continue
                uname = str(p.get("name") or p.get("user_name") or "").strip()[:48]
                is_self = 1 if p.get("is_bot_self") else 0
                await self.conn.execute(
                    """
                    INSERT INTO message_reactions(chat_id, msg_id, user_id, user_name, emoji, is_bot_self, ts)
                    VALUES(?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, msg_id, user_id, emoji) DO UPDATE SET
                        user_name=CASE WHEN excluded.user_name != '' THEN excluded.user_name ELSE message_reactions.user_name END,
                        is_bot_self=MAX(message_reactions.is_bot_self, excluded.is_bot_self),
                        ts=excluded.ts
                    """,
                    (cid, mid, uid, uname, em, is_self, now + idx_p * 1e-4),
                )
            # Rebuild canonical summary from stored peer rows + aggregate counts
            pcur = await self.conn.execute(
                """
                SELECT user_id, user_name, emoji, is_bot_self, ts
                FROM message_reactions
                WHERE chat_id = ? AND msg_id = ?
                ORDER BY ts ASC
                """,
                (cid, mid),
            )
            stored_peers = [
                {
                    "uid": int(r["user_id"]),
                    "name": str(r["user_name"] or ""),
                    "emoji": str(r["emoji"] or ""),
                    "self": bool(r["is_bot_self"]),
                }
                for r in await pcur.fetchall()
            ]
            merged_counts: dict[str, int] = {}
            if counts is not None:
                for k, v in counts.items():
                    if str(k).strip() and int(v or 0) > 0:
                        merged_counts[str(k).strip()[:16]] = int(v)
            else:
                # Preserve previous counts if caller only added/changed a single reaction (e.g. bot's own _do_react)
                mcur = await self.conn.execute(
                    "SELECT reactions_json FROM messages WHERE chat_id = ? AND msg_id = ?",
                    (cid, mid),
                )
                mrow = await mcur.fetchone()
                if mrow and mrow["reactions_json"]:
                    try:
                        prev_j = json.loads(mrow["reactions_json"])
                        for k, v in (prev_j.get("counts") or {}).items():
                            if int(v or 0) > 0:
                                merged_counts[str(k)] = int(v)
                    except Exception:
                        pass
                for rem_em in removed_bot_emojis:
                    if rem_em in merged_counts:
                        nv = int(merged_counts[rem_em]) - 1
                        if nv <= 0:
                            merged_counts.pop(rem_em, None)
                        else:
                            merged_counts[rem_em] = nv
            peer_tally: dict[str, int] = {}
            for sp in stored_peers:
                peer_tally[sp["emoji"]] = peer_tally.get(sp["emoji"], 0) + 1
            for em_k, p_cnt in peer_tally.items():
                if counts is None or em_k in merged_counts:
                    merged_counts[em_k] = max(merged_counts.get(em_k, 0), p_cnt)
            summary_obj = {"counts": merged_counts, "peers": stored_peers[:18]}
            summary_json = json.dumps(summary_obj, ensure_ascii=False) if (merged_counts or stored_peers) else ""
            await self.conn.execute(
                "UPDATE messages SET reactions_json = ? WHERE chat_id = ? AND msg_id = ?",
                (summary_json, cid, mid),
            )
            await self.conn.commit()
            return summary_obj

    async def remove_bot_reaction(self, chat_id: int, msg_id: int) -> dict[str, Any]:
        """Remove Slavik's own (`is_bot_self=1`) reaction rows for `(chat_id, msg_id)` and rebuild `reactions_json`."""
        cid = int(chat_id)
        mid = int(msg_id or 0)
        if mid <= 0:
            return {"counts": {}, "peers": []}
        async with self._write_lock:
            bcur = await self.conn.execute(
                "SELECT emoji FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 1",
                (cid, mid),
            )
            removed_emojis = [str(r["emoji"] or "") for r in await bcur.fetchall() if str(r["emoji"] or "")]
            await self.conn.execute(
                "DELETE FROM message_reactions WHERE chat_id = ? AND msg_id = ? AND is_bot_self = 1",
                (cid, mid),
            )
            pcur = await self.conn.execute(
                """
                SELECT user_id, user_name, emoji, is_bot_self, ts
                FROM message_reactions
                WHERE chat_id = ? AND msg_id = ?
                ORDER BY ts ASC
                """,
                (cid, mid),
            )
            stored_peers = [
                {
                    "uid": int(r["user_id"]),
                    "name": str(r["user_name"] or ""),
                    "emoji": str(r["emoji"] or ""),
                    "self": bool(r["is_bot_self"]),
                }
                for r in await pcur.fetchall()
            ]
            merged_counts: dict[str, int] = {}
            mcur = await self.conn.execute(
                "SELECT reactions_json FROM messages WHERE chat_id = ? AND msg_id = ?",
                (cid, mid),
            )
            mrow = await mcur.fetchone()
            if mrow and mrow["reactions_json"]:
                try:
                    prev_j = json.loads(mrow["reactions_json"])
                    for k, v in (prev_j.get("counts") or {}).items():
                        if int(v or 0) > 0:
                            merged_counts[str(k)] = int(v)
                except Exception:
                    pass
            for rem_em in removed_emojis:
                if rem_em in merged_counts:
                    new_v = merged_counts[rem_em] - 1
                    if new_v > 0:
                        merged_counts[rem_em] = new_v
                    else:
                        merged_counts.pop(rem_em, None)
            peer_tally: dict[str, int] = {}
            for sp in stored_peers:
                peer_tally[sp["emoji"]] = peer_tally.get(sp["emoji"], 0) + 1
            for em_k, p_cnt in peer_tally.items():
                merged_counts[em_k] = max(merged_counts.get(em_k, 0), p_cnt)
            summary_obj = {"counts": merged_counts, "peers": stored_peers[:18]}
            summary_json = json.dumps(summary_obj, ensure_ascii=False) if (merged_counts or stored_peers) else ""
            await self.conn.execute(
                "UPDATE messages SET reactions_json = ? WHERE chat_id = ? AND msg_id = ?",
                (summary_json, cid, mid),
            )
            await self.conn.commit()
            return summary_obj

    async def list_recent_chat_reactions(self, chat_id: int, limit: int = 14) -> list[dict[str, Any]]:
        """Return recent messages in this chat that have active reactions (both user & Slavik messages)."""
        lim = max(1, min(40, int(limit or 14)))
        cur = await self.ro_conn.execute(
            """
            SELECT msg_id, sender_id, sender_name, is_bot, text, media_type, media_desc, reactions_json, ts
            FROM messages
            WHERE chat_id = ? AND reactions_json != ''
            ORDER BY msg_id DESC LIMIT ?
            """,
            (int(chat_id), lim),
        )
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                rj = json.loads(d.get("reactions_json") or "{}")
            except Exception:
                rj = {}
            if not (rj.get("counts") or rj.get("peers")):
                continue
            d["reactions"] = rj
            out.append(d)
        out.reverse()
        return out

    # ---- v9.7.0 Context Enrichment Storage (10 Sources) ----
    async def replace_chat_pins(self, chat_id: int, thread_id: int, pins: Sequence[dict[str, Any]]) -> None:
        cid, tid = int(chat_id), int(thread_id or 0)
        now = time.time()
        async with self._write_lock:
            await self.conn.execute("DELETE FROM chat_pins WHERE chat_id = ? AND thread_id = ?", (cid, tid))
            for p in list(pins or ())[:10]:
                mid = int(p.get("msg_id") or 0)
                if mid <= 0:
                    continue
                await self.conn.execute(
                    """
                    INSERT OR REPLACE INTO chat_pins(chat_id, thread_id, msg_id, sender_name, text, media_type, pinned_at, updated_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid, tid, mid,
                        str(p.get("sender_name") or "")[:48],
                        str(p.get("text") or "")[:500],
                        str(p.get("media_type") or "")[:32],
                        float(p.get("pinned_at") or now),
                        now,
                    ),
                )
            await self.conn.commit()

    async def list_chat_pins(self, chat_id: int, thread_id: int = 0, limit: int = 4) -> list[dict[str, Any]]:
        cid, tid = int(chat_id), int(thread_id or 0)
        lim = max(1, min(10, int(limit or 4)))
        if tid > 0:
            cur = await self.ro_conn.execute(
                "SELECT * FROM chat_pins WHERE chat_id = ? AND thread_id IN (?, 0) ORDER BY CASE WHEN thread_id = ? THEN 0 ELSE 1 END, msg_id DESC LIMIT ?",
                (cid, tid, tid, lim),
            )
        else:
            cur = await self.ro_conn.execute(
                "SELECT * FROM chat_pins WHERE chat_id = ? AND thread_id = 0 ORDER BY msg_id DESC LIMIT ?",
                (cid, lim),
            )
        return [dict(r) for r in await cur.fetchall()]

    async def get_user_context_profile(self, user_id: int) -> Optional[dict[str, Any]]:
        uid = int(user_id or 0)
        if uid <= 0:
            return None
        cur = await self.ro_conn.execute("SELECT * FROM user_context_profiles WHERE user_id = ?", (uid,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_user_context_profiles(self, user_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        uids = [int(u) for u in user_ids if int(u or 0) > 0][:20]
        if not uids:
            return {}
        ph = ",".join("?" for _ in uids)
        cur = await self.ro_conn.execute(f"SELECT * FROM user_context_profiles WHERE user_id IN ({ph})", uids)
        return {int(r["user_id"]): dict(r) for r in await cur.fetchall()}

    async def upsert_user_context_profile(
        self,
        *,
        user_id: int,
        display_name: str = "",
        username: str = "",
        bio: Optional[str] = None,
        birthday: Optional[str] = None,
        personal_channel: Optional[str] = None,
        photo_id: Optional[str] = None,
        avatar_desc: Optional[str] = None,
        mark_synced: bool = False,
    ) -> dict[str, Any]:
        uid = int(user_id or 0)
        if uid <= 0:
            return {}
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute("SELECT * FROM user_context_profiles WHERE user_id = ?", (uid,))
            prev = dict(await cur.fetchone() or {})
            old_pid = str(prev.get("photo_id") or "")
            new_pid = old_pid if photo_id is None else str(photo_id or "")
            prev_pid = str(prev.get("prev_photo_id") or "")
            av_chg = float(prev.get("avatar_changed_at") or 0.0)
            if photo_id is not None and old_pid and new_pid and new_pid != old_pid:
                prev_pid = old_pid
                av_chg = now
            elif photo_id == "" and old_pid:
                av_chg = 0.0
            row_vals = {
                "user_id": uid,
                "display_name": (display_name or str(prev.get("display_name") or ""))[:64],
                "username": (username.lstrip("@") if username else str(prev.get("username") or ""))[:48],
                "bio": str(prev.get("bio") or "") if bio is None else str(bio)[:220],
                "birthday": str(prev.get("birthday") or "") if birthday is None else str(birthday)[:24],
                "personal_channel": str(prev.get("personal_channel") or "") if personal_channel is None else str(personal_channel)[:100],
                "photo_id": new_pid[:64],
                "prev_photo_id": prev_pid[:64],
                "avatar_desc": str(prev.get("avatar_desc") or "") if avatar_desc is None else str(avatar_desc)[:260],
                "avatar_changed_at": av_chg,
                "profile_synced_at": now if mark_synced else float(prev.get("profile_synced_at") or 0.0),
                "updated_at": now,
            }
            await self.conn.execute(
                """
                INSERT INTO user_context_profiles(
                    user_id, display_name, username, bio, birthday, personal_channel,
                    photo_id, prev_photo_id, avatar_desc, avatar_changed_at, profile_synced_at, updated_at
                ) VALUES(:user_id, :display_name, :username, :bio, :birthday, :personal_channel,
                         :photo_id, :prev_photo_id, :avatar_desc, :avatar_changed_at, :profile_synced_at, :updated_at)
                ON CONFLICT(user_id) DO UPDATE SET
                    display_name=excluded.display_name,
                    username=excluded.username,
                    bio=excluded.bio,
                    birthday=excluded.birthday,
                    personal_channel=excluded.personal_channel,
                    photo_id=excluded.photo_id,
                    prev_photo_id=excluded.prev_photo_id,
                    avatar_desc=excluded.avatar_desc,
                    avatar_changed_at=excluded.avatar_changed_at,
                    profile_synced_at=excluded.profile_synced_at,
                    updated_at=excluded.updated_at
                """,
                row_vals,
            )
            await self.conn.commit()
            return row_vals

    async def touch_chat_member_activity(
        self,
        chat_id: int,
        user_id: int,
        *,
        role: Optional[str] = None,
        custom_title: Optional[str] = None,
        seen_ts: Optional[float] = None,
    ) -> dict[str, Any]:
        cid, uid = int(chat_id), int(user_id or 0)
        if uid <= 0:
            return {}
        now = float(seen_ts or time.time())
        async with self._write_lock:
            cur = await self.conn.execute(
                "SELECT * FROM chat_member_roles WHERE chat_id = ? AND user_id = ?", (cid, uid)
            )
            prev = dict(await cur.fetchone() or {})
            old_last = float(prev.get("last_seen_ts") or 0.0)
            old_prev = float(prev.get("prev_seen_ts") or 0.0)
            # Only advance prev_seen_ts when gap >= 2h so return-after-absence stays visible for the session
            if seen_ts is not None:
                if old_last > 0 and (now - old_last) >= 7200.0:
                    new_prev = old_last
                else:
                    new_prev = old_prev
                new_last = max(now, old_last)
            else:
                new_last = old_last
                new_prev = old_prev
            eff_role = str(prev.get("role") or "member") if role is None else str(role)[:24]
            eff_title = str(prev.get("custom_title") or "") if custom_title is None else str(custom_title)[:64]
            await self.conn.execute(
                """
                INSERT INTO chat_member_roles(chat_id, user_id, role, custom_title, last_seen_ts, prev_seen_ts, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    role=excluded.role,
                    custom_title=excluded.custom_title,
                    last_seen_ts=excluded.last_seen_ts,
                    prev_seen_ts=excluded.prev_seen_ts,
                    updated_at=excluded.updated_at
                """,
                (cid, uid, eff_role, eff_title, new_last, new_prev, time.time()),
            )
            await self.conn.commit()
            return {"chat_id": cid, "user_id": uid, "role": eff_role, "custom_title": eff_title, "last_seen_ts": new_last, "prev_seen_ts": new_prev}

    async def sync_chat_admins(
        self,
        chat_id: int,
        admins: Sequence[tuple[int, str, str]],
    ) -> int:
        """Atomically upsert current chat admins/creators and demote any removed admins in one transaction."""
        cid = int(chat_id)
        now = time.time()
        clean_entries: list[tuple[int, str, str]] = []
        active_uids: list[int] = []
        for uid_raw, role_raw, title_raw in list(admins or ()):
            uid = int(uid_raw or 0)
            if uid <= 0:
                continue
            r_val = str(role_raw or "admin")[:24]
            t_val = str(title_raw or "")[:64]
            clean_entries.append((uid, r_val, t_val))
            active_uids.append(uid)
        async with self._write_lock:
            for uid, r_val, t_val in clean_entries:
                await self.conn.execute(
                    """
                    INSERT INTO chat_member_roles(chat_id, user_id, role, custom_title, last_seen_ts, prev_seen_ts, updated_at)
                    VALUES(?, ?, ?, ?, 0.0, 0.0, ?)
                    ON CONFLICT(chat_id, user_id) DO UPDATE SET
                        role=excluded.role,
                        custom_title=excluded.custom_title,
                        updated_at=excluded.updated_at
                    """,
                    (cid, uid, r_val, t_val, now),
                )
            if active_uids:
                ph = ",".join("?" for _ in active_uids)
                await self.conn.execute(
                    f"""
                    UPDATE chat_member_roles
                    SET role = 'member', custom_title = '', updated_at = ?
                    WHERE chat_id = ? AND role IN ('admin', 'creator') AND user_id NOT IN ({ph})
                    """,
                    [now, cid, *active_uids],
                )
            else:
                await self.conn.execute(
                    """
                    UPDATE chat_member_roles
                    SET role = 'member', custom_title = '', updated_at = ?
                    WHERE chat_id = ? AND role IN ('admin', 'creator')
                    """,
                    (now, cid),
                )
            await self.conn.commit()
        return len(clean_entries)

    async def get_chat_member_roles(self, chat_id: int, user_ids: Sequence[int]) -> dict[int, dict[str, Any]]:
        uids = [int(u) for u in user_ids if int(u or 0) > 0][:20]
        if not uids:
            return {}
        ph = ",".join("?" for _ in uids)
        cur = await self.ro_conn.execute(
            f"SELECT * FROM chat_member_roles WHERE chat_id = ? AND user_id IN ({ph})",
            [int(chat_id), *uids],
        )
        return {int(r["user_id"]): dict(r) for r in await cur.fetchall()}

    async def upsert_chat_poll(
        self,
        *,
        poll_id: str,
        chat_id: int,
        msg_id: int = 0,
        thread_id: int = 0,
        question: str = "",
        is_quiz: bool = False,
        closed: bool = False,
        total_voters: int = 0,
        options: Optional[Sequence[dict[str, Any]]] = None,
        voter_update: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        pid = str(poll_id or "").strip()
        if not pid:
            return {}
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute("SELECT * FROM chat_polls WHERE poll_id = ?", (pid,))
            prev = dict(await cur.fetchone() or {})
            eff_cid = int(chat_id or prev.get("chat_id") or 0)
            if eff_cid == 0:
                return {}
            eff_mid = int(msg_id or prev.get("msg_id") or 0)
            eff_tid = int(thread_id or prev.get("thread_id") or 0)
            eff_q = (question or str(prev.get("question") or ""))[:260]
            eff_quiz = 1 if (is_quiz or prev.get("is_quiz")) else 0
            eff_closed = 1 if closed else int(prev.get("closed") or 0)
            try:
                prev_opts = json.loads(prev.get("options_json") or "[]")
            except Exception:
                prev_opts = []
            if options is not None:
                # Merge option text from previous record when UpdateMessagePoll sends results without poll text
                text_by_b64 = {str(o.get("option_b64") or ""): str(o.get("text") or "") for o in prev_opts if isinstance(o, dict)}
                merged_opts: list[dict[str, Any]] = []
                for o in list(options)[:12]:
                    ob = str(o.get("option_b64") or "")
                    txt = str(o.get("text") or text_by_b64.get(ob) or "")[:120]
                    merged_opts.append({
                        "text": txt,
                        "option_b64": ob,
                        "voters": int(o.get("voters") or 0),
                        "correct": bool(o.get("correct")),
                    })
                eff_opts = merged_opts
            else:
                eff_opts = prev_opts
            try:
                voters = json.loads(prev.get("voters_json") or "[]")
                if not isinstance(voters, list):
                    voters = []
            except Exception:
                voters = []
            if isinstance(voter_update, dict) and int(voter_update.get("uid") or 0) > 0:
                v_uid = int(voter_update["uid"])
                voters = [v for v in voters if int(v.get("uid") or 0) != v_uid]
                if voter_update.get("options"):
                    voters.append({
                        "uid": v_uid,
                        "name": str(voter_update.get("name") or "")[:40],
                        "options": [str(x)[:80] for x in voter_update["options"][:4]],
                    })
                voters = voters[-25:]
            if options is not None and total_voters >= 0:
                eff_tot = int(total_voters)
            else:
                eff_tot = max(int(total_voters or 0), int(prev.get("total_voters") or 0))
            await self.conn.execute(
                """
                INSERT INTO chat_polls(poll_id, chat_id, msg_id, thread_id, question, is_quiz, closed, total_voters, options_json, voters_json, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(poll_id) DO UPDATE SET
                    chat_id=excluded.chat_id,
                    msg_id=CASE WHEN excluded.msg_id > 0 THEN excluded.msg_id ELSE chat_polls.msg_id END,
                    question=CASE WHEN excluded.question != '' THEN excluded.question ELSE chat_polls.question END,
                    is_quiz=MAX(chat_polls.is_quiz, excluded.is_quiz),
                    closed=excluded.closed,
                    total_voters=excluded.total_voters,
                    options_json=excluded.options_json,
                    voters_json=excluded.voters_json,
                    updated_at=excluded.updated_at
                """,
                (
                    pid, eff_cid, eff_mid, eff_tid, eff_q, eff_quiz, eff_closed, eff_tot,
                    self._dumps_bounded_list(eff_opts, 4000, drop_oldest=False),
                    self._dumps_bounded_list(voters, 3000, drop_oldest=True),
                    now,
                ),
            )
            await self.conn.commit()
            return {"poll_id": pid, "chat_id": eff_cid, "msg_id": eff_mid, "question": eff_q, "options": eff_opts, "voters": voters, "total_voters": eff_tot, "closed": bool(eff_closed)}

    async def get_chat_poll_by_id(self, poll_id: str) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM chat_polls WHERE poll_id = ?", (str(poll_id or ""),))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["options"] = json.loads(d.get("options_json") or "[]")
        except Exception:
            d["options"] = []
        try:
            d["voters"] = json.loads(d.get("voters_json") or "[]")
        except Exception:
            d["voters"] = []
        return d

    async def list_recent_chat_polls(self, chat_id: int, limit: int = 2, max_age_sec: float = 172800.0) -> list[dict[str, Any]]:
        cutoff = time.time() - max_age_sec
        cur = await self.ro_conn.execute(
            "SELECT * FROM chat_polls WHERE chat_id = ? AND updated_at >= ? ORDER BY updated_at DESC LIMIT ?",
            (int(chat_id), cutoff, max(1, min(20, int(limit or 2)))),
        )
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["options"] = json.loads(d.get("options_json") or "[]")
            except Exception:
                d["options"] = []
            try:
                d["voters"] = json.loads(d.get("voters_json") or "[]")
            except Exception:
                d["voters"] = []
            out.append(d)
        return out

    async def list_active_polls(self, chat_id: int, limit: int = 10, max_age_sec: float = 604800.0) -> list[dict[str, Any]]:
        """List recent polls in a chat (open polls ordered first) for telegram_poll(action='list'|'vote')."""
        cutoff = time.time() - max_age_sec
        cur = await self.ro_conn.execute(
            "SELECT * FROM chat_polls WHERE chat_id = ? AND updated_at >= ? ORDER BY closed ASC, updated_at DESC LIMIT ?",
            (int(chat_id), cutoff, max(1, min(20, int(limit or 10)))),
        )
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["options"] = json.loads(d.get("options_json") or "[]")
            except Exception:
                d["options"] = []
            try:
                d["voters"] = json.loads(d.get("voters_json") or "[]")
            except Exception:
                d["voters"] = []
            out.append(d)
        return out

    async def record_message_edit(
        self,
        *,
        chat_id: int,
        msg_id: int,
        sender_id: int,
        sender_name: str,
        old_text: str,
        new_text: str,
    ) -> None:
        ot = (old_text or "").strip()
        nt = (new_text or "").strip()
        if not ot or ot == nt:
            return
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO message_edits(chat_id, msg_id, sender_id, sender_name, old_text, new_text, edited_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                (int(chat_id), int(msg_id), int(sender_id or 0), str(sender_name or "")[:48], ot[:400], nt[:400], time.time()),
            )
            # Keep table bounded per chat (latest 60 edits)
            await self.conn.execute(
                """
                DELETE FROM message_edits WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM message_edits WHERE chat_id = ? ORDER BY id DESC LIMIT 60
                )
                """,
                (int(chat_id), int(chat_id)),
            )
            await self.conn.commit()

    async def list_recent_message_edits(self, chat_id: int, limit: int = 5, max_age_sec: float = 21600.0) -> list[dict[str, Any]]:
        cutoff = time.time() - max_age_sec
        cur = await self.ro_conn.execute(
            "SELECT * FROM message_edits WHERE chat_id = ? AND edited_at >= ? ORDER BY edited_at DESC LIMIT ?",
            (int(chat_id), cutoff, max(1, min(10, int(limit or 5)))),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def record_group_call_event(
        self,
        *,
        chat_id: int,
        msg_id: int = 0,
        event_kind: str,
        actor_name: str = "",
        participants: Optional[Sequence[str]] = None,
        duration_sec: int = 0,
        title: str = "",
        ts: Optional[float] = None,
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO chat_group_calls(chat_id, msg_id, event_kind, actor_name, participants_json, duration_sec, title, ts)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(chat_id),
                    int(msg_id or 0),
                    str(event_kind or "")[:24],
                    str(actor_name or "")[:48],
                    json.dumps([str(p)[:40] for p in (participants or [])[:12]], ensure_ascii=False),
                    int(duration_sec or 0),
                    str(title or "")[:120],
                    float(ts or time.time()),
                ),
            )
            await self.conn.execute(
                """
                DELETE FROM chat_group_calls WHERE chat_id = ? AND id NOT IN (
                    SELECT id FROM chat_group_calls WHERE chat_id = ? ORDER BY id DESC LIMIT 25
                )
                """,
                (int(chat_id), int(chat_id)),
            )
            await self.conn.commit()

    async def list_recent_group_calls(self, chat_id: int, limit: int = 3, max_age_sec: float = 172800.0) -> list[dict[str, Any]]:
        cutoff = time.time() - max_age_sec
        cur = await self.ro_conn.execute(
            "SELECT * FROM chat_group_calls WHERE chat_id = ? AND ts >= ? ORDER BY ts DESC LIMIT ?",
            (int(chat_id), cutoff, max(1, min(8, int(limit or 3)))),
        )
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["participants"] = json.loads(d.get("participants_json") or "[]")
            except Exception:
                d["participants"] = []
            out.append(d)
        out.reverse()
        return out
