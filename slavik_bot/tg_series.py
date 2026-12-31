"""SlavikUserbot layer: TgSeries (extracted from tg_client.py in v40.5 W2b)."""
from __future__ import annotations

from .tg_base import (
    Any,
    Image,
    ImageOps,
    MessageMediaPhoto,
    Optional,
    SendMessageCancelAction,
    Sequence,
    UpdateChannelUserTyping,
    UpdateChatUserTyping,
    UpdateUserTyping,
    _safe_display_name,
    asyncio,
    base64,
    download_best_visual,
    io,
    log,
    re,
    time,
)
from .tg_core import TgCore


class TgSeries(TgCore):
    # A series: people often say one thing in several messages. Right before the main request Slavik is shown what the
    # same person wrote after the message he is answering, and his one answer (or silence) covers all of it: the turns
    # queued for those messages do not run. No waiting is added anywhere.
    SERIES_MAX_MSGS = 6

    SERIES_WINDOW_SEC = 600.0

    def ingress_series_facts(self, chat_id: int, thread_id: int, sender_id: int, msg_id: int = 0) -> dict[str, Any]:
        """Only observed messages through the trigger, including non-triggering ones."""
        ring = self._recent_ingress.get((chat_id, thread_id, sender_id), ())
        rows = sorted((r for r in ring if not msg_id or r.msg_id <= msg_id), key=lambda r: r.msg_seq)
        if not rows or (msg_id and rows[-1].msg_id != msg_id):
            return {}
        start = len(rows) - 1
        while start and rows[start].message_ts - rows[start - 1].message_ts <= self.SERIES_WINDOW_SEC:
            start -= 1
        first = rows[start]
        truncated = start == 0 and len(rows) == getattr(ring, "maxlen", None) and (
            first.gap_sec is not None and first.gap_sec <= self.SERIES_WINDOW_SEC
        )
        return {"msg_ids": [r.msg_id for r in rows[start:]], "msg_seq": rows[-1].msg_seq,
                "gap_before_series_sec": None if truncated else first.gap_sec, "truncated": truncated}

    def _series_map(self) -> dict[tuple[int, int], dict[str, Any]]:
        return self.__dict__.setdefault("_series_cover", {})

    def _live_inflight(self, chat_id: int, st_inf: dict[str, Any]) -> int:
        """Turns this person really still holds: a message already taken into another turn's series holds none."""
        return sum(1 for mid in st_inf.get("ids") or () if (int(chat_id), int(mid)) not in self._series_map())

    def _series_answered(self, chat_id: int, msg_id: int) -> bool:
        ent = self._series_map().get((int(chat_id), int(msg_id)))
        return bool(ent and ent.get("done"))

    def _record_typing_update(self, upd: Any) -> None:
        """Track live Telegram typing pings so short/split multi-message bursts coalesce cleanly."""
        cid = 0
        uid = 0
        if isinstance(upd, UpdateUserTyping):
            uid = int(getattr(upd, "user_id", 0) or 0)
            cid = uid
        elif isinstance(upd, UpdateChatUserTyping):
            raw_cid = int(getattr(upd, "chat_id", 0) or 0)
            cid = -raw_cid if raw_cid > 0 else raw_cid
            uid = int(getattr(getattr(upd, "from_id", None), "user_id", 0) or 0)
        elif isinstance(upd, UpdateChannelUserTyping):
            raw_ch = int(getattr(upd, "channel_id", 0) or 0)
            cid = int(f"-100{raw_ch}") if raw_ch > 0 else raw_ch
            uid = int(getattr(getattr(upd, "from_id", None), "user_id", 0) or 0)
        if not cid or not uid:
            return
        act = getattr(upd, "action", None)
        is_typing = not isinstance(act, SendMessageCancelAction)
        ts_map = getattr(self, "_typing_state", None)
        if ts_map is None:
            ts_map = self._typing_state = {}
        if len(ts_map) > 512:
            cutoff = time.monotonic() - 30.0
            for k in [k for k, (t_v, _) in ts_map.items() if t_v < cutoff]:
                ts_map.pop(k, None)
        ts_map[(cid, uid)] = (time.monotonic(), is_typing)

    def _is_sender_actively_typing(self, chat_id: int, sender_id: int, *, max_age_sec: float = 4.5) -> bool:
        ts_map = getattr(self, "_typing_state", None)
        if not ts_map or not sender_id:
            return False
        rec = ts_map.get((int(chat_id), int(sender_id)))
        if not rec:
            return False
        t_v, is_t = rec
        return bool(is_t and (time.monotonic() - t_v) <= max_age_sec)

    async def _wait_for_burst_completion(
        self,
        chat_id: int,
        sender_id: int,
        msg_id: int,
        text: str,
        *,
        has_media: bool = False,
        thread_id: int = 0,
    ) -> int:
        """Brief typing-aware coalesce wait before acquiring the chat lock for rapid multi-message bursts.

        Triggers ONLY on objective physical signals:
        - sender is actively typing right now (live Telegram typing ping <= 4.5s), OR
        - ultra-short unfinished text fragment (<= 14 chars without '?'/'!' and no media, or trailing '...' / ',').
        Returns waited ms (0ms for normal complete messages when sender is not typing).
        """
        if not sender_id or getattr(self, "_historical_shadow", False):
            return 0
        clean = (text or "").strip()
        short_frag = bool(
            (not has_media)
            and (
                (0 < len(clean) <= 14 and not clean.endswith(("?", "!")))
                or clean.endswith(("...", "…", ","))
            )
        )
        actively_typing = self._is_sender_actively_typing(chat_id, sender_id)
        if not actively_typing and not short_frag:
            return 0

        t0 = time.monotonic()
        soft_cap = 2.4 if actively_typing else 1.0
        hard_cap = 3.6
        last_seen_id = int(msg_id)
        while True:
            elapsed = time.monotonic() - t0
            if elapsed >= hard_cap:
                break
            cur_typing = self._is_sender_actively_typing(chat_id, sender_id)
            if cur_typing:
                soft_cap = max(soft_cap, min(hard_cap, elapsed + 1.1))
            if elapsed >= soft_cap and not cur_typing:
                break
            await asyncio.sleep(0.25)
            # Check if a follow-up from the same sender already landed in DB (bounded so SQLite never breaches hard_cap)
            if self.db is not None and hasattr(self.db, "get_messages_since"):
                try:
                    newer = await asyncio.wait_for(
                        self.db.get_messages_since(chat_id, last_seen_id, limit=8),
                        timeout=0.35,
                    )
                    same = [
                        r for r in newer
                        if not r.get("is_bot")
                        and int(r.get("sender_id") or 0) == int(sender_id)
                        and int(r.get("thread_id") or 0) == int(thread_id or 0)
                    ]
                    if same:
                        last_seen_id = max(int(r.get("msg_id") or 0) for r in same)
                        # If they sent the follow-up and stopped typing, we have the full burst!
                        if not self._is_sender_actively_typing(chat_id, sender_id, max_age_sec=2.5):
                            break
                        soft_cap = min(hard_cap, (time.monotonic() - t0) + 1.0)
                except Exception:
                    pass
            # Explicit SendMessageCancelAction -> exit immediately once >= 0.35s passed
            rec_now = (getattr(self, "_typing_state", None) or {}).get((int(chat_id), int(sender_id)))
            if rec_now and (not rec_now[1]) and (time.monotonic() - t0) >= 0.35:
                break
        return int((time.monotonic() - t0) * 1000)

    _NATIVE_VISUAL_MEDIA_TYPES = frozenset({
        "фото", "картинка-файл", "стикер", "гифка", "видео", "кружок",
        "photo", "sticker", "gif", "video",
    })

    async def _prepare_turn_inline_images(
        self,
        chat_id: int,
        msg_id: int,
        reply_to_id: Optional[int],
        recent: Sequence[dict[str, Any]],
        tgt_row: Optional[dict[str, Any]],
        *,
        max_images: int = 2,
        shadow: bool = False,
    ) -> list[dict[str, Any]]:
        """Fetch & compress up to 2 compact JPEG images (trigger + reply_target) for Terra's direct native vision."""
        shadow = shadow or bool(getattr(self, "_historical_shadow", False))
        provider = getattr(self, "_shadow_visual_provider", None) if shadow else None
        local = getattr(self, "_shadow_visual_bytes", {}) if shadow else {}
        client_read = not shadow or getattr(self, "_shadow_visual_client_read", False)
        if not (provider or local or (client_read and self.client is not None)):
            return []
        cand_ids: list[tuple[int, str]] = []
        trig_row = next((r for r in reversed(recent or ()) if int(r.get("msg_id") or 0) == int(msg_id)), None)
        t_mt = str((trig_row or {}).get("media_type") or "").strip().lower()
        if t_mt in self._NATIVE_VISUAL_MEDIA_TYPES:
            cand_ids.append((int(msg_id), f"{t_mt} из #{int(msg_id)}"))
        rep_mid = int(reply_to_id or 0)
        if 0 < rep_mid < int(msg_id) and len(cand_ids) < max_images:
            r_row = tgt_row or next((r for r in reversed(recent or ()) if int(r.get("msg_id") or 0) == rep_mid), None)
            r_mt = str((r_row or {}).get("media_type") or "").strip().lower()
            if r_mt in self._NATIVE_VISUAL_MEDIA_TYPES:
                cand_ids.append((rep_mid, f"{r_mt} из реплая #{rep_mid}"))
        if not cand_ids:
            return []

        from .media_cache import download_media_cached

        def _compress_jpeg(raw_b: bytes) -> str:
            try:
                with Image.open(io.BytesIO(raw_b)) as im:
                    im = ImageOps.exif_transpose(im)
                    if im.mode in ("RGBA", "LA", "P"):
                        im = im.convert("RGBA")
                        bg = Image.new("RGB", im.size, (240, 240, 240))
                        bg.paste(im, mask=im.split()[-1])
                        im = bg
                    elif im.mode != "RGB":
                        im = im.convert("RGB")
                    if max(im.size) > 768:
                        im.thumbnail((768, 768))
                    buf = io.BytesIO()
                    im.save(buf, format="JPEG", quality=80, optimize=True)
                    out_b = buf.getvalue()
                    if len(out_b) > 220_000:
                        im.thumbnail((512, 512))
                        buf = io.BytesIO()
                        im.save(buf, format="JPEG", quality=72, optimize=True)
                        out_b = buf.getvalue()
                    if 64 <= len(out_b) <= 260_000:
                        return base64.b64encode(out_b).decode("ascii")
            except Exception:
                return ""
            return ""

        out: list[dict[str, Any]] = []
        for mid_c, lbl_c in cand_ids[:max_images]:
            try:
                if not 0 < mid_c <= int(msg_id):
                    continue
                raw_vis = local.get((chat_id, mid_c))
                if provider and not raw_vis:
                    import inspect
                    result = provider(chat_id, mid_c)
                    raw_vis = await result if inspect.isawaitable(result) else result
                    if raw_vis:
                        # Only the per-case Shadow client shares this map, including for later crops.
                        local[(chat_id, mid_c)] = raw_vis
                if not raw_vis and client_read and self.client is not None:
                    tg_msg = await asyncio.wait_for(self.client.get_messages(chat_id, ids=mid_c), timeout=2.5)
                    if not tg_msg or not getattr(tg_msg, "media", None):
                        continue
                    if shadow:
                        # Isolated reads bypass the process-wide production media cache.
                        if tg_msg.id != mid_c or tg_msg.chat_id != chat_id:
                            continue
                        raw_vis = await asyncio.wait_for(self.client.download_media(tg_msg, file=bytes), timeout=2.5)
                    elif isinstance(tg_msg.media, MessageMediaPhoto):
                        raw_vis = await download_media_cached(
                            self.client, tg_msg, chat_id=int(chat_id), msg_id=mid_c, timeout=2.5
                        )
                    else:
                        raw_vis, _ = await asyncio.wait_for(
                            download_best_visual(self.client, tg_msg, max_bytes=8_000_000), timeout=2.5,
                        )
                if not raw_vis or len(raw_vis) < 64:
                    continue
                b64 = await asyncio.to_thread(_compress_jpeg, raw_vis)
                if b64:
                    out.append({"msg_id": mid_c, "label": lbl_c, "mime": "image/jpeg", "b64": b64})
            except Exception as _nve:
                log.debug("Native inline visual skipped chat=%s msg=%s: %s", chat_id, mid_c, _nve)
        return out

    async def _series_followups(self, chat_id: int, sender_id: int, msg_id: int, thread_id: int = 0) -> list[dict[str, Any]]:
        """What the same person wrote after #msg_id (facts only). The series ends where they turned to someone else
        or sent media nobody has looked at yet: that message gets its own turn."""
        trig = await self.db.get_message_by_id(chat_id, int(msg_id))
        t0 = float((trig or {}).get("ts") or 0.0)
        thr = int((trig or {}).get("thread_id") or thread_id or 0)
        out: list[dict[str, Any]] = []
        other_count = 0
        last_author_ts = t0
        bot_name_low = str(getattr(getattr(self, "settings", None), "bot_name", "") or "славик").strip().lower()
        bot_un_low = str(getattr(getattr(self, "me", None), "username", "") or "").strip().lower()
        for row in await self.db.get_messages_since(chat_id, int(msg_id), limit=80):
            if int(row.get("thread_id") or 0) != thr:
                continue
            if row.get("is_bot"):
                break
            if int(row.get("sender_id") or 0) != int(sender_id):
                other_count += 1
                continue
            if (int(chat_id), int(row.get("msg_id") or 0)) in self._series_map():
                continue
            row_ts = float(row.get("ts") or 0.0)
            if t0 and row_ts - t0 > self.SERIES_WINDOW_SEC:
                break
            txt = str(row.get("text") or "").strip()
            if txt.startswith("/"):
                continue            # a bot command is not part of what he asks
            if str(row.get("media_type") or "").strip() and not str(row.get("media_desc") or "").strip():
                break
            rid = int(row.get("reply_to_msg_id") or 0)
            series_ids = {int(x["msg_id"]) for x in out}
            if rid and rid != int(msg_id) and rid not in series_ids:
                tgt = await self.db.get_message_by_id(chat_id, rid)
                if tgt and not tgt.get("is_bot") and int(tgt.get("sender_id") or 0) != int(sender_id):
                    break
            # P1-12: If other participants spoke in between and this message isn't an explicit reply into the series,
            # break when the conversation moved on (>=3 bystander messages, >15s gap, or fresh direct invocation)
            # while still keeping rapid multi-bubble continuations (<=15s after 1-2 bystander remarks).
            if other_count > 0 and rid != int(msg_id) and rid not in series_ids:
                gap_sec = (row_ts - last_author_ts) if (row_ts and last_author_ts) else 0.0
                txt_low = txt.lower()
                fresh_call = bool(
                    (bot_un_low and f"@{bot_un_low}" in txt_low)
                    or (bot_name_low and re.match(rf"^(?:эй[,\s]+)?{re.escape(bot_name_low)}\b", txt_low))
                )
                if other_count >= 3 or gap_sec > 15.0 or fresh_call:
                    break
            if not txt and not str(row.get("media_desc") or "").strip():
                continue
            out.append(row)
            if row_ts:
                last_author_ts = row_ts
            if len(out) >= self.SERIES_MAX_MSGS:
                break
        return out

    @staticmethod
    def _series_note(rows: list[dict[str, Any]], sender_name: str) -> str:
        parts: list[str] = []
        for row in rows:
            txt = str(row.get("text") or "").strip()
            md = str(row.get("media_desc") or "").strip()
            body = " ".join(filter(None, [
                f"[{row.get('media_type') or 'медиа'}: {md}]" if md else "",
                f"«{txt}»" if txt else "",
            ]))
            parts.append(f"#{int(row['msg_id'])} {body}")
        return (
            f"[Следом от {_safe_display_name(sender_name)} пришло ещё, пока ты не ответил: " + "; ".join(parts) + ". "
            "Это одна серия: ответ у тебя один на всё сразу (или молчание), отдельного хода на эти сообщения не будет.]"
        )

    def _cover_series(self, chat_id: int, msg_ids: list[int], turn_id: str) -> None:
        now = time.time()
        cover = self._series_map()
        if len(cover) > 400:
            for k in [k for k, v in cover.items() if now - float(v.get("ts") or 0.0) > 3600.0]:
                cover.pop(k, None)
        for mid in msg_ids:
            cover[(int(chat_id), int(mid))] = {"turn": turn_id, "done": False, "ts": now}

    def _close_series(self, chat_id: int, msg_ids: list[int], answered: bool) -> None:
        cover = self._series_map()
        for mid in msg_ids:
            key = (int(chat_id), int(mid))
            if answered and key in cover:
                cover[key]["done"] = True
            else:
                cover.pop(key, None)

