"""Database layer: DbChats."""
from __future__ import annotations

from .db_base import Any, Optional, time
from .db_core import DbCore


class DbChats(DbCore):
    # ---- Chats ----
    async def upsert_chat(
        self, chat_id: int, title: str = "", username: str = "", chat_type: str = ""
    ) -> dict[str, Any]:
        now = time.time()
        ins_type = chat_type or "group"
        upd_type = chat_type or ""
        async with self._write_lock:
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
        cur = await self.ro_conn.execute("SELECT * FROM chats WHERE chat_id = ?", (chat_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_chats(self) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM chats ORDER BY enabled DESC, updated_at DESC")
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
            "image_model_override", "music_model_override", "voice_override",
            "style_coach_model_override", "style_coach_intensity_override",
            "persona_id", "persona_facets", "allow_art", "allow_voice", "allow_music", "allow_stickers",
            "daily_music_limit", "user_daily_music_limit",
            "allow_user_save_stickers", "allow_reactions", "allow_spontaneous",
            "allow_nsfw", "spontaneous_chance", "cross_chat_visible",
            "active_hours", "custom_note",
            # v2 columns (were silently dropped by the panel PATCH before)
            "allow_sandbox", "sandbox_owner_only", "human_typos",
            "allow_deletion_react", "allow_proactive", "allow_tg_links",
            "dream_enabled",
            "afterthought_enabled",
            # v4.1+ first-class per-chat strict limits & pacing controls
            "max_burst_override", "allow_progress_updates", "silent_on_limit",
            "strict_hard_limits", "limit_owner",
            # v7.0+ per-chat combinable reply triggers (mentions + random % + context_ai via Gemini Decision-1)
            "reply_mode", "allow_mentions", "allow_context_ai",
            "context_reply_threshold", "context_reply_cooldown_sec",
            "context_ai_condition",
            # v37.15: native vision override (-1=auto, 0=off, 1=on) & DM controls
            "native_vision", "dm_initiated_by_bot", "dm_opt_out", "dm_source_chat_id",
        }
        clean = {k: v for k, v in fields.items() if k in allowed}
        async with self._write_lock:
            if "allow_nsfw" in clean and (type(clean["allow_nsfw"]) not in (int, bool) or clean["allow_nsfw"] not in (0, 1)):
                raise ValueError("allow_nsfw должен быть 0 или 1")
            return await self._update_chat_locked(chat_id, clean)

    async def _update_chat_locked(self, chat_id: int, clean: dict[str, Any]) -> dict[str, Any]:
        existing_chat = await self.get_chat(chat_id)
        if not existing_chat:
            await self.conn.execute(
                "INSERT INTO chats(chat_id, title, username, chat_type, updated_at) VALUES(?, '', '', 'group', ?)",
                (chat_id, time.time()),
            )
            existing_chat = {}
        prev_nsfw = bool(existing_chat.get("allow_nsfw", 0))
        turning_nsfw_off = prev_nsfw and ("allow_nsfw" in clean) and (not int(clean["allow_nsfw"]))
        eff_nsfw = bool(int(clean["allow_nsfw"])) if "allow_nsfw" in clean else prev_nsfw
        if turning_nsfw_off:
            from .persona import NSFW_ONLY_PERSONA_IDS
            from .personality_facets import normalize_facet_list, serialize_facet_list
            cur_pid = str(clean.get("persona_id", existing_chat.get("persona_id", "slavik")) or "slavik")
            if cur_pid in NSFW_ONLY_PERSONA_IDS:
                clean["persona_id"] = "slavik"
            cur_raw_facets = clean.get("persona_facets", existing_chat.get("persona_facets", ""))
            stripped = serialize_facet_list(normalize_facet_list(cur_raw_facets, allow_nsfw=False), allow_nsfw=False)
            if "persona_facets" in clean or stripped != str(existing_chat.get("persona_facets") or ""):
                clean["persona_facets"] = stripped
        if "persona_id" in clean:
            from .persona import NSFW_ONLY_PERSONA_IDS
            if str(clean["persona_id"] or "") in NSFW_ONLY_PERSONA_IDS and not eff_nsfw:
                raise ValueError(
                    f"Чат {chat_id}: режим «Хорни с огоньком (18+)» доступен только при включённом тумблере 18+ (allow_nsfw)"
                )
        if "persona_facets" in clean:
            from .personality_facets import NSFW_ONLY_FACETS, SLAVIK_FACETS, normalize_facet_list, serialize_facet_list
            if self.v35_mode != "off":
                from .personality_facets import validate_v35_pins
                validate_v35_pins(clean["persona_facets"], chat_id, allow_nsfw=eff_nsfw)
            elif not eff_nsfw:
                req_all = normalize_facet_list(clean["persona_facets"], allow_nsfw=True)
                blocked = [k for k in req_all if k in NSFW_ONLY_FACETS]
                if blocked:
                    lbls = ", ".join(SLAVIK_FACETS[k]["label"] for k in blocked)
                    raise ValueError(f"Чат {chat_id}: грань «{lbls}» доступна только при включённом тумблере 18+ (allow_nsfw)")
            clean["persona_facets"] = serialize_facet_list(
                normalize_facet_list(clean["persona_facets"], allow_nsfw=eff_nsfw),
                allow_nsfw=eff_nsfw,
            )
        if clean:
            clean["updated_at"] = time.time()
            sets = ", ".join(f"{k} = ?" for k in clean)
            vals = list(clean.values()) + [chat_id]
            await self.conn.execute(f"UPDATE chats SET {sets} WHERE chat_id = ?", vals)
        await self.conn.commit()
        if turning_nsfw_off:
            from .persona import NSFW_ONLY_PERSONA_IDS
            for pair in list(self.scene_heat):
                if pair[0] == chat_id:
                    del self.scene_heat[pair]
            for pair, sp in list(self.scene_personas.items()):
                if pair[0] == chat_id and str((sp or {}).get("persona_id") or "") in NSFW_ONLY_PERSONA_IDS:
                    del self.scene_personas[pair]
        return await self.get_chat(chat_id)
