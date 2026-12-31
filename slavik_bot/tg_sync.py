"""SlavikUserbot layer: TgSync (extracted from tg_client.py in v40.5 W2b)."""
from __future__ import annotations

from .tg_base import (
    Any,
    DocumentAttributeSticker,
    GetFullUserRequest,
    GetStickerSetRequest,
    InputStickerSetShortName,
    Optional,
    SLAVIK_CLEAN_STICKER_PACKS,
    asyncio,
    base64,
    emit_event,
    extract_text_with_entity_urls,
    json,
    log,
    re,
    real_reply_to_msg_id,
    time,
)
from .tg_core import TgCore


class TgSync(TgCore):
    async def backfill_chat_history(self, chat_id: int, limit: int = 150) -> int:
        """Pull recent history directly from Telegram into local DB when joining/enabling a chat."""
        if not self.client or not self.authorized:
            return 0
        saved = 0
        try:
            lim = max(10, min(500, int(limit or 150)))
            msgs = list(await self.client.get_messages(chat_id, limit=lim) or [])
            batch_rows: list[tuple[int, int, int, str, str, Optional[int], str, str, str, int, float, int]] = []
            for m in reversed(msgs):
                if not m or (getattr(m, "action", None) is not None and not (m.raw_text or "").strip() and not m.media):
                    continue
                if await self.db.get_message_by_id(chat_id, int(m.id)):
                    continue
                rt, rd = self._media_label(m) if m.media else ("", "")
                r_sender = await m.get_sender()
                rn = (f"{getattr(r_sender, 'first_name', '') or ''} {getattr(r_sender, 'last_name', '') or ''}".strip()
                      or getattr(r_sender, "title", "") or str(m.sender_id or 0))
                batch_rows.append((
                    chat_id, int(m.id), int(m.sender_id or 0), rn, getattr(r_sender, "username", "") or "",
                    real_reply_to_msg_id(m),
                    self._format_forwarded_text(m, extract_text_with_entity_urls(m)), rt, rd,
                    1 if (self.me and m.sender_id == self.me.id) else 0,
                    m.date.timestamp() if m.date else time.time(), self._extract_thread_id(m),
                ))
            if batch_rows:
                saved = await self.db.save_messages_batch(batch_rows)
                self._spawn_bg(self.vec_mem.sync_chat_index(chat_id))
            log.info("Backfilled %d recent messages for chat=%s", saved, chat_id)
        except Exception as e:
            log.warning("backfill_chat_history failed chat=%s: %s", chat_id, e)
        return saved

    async def _history_keep_days(self) -> float:
        try:
            return max(1.0, min(60.0, float(await self.db.get_setting("history_keep_days", "7") or 7)))
        except (TypeError, ValueError):
            return 7.0

    async def heal_recent_history(
        self, chat_id: int, days: Optional[float] = None, *, time_budget_sec: float = 180.0
    ) -> dict[str, Any]:
        """Keep at least `history_keep_days` of real Telegram history in the local cache of a chat:
        pulls missing head, tail (downtime) and interior holes under one shared budget. No media/vision cost."""
        from .history_sync import ensure_history_coverage

        if not self.client or not self.authorized:
            return {"ok": False, "reason": "not_authorized"}
        d = float(days) if days else await self._history_keep_days()
        try:
            cov = await ensure_history_coverage(
                self.client, self.db, int(chat_id),
                start_ts=time.time() - d * 86400.0,
                me_id=int(self.me.id) if self.me else 0,
                owner_id=int(self.settings.owner_id or 0),
                max_msgs=40000, time_budget_sec=float(time_budget_sec),
                max_keep=int(self.settings.max_stored_msgs_per_chat),
            )
        except Exception as e:
            log.warning("heal_recent_history chat=%s failed: %s", chat_id, e)
            return {"ok": False, "reason": str(e)[:200]}
        if int(cov.get("fetched_from_telegram") or 0) > 0:
            emit_event("history_heal", chat_id=int(chat_id), ok=True, echo_info=False, data=cov)
            if self.vec_mem is not None:
                self._spawn_bg(self.vec_mem.sync_chat_index(int(chat_id), limit_msgs=5000))
        return {"ok": True, **cov}

    async def heal_recent_history_all(self, initial_delay_sec: float = 0.0) -> None:
        """Startup pass over enabled group chats, one chat at a time to stay gentle with Telegram."""
        if initial_delay_sec > 0:
            await asyncio.sleep(initial_delay_sec)
        try:
            chats = [c for c in await self.db.list_chats() if c.get("enabled") and c.get("chat_type") != "dm"]
        except Exception:
            return
        for ch in chats:
            res = await self.heal_recent_history(int(ch["chat_id"]))
            if int(res.get("flood_wait_sec") or 0) > 0:
                log.warning("heal_recent_history_all stopping early due to FloodWait(%ss)", res["flood_wait_sec"])
                break

    async def sync_dialogs(self, limit: int = 80) -> list[dict[str, Any]]:
        if not self.client or not self.authorized:
            return await self.db.list_chats()
        async for d in self.client.iter_dialogs(limit=limit):
            ctype = "dm" if d.is_user else ("channel" if d.is_channel and not d.is_group else "group")
            uname = getattr(d.entity, "username", "") or ""
            await self.db.upsert_chat(d.id, title=d.name or str(d.id), username=uname, chat_type=ctype)
        return await self.db.list_chats()

    async def seed_slavik_stickers(self, describe_with_vision: bool = True) -> dict[str, Any]:
        if not self.client or not self.authorized:
            raise RuntimeError("Сначала авторизуй Telegram-аккаунт")
        added = 0
        errors = []
        for short_name, mood_hint, max_take in SLAVIK_CLEAN_STICKER_PACKS:
            try:
                _tg_cli = self.client
                res = await _tg_cli(
                    GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=short_name), hash=0)
                )
                pack_title = res.set.title or short_name
                alt_map: dict[int, str] = {}
                for pack in res.packs:
                    for did in pack.documents:
                        alt_map.setdefault(did, pack.emoticon)

                for doc in res.documents[:max_take]:
                    alt = alt_map.get(doc.id, "")
                    for attr in (doc.attributes or []):
                        if isinstance(attr, DocumentAttributeSticker) and attr.alt:
                            alt = attr.alt
                    desc = f"{pack_title} ({alt}) — {mood_hint}"
                    if describe_with_vision and (doc.mime_type or "") == "image/webp" and added < 20:
                        try:
                            raw = await self.client.download_media(doc, file=bytes)
                            if raw:
                                vdesc = await self.llm.vision_describe(
                                    raw, mime_type="image/webp",
                                    prompt="Очень кратко (до 10 слов) опиши этот стикер и эмоцию, для чего он в чате.",
                                )
                                if vdesc:
                                    desc = vdesc[:140]
                        except Exception:
                            pass
                    await self.db.upsert_sticker(
                        doc_id=doc.id,
                        access_hash=doc.access_hash,
                        file_reference_b64=base64.b64encode(doc.file_reference or b"").decode("ascii"),
                        pack_short=short_name,
                        pack_title=pack_title,
                        alt_emoji=alt,
                        description=desc,
                        mood_tags=f"{alt} {mood_hint}",
                        mime_type=doc.mime_type or "image/webp",
                        approved=1,
                        added_by=self.settings.owner_id,
                    )
                    added += 1
            except Exception as e:
                errors.append(f"{short_name}: {e}")
        return {"added": added, "errors": errors}

    async def sync_self_profile(self, *, force_vision: bool = False) -> dict[str, Any]:
        """Cache Slavik's own Telegram profile name, @username, bio, and current avatar visual description."""
        if not self.client or not self.authorized:
            return {}
        try:
            me = await self.client.get_me()
            if not me:
                return {}
            self.me = me
            uid = int(getattr(me, "id", 0) or 0)
            fn = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip() or self.settings.bot_name
            un = str(getattr(me, "username", "") or "")
            photo_obj = getattr(me, "photo", None)
            photo_id = str(getattr(photo_obj, "photo_id", "") or "")
            bio = ""
            try:
                _tg_cli = self.client
                full_u = await _tg_cli(GetFullUserRequest(me))
                bio = str(getattr(getattr(full_u, "full_user", None), "about", "") or "").strip()
            except Exception:
                bio = ""
            prev_raw = await self.db.get_setting("bot_self_profile_json", "")
            prev: dict[str, Any] = {}
            if prev_raw:
                try:
                    prev = json.loads(prev_raw)
                except Exception:
                    prev = {}
            avatar_desc = str(prev.get("avatar_desc") or "").strip()
            need_vis = force_vision or (bool(photo_id) and (prev.get("photo_id") != photo_id or not avatar_desc))
            vis_ok = False
            if not photo_id:
                avatar_desc = "аватарка не установлена"
                vis_ok = True
            elif need_vis:
                try:
                    raw_av = await self.client.download_profile_photo(me, file=bytes)
                    if raw_av:
                        cache_dir = self.settings.db_path.parent / "cache"
                        cache_dir.mkdir(parents=True, exist_ok=True)
                        await asyncio.to_thread((cache_dir / f"self_avatar_{uid}.jpg").write_bytes, raw_av)
                        vis_mdl = await self.db.get_setting("vision_model", "") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                        v_txt = await self.llm.vision_describe(
                            raw_av,
                            mime_type="image/jpeg",
                            prompt=(
                                "Кратко и точно (1-2 предложения) опиши персонажа/человека на этой аватарке "
                                "(волосы, глаза, головной убор, наряд — называй покрой прямо, например матроска/берет/куртка, "
                                "без штампа «школьная форма», стиль) и все надписи на ней."
                            ),
                            model=vis_mdl,
                        )
                        if v_txt and v_txt.strip():
                            avatar_desc = re.sub(r"\s+", " ", v_txt).strip()[:260]
                            vis_ok = True
                except Exception as av_e:
                    log.debug("Self-avatar vision skipped: %s", av_e)
            # Only advance persisted photo_id if Vision succeeded (prevents locking stale avatar_desc on transient error!)
            eff_photo_id = photo_id if (not need_vis or vis_ok) else str(prev.get("photo_id") or "")
            prof = {
                "user_id": uid,
                "name": fn,
                "username": un,
                "bio": bio[:180],
                "photo_id": eff_photo_id,
                "avatar_desc": avatar_desc,
                "updated_at": time.time(),
            }
            self._self_profile_cache = prof
            await self.db.set_setting("bot_self_profile_json", json.dumps(prof, ensure_ascii=False))
            log.info("Synced Slavik self-profile (@%s, photo_id=%s, avatar=%r)", un, photo_id, avatar_desc[:80])
            return prof
        except Exception as e:
            log.debug("sync_self_profile failed: %s", e)
            return {}

    async def sync_account_stickers(
        self,
        *,
        max_per_pack: int = 120,
        describe_with_vision: bool = False,
        max_vision_batches: int = 40,
    ) -> dict[str, Any]:
        """Index ALL stickerpacks installed on Slavik's Telegram userbot account (no 20-cap!) + faved/recent
        stickers + Saved GIFs, batch-describe blind items via 4x4 Vision contact sheets + OCR, and vector-index."""
        if not self.client or not self.authorized:
            return {"packs": 0, "stickers": 0, "gifs": 0}
        from .sticker_gif_engine import sync_all_account_stickers_and_gifs

        self._last_sticker_sync_ts = time.monotonic()
        res = await sync_all_account_stickers_and_gifs(
            self.client,
            self.db,
            self.llm,
            self.settings,
            vec_mem=self.vec_mem,
            max_packs=100,
            max_per_pack=int(max_per_pack or 120),
            describe_with_vision=bool(describe_with_vision),
            max_vision_batches=int(max_vision_batches),
            is_busy=lambda: int(getattr(self, "_active_turns_count", 0) or 0) > 0,
        )
        if int(res.get("packs") or 0) == 0 and not await self.db.list_stickers(approved_only=False):
            try:
                await self.seed_slavik_stickers(describe_with_vision=False)
            except Exception:
                pass
        return res

