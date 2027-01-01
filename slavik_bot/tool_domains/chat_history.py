from __future__ import annotations

import json

from ..chat_scan import ScanReport
from ..multimodal_turn import inspect_pixels, pixel_view

from ._shared import *  # noqa: F401,F403


class AmbiguousUserError(ValueError):
    """Several current-chat participants match a requested identity."""


class ChatHistoryMixin:
    @staticmethod
    def _parse_single_dt(val: str, *, is_end: bool = False) -> Optional[datetime]:
        s = (val or "").strip()
        if not s:
            return None
        low = s.lower()
        now_loc = datetime.now(TZ_LOCAL)
        today_start = now_loc.replace(hour=0, minute=0, second=0, microsecond=0)
        if low in ("now", "сейчас"):
            return now_loc + timedelta(minutes=1)
        if low in ("today", "сегодня"):
            return (now_loc + timedelta(minutes=1)) if is_end else today_start
        if low in ("yesterday", "вчера"):
            return today_start if is_end else (today_start - timedelta(days=1))
        if low in ("day_before_yesterday", "позавчера"):
            return (today_start - timedelta(days=1)) if is_end else (today_start - timedelta(days=2))

        norm = s.replace("T", " ").strip()
        # With explicit time (HH:MM or HH:MM:SS)
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M:%S", "%d.%m.%Y %H:%M"):
            try:
                dt = datetime.strptime(norm, fmt).replace(tzinfo=TZ_LOCAL)
                return (dt + timedelta(minutes=1)) if is_end else dt
            except ValueError:
                pass
        # Date only -> inclusive whole day when is_end=True!
        for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
            try:
                dt = datetime.strptime(norm, fmt).replace(tzinfo=TZ_LOCAL)
                return (dt + timedelta(days=1)) if is_end else dt
            except ValueError:
                pass
        # HH:MM today shortcut
        m_hm = re.fullmatch(r"(\d{1,2}):(\d{2})", norm)
        if m_hm:
            hh, mm = int(m_hm.group(1)), int(m_hm.group(2))
            if 0 <= hh <= 23 and 0 <= mm <= 59:
                dt = today_start.replace(hour=hh, minute=mm)
                return (dt + timedelta(minutes=1)) if is_end else dt
        return None

    async def _ensure_period_coverage(
        self, start_ts: Optional[float], end_ts: Optional[float] = None, *, time_budget_sec: float = 35.0
    ) -> dict[str, Any]:
        """Local-cache tools call this first: pull the uncovered part of [start_ts, end_ts) from Telegram."""
        from ..history_sync import ensure_history_coverage

        c = self.ctx
        me_id = 0
        try:
            me = await c.client.get_me() if c.client is not None else None
            me_id = int(getattr(me, "id", 0) or 0)
        except Exception:
            me_id = 0
        try:
            return await ensure_history_coverage(
                c.client, c.db, c.chat_id,
                start_ts=start_ts, end_ts=end_ts, me_id=me_id,
                owner_id=int(getattr(c.settings, "owner_id", 0) or 0),
                time_budget_sec=min(float(time_budget_sec), 45.0),
                max_keep=int(getattr(c.settings, "max_stored_msgs_per_chat", 25000) or 25000),
            )
        except Exception as e:
            log.warning("ensure_period_coverage failed chat=%s: %s", c.chat_id, e)
            return {"source": "local_cache", "complete": False, "note": f"дозагрузка не удалась: {type(e).__name__}"}

    async def _estimate_period_size(self, period: str = "", date_from: str = "", date_to: str = "") -> int:
        """Approximate number of messages in a period straight from Telegram (2 cheap RPCs).
        Supergroup message ids are sequential per chat, so id(end) - id(start) ≈ count (minus deletions)."""
        c = self.ctx
        if c.client is None or not str(int(c.chat_id)).startswith("-100"):
            return 0
        s_dt, e_dt, _ = self._resolve_time_bounds(period=period, date_from=date_from, date_to=date_to)
        if s_dt is None:
            return 0
        try:
            end_kw: dict[str, Any] = {"limit": 1}
            if e_dt is not None:
                end_kw["offset_date"] = e_dt.astimezone(timezone.utc)
            m_end = list(await c.client.get_messages(c.chat_id, **end_kw) or [])
            m_start = list(await c.client.get_messages(c.chat_id, limit=1, offset_date=s_dt.astimezone(timezone.utc)) or [])
            if not m_end:
                return 0
            start_id = int(m_start[0].id) if m_start else 0
            return max(0, int(m_end[0].id) - start_id)
        except Exception as e:
            log.debug("estimate_period_size failed: %s", e)
            return 0

    @classmethod
    def _resolve_time_bounds(
        cls,
        period: str = "",
        date_from: str = "",
        date_to: str = "",
    ) -> tuple[Optional[datetime], Optional[datetime], str]:
        now_loc = datetime.now(TZ_LOCAL)
        today_start = now_loc.replace(hour=0, minute=0, second=0, microsecond=0)

        # 1. Explicit date_from / date_to range takes precedence!
        if (date_from or "").strip() or (date_to or "").strip():
            d_from = cls._parse_single_dt(date_from, is_end=False)
            d_to = cls._parse_single_dt(date_to, is_end=True) or (now_loc + timedelta(minutes=1))
            if d_from and d_to and d_from > d_to:
                # Overnight HH:MM..HH:MM (e.g. "18:00" to "10:00"): treat start as previous day!
                if re.fullmatch(r"\d{1,2}:\d{2}", (date_from or "").strip()) and re.fullmatch(r"\d{1,2}:\d{2}", (date_to or "").strip()):
                    d_from = d_from - timedelta(days=1)
                else:
                    d_from, d_to = d_to, d_from
            lbl_f = d_from.strftime("%Y-%m-%d %H:%M") if d_from else "начала"
            lbl_t = (d_to - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M") if d_to else "сейчас"
            return d_from, d_to, f"с {lbl_f} по {lbl_t}"

        p = (period or "recent").strip().lower()
        if p in ("", "recent", "latest"):
            return None, None, "последние сообщения"
        if p in ("today", "сегодня"):
            return today_start, now_loc + timedelta(minutes=1), f"сегодня ({today_start.strftime('%Y-%m-%d')})"
        if p in ("yesterday", "вчера"):
            y_start = today_start - timedelta(days=1)
            return y_start, today_start, f"вчера ({y_start.strftime('%Y-%m-%d')})"
        if p in ("day_before_yesterday", "позавчера"):
            d2 = today_start - timedelta(days=2)
            return d2, today_start - timedelta(days=1), f"позавчера ({d2.strftime('%Y-%m-%d')})"

        m_rel_h = re.fullmatch(r"(?:last_)?(\d{1,3})h", p)
        if m_rel_h:
            hrs = max(1, min(240, int(m_rel_h.group(1))))
            return now_loc - timedelta(hours=hrs), now_loc + timedelta(minutes=1), f"последние {hrs} ч."
        if p in ("сутки",):
            return now_loc - timedelta(hours=24), now_loc + timedelta(minutes=1), "последние 24 часа"
        m_rel_d = re.fullmatch(r"(?:last_)?(\d{1,2})d", p)
        if m_rel_d:
            days = max(1, min(30, int(m_rel_d.group(1))))
            return now_loc - timedelta(days=days), now_loc + timedelta(minutes=1), f"последние {days} дн."
        if p in ("week", "last_week", "неделя", "за неделю"):
            return now_loc - timedelta(days=7), now_loc + timedelta(minutes=1), "последние 7 дней"
        if p in ("month", "last_month", "месяц", "за месяц"):
            return now_loc - timedelta(days=30), now_loc + timedelta(minutes=1), "последние 30 дней"

        # Inline range "YYYY-MM-DD..YYYY-MM-DD" or "YYYY-MM-DD to YYYY-MM-DD"
        m_rng = re.search(r"(\d{4}-\d{2}-\d{2})\s*(?:\.\.|to|—|–|до)\s*(\d{4}-\d{2}-\d{2})", p)
        if m_rng:
            return cls._resolve_time_bounds(date_from=m_rng.group(1), date_to=m_rng.group(2))

        m_dt = re.search(r"(\d{4}-\d{2}-\d{2})", p)
        if m_dt:
            try:
                d_start = datetime.strptime(m_dt.group(1), "%Y-%m-%d").replace(tzinfo=TZ_LOCAL)
                return d_start, d_start + timedelta(days=1), f"день {m_dt.group(1)}"
            except ValueError:
                pass
        return None, None, "последние сообщения"

    @staticmethod
    def _validate_safe_regex(pattern: str) -> str:
        pat = str(pattern or "")
        if len(pat) > 80:
            raise ValueError("Регулярное выражение слишком длинное (макс. 80 символов)")
        if _REDOS_NESTED_Q_RE.search(pat) or _REDOS_ADJACENT_WILDCARD_RE.search(pat):
            raise ValueError("Небезопасное регулярное выражение (вложенные/смежные wildcards или backreferences запрещены)")
        if len(_REDOS_UNBOUNDED_Q_RE.findall(pat)) > 3:
            raise ValueError("Слишком много неограниченных квантификаторов (+, *, {n,}) в регулярном выражении (макс. 3)")
        return pat

    @staticmethod
    def _extract_doc_meta(m_obj: Any) -> tuple[str, str, int]:
        """Extract (filename, mime_type, size_bytes) from a Telethon document message."""
        media = getattr(m_obj, "media", None)
        doc = getattr(media, "document", None) or getattr(m_obj, "document", None)
        if doc is None:
            return "", "", 0
        mime = str(getattr(doc, "mime_type", "") or "").strip()
        size = int(getattr(doc, "size", 0) or 0)
        fname = ""
        for a in getattr(doc, "attributes", None) or ():
            fn = getattr(a, "file_name", None)
            if fn:
                fname = str(fn).strip()[:160]
                break
        return fname, mime, size

    @staticmethod
    def _is_real_document_msg(m_obj: Any) -> bool:
        """True only for actual file attachments (excludes GIFs, videos, stickers, voices, video notes)."""
        media = getattr(m_obj, "media", None)
        from telethon.tl.types import MessageMediaDocument as _MMD

        if media is not None and not isinstance(media, _MMD):
            # Reject MessageMediaWebPage / MessageMediaPhoto etc. even if webpage embeds a preview document
            if type(media).__name__ != "MessageMediaDocument" and not (
                getattr(media, "document", None) is not None and type(media).__name__ == "SimpleNamespace"
            ):
                return False
        doc = getattr(media, "document", None) or getattr(m_obj, "document", None)
        if doc is None:
            return False
        if (
            getattr(m_obj, "gif", None)
            or getattr(m_obj, "video", None)
            or getattr(m_obj, "sticker", None)
            or getattr(m_obj, "voice", None)
            or getattr(m_obj, "video_note", None)
        ):
            return False
        attrs = getattr(doc, "attributes", None) or ()
        doc_fname = ""
        for a in attrs:
            if isinstance(a, (DocumentAttributeAnimated, DocumentAttributeSticker, DocumentAttributeVideo, DocumentAttributeAudio)):
                return False
            fn_a = getattr(a, "file_name", None)
            if fn_a and not doc_fname:
                doc_fname = str(fn_a)
        mime = str(getattr(doc, "mime_type", "") or "").lower()
        if mime in ("image/gif", "application/x-tgsticker") or mime.startswith(("video/", "audio/")):
            return False
        if doc_fname:
            ext_low = Path(doc_fname).suffix.lower()
            if ext_low in (
                ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".3gp",
                ".mp3", ".ogg", ".oga", ".wav", ".flac", ".m4a", ".aac", ".opus", ".tgs",
            ):
                return False
        return True

    @staticmethod
    def _fmt_doc_size(size: int) -> str:
        sz = int(size or 0)
        if sz <= 0:
            return ""
        if sz < 1024:
            return f"{sz} Б"
        if sz < 1024 * 1024:
            return f"{sz / 1024.0:.1f} КБ"
        return f"{sz / (1024.0 * 1024.0):.1f} МБ"

    @classmethod
    def _filename_or_text_matches(
        cls,
        text: str,
        fname: str,
        query: str,
        *,
        exact: bool = False,
        regex: bool = False,
        case_sensitive: bool = False,
    ) -> bool:
        """Match message text or attachment filename, including Cyrillic<->Latin phonetic translit for filenames."""
        if not query:
            return True
        combined = f"{text or ''} {fname or ''}".strip()
        if cls._text_matches(combined, query, exact=exact, regex=regex, case_sensitive=case_sensitive):
            return True
        if exact or regex or case_sensitive or not fname:
            return False
        from ..search_notebook import phonetic_lat

        fn_stem = Path(fname).stem or fname
        fn_low = fn_stem.lower()
        fn_ph = phonetic_lat(fn_stem)
        if len(fn_ph) < 3:
            return False
        fn_raw_toks = [t for t in re.split(r"[^A-Za-zА-Яа-яЁё0-9]+", fn_low) if t]
        fn_toks = [phonetic_lat(t) for t in fn_raw_toks if len(t) >= 2]
        fn_toks = [t for t in fn_toks if len(t) >= 2]
        raw_q_toks = re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", query.lower())
        q_toks = [t for t in raw_q_toks if len(t) >= 3 or any(ch.isdigit() for ch in t)]
        if not q_toks:
            return False
        for qt in q_toks:
            if any(ch.isdigit() for ch in qt):
                if qt not in fn_low and qt not in fn_raw_toks:
                    return False
                continue
            pq = phonetic_lat(qt)
            if len(pq) < 3:
                return False
            cands = [pq]
            if re.search(r"[а-яё]", qt) and len(pq) >= 5:
                for suf in ("om", "em", "ov", "ev", "am", "ah", "oi", "ei", "yi", "ii", "a", "u", "e", "i", "y", "o"):
                    if pq.endswith(suf) and len(pq) - len(suf) >= 4:
                        cands.append(pq[: -len(suf)])
            matched_tok = any(
                (len(c) >= 4 and c in fn_ph) or any(ft.startswith(c) or (len(ft) >= 4 and c.startswith(ft)) for ft in fn_toks)
                for c in cands
            )
            if not matched_tok:
                return False
        return True

    @classmethod
    def _text_matches(cls, text: str, query: str, *, exact: bool = False, regex: bool = False, case_sensitive: bool = False) -> bool:
        if not query:
            return True
        hay = (text or "")[:1500]
        if regex:
            try:
                pat = cls._validate_safe_regex(query)
            except ValueError:
                return False
            flags = 0 if case_sensitive else re.I
            try:
                return bool(re.search(pat, hay, flags))
            except re.error:
                return (query in hay) if case_sensitive else (query.lower() in hay.lower())
        if exact:
            return (query in hay) if case_sensitive else (query.lower() in hay.lower())
        # Default flexible phrase/token match
        if case_sensitive:
            return query in hay
        q_low = query.lower()
        h_low = hay.lower()
        if q_low in h_low:
            return True
        toks = [t for t in re.split(r"\s+", q_low) if len(t) >= 2]
        return bool(toks) and all(t in h_low for t in toks)

    async def _do_chat_search(
        self,
        query: str = "",
        sender: str = "",
        media_filter: str = "all",
        limit: int = 40,
        *,
        queries: Optional[list[str]] = None,
        before_id: int = 0,
        min_id: int = 0,
        reverse: bool = False,
        deep: bool = False,
        max_return: int = 0,
        date_from: str = "",
        date_to: str = "",
        period: str = "",
        exact: bool = False,
        case_sensitive: bool = False,
        regex: bool = False,
        topic_ids: Any = None,
        min_chars: int = 0,
        timeline: bool = False,
        include_reply_parents: bool = True,
        _return_stats: bool = False,
    ) -> Any:
        from ..search_notebook import (
            build_day_clusters,
            fetch_telegram_search_overview,
            hydrate_reply_parents,
        )
        hard_cap = 2000 if (deep or timeline or max_return > 150) else 200
        lim = max(1, min(hard_cap, int(limit or 40)))
        min_ch = max(0, int(min_chars or 0))
        scan_cap = max(lim, 1500) if (deep or timeline) else (max(lim * 4, 400) if min_ch > 0 else lim)
        mf = (media_filter or "all").lower()
        q_clean = (query or "").strip()
        bid = max(0, int(before_id or 0))
        mid_floor = max(0, int(min_id or 0))
        if regex and q_clean:
            self._validate_safe_regex(q_clean)
        sel_topics, topic_title_map = await self._resolve_topic_ids(topic_ids)
        # Effective per-topic targets for live Telegram iteration:
        # None -> default (current c.thread_id if set, else whole chat [0])
        # [] -> explicit 'all' -> whole supergroup [0] without reply_to filter!
        # [t1, t2, ...] -> selectively search each requested topic!
        if sel_topics is None:
            iter_topic_targets = [int(self.ctx.thread_id)] if self.ctx.thread_id else [0]
        elif len(sel_topics) == 0:
            iter_topic_targets = [0]
        else:
            iter_topic_targets = list(sel_topics[:6])

        # Build list of synonym queries (supports queries=[...] OR '|' separated query when not regex)
        q_list: list[str] = []
        dropped_queries: list[str] = []
        if queries and isinstance(queries, list):
            for x in queries:
                sx = str(x or "").strip()
                if sx and sx not in q_list:
                    if len(q_list) < 10:
                        q_list.append(sx)
                    else:
                        dropped_queries.append(sx)
        if q_clean:
            if not regex and not exact and "|" in q_clean:
                for part in q_clean.split("|")[:10]:
                    sp = part.strip()
                    if sp and sp not in q_list and len(q_list) < 10:
                        q_list.append(sp)
            elif q_clean not in q_list:
                q_list.insert(0, q_clean)
        q_list = q_list[:10]

        start_dt, end_dt, _ = self._resolve_time_bounds(period=period, date_from=date_from, date_to=date_to)
        start_ts = start_dt.timestamp() if start_dt else None
        end_ts = end_dt.timestamp() if end_dt else None
        has_time_filter = start_dt is not None or end_dt is not None

        # Resolve sender (supports phonetic Cyrillic<->Latin, nicknames, aliases & full chat people directory!)
        from_user_id: Optional[int] = None
        resolved_sender_info: Optional[dict[str, Any]] = None
        unresolved_sender: str = ""
        sender_candidates: list[dict[str, Any]] = []
        if sender.strip():
            self._last_resolve_candidates = []
            try:
                uid_res, dn_res, un_res = await self._resolve_user(sender.strip())
                if uid_res:
                    from_user_id = int(uid_res)
                    resolved_sender_info = {"user_id": from_user_id, "name": dn_res, "username": un_res}
            except Exception:
                from_user_id = None
                unresolved_sender = sender.strip()
                sender_candidates = list(getattr(self, "_last_resolve_candidates", None) or [])

        results: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        sender_cache: dict[int, tuple[str, str]] = {}

        def _sender_ok(sid: int, sname: str, suname: str) -> bool:
            if not sender.strip():
                return True
            if from_user_id:
                return sid == from_user_id
            return name_match_score(sender.strip(), sname, suname) >= 0.72

        def _time_ok(ts_val: float) -> bool:
            if start_ts is not None and ts_val < start_ts:
                return False
            if end_ts is not None and ts_val >= end_ts:
                return False
            return True

        def _media_ok(m_obj: Any, mk: str = "") -> bool:
            if mf == "all":
                return True
            if m_obj is not None:
                if mf == "photo":
                    return bool(getattr(m_obj, "photo", None))
                if mf == "voice":
                    return bool(getattr(m_obj, "voice", None))
                if mf == "video":
                    return bool(getattr(m_obj, "video", None))
                if mf == "document":
                    return self._is_real_document_msg(m_obj)
                if mf == "url":
                    return bool(re.search(r"https?://|t\.me/", str(getattr(m_obj, "raw_text", "") or ""), flags=re.I))
                if mf == "pinned":
                    return bool(getattr(m_obj, "pinned", False))
            return mf in (mk or "").lower()

        async def _get_sender_fast(m_obj: Any) -> tuple[int, str, str]:
            return await self._extract_tg_sender(m_obj, sender_cache)

        # 1. Local SQLite search (fast supplement for cached vision/voice/doc media_desc & offline media_filter fallback!)
        if (q_list or mf != "all" or from_user_id) and not regex and not exact and not reverse:
            from ..search_notebook import local_media_filter_ok
            local_terms = q_list if q_list else [""]
            has_doc_search = hasattr(self.ctx.db, "search_chat_documents")
            for q_sub in local_terms:
                if mf == "document" and has_doc_search:
                    db_hits = await self.ctx.db.search_chat_documents(
                        self.ctx.chat_id,
                        q_sub,
                        limit=max(lim, 80),
                    )
                elif q_sub:
                    db_hits = await self.ctx.db.search_messages(self.ctx.chat_id, q_sub, sender_filter="", limit=min(lim, 80))
                    if mf == "all" and has_doc_search:
                        doc_extra = await self.ctx.db.search_chat_documents(self.ctx.chat_id, q_sub, limit=40)
                        seen_loc = {int(x["msg_id"]) for x in db_hits}
                        for dh in doc_extra:
                            if int(dh["msg_id"]) not in seen_loc:
                                db_hits.append(dh)
                else:
                    db_hits = await self.ctx.db.get_recent_messages(self.ctx.chat_id, limit=min(max(lim * 3, 180), 400))
                for h in db_hits:
                    mid = int(h["msg_id"])
                    if mid in seen_ids or (bid and mid >= bid) or (mid_floor and mid <= mid_floor):
                        continue
                    h_tid = int(h.get("thread_id") or 0)
                    if (sel_topics and h_tid not in sel_topics) or (
                        sel_topics is None and self.ctx.thread_id and h_tid != self.ctx.thread_id
                    ):
                        continue
                    ts_val = float(h.get("ts") or 0)
                    if not _time_ok(ts_val):
                        continue
                    sid_h = int(h.get("sender_id") or 0)
                    sn_h = "Админ чата" if sid_h == 0 or str(h.get("sender_name") or "").strip() == "0" else (h.get("sender_name") or str(sid_h))
                    if not _sender_ok(sid_h, sn_h, h.get("sender_username") or ""):
                        continue
                    raw_h = h.get("text") or ""
                    if mf != "all" and not local_media_filter_ok(mf, h.get("media_type") or "", raw_h):
                        continue
                    mdesc_h = str(h.get("media_desc") or "")
                    fn_m = re.search(r"(?:файл:\s*|python_repl\s*\(|браузера\s*\()([^\s()|]{2,120}\.[a-z0-9]{1,8})", mdesc_h, re.I)
                    fname_h = fn_m.group(1) if fn_m else ""
                    hay = f"{raw_h} {mdesc_h}"
                    if q_sub and not self._filename_or_text_matches(
                        hay, fname_h, q_sub, exact=exact, regex=regex, case_sensitive=case_sensitive
                    ):
                        continue
                    seen_ids.add(mid)
                    dt_str = datetime.fromtimestamp(ts_val, TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if ts_val else ""
                    results.append({
                        "msg_id": mid, "sender_id": sid_h, "sender": sn_h, "username": h.get("sender_username") or "",
                        "text": raw_h[:320], "text_len": len(raw_h), "reply_to_id": int(h.get("reply_to_msg_id") or 0),
                        "media_type": h.get("media_type") or "", "media_desc": mdesc_h[:200],
                        **({"filename": fname_h} if fname_h else {}),
                        "ts": int(ts_val), "date_local": dt_str, "topic_id": h_tid, "topic_title": topic_title_map.get(h_tid, ""),
                        "matched_query": q_sub,
                    })

        # 2. Live Telegram server-side search (ALWAYS runs! Scans ENTIRE chat history across months/years!)
        # Even if regex=True was passed with a plain literal word (e.g. "нявк"), use it as Telegram server prefix search first!
        regex_is_plain_words = bool(regex and q_list and all(re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9_\- ]{2,}", qt) for qt in q_list))
        can_server_search = bool(self.ctx.client and (not regex or regex_is_plain_words))
        hit_server_cap = False
        if can_server_search:
            from telethon.tl.types import InputMessagesFilterPinned, InputMessagesFilterUrl
            tl_filter = {
                "photo": InputMessagesFilterPhotos(),
                "document": InputMessagesFilterDocument(),
                "voice": InputMessagesFilterVoice(),
                "video": InputMessagesFilterVideo(),
                "url": InputMessagesFilterUrl(),
                "pinned": InputMessagesFilterPinned(),
            }.get(mf)
            search_terms = list(q_list) if q_list else [""]
            # For document search with Cyrillic terms, also query Latin translit phrase on Telegram server
            # so Telegram's server-side filename index hits Latin filenames like `propoved.txt` WITHOUT dropping extra words!
            synthetic_lat_map: dict[str, str] = {}
            if mf == "document" and q_list and not exact and not regex:
                from ..search_notebook import phonetic_lat

                def _stem_lat_tok(m_cyr: re.Match[str]) -> str:
                    stem = phonetic_lat(m_cyr.group(0))
                    for suf in ("om", "em", "ov", "ev", "a", "u", "e", "i", "y"):
                        if stem.endswith(suf) and len(stem) - len(suf) >= 4:
                            return stem[: -len(suf)]
                    return stem

                extra_lat: list[str] = []
                for qt in q_list:
                    qt_low = qt.lower()
                    if re.search(r"[а-яё]", qt_low):
                        trans_phrase = re.sub(r"[а-яё]{4,}", _stem_lat_tok, qt_low).strip()
                        if len(trans_phrase) >= 4 and trans_phrase not in search_terms and trans_phrase not in extra_lat:
                            extra_lat.append(trans_phrase)
                            synthetic_lat_map[trans_phrase] = qt
                for st_lat in extra_lat[:3]:
                    search_terms.append(st_lat)
            if deep or reverse or timeline:
                per_term_lim = max(scan_cap, 1500) if len(search_terms) == 1 else max(350, 1600 // len(search_terms))
            elif min_ch > 0:
                per_term_lim = max(scan_cap, 450)
            else:
                per_term_lim = max(lim, 120) if (len(search_terms) > 1 or mf != "all") else (
                    max(lim * 3, 180) if (has_time_filter or exact or case_sensitive or (sender and not from_user_id)) else max(lim * 2, 100)
                )
            per_term_lim = min(per_term_lim, 1800)

            for target_tid in iter_topic_targets:
                for q_term in search_terms:
                    eff_term_lim = max(20, per_term_lim // max(1, len(iter_topic_targets)))
                    iter_kwargs: dict[str, Any] = {
                        "search": (q_term or None),
                        "filter": tl_filter,
                        "limit": eff_term_lim,
                    }
                    if target_tid > 0:
                        iter_kwargs["reply_to"] = int(target_tid)
                    # Native reverse=True works cleanly in Telethon ONLY on GetHistory (NO text search AND NO from_user,
                    # since Telethon maps from_user -> SearchRequest(max_date=offset_date) which inverts start_dt!)
                    use_native_rev = bool(reverse and not q_term and not from_user_id)
                    if use_native_rev:
                        iter_kwargs["reverse"] = True
                        if mid_floor:
                            iter_kwargs["min_id"] = mid_floor
                        if bid:
                            iter_kwargs["max_id"] = bid
                        if start_dt is not None and not mid_floor:
                            iter_kwargs["offset_date"] = start_dt.astimezone(timezone.utc)
                    else:
                        if bid:
                            iter_kwargs["offset_id"] = bid
                        if mid_floor:
                            iter_kwargs["min_id"] = mid_floor
                        if end_dt is not None:
                            iter_kwargs["offset_date"] = end_dt.astimezone(timezone.utc)
                    if from_user_id:
                        iter_kwargs["from_user"] = from_user_id

                    start_utc = start_dt.astimezone(timezone.utc) if start_dt else None
                    end_utc = end_dt.astimezone(timezone.utc) if end_dt else None

                    async def _iter_server_topic_search(kw: dict[str, Any], tid_v: int, lim_v: int):
                        """Use MTProto SearchRequest(top_msg_id=tid) instead of Telethon's iter_messages(reply_to=tid, search=...),
                        which silently falls back to GetRepliesRequest and downloads the ENTIRE forum topic client-side!"""
                        from telethon import functions as _tl_fn, types as _tl_ty
                        peer = await self.ctx.client.get_input_entity(self.ctx.chat_id)
                        from_ent = None
                        if kw.get("from_user"):
                            try:
                                from_ent = await self.ctx.client.get_input_entity(kw["from_user"])
                            except Exception:
                                from_ent = None
                        flt = kw.get("filter") or _tl_ty.InputMessagesFilterEmpty()
                        off_id = int(kw.get("offset_id") or 0)
                        min_i = int(kw.get("min_id") or 0)
                        max_dt = kw.get("offset_date")
                        yielded = 0
                        while yielded < lim_v:
                            page_sz = min(100, lim_v - yielded)
                            req = _tl_fn.messages.SearchRequest(
                                peer=peer,
                                q=str(kw.get("search") or ""),
                                filter=flt,
                                min_date=None,
                                max_date=max_dt,
                                offset_id=off_id,
                                add_offset=0,
                                limit=page_sz,
                                max_id=0,
                                min_id=min_i,
                                hash=0,
                                from_id=from_ent,
                                top_msg_id=int(tid_v),
                            )
                            resp = await self.ctx.client(req)
                            msgs_p = list(getattr(resp, "messages", None) or ())
                            if not msgs_p:
                                break
                            users_map = {int(u.id): u for u in (getattr(resp, "users", None) or ()) if getattr(u, "id", None)}
                            chats_map = {int(ch.id): ch for ch in (getattr(resp, "chats", None) or ()) if getattr(ch, "id", None)}
                            for mp in msgs_p:
                                # Attach cached sender entity when present so _get_sender_fast never calls get_entity
                                sid_p = getattr(mp, "sender_id", None)
                                if sid_p and getattr(mp, "_sender", None) is None:
                                    ent_p = users_map.get(int(sid_p)) or chats_map.get(abs(int(sid_p)))
                                    if ent_p is not None:
                                        try:
                                            mp._sender = ent_p
                                        except Exception:
                                            pass
                                yield mp
                                yielded += 1
                                if yielded >= lim_v:
                                    break
                            last_id = int(getattr(msgs_p[-1], "id", 0) or 0)
                            if len(msgs_p) < page_sz or not last_id or last_id == off_id:
                                break
                            off_id = last_id

                    async def _run_iter(kw: dict[str, Any], local_media_filter: bool, _tid_hint: int = target_tid, _elim: int = eff_term_lim) -> int:
                        nonlocal hit_server_cap
                        added_here = 0
                        scanned_here = 0
                        use_srv_topic_search = bool(
                            _tid_hint > 0
                            and (kw.get("search") or kw.get("from_user") or kw.get("filter"))
                            and not kw.get("reverse")
                            and callable(self.ctx.client)
                            and hasattr(self.ctx.client, "get_input_entity")
                        )
                        if use_srv_topic_search:
                            msg_stream = _iter_server_topic_search(kw, _tid_hint, _elim)
                        else:
                            msg_stream = self.ctx.client.iter_messages(self.ctx.chat_id, **kw)
                        async for m in msg_stream:
                            if not m:
                                continue
                            scanned_here += 1
                            if bid and m.id >= bid:
                                continue
                            if mid_floor and m.id <= mid_floor:
                                if not use_native_rev:
                                    break
                                continue
                            m_dt = m.date
                            if m_dt is not None and m_dt.tzinfo is None:
                                m_dt = m_dt.replace(tzinfo=timezone.utc)
                            if not use_native_rev and start_utc is not None and m_dt is not None and m_dt < start_utc:
                                break
                            if use_native_rev and end_utc is not None and m_dt is not None and m_dt >= end_utc:
                                break
                            if m.id in seen_ids:
                                continue
                            ts_val = m_dt.timestamp() if m_dt else 0.0
                            if not _time_ok(ts_val):
                                continue
                            if (local_media_filter or mf != "all") and not _media_ok(m):
                                continue
                            if getattr(m, "action", None) is not None and not (m.raw_text or "").strip() and not m.media:
                                continue
                            sid, sname, suname = await _get_sender_fast(m)
                            if not _sender_ok(sid, sname, suname):
                                continue
                            from ..burst_sender import extract_text_with_entity_urls
                            raw_t = extract_text_with_entity_urls(m)
                            doc_fname, doc_mime, doc_size = self._extract_doc_meta(m)
                            orig_q_check = synthetic_lat_map.get(q_term, q_term)
                            if orig_q_check and not self._filename_or_text_matches(
                                raw_t, doc_fname, orig_q_check, exact=exact, regex=regex, case_sensitive=case_sensitive
                            ):
                                continue
                            seen_ids.add(m.id)
                            self.ctx.verified_msg_ids.add(int(m.id))
                            dt_loc = m_dt.astimezone(TZ_LOCAL) if m_dt else None
                            mtid = _tid_hint or self._msg_topic_id(m)
                            from ..context_enrichment import real_reply_to_msg_id
                            rto_m = int(real_reply_to_msg_id(m) or 0)
                            live_mdesc = ""
                            if doc_fname:
                                sz_s = self._fmt_doc_size(doc_size)
                                meta_b = ", ".join(x for x in (sz_s, doc_mime) if x)
                                live_mdesc = f"файл: {doc_fname}" + (f" ({meta_b})" if meta_b else "")
                            results.append({
                                "msg_id": m.id, "sender_id": sid, "sender": sname, "username": suname,
                                "text": raw_t[:320], "text_len": len(raw_t), "reply_to_id": rto_m,
                                "media_type": type(m.media).__name__ if m.media else "", "media_desc": live_mdesc,
                                **({"filename": doc_fname} if doc_fname else {}),
                                "ts": int(ts_val), "date_local": dt_loc.strftime("%Y-%m-%d %H:%M") if dt_loc else "",
                                "topic_id": mtid, "topic_title": topic_title_map.get(mtid, ""),
                                "matched_query": q_term,
                            })
                            added_here += 1
                            if not deep and not reverse and not timeline and min_ch == 0 and len(search_terms) == 1 and len(iter_topic_targets) == 1 and added_here >= lim:
                                hit_server_cap = True
                                break
                            if added_here >= _elim:
                                hit_server_cap = True
                                break
                        if scanned_here >= _elim:
                            hit_server_cap = True
                        return added_here

                    try:
                        from ..history_sync import ensure_tg_connected, is_tg_tl_or_disconnect_error
                        await ensure_tg_connected(self.ctx.client)
                        await _run_iter(iter_kwargs, local_media_filter=False)
                    except FloodWaitError as fw:
                        log.warning("Telegram chat_search FloodWait %ss (q=%r), keeping %d results", fw.seconds, q_term, len(results))
                        if fw.seconds <= 8:
                            await asyncio.sleep(fw.seconds + 1)
                    except Exception as e:
                        # Pocket_bitik fix: some Telegram peers reject combined search + media filter -> retry without filter!
                        if tl_filter is not None and "filter" in str(e).lower():
                            retry_kw = dict(iter_kwargs)
                            retry_kw.pop("filter", None)
                            retry_kw["limit"] = min(eff_term_lim * 2, 1800)
                            try:
                                await _run_iter(retry_kw, local_media_filter=True)
                            except Exception as e2:
                                log.debug("Live Telegram chat_search retry error (q=%r): %s", q_term, e2)
                        else:
                            log.debug("Live Telegram chat_search partial error (q=%r): %s", q_term, e)
                            if is_tg_tl_or_disconnect_error(e):
                                await ensure_tg_connected(self.ctx.client, force_reconnect=True)

        # 3. Local exact/regex scan over real Telegram range (now honors before_id, min_id, reverse, topic_ids & deeper limit!)
        if len(results) < scan_cap and (exact or (regex and not regex_is_plain_words) or case_sensitive or (has_time_filter and len(results) == 0)):
            try:
                scan_rows, _ = await self._fetch_tg_history(
                    period=period or ("recent" if not has_time_filter else ""),
                    date_from=date_from,
                    date_to=date_to,
                    limit=2000 if (has_time_filter or deep) else 1000,
                    topic_ids=topic_ids,
                    offset_id=bid,
                    min_id=mid_floor,
                    reverse=reverse,
                    sender=sender,
                )
                def _scan_sync() -> list[dict[str, Any]]:
                    found_local: list[dict[str, Any]] = []
                    seq = scan_rows if reverse else list(reversed(scan_rows))
                    for r in seq:
                        mid = int(r["msg_id"])
                        if mid in seen_ids or (bid and mid >= bid) or (mid_floor and mid <= mid_floor):
                            continue
                        if not _media_ok(None, r.get("media_kind") or r.get("media_type") or ""):
                            continue
                        if not _sender_ok(int(r.get("sender_id") or 0), r.get("sender_name") or "", r.get("sender_username") or ""):
                            continue
                        hay_r = f"{r.get('text') or ''} {r.get('media_desc') or ''}"
                        active_terms = [t for t in (q_list or ([q_clean] if q_clean else [])) if t]
                        if active_terms and not any(
                            self._text_matches(hay_r, t_q, exact=exact, regex=regex, case_sensitive=case_sensitive)
                            for t_q in active_terms
                        ):
                            continue
                        seen_ids.add(mid)
                        found_local.append({
                            "msg_id": mid, "sender_id": int(r.get("sender_id") or 0),
                            "sender": r.get("sender_name") or str(r.get("sender_id")), "username": r.get("sender_username") or "",
                            "text": (r.get("text") or "")[:320], "media_type": r.get("media_kind") or r.get("media_type") or "",
                            "media_desc": (r.get("media_desc") or "")[:180], "ts": int(r.get("ts") or 0),
                            "date_local": r.get("date_local") or "",
                        })
                        if len(results) + len(found_local) >= scan_cap:
                            break
                    return found_local

                extra_hits = await asyncio.wait_for(asyncio.to_thread(_scan_sync), timeout=8.0)
                results.extend(extra_hits)
            except Exception as e:
                log.debug("Range exact scan partial error: %s", e)

        total_before_min_chars = len(results)
        if min_ch > 0:
            results = [r for r in results if int(r.get("text_len", len(str(r.get("text") or "")))) >= min_ch]

        results.sort(key=lambda x: x["msg_id"])

        # Compute day-clusters & native Telegram server overview when requested or on multi-day author overviews
        want_timeline = bool(timeline or (from_user_id and not q_list and len(results) >= 4))
        day_clusters = build_day_clusters(results) if (want_timeline or len(results) >= 8) else []
        tg_overview: dict[str, Any] = {}
        if want_timeline and self.ctx.client is not None:
            try:
                tg_overview = await fetch_telegram_search_overview(
                    self.ctx.client,
                    self.ctx.chat_id,
                    from_user_id=from_user_id,
                    media_filter=mf,
                    thread_id=int(self.ctx.thread_id or 0),
                )
            except Exception:
                tg_overview = {}

        # Compute full aggregate stats BEFORE truncating for LLM display (crucial for "сколько людей за всё время"!)
        sender_counts: dict[str, int] = {}
        for r in results:
            lbl = f"{r['sender']}" + (f" (@{r['username']})" if r.get("username") else "")
            sender_counts[lbl] = sender_counts.get(lbl, 0) + 1
        top_senders = sorted(sender_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
        by_query_counts: dict[str, int] = {}
        if len(q_list) > 1:
            for qt in q_list:
                by_query_counts[qt] = 0
            for r in results:
                hay_q = f"{r.get('text') or ''} {r.get('media_desc') or ''}"
                matched_any = False
                for qt in q_list:
                    if self._text_matches(hay_q, qt, exact=exact, regex=regex, case_sensitive=case_sensitive):
                        by_query_counts[qt] += 1
                        matched_any = True
                if not matched_any and r.get("matched_query") in by_query_counts:
                    by_query_counts[r["matched_query"]] += 1
        search_stats = {
            "total_matched": len(results),
            "total_before_min_chars": total_before_min_chars,
            "min_chars": min_ch,
            "unique_senders": len(sender_counts),
            "top_senders": top_senders,
            "by_query_counts": by_query_counts,
            "dropped_queries": dropped_queries,
            "oldest_id": results[0]["msg_id"] if results else 0,
            "oldest_date": results[0].get("date_local", "") if results else "",
            "newest_id": results[-1]["msg_id"] if results else 0,
            "newest_date": results[-1].get("date_local", "") if results else "",
            "hit_cap": hit_server_cap or len(results) >= scan_cap,
            "deep": deep,
            "reverse": reverse,
            "timeline": want_timeline,
            "day_clusters": day_clusters,
            "server_overview": tg_overview,
            "resolved_sender": resolved_sender_info,
            "unresolved_sender": unresolved_sender,
            "sender_candidates": sender_candidates,
        }
        self._last_search_stats = search_stats

        ret_cap = max_return if max_return > 0 else lim
        if len(results) > ret_cap:
            if len(q_list) > 1:
                # Fair balanced multi-query selection: guarantee rare 1-hit queries are NEVER drowned out by a 200-hit term!
                buckets: dict[str, list[dict[str, Any]]] = {qt: [] for qt in q_list}
                other_bucket: list[dict[str, Any]] = []
                for r in results:
                    mq = str(r.get("matched_query") or "")
                    if mq in buckets:
                        buckets[mq].append(r)
                    else:
                        placed = False
                        hay_q = f"{r.get('text') or ''} {r.get('media_desc') or ''}"
                        for qt in q_list:
                            if self._text_matches(hay_q, qt, exact=exact, regex=regex, case_sensitive=case_sensitive):
                                buckets[qt].append(r)
                                placed = True
                                break
                        if not placed:
                            other_bucket.append(r)
                picked: list[dict[str, Any]] = []
                picked_ids: set[int] = set()
                # Order each bucket oldest+newest interleaved so earliest AND latest hits of every query survive
                ordered_buckets: list[list[dict[str, Any]]] = []
                for qt in q_list:
                    b_rows = buckets[qt]
                    if not b_rows:
                        continue
                    inter: list[dict[str, Any]] = []
                    lo, hi = 0, len(b_rows) - 1
                    while lo <= hi:
                        inter.append(b_rows[lo])
                        if hi != lo:
                            inter.append(b_rows[hi])
                        lo += 1
                        hi -= 1
                    ordered_buckets.append(inter)
                if other_bucket:
                    ordered_buckets.append(other_bucket)
                pos = 0
                while len(picked) < ret_cap and ordered_buckets:
                    progressed = False
                    for b_inter in ordered_buckets:
                        if pos < len(b_inter) and len(picked) < ret_cap:
                            item = b_inter[pos]
                            if item["msg_id"] not in picked_ids:
                                picked_ids.add(item["msg_id"])
                                picked.append(item)
                            progressed = True
                    if not progressed:
                        break
                    pos += 1
                picked.sort(key=lambda x: x["msg_id"])
                results = picked
            elif reverse:
                results = results[:ret_cap]
            else:
                # Keep both oldest (earliest in chat history!) and newest so full-history surveys never drop the beginning!
                half = ret_cap // 2
                results = results[:half] + results[-(ret_cap - half):]
        # Pocket_bitik-style batched reply_to parent hydration (1 RPC max, auto-learns parent authors!)
        if include_reply_parents and results and len(results) <= 35 and self.ctx.client is not None:
            try:
                await hydrate_reply_parents(self.ctx.client, self.ctx.db, self.ctx.chat_id, results, max_parents=20)
            except Exception:
                pass
        from ..project_store import attach_project_messages
        await attach_project_messages(self.ctx, results)
        if _return_stats:
            return results, search_stats
        return results

    async def _do_count_mentions(
        self,
        query: str = "",
        *,
        queries: Optional[list[str]] = None,
        topic_ids: Any = "all",
        sender: str = "",
        max_scan: int = 3000,
    ) -> dict[str, Any]:
        """Fast all-history mention counter across a chat or all/selected forum topics via Telegram server search."""
        c = self.ctx
        terms: list[str] = []
        if queries and isinstance(queries, list):
            for x in queries[:5]:
                sx = str(x or "").strip()
                if sx and sx not in terms:
                    terms.append(sx)
        q_clean = str(query or "").strip()
        if q_clean:
            if "|" in q_clean:
                for part in q_clean.split("|")[:5]:
                    sp = part.strip()
                    if sp and sp not in terms:
                        terms.append(sp)
            elif q_clean not in terms:
                terms.insert(0, q_clean)
        terms = terms[:5]
        if not terms:
            raise ValueError("Укажи query или queries=[...] — что именно считать (напр. query='ТостеРия').")

        sel_topics, topic_title_map = await self._resolve_topic_ids(topic_ids if topic_ids is not None else "all")
        if sel_topics is None or len(sel_topics) == 0:
            iter_topic_targets = [0]
        else:
            iter_topic_targets = list(sel_topics[:8])

        from_user_id: Optional[int] = None
        if sender.strip():
            try:
                uid_r, _, _ = await self._resolve_user(sender.strip())
                if uid_r:
                    from_user_id = int(uid_r)
            except Exception:
                from_user_id = None

        cap = max(50, min(5000, int(max_scan or 3000)))
        seen_ids: set[int] = set()
        matches: list[dict[str, Any]] = []
        sender_cache: dict[int, tuple[str, str]] = {}
        server_totals: dict[str, int] = {}

        if c.client is not None:
            for target_tid in iter_topic_targets:
                for q_term in terms:
                    if target_tid > 0:
                        # Server-side SearchRequest(top_msg_id=target_tid) avoids Telethon's GetRepliesRequest full-topic scan!
                        try:
                            from telethon.tl.functions.messages import SearchRequest
                            from telethon.tl.types import InputMessagesFilterEmpty

                            peer = await c.client.get_input_entity(c.chat_id)
                            from_peer = await c.client.get_input_entity(from_user_id) if from_user_id else None
                            off_id = 0
                            page_n = 0
                            while len(matches) < cap and page_n < 15:
                                page_n += 1
                                req_cm = SearchRequest(
                                    peer=peer,
                                    q=q_term,
                                    filter=InputMessagesFilterEmpty(),
                                    min_date=None,
                                    max_date=None,
                                    offset_id=off_id,
                                    add_offset=0,
                                    limit=min(100, cap - len(matches)),
                                    max_id=0,
                                    min_id=0,
                                    hash=0,
                                    from_id=from_peer,
                                    top_msg_id=int(target_tid),
                                )
                                res_s = await c.client(req_cm)
                                if page_n == 1:
                                    tot_i = int(getattr(res_s, "count", 0) or len(getattr(res_s, "messages", None) or []))
                                    server_totals[f"{q_term} [topic={target_tid}]"] = tot_i
                                batch_m = list(getattr(res_s, "messages", None) or [])
                                if not batch_m:
                                    break
                                users_map = {int(u.id): u for u in (getattr(res_s, "users", None) or []) if getattr(u, "id", None)}
                                for m in batch_m:
                                    if not m or getattr(m, "id", None) is None or int(m.id) in seen_ids:
                                        continue
                                    mid_i = int(m.id)
                                    sid_m = int(getattr(getattr(m, "from_id", None), "user_id", 0) or getattr(m, "sender_id", 0) or 0)
                                    u_obj = users_map.get(sid_m)
                                    if u_obj is not None:
                                        sname_m = f"{getattr(u_obj, 'first_name', '') or ''} {getattr(u_obj, 'last_name', '') or ''}".strip() or (getattr(u_obj, "username", "") or str(sid_m))
                                        sun_m = str(getattr(u_obj, "username", "") or "")
                                    else:
                                        sid_m, sname_m, sun_m = await self._extract_tg_sender(m, sender_cache)
                                    if sender.strip() and not from_user_id:
                                        if name_match_score(sender.strip(), sname_m, sun_m) < 0.72:
                                            continue
                                    txt_m = (getattr(m, "message", None) or getattr(m, "raw_text", None) or "").strip()
                                    seen_ids.add(mid_i)
                                    c.verified_msg_ids.add(mid_i)
                                    mtid = self._msg_topic_id(m) or int(target_tid)
                                    ts_m = m.date.timestamp() if getattr(m, "date", None) else 0.0
                                    dt_m = m.date.astimezone(TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if getattr(m, "date", None) else ""
                                    matches.append({
                                        "msg_id": mid_i,
                                        "sender_id": sid_m,
                                        "sender": sname_m,
                                        "username": sun_m,
                                        "topic_id": mtid,
                                        "topic_title": topic_title_map.get(mtid, ""),
                                        "ts": int(ts_m),
                                        "date_local": dt_m,
                                        "text": txt_m[:200],
                                    })
                                    if len(matches) >= cap:
                                        break
                                last_id = min(int(m.id) for m in batch_m if getattr(m, "id", None) is not None)
                                if len(batch_m) < 100 or last_id == off_id:
                                    break
                                off_id = last_id
                            continue
                        except FloodWaitError as fw:
                            log.warning("count_mentions SearchRequest FloodWait %ss (q=%r), keeping %d matches", fw.seconds, q_term, len(matches))
                            if fw.seconds <= 6:
                                await asyncio.sleep(fw.seconds + 1)
                            continue
                        except Exception as e_sr:
                            log.debug("count_mentions SearchRequest(top_msg_id=%s) fallback: %s", target_tid, e_sr)

                    # 1) Fast exact server total count via get_messages(..., limit=0).total
                    try:
                        cnt_kw: dict[str, Any] = {"search": q_term, "limit": 0}
                        if target_tid > 0:
                            cnt_kw["reply_to"] = int(target_tid)
                        if from_user_id:
                            cnt_kw["from_user"] = from_user_id
                        res_cnt = await c.client.get_messages(c.chat_id, **cnt_kw)
                        tot_i = int(getattr(res_cnt, "total", 0) or 0)
                        k_tot = f"{q_term}" + (f" [topic={target_tid}]" if target_tid > 0 else "")
                        server_totals[k_tot] = tot_i
                    except Exception:
                        pass

                    # 2) Iterate ONLY matching messages from Telegram server (fast!)
                    iter_kw: dict[str, Any] = {"search": q_term, "limit": cap}
                    if target_tid > 0:
                        iter_kw["reply_to"] = int(target_tid)
                    if from_user_id:
                        iter_kw["from_user"] = from_user_id
                    try:
                        async for m in c.client.iter_messages(c.chat_id, **iter_kw):
                            if not m or m.id in seen_ids:
                                continue
                            sid_m, sname_m, sun_m = await self._extract_tg_sender(m, sender_cache)
                            if sender.strip() and not from_user_id:
                                if name_match_score(sender.strip(), sname_m, sun_m) < 0.72:
                                    continue
                            txt_m = (getattr(m, "raw_text", None) or "").strip()
                            seen_ids.add(int(m.id))
                            c.verified_msg_ids.add(int(m.id))
                            mtid = self._msg_topic_id(m) or (target_tid if target_tid > 0 else 0)
                            ts_m = m.date.timestamp() if getattr(m, "date", None) else 0.0
                            dt_m = m.date.astimezone(TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if getattr(m, "date", None) else ""
                            matches.append({
                                "msg_id": int(m.id),
                                "sender_id": sid_m,
                                "sender": sname_m,
                                "username": sun_m,
                                "topic_id": mtid,
                                "topic_title": topic_title_map.get(mtid, ""),
                                "ts": int(ts_m),
                                "date_local": dt_m,
                                "text": txt_m[:200],
                            })
                            if len(matches) >= cap:
                                break
                    except FloodWaitError as fw:
                        log.warning("count_mentions FloodWait %ss (q=%r), keeping %d matches", fw.seconds, q_term, len(matches))
                        if fw.seconds <= 6:
                            await asyncio.sleep(fw.seconds + 1)
                    except Exception as e_cm:
                        log.debug("count_mentions partial error (q=%r): %s", q_term, e_cm)
        else:
            # Offline/test fallback via SQLite
            for q_term in terms:
                db_hits = await c.db.search_messages(c.chat_id, q_term, sender_filter="", limit=min(cap, 500))
                for h in db_hits:
                    mid = int(h["msg_id"])
                    if mid in seen_ids:
                        continue
                    sid_h = int(h.get("sender_id") or 0)
                    sn_h = "Админ чата" if sid_h == 0 else (h.get("sender_name") or str(sid_h))
                    if sender.strip() and name_match_score(sender.strip(), sn_h, h.get("sender_username") or "") < 0.72:
                        continue
                    seen_ids.add(mid)
                    ts_h = float(h.get("ts") or 0)
                    dt_h = datetime.fromtimestamp(ts_h, TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if ts_h else ""
                    tid_h = int(h.get("thread_id") or 0)
                    matches.append({
                        "msg_id": mid,
                        "sender_id": sid_h,
                        "sender": sn_h,
                        "username": h.get("sender_username") or "",
                        "topic_id": tid_h,
                        "topic_title": topic_title_map.get(tid_h, ""),
                        "ts": int(ts_h),
                        "date_local": dt_h,
                        "text": (h.get("text") or "")[:200],
                    })

        matches.sort(key=lambda x: x["msg_id"])
        sender_counts: dict[str, int] = {}
        topic_counts: dict[str, int] = {}
        total_occurrences = 0
        term_pats = [re.compile(re.escape(t), re.I) for t in terms if t]
        for m in matches:
            sk = m["sender"] + (f" (@{m['username']})" if m.get("username") else "")
            sender_counts[sk] = sender_counts.get(sk, 0) + 1
            tk = m.get("topic_title") or (f"Топик #{m['topic_id']}" if m.get("topic_id") else "Общий")
            topic_counts[tk] = topic_counts.get(tk, 0) + 1
            occ_here = sum(len(p.findall(m.get("text") or "")) for p in term_pats)
            total_occurrences += max(1, occ_here)

        top_senders = sorted(sender_counts.items(), key=lambda kv: kv[1], reverse=True)[:15]
        top_topics = sorted(topic_counts.items(), key=lambda kv: kv[1], reverse=True)[:15]
        samples = matches[:5] + (matches[-5:] if len(matches) > 5 else [])
        # Dedup samples preserving order
        seen_s: set[int] = set()
        uniq_samples = []
        for s_m in samples:
            if s_m["msg_id"] not in seen_s:
                seen_s.add(s_m["msg_id"])
                uniq_samples.append(s_m)

        return {
            "terms": terms,
            "total_occurrences": total_occurrences,
            "unique_matched_messages": len(matches),
            "unique_senders": len(sender_counts),
            "server_totals": server_totals,
            "hit_cap": len(matches) >= cap,
            "oldest": ({"msg_id": matches[0]["msg_id"], "date": matches[0]["date_local"], "sender": matches[0]["sender"]} if matches else None),
            "newest": ({"msg_id": matches[-1]["msg_id"], "date": matches[-1]["date_local"], "sender": matches[-1]["sender"]} if matches else None),
            "top_senders": [{"sender": k, "count": v} for k, v in top_senders],
            "top_topics": [{"topic": k, "count": v} for k, v in top_topics],
            "samples": uniq_samples,
        }

    async def _do_check_my_quota(
        self,
        target_user: str = "sender",
        *,
        view: str = "user",
        cursor: str = "",
        limit: int = 20,
    ) -> str:
        """Read-only quota inspector safe for ANY chat participant (`user`, `chat`, `roster`)."""
        c = self.ctx
        if c.quotas is None:
            return "Менеджер лимитов сейчас не инициализирован."
        v = str(view or "user").strip().lower()
        if v not in ("user", "chat", "roster"):
            return json.dumps({"error": "invalid_view", "allowed": ["user", "chat", "roster"]}, ensure_ascii=False)
        if v == "chat":
            data = await c.quotas.get_chat_quota_summary(c.chat_id)
            return json.dumps(data, ensure_ascii=False)
        if v == "roster":
            data = await c.quotas.get_chat_quota_roster(c.chat_id, cursor=str(cursor or ""), limit=int(limit or 20))
            return json.dumps(data, ensure_ascii=False)
        tu = str(target_user if target_user is not None else "sender").strip()
        uid = c.sender_id
        dname = c.sender_name
        if tu and tu.lower() not in ("sender", "me", "self", "я", "мой", "свой"):
            try:
                r_uid, r_name, _ = await self._resolve_user(tu, strict_identity=True)
                uid = int(r_uid)
                if uid <= 0:
                    raise ValueError("invalid user id")
                dname = r_name or tu
            except AmbiguousUserError:
                return "Ошибка: ambiguous — найдено несколько участников."
            except Exception:
                return "Ошибка: unresolved — участник не найден."
        hide_owner = bool(int(c.chat_id) < 0 and not c.is_owner)
        return await c.quotas.format_user_status_plain(
            c.chat_id,
            uid,
            display_name=dname,
            include_chat_budget=True,
            hide_owner_label=hide_owner,
        )

    async def _do_chat_read_context(
        self, msg_id: int, before: int = 8, after: int = 8, *, mode: str = "window"
    ) -> list[dict[str, Any]]:
        """Gap-safe context & thread reader:
        - `mode='window'`: reads chronological window around `msg_id` + parent chain, labeling every item's relation.
        - `mode='thread'`: walks the reply-parent chain UP (up to 10 hops) AND direct replies DOWN (from SQLite + live),
          keeping bounded same-topic chronological neighbors explicitly tagged as `neighbor` so parallel chats never blur!"""
        mid = int(msg_id or 0)
        if not mid:
            return []
        eff_mode = str(mode or "window").strip().lower()
        is_thread = (eff_mode == "thread")
        is_full = (eff_mode == "full")
        msg_text_cap = 4096 if is_full else 420
        b = max(1, min(80, int(before or (6 if is_thread else 8))))
        a = max(1, min(80, int(after or (6 if is_thread else 8))))
        neighbor_b = min(b, 8) if is_thread else b
        neighbor_a = min(a, 12) if is_thread else a
        # In thread mode, scan deeper live forward so replies to historical posts (older than local SQLite floor) aren't missed!
        live_after_lim = max(neighbor_a, 120) if is_thread else a
        by_id: dict[int, dict[str, Any]] = {}
        live_after_ids: list[int] = []
        sender_cache: dict[int, tuple[str, str]] = {}

        async def _fmt_tg_msg(m: Any) -> dict[str, Any]:
            self.ctx.verified_msg_ids.add(int(m.id))
            sid = int(getattr(m, "sender_id", None) or 0)
            if sid and sid in sender_cache:
                sname, suname = sender_cache[sid]
            else:
                s = getattr(m, "sender", None)
                if s is None:
                    try:
                        s = await m.get_sender()
                    except Exception:
                        s = None
                sname = (
                    f"{getattr(s, 'first_name', '') or ''} {getattr(s, 'last_name', '') or ''}".strip()
                    or getattr(s, "title", "")
                    or (str(sid) if sid else "Чат")
                )[:64]
                suname = (getattr(s, "username", "") or "")[:40]
                if sid:
                    sender_cache[sid] = (sname, suname)
            m_dt = m.date
            if m_dt is not None and m_dt.tzinfo is None:
                m_dt = m_dt.replace(tzinfo=timezone.utc)
            dt_loc = m_dt.astimezone(TZ_LOCAL) if m_dt else None
            rt_obj = getattr(m, "reply_to", None)
            rep_id = getattr(m, "reply_to_msg_id", None) or getattr(rt_obj, "reply_to_msg_id", None)
            mtid = self._msg_topic_id(m)
            # In forum topics, a top-level message has reply_to_msg_id == topic_id (not a human reply)
            if mtid > 0 and rep_id and int(rep_id) == mtid:
                rep_id = None
            from ..bot_buttons import extract_buttons_from_message, serialize_buttons_json
            from ..burst_sender import extract_text_with_entity_urls
            return {
                "msg_id": int(m.id),
                "date_local": dt_loc.strftime("%Y-%m-%d %H:%M") if dt_loc else "",
                "sender": sname,
                "username": suname,
                "reply_to": int(rep_id) if rep_id else None,
                "topic_id": mtid,
                "text": extract_text_with_entity_urls(m)[:msg_text_cap],
                "has_media": bool(m.media),
                "media_type": type(m.media).__name__ if m.media else "",
                "buttons_json": serialize_buttons_json(extract_buttons_from_message(m)),
                "is_target": (int(m.id) == mid),
            }

        def _fmt_db_row(r: Any) -> dict[str, Any]:
            # Supports both sqlite Row/dict and tuple (msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts, thread_id)
            if isinstance(r, dict) or hasattr(r, "keys"):
                rid = int(r["msg_id"])
                sn = str(r["sender_name"] or "")
                su = str(r["sender_username"] or "")
                rep = r["reply_to_msg_id"]
                txt = str(r["text"] or "")[:msg_text_cap]
                mt = str(r["media_type"] or "")
                ts_v = float(r["ts"] or 0)
                tid_v = int(r["thread_id"] or 0) if "thread_id" in r.keys() else 0
            else:
                rid, sn, su, rep, txt, mt, ts_v = int(r[0]), str(r[1] or ""), str(r[2] or ""), r[3], str(r[4] or "")[:msg_text_cap], str(r[5] or ""), float(r[6] or 0)
                tid_v = int(r[7] or 0) if len(r) > 7 else 0
            if tid_v > 0 and rep and int(rep) == tid_v:
                rep = None
            dt_loc = datetime.fromtimestamp(ts_v, TZ_LOCAL) if ts_v else None
            return {
                "msg_id": rid,
                "date_local": dt_loc.strftime("%Y-%m-%d %H:%M") if dt_loc else "",
                "sender": sn,
                "username": su,
                "reply_to": int(rep) if rep else None,
                "topic_id": tid_v,
                "text": txt,
                "has_media": bool(mt),
                "media_type": mt,
                "buttons_json": str(r["buttons_json"] or "") if (isinstance(r, dict) or (hasattr(r, "keys") and "buttons_json" in r.keys())) else "",
                "is_target": (rid == mid),
            }

        # 1. SQLite-first fast-path: if local `slavik.db` already has target `mid` and surrounding context,
        # serve immediately in <5ms with ZERO Telegram GetHistoryRequest FloodWait!
        db_has_target = False
        if self.ctx.db is not None and getattr(self.ctx.db, "conn", None) is not None:
            try:
                async with self.ctx.db.ro_conn.execute(
                    """SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts, thread_id, buttons_json
                       FROM (
                         SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts, thread_id, buttons_json
                         FROM messages WHERE chat_id=? AND msg_id <= ? ORDER BY msg_id DESC LIMIT ?
                       )
                       UNION
                       SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts, thread_id, buttons_json
                       FROM (
                         SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts, thread_id, buttons_json
                         FROM messages WHERE chat_id=? AND msg_id > ? ORDER BY msg_id ASC LIMIT ?
                       )
                       ORDER BY msg_id ASC""",
                    (self.ctx.chat_id, mid, neighbor_b + 1, self.ctx.chat_id, mid, neighbor_a),
                ) as cur:
                    db_rows = await cur.fetchall()
                for r in db_rows:
                    d_r = _fmt_db_row(r)
                    by_id[d_r["msg_id"]] = d_r
                    self.ctx.verified_msg_ids.add(d_r["msg_id"])
                db_has_target = (mid in by_id)
            except Exception as dbe:
                log.debug("chat_read_context DB fast-path error: %s", dbe)

        _before_cnt = sum(1 for k in by_id if k < mid)
        _after_cnt = sum(1 for k in by_id if k > mid)
        _need_live_fetch = (
            self.ctx.client is not None
            and (
                not db_has_target
                or (_before_cnt < min(neighbor_b, 3) and mid > 5)
                or (is_thread and _after_cnt < min(neighbor_a, 3))
            )
        )
        # 2. Live Telethon fetch ONLY when local SQLite lacks the target or surrounding window!
        if _need_live_fetch:
            try:
                before_msgs: list[Any] = []
                async for m in self.ctx.client.iter_messages(self.ctx.chat_id, offset_id=mid, limit=neighbor_b):
                    if m:
                        before_msgs.append(m)
                target_msg = await self.ctx.client.get_messages(self.ctx.chat_id, ids=mid)
                after_msgs: list[Any] = []
                async for m in self.ctx.client.iter_messages(self.ctx.chat_id, min_id=mid, reverse=True, limit=live_after_lim):
                    if m:
                        after_msgs.append(m)
                for m in list(reversed(before_msgs)) + ([target_msg] if target_msg else []) + after_msgs:
                    if m:
                        by_id[int(m.id)] = await _fmt_tg_msg(m)
                live_after_ids = [int(m.id) for m in after_msgs if m]
            except Exception as e:
                log.debug("chat_read_context live error: %s", e)

        if not by_id:
            return []

        target_row = by_id.get(mid)
        target_tid = int((target_row or {}).get("topic_id") or 0)

        # 3. Walk reply-parent chain UP (1 hop in window mode, up to 10 hops in thread mode!)
        ancestor_ids: set[int] = set()
        direct_parent_id: Optional[int] = None
        cur_parent = (target_row or {}).get("reply_to")
        if cur_parent:
            direct_parent_id = int(cur_parent)
        max_hops = 10 if is_thread else 2
        hop = 0
        while cur_parent and hop < max_hops:
            pid = int(cur_parent)
            if pid in ancestor_ids or pid == mid:
                break
            ancestor_ids.add(pid)
            if pid not in by_id:
                loaded_p: Optional[dict[str, Any]] = None
                if self.ctx.db is not None:
                    try:
                        db_p = await self.ctx.db.get_message_by_id(self.ctx.chat_id, pid)
                        if db_p:
                            loaded_p = _fmt_db_row(db_p)
                    except Exception:
                        loaded_p = None
                if loaded_p is None and self.ctx.client is not None:
                    try:
                        pm = await self.ctx.client.get_messages(self.ctx.chat_id, ids=pid)
                        if pm:
                            loaded_p = await _fmt_tg_msg(pm)
                    except Exception:
                        loaded_p = None
                if loaded_p:
                    by_id[pid] = loaded_p
                else:
                    break
            cur_parent = by_id[pid].get("reply_to")
            hop += 1

        # 4. In thread mode, also pull direct child replies DOWN from SQLite (even if later in busy chat!)
        thread_set: set[int] = {mid} | ancestor_ids
        reply_ids: set[int] = set()
        if is_thread and self.ctx.db is not None and getattr(self.ctx.db, "conn", None) is not None:
            try:
                frontier = list(thread_set)
                for _depth in range(2):
                    if not frontier:
                        break
                    ph = ",".join("?" for _ in frontier)
                    cur_ch = await self.ctx.db.ro_conn.execute(
                        f"""SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts, thread_id
                            FROM messages WHERE chat_id=? AND reply_to_msg_id IN ({ph})
                            ORDER BY msg_id ASC LIMIT 30""",
                        [int(self.ctx.chat_id), *frontier],
                    )
                    next_f: list[int] = []
                    for cr in await cur_ch.fetchall():
                        d_c = _fmt_db_row(cr)
                        cid_m = d_c["msg_id"]
                        by_id.setdefault(cid_m, d_c)
                        if cid_m not in thread_set:
                            thread_set.add(cid_m)
                            reply_ids.add(cid_m)
                            next_f.append(cid_m)
                    frontier = next_f
            except Exception as e_th:
                log.debug("chat_read_context thread children lookup skipped: %s", e_th)

        # Also catch multi-hop replies already present in chronological after_msgs (crucial for historical threads!)
        target_sender = str((target_row or {}).get("sender") or "").strip()
        changed_th = True
        while changed_th:
            changed_th = False
            for rid_m in sorted(by_id.keys()):
                if rid_m in thread_set:
                    continue
                row_m = by_id[rid_m]
                rt_m = row_m.get("reply_to")
                if rt_m and int(rt_m) in thread_set:
                    thread_set.add(rid_m)
                    reply_ids.add(rid_m)
                    changed_th = True
                elif (
                    is_thread
                    and target_sender
                    and str(row_m.get("sender") or "").strip() == target_sender
                    and rt_m
                    and int(rt_m) in by_id
                    and int(rt_m) > mid
                ):
                    # Author answering a follow-up question right under their post -> pull both question & answer into thread!
                    thread_set.add(int(rt_m))
                    thread_set.add(rid_m)
                    reply_ids.add(int(rt_m))
                    reply_ids.add(rid_m)
                    changed_th = True

        # Trim non-thread far neighbors from the expanded 120-msg live forward scan so parallel chatter doesn't clutter thread mode
        keep_far_neighbors = set(live_after_ids[:neighbor_a])

        # 5. In thread mode, drop neighbors from DIFFERENT forum topics or far past neighbor_a; tag every item's relation & reply_to_sender!
        out: list[dict[str, Any]] = []
        for rid_m in sorted(by_id.keys()):
            row_m = dict(by_id[rid_m])
            if is_thread and rid_m not in thread_set:
                if rid_m > mid and live_after_ids and rid_m not in keep_far_neighbors:
                    continue
                if target_tid > 0:
                    rtid_m = int(row_m.get("topic_id") or 0)
                    if rtid_m > 0 and rtid_m != target_tid:
                        continue
            if rid_m == mid:
                rel = "target"
            elif direct_parent_id and rid_m == direct_parent_id:
                rel = "parent"
            elif rid_m in ancestor_ids:
                rel = "ancestor"
            elif rid_m in reply_ids:
                rel = "reply"
            else:
                rel = "neighbor"
            row_m["relation"] = rel
            rt_id = row_m.get("reply_to")
            if rt_id and int(rt_id) in by_id:
                row_m["reply_to_sender"] = by_id[int(rt_id)].get("sender") or ""
            else:
                row_m["reply_to_sender"] = ""
            out.append(row_m)
        from ..project_store import attach_project_messages
        await attach_project_messages(self.ctx, out)
        return out

    async def _do_batch_inspect_chat_images(
        self,
        message_ids: list[int],
        media_ids: list[int],
        question: str = "",
        *, view: str = "auto",
    ) -> str:
        """v9.6 Batch Chat Vision: fetch up to 6 chat messages/vault images concurrently, auto-skip text-only IDs,
        compose ONE labeled contact sheet, and inspect all in a single Vision LLM call."""
        from .batch_helpers import build_labeled_contact_sheet

        async def _load_mid(mid: int) -> tuple[str, Optional[bytes], str]:
            try:
                msg = await self.ctx.client.get_messages(self.ctx.chat_id, ids=int(mid))
                if not msg or not getattr(msg, "media", None):
                    # Try vault fallback if caller accidentally put media_id in message_ids
                    if self.ctx.db is not None:
                        v_it = await self.ctx.db.get_media_item_for_chat(int(mid), self.ctx.chat_id)
                        if v_it and Path(str(v_it.get("file_path") or "")).is_file():
                            return f"[V-{mid}]", Path(str(v_it["file_path"])).read_bytes(), "из сейфа"
                    return f"[#{mid}]", None, "нет медиа"
                self.ctx.verified_msg_ids.add(int(mid))
                raw_b, _bm = await download_best_visual(self.ctx.client, msg, max_bytes=12_000_000)
                if raw_b:
                    return f"[#{mid}]", raw_b, "OK"
                return f"[#{mid}]", None, "не картинка"
            except Exception as e:
                return f"[#{mid}]", None, f"ошибка: {str(e)[:80]}"

        async def _load_vid(vid: int) -> tuple[str, Optional[bytes], str]:
            try:
                if self.ctx.db is None:
                    return f"[V-{vid}]", None, "БД недоступна"
                v_it = await self.ctx.db.get_media_item_for_chat(int(vid), self.ctx.chat_id)
                if not v_it or not Path(str(v_it.get("file_path") or "")).is_file():
                    return f"[V-{vid}]", None, "не найден в сейфе"
                raw_b = Path(str(v_it["file_path"])).read_bytes()
                return f"[V-{vid}]", raw_b, f"OK ({str(v_it.get('title') or '')[:30]})"
            except Exception as e:
                return f"[V-{vid}]", None, f"ошибка: {str(e)[:80]}"

        tasks = [_load_mid(m) for m in message_ids[:6]] + [_load_vid(v) for v in media_ids[: max(0, 6 - len(message_ids))]]
        loaded = list(await asyncio.gather(*tasks))
        labeled: list[tuple[str, bytes]] = []
        notes: list[str] = []
        for lbl, raw_b, st in loaded:
            notes.append(f"{lbl}: {st}")
            if raw_b:
                labeled.append((lbl, raw_b))
        if not labeled:
            return "Ни в одном из указанных ID не оказалось изображений:\n" + "\n".join(notes)
        if len(labeled) == 1:
            # Single valid image — no grid needed
            sheet_bytes = labeled[0][1]
            sheet_mime = sniff_image_mime(sheet_bytes) or "image/jpeg"
        else:
            sheet_bytes = await asyncio.to_thread(build_labeled_contact_sheet, labeled)
            sheet_mime = "image/jpeg"
            if not sheet_bytes:
                return "Не удалось собрать контакт-лист изображений:\n" + "\n".join(notes)
        fact, describe = await inspect_pixels(self.ctx, view, sheet_bytes, "sheet:chat",
                                             label=", ".join(lbl for lbl, _ in labeled))
        if fact:
            notes.append(fact)
        if not describe:
            return "\n".join(notes)
        vis_mdl = (
            self.ctx.chat.get("vision_model_override")
            or await self.ctx.db.get_setting("vision_model", "")
            or await self.ctx.db.get_setting("aux_model", self.ctx.settings.default_aux_model)
        )
        base_q = (question or "").strip() or "Подробно опиши каждое подписанное изображение: кто/что на нём, стиль, текст и отличия."
        q = (
            f"На изображении пронумерованные кадры: {', '.join(l for l, _ in labeled)}. "
            f"Разбери КАЖДЫЙ подписанный кадр отдельно (указывая его метку [#id] или [V-id]).\nЗадача: {base_q}"
        )
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        vis_b_kw: dict[str, Any] = {"mime_type": sheet_mime, "prompt": q, "model": vis_mdl, "allow_nsfw": allow_nsfw}
        if isinstance(self.ctx.llm, LLMClient) and (question or "").strip():
            vis_b_kw["reasoning_effort"] = "low"
        desc = await self.ctx.llm.vision_describe(sheet_bytes, **vis_b_kw)
        return "Статус загрузки:\n" + "\n".join(notes) + "\n\nРезультат Vision (1 батч-вызов):\n" + (desc or "Не удалось описать.")

    async def _do_inspect_image(
        self,
        target: int | str,
        question: str = "",
        *,
        media_id: int = 0,
        crop: Any = None,
        view: str = "auto",
    ) -> str:
        raw: Optional[bytes] = None
        mime = "image/jpeg"
        mid_inspected = 0
        anim_meta: dict[str, Any] = {}
        vault_fallback_note = ""
        pixels = pixel_view(self.ctx, view)
        ref = str(target).strip()
        previous = None

        async def _load_from_vault(vid: int) -> Optional[tuple[bytes, str, dict[str, Any]]]:
            if self.ctx.db is None or vid <= 0:
                return None
            item = await self.ctx.db.get_media_item_for_chat(int(vid), self.ctx.chat_id)
            if not item:
                return None
            fp_s = str(item.get("file_path") or "").strip()
            if not fp_s:
                return None
            fp_v = Path(fp_s)
            if not fp_v.is_file():
                return None
            raw_v = fp_v.read_bytes()
            if not raw_v:
                return None
            if is_animated_bytes(raw_v, filename=fp_v.name):
                sheet_b, sheet_m, sheet_meta = await extract_video_keyframes_sheet(
                    raw_v, filename=fp_v.name, max_frames=3
                )
                if sheet_b:
                    return sheet_b, (sheet_m or "image/jpeg"), sheet_meta
            ext_v = fp_v.suffix.lower()
            m_v = sniff_image_mime(raw_v) or ("image/png" if ext_v == ".png" else ("image/webp" if ext_v == ".webp" else "image/jpeg"))
            return raw_v, m_v, {}

        if int(media_id or 0) > 0:
            v_loaded = await _load_from_vault(int(media_id))
            if not v_loaded:
                return f"В медиа-сейфе этого чата не найден файл media_id={int(media_id)}."
            raw, mime, anim_meta = v_loaded
        elif ref.startswith(("avatar:", "A-")):
            from ..avatar_catalog import AvatarUnavailable, catalog_for
            try:
                _, _, raw, mime, _ = await catalog_for(self).resolve(ref)
            except AvatarUnavailable as exc:
                return json.dumps(exc.fact)
        elif ref.startswith("img#"):
            store = self.ctx.observation_store
            previous = store.get(ref) if store else None
            if not previous:
                return f"Ошибка: {ref} отсутствует в этом ходе."
            raw, mime = store.read(ref), previous.mime
        elif isinstance(target, int) or (isinstance(target, str) and target.strip().lstrip("#").isdigit()):
            mid = int(str(target).strip().lstrip("#"))
            if mid <= 0:
                return "Укажи корректный message_id, media_id или file_path (например, 'donut.png')."
            mid_inspected = mid
            msg = await self.ctx.client.get_messages(self.ctx.chat_id, ids=mid)
            if not msg or not msg.media:
                # Smart auto-disambiguation: if model passed a vault ref_media_id (e.g. 641) into message_id, resolve cleanly!
                v_loaded = await _load_from_vault(mid)
                if v_loaded:
                    raw, mime, anim_meta = v_loaded
                    mid_inspected = 0
                    media_id = mid
                    vault_fallback_note = f"(Открыто из медиа-сейфа media_id={mid}.)\n"
                else:
                    return f"В сообщении #{mid} нет медиа."
            if raw is None and msg and msg.media:
                if type(msg.media).__name__ == "MessageMediaStory":
                    msg = await unwrap_story_media(self.ctx.client, msg)
                if isinstance(msg.media, MessageMediaDocument) and msg.media.document:
                    dm, dsize = msg_mime_and_size(msg)
                    if dm in ("image/png", "image/webp", "image/jpeg"):
                        mime = dm
                        raw = await self._download_msg_media(msg, max_bytes=16_000_000)
                    else:
                        # Seamless upgrade: route real chat videos / video_notes / GIFs through native video_describe (tinsel-alpha + STT)!
                        if not pixels and is_animated_video_msg(msg) and dm not in ("image/webp", "application/x-tgsticker") and (not dsize or dsize <= 45_000_000) and hasattr(self.ctx.llm, "video_describe"):
                            try:
                                v_out = await self._do_inspect_video(message_id=mid, question=question)
                                if v_out and not v_out.startswith("Не удалось"):
                                    return v_out
                            except Exception as ve_r:
                                log.debug("Auto-route chat_inspect_image -> inspect_video failed on #%s: %s", mid, ve_r)
                        # Fallback: extract 3 keyframes (start/mid/end) + metadata!
                        if is_animated_video_msg(msg) and (not dsize or dsize <= 16_000_000):
                            try:
                                vraw = await self._download_msg_media(msg, max_bytes=16_000_000)
                                if vraw:
                                    sheet_b, sheet_m, sheet_meta = await extract_video_keyframes_sheet(
                                        vraw, mime=dm, max_frames=3
                                    )
                                    if sheet_b:
                                        raw = sheet_b
                                        mime = sheet_m or "image/jpeg"
                                        anim_meta = sheet_meta
                            except Exception as ae:
                                log.debug("Multi-frame inspect fallback on #%s: %s", mid, ae)
                        if not raw:
                            try:
                                raw, best_m = await download_best_visual(self.ctx.client, msg, max_bytes=16_000_000)
                            except Exception:
                                raw, best_m = b"", ""
                            mime = sniff_image_mime(raw) or best_m or "image/png"
                        if not raw:
                            return f"У сообщения #{mid} ({dm or 'документ'}) нет превью-картинки для зрения."
                else:
                    raw = await self._download_msg_media(msg, max_bytes=16_000_000)
                    mime = sniff_image_mime(raw) or mime
        else:
            fp, raw_ws = self._read_ws_file(str(target))
            ext = fp.suffix.lower()
            if not pixels and ext in (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v") and hasattr(self.ctx.llm, "video_describe"):
                try:
                    v_out = await self._do_inspect_video(file_path=str(target), question=question)
                    if v_out and not v_out.startswith("Не удалось"):
                        return v_out
                except Exception as ve_ws:
                    log.debug("Auto-route ws video inspect failed on %s: %s", fp.name, ve_ws)
            if is_animated_bytes(raw_ws, filename=fp.name):
                sheet_b, sheet_m, sheet_meta = await extract_video_keyframes_sheet(
                    raw_ws, filename=fp.name, max_frames=3
                )
                if sheet_b:
                    raw = sheet_b
                    mime = sheet_m or "image/jpeg"
                    anim_meta = sheet_meta
                else:
                    return f"Не удалось извлечь кадры из анимации/видео '{fp.name}'."
            else:
                raw = raw_ws
                mime = "image/png" if ext == ".png" else ("image/webp" if ext == ".webp" else "image/jpeg")

        if not raw:
            return "Не удалось скачать изображение."
        from ..reverse_image_search import apply_image_crop, probe_image_size

        size_hdr = ""
        if crop is not None:
            try:
                raw, mime, crop_meta = await asyncio.to_thread(apply_image_crop, raw, crop, upscale_small=True)
                ow, oh = crop_meta["orig_size"]
                rw, rh = crop_meta["out_size"]
                cpx = crop_meta["crop_px"]
                size_hdr = f"[Кроп {cpx} из {ow}×{oh} px → {rw}×{rh} px]"
            except Exception as ce:
                return f"Ошибка crop: {ce}"
        else:
            sz_p = probe_image_size(raw)
            if sz_p:
                size_hdr = f"[Изображение: {sz_p[0]}×{sz_p[1]} px]"
        if previous and crop is None and pixels:
            fact = json.dumps(store.reopen(ref).fact(), ensure_ascii=False)
            describe = view == "both"
        else:
            source = f"msg:#{mid_inspected}" if mid_inspected else (f"vault:{media_id}" if media_id else f"ws:{ref}")
            fact, describe = await inspect_pixels(self.ctx, view, raw, ref if previous or ref.startswith(("avatar:", "A-")) else source,
                                                  crop=crop, cropped=True)
        desc = ""
        if describe:
            vis_mdl = (
                self.ctx.chat.get("vision_model_override")
                or await self.ctx.db.get_setting("vision_model", "")
                or await self.ctx.db.get_setting("aux_model", self.ctx.settings.default_aux_model)
            )
            base_q = question.strip()
            anim_note = ""
            if anim_meta and int(anim_meta.get("frames_extracted") or 0) > 1:
                anim_note = (
                    f" Это контакт-лист из {anim_meta['frames_extracted']} ключевых кадров видео/GIF слева направо "
                    "(начало → середина → финал). Тёмные верхние полосы с подписями «КАДР 1/3 · ...», «КАДР 2/3 · ...», «КАДР 3/3 · ...» — "
                    "это наша служебная разметка контакт-листа, НЕ часть самого видео/GIF (не упоминай их как элементы видео!). "
                    "Опиши визуальный стиль, динамику изменений между кадрами, даты/числа/лидеров на каждом кадре и заметные перестановки."
                )
            q = (base_q or "Опиши сцену, людей, персонажей, стиль и видимый текст.") + anim_note + (
                " Отдели видимые элементы от догадок. На скриншоте учти поле ввода, выделение и подсказки рядом."
                " При чтении диаграмм выпиши сырые числа/позиции, цвета легенды и направление шкалы."
                " При транскрипции каждый пункт С НОВОЙ СТРОКИ отдельным маркером, НИКОГДА не склеивай две отдельные подписи."
            )
            allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
            vis_kw: dict[str, Any] = {"mime_type": mime, "prompt": q, "model": vis_mdl}
            if allow_nsfw:
                vis_kw["allow_nsfw"] = True
            if isinstance(self.ctx.llm, LLMClient):
                vis_kw["fallback_models"] = await self._search_fallback_models()
                if base_q:
                    vis_kw["reasoning_effort"] = "low"
            desc = await self.ctx.llm.vision_describe(raw, **vis_kw)
        meta_hdr = format_video_meta_header(anim_meta) if anim_meta else ""
        art_gen_hdr = ""
        if mid_inspected > 0 and self.ctx.db is not None and hasattr(self.ctx.db, "get_art_generation"):
            try:
                ag = await self.ctx.db.get_art_generation(self.ctx.chat_id, mid_inspected)
                if ag:
                    from .batch_helpers import format_art_generation_meta, format_art_originals
                    art_gen_hdr = "[Метаданные генерации этого арта Славика]\n" + format_art_generation_meta(ag, max_req=700, max_prompt=800)
                    await self.ctx.db.attach_art_originals(self.ctx.chat_id, [ag])
                    art_gen_hdr = "\n".join(filter(None, (art_gen_hdr, format_art_originals([ag]))))
            except Exception:
                pass
        hdr_combined = "\n".join(x for x in (size_hdr, art_gen_hdr, meta_hdr) if x)
        full_desc = f"{hdr_combined}\n\n{desc}".strip() if (hdr_combined and desc) else (desc or hdr_combined)
        if desc and mid_inspected > 0 and crop is None and self.ctx.db is not None:
            try:
                old_row = await self.ctx.db.get_message_by_id(self.ctx.chat_id, mid_inspected)
                old_md = str((old_row or {}).get("media_desc") or "").strip()
                is_bare_stub = (not old_md) or bool(re.fullmatch(r"Создано в python_repl\s*\([^)]*\)\.?", old_md))
                if old_row and is_bare_stub:
                    await self.ctx.db.save_message(
                        chat_id=self.ctx.chat_id,
                        msg_id=mid_inspected,
                        sender_id=int(old_row.get("sender_id") or 0),
                        sender_name=str(old_row.get("sender_name") or ""),
                        sender_username=str(old_row.get("sender_username") or ""),
                        reply_to_msg_id=old_row.get("reply_to_msg_id"),
                        text=str(old_row.get("text") or ""),
                        media_type=str(old_row.get("media_type") or "photo"),
                        media_desc=full_desc[:700],
                        is_bot=bool(old_row.get("is_bot")),
                        thread_id=int(old_row.get("thread_id") or 0),
                    )
            except Exception:
                pass
        full_desc = "\n".join(filter(None, (fact, full_desc)))
        if full_desc:
            anchor_note = ""
            trig_mid = int(getattr(self.ctx, "msg_id", 0) or 0)
            if mid_inspected > 0 and trig_mid > 0 and mid_inspected != trig_mid:
                anchor_note = (
                    f"\n[Факт среды: осмотрено сообщение #{mid_inspected}; триггер текущего хода — #{trig_mid}, "
                    f"поэтому обычный текстовый ответ уйдёт реплаем на #{trig_mid}.]"
                )
            return f"{vault_fallback_note}{full_desc}{anchor_note}"
        return "Не удалось распознать изображение."

    @classmethod
    def _resolve_period_bounds(cls, period: str) -> tuple[Optional[datetime], Optional[datetime], str]:
        return cls._resolve_time_bounds(period=period)

    async def _fetch_tg_history(
        self,
        *,
        period: str = "recent",
        date_from: str = "",
        date_to: str = "",
        limit: int = 120,
        offset_id: int = 0,
        min_id: int = 0,
        reverse: bool = False,
        sender: str = "",
        parallel: bool = True,
        include_service: bool = False,
        topic_ids: Any = None,
    ) -> tuple[list[dict[str, Any]], str]:
        """Fetch real message history directly from Telegram:
        - Supports reverse=True (instant read from msg #1 or date_from forward in ~150ms!)
        - Supports multi-topic forum reads via topic_ids=[...] or topic_ids='all'
        - Supports native server-side from_user, arbitrary date_from..date_to, offset_id & min_id."""
        c = self.ctx
        start_dt, end_dt, label = self._resolve_time_bounds(period=period, date_from=date_from, date_to=date_to)
        limit_int = int(limit) if limit is not None else 120
        max_total = max(1, min(15000, limit_int or 120))
        if (start_dt is not None or end_dt is not None) and not reverse and max_total < 400 and limit_int >= 120:
            max_total = 1000
        sel_topics, topic_title_map = await self._resolve_topic_ids(topic_ids)
        if sel_topics is None:
            fetch_tids = [int(c.thread_id)] if c.thread_id else [0]
        elif len(sel_topics) == 0:
            fetch_tids = [0]
            label = f"{label}, все разделы"
        else:
            fetch_tids = list(sel_topics[:6])
            t_names = ", ".join(topic_title_map.get(t, f"#{t}") for t in fetch_tids)
            label = f"{label}, разделы: {t_names}"

        cur_offset_id = max(0, int(offset_id or 0))
        mid_floor = max(0, int(min_id or 0))
        end_utc = end_dt.astimezone(timezone.utc) if end_dt is not None else None
        start_utc = start_dt.astimezone(timezone.utc) if start_dt is not None else None

        # Local SQLite fast-path + Delta Backfill:
        # 1) Date-bounded range [start_utc, end_utc]: full coverage -> 0 Telegram RPCs (~15ms); partial -> delta-backfill.
        # 2) v9.6 `period='recent'` (`start_utc is None`): serves contiguous recent tail from local SQLite in ~18ms
        #    (fixes 62.9s 60-page Telethon pagination on `chat_recent(limit=6000)`!) and delta-fetches ONLY if gap exists!
        delta_local_rows: list[dict[str, Any]] = []
        delta_orig_limit = max_total

        def _fmt_local_rows(src_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            out_l: list[dict[str, Any]] = []
            for _r in src_rows:
                _rts = float(_r.get("ts") or 0.0)
                _dt_loc = datetime.fromtimestamp(_rts, TZ_LOCAL)
                _mk = str(_r.get("media_type") or "")
                _is_own = bool(_r.get("is_bot"))
                _mtid = int(_r.get("thread_id") or 0)
                _suname = str(_r.get("sender_username") or "")
                _mid_i = int(_r["msg_id"])
                c.verified_msg_ids.add(_mid_i)
                _raw_rx = _r.get("reactions_json")
                _parsed_rx: Any = []
                if isinstance(_raw_rx, (dict, list)):
                    _parsed_rx = _raw_rx
                elif isinstance(_raw_rx, str) and _raw_rx.strip():
                    try:
                        _parsed_rx = json.loads(_raw_rx)
                    except Exception:
                        _parsed_rx = []
                out_l.append({
                    "msg_id": _mid_i,
                    "ts": _rts,
                    "date": _dt_loc.isoformat(),
                    "date_local": _dt_loc.strftime("%Y-%m-%d %H:%M"),
                    "sender_id": int(_r.get("sender_id") or 0),
                    "sender_name": str(_r.get("sender_name") or ""),
                    "sender_username": _suname,
                    "username": _suname,
                    "text": str(_r.get("text") or "")[:900],
                    "reply_to_msg_id": _r.get("reply_to_msg_id"),
                    "media_type": _mk,
                    "media_kind": _mk,
                    "media_desc": str(_r.get("media_desc") or ""),
                    "is_bot": _is_own,
                    "is_self": _is_own,
                    "is_tg_bot": bool(_suname.lower().endswith("bot")) and not _is_own,
                    "reactions": _parsed_rx,
                    "topic_id": _mtid,
                    "topic_title": topic_title_map.get(_mtid, ""),
                })
            return out_l

        if (
            c.db is not None
            and hasattr(c.db, "get_local_recent_messages")
            and start_utc is None
            and end_utc is None
            and not reverse
            and not include_service
            and len(fetch_tids) == 1
        ):
            try:
                _local_uid_r: Optional[int] = None
                _sender_ok_r = True
                if (sender or "").strip():
                    try:
                        _suid_r, _, _ = await self._resolve_user(sender.strip())
                        if _suid_r:
                            _local_uid_r = int(_suid_r)
                        else:
                            _sender_ok_r = False
                    except Exception:
                        _sender_ok_r = False
                if _sender_ok_r:
                    _max_ts_r, _tot_local_r, _db_recent = await c.db.get_local_recent_messages(
                        c.chat_id,
                        limit=max_total,
                        thread_id=fetch_tids[0],
                        sender_id=_local_uid_r,
                        offset_id=cur_offset_id,
                        min_id=mid_floor,
                    )
                    _tail_fresh = bool(_max_ts_r is not None and _max_ts_r >= (time.time() - 600.0))
                    if _db_recent:
                        _fast_recent = _fmt_local_rows(_db_recent)
                        # Full local hit: we have >= requested limit AND either tail is fresh or querying historical offset_id
                        if len(_fast_recent) >= max_total and (_tail_fresh or cur_offset_id > 0):
                            return _fast_recent, label
                        # Whole chat is locally cached from the beginning (oldest msg_id <= 5) and fresh
                        if _tail_fresh and not cur_offset_id and not mid_floor and int(_fast_recent[0]["msg_id"]) <= 5:
                            return _fast_recent, label
                        # Partial local hit: keep fresh local tail and delta-backfill ONLY older messages before oldest local msg_id!
                        if _tail_fresh and not cur_offset_id and not mid_floor and len(_fast_recent) >= 50:
                            delta_local_rows = _fast_recent
                            cur_offset_id = int(_fast_recent[0]["msg_id"])
                            max_total = max(1, max_total - len(delta_local_rows))
            except Exception as _fre:
                log.debug("Local SQLite recent fast-path skipped: %s", _fre)

        if (
            c.db is not None
            and hasattr(c.db, "get_local_messages_range")
            and start_utc is not None
            and not reverse
            and not include_service
            and not cur_offset_id
            and not mid_floor
            and len(fetch_tids) == 1
        ):
            try:
                _local_uid: Optional[int] = None
                _sender_ok = True
                if (sender or "").strip():
                    try:
                        _suid, _, _ = await self._resolve_user(sender.strip())
                        if _suid:
                            _local_uid = int(_suid)
                        else:
                            _sender_ok = False
                    except Exception:
                        _sender_ok = False
                if _sender_ok:
                    _s_ts = start_utc.timestamp()
                    _e_ts = end_utc.timestamp() if end_utc is not None else None
                    _min_ts, _max_ts, _db_rows = await c.db.get_local_messages_range(
                        c.chat_id,
                        start_ts=_s_ts,
                        end_ts=_e_ts,
                        limit=max_total,
                        thread_id=fetch_tids[0],
                        sender_id=_local_uid,
                        allow_partial=True,
                    )
                    _eff_end = min(_e_ts, time.time()) if _e_ts is not None else time.time()

                    if (
                        _min_ts is not None
                        and _max_ts is not None
                        and _min_ts <= _s_ts
                        and _max_ts >= (_eff_end - 600.0)
                        and _db_rows
                    ):
                        _fast_rows = _fmt_local_rows(_db_rows)
                        if len(_fast_rows) >= max_total:
                            label = f"{label} [достигнут лимит {len(_fast_rows)} новейших]"
                        return _fast_rows, label
                    if (
                        _min_ts is not None
                        and _max_ts is not None
                        and _min_ts > _s_ts
                        and _max_ts >= (_eff_end - 600.0)
                        and len(_db_rows) >= 50
                    ):
                        _fast_rows = _fmt_local_rows(_db_rows)
                        if len(_fast_rows) >= max_total:
                            label = f"{label} [достигнут лимит {len(_fast_rows)} новейших]"
                            return _fast_rows, label
                        # Delta Backfill: keep local recent rows and pull ONLY older messages before oldest local msg_id!
                        delta_local_rows = _fast_rows
                        cur_offset_id = int(_fast_rows[0]["msg_id"])
                        max_total = max(1, max_total - len(delta_local_rows))
            except Exception as _fe:
                log.debug("Local SQLite history fast-path skipped: %s", _fe)

        me_id = 0
        try:
            me = await c.client.get_me()
            me_id = int(me.id) if me else 0
        except Exception:
            me_id = 0
        owner_manual_ids: set[int] = set()
        if c.db is not None and hasattr(c.db, "get_owner_manual_ids"):
            try:
                owner_manual_ids = await c.db.get_owner_manual_ids(c.chat_id)
            except Exception:
                owner_manual_ids = set()

        from_user_id: Optional[int] = None
        unresolved_sender_err = ""
        if (sender or "").strip():
            try:
                uid_res, _, _ = await self._resolve_user(sender.strip())
                if uid_res:
                    from_user_id = int(uid_res)
                else:
                    unresolved_sender_err = sender.strip()
            except Exception:
                from_user_id = None
                unresolved_sender_err = sender.strip()
        if unresolved_sender_err and reverse:
            return [], (
                f"участник «{unresolved_sender_err}» не найден среди текущих участников чата "
                "(поиск истории в Telegram идёт по числовому user_id аккаунта, а не по старым display-никам; "
                "если человек сменил ник на том же аккаунте — ищи по его текущему @username или имени)"
            )

        if c.client is None:
            return [], label
        collected_map: dict[int, Any] = {}
        first_service_note = ""

        def _is_skipped_service(m_obj: Any) -> bool:
            nonlocal first_service_note
            if include_service:
                return False
            act = getattr(m_obj, "action", None)
            if act is not None and not (m_obj.raw_text or "").strip() and not m_obj.media:
                if not first_service_note and reverse:
                    m_dt = m_obj.date
                    if m_dt is not None and m_dt.tzinfo is None:
                        m_dt = m_dt.replace(tzinfo=timezone.utc)
                    dt_s = m_dt.astimezone(TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if m_dt else ""
                    first_service_note = f"служебное событие #{m_obj.id} ({type(act).__name__}, {dt_s})"
                return True
            return False

        per_topic_cap = max(25, max_total // max(1, len(fetch_tids))) if len(fetch_tids) > 1 else max_total
        msg_topic_hint: dict[int, int] = {}

        if reverse:
            # Instant chronological read from the beginning of the chat (#1) or per selected forum topics!
            fb_truncated = False
            server_total = 0
            deep_bsearch_used = False
            server_capped = False
            for target_tid in fetch_tids:
                iter_kw: dict[str, Any] = {"reverse": True, "limit": per_topic_cap + (15 if not include_service else 0)}
                if target_tid > 0:
                    iter_kw["reply_to"] = int(target_tid)
                eff_min_id = mid_floor
                if start_utc is not None and not eff_min_id:
                    if from_user_id:
                        # Telethon SearchRequest maps offset_date -> max_date (NOT min_date!), so convert start_utc
                        # into a message-ID floor via 1 lightweight GetHistory lookup instead of passing offset_date!
                        try:
                            _anch = await c.client.get_messages(c.chat_id, limit=1, offset_date=start_utc)
                            if _anch and getattr(_anch[0], "id", 0):
                                eff_min_id = int(_anch[0].id)
                        except Exception:
                            eff_min_id = 0
                    else:
                        iter_kw["offset_date"] = start_utc
                if eff_min_id:
                    iter_kw["min_id"] = eff_min_id
                if cur_offset_id:
                    iter_kw["max_id"] = cur_offset_id
                if from_user_id:
                    iter_kw["from_user"] = from_user_id
                added_t = 0
                _primary_fw = False
                topic_server_total = 0
                try:
                    _it = c.client.iter_messages(c.chat_id, **iter_kw)
                    async for m in _it:
                        if not m:
                            continue
                        if eff_min_id and m.id <= eff_min_id:
                            continue
                        if cur_offset_id and m.id >= cur_offset_id:
                            break
                        m_dt = m.date
                        if m_dt is not None and m_dt.tzinfo is None:
                            m_dt = m_dt.replace(tzinfo=timezone.utc)
                        if start_utc is not None and m_dt is not None and m_dt < start_utc:
                            continue
                        if end_utc is not None and m_dt is not None and m_dt >= end_utc:
                            break
                        if _is_skipped_service(m):
                            continue
                        collected_map[int(m.id)] = m
                        if target_tid > 0:
                            msg_topic_hint[int(m.id)] = int(target_tid)
                        added_t += 1
                        if added_t >= per_topic_cap:
                            break
                    topic_server_total = int(getattr(_it, "total", 0) or 0)
                    server_total = max(server_total, topic_server_total)
                except FloodWaitError as fw:
                    _primary_fw = True
                    log.warning("Reverse history FloodWait %ss, keeping %d msgs", fw.seconds, len(collected_map))

                # v9.6.6 Deep Binary Search on `max_id` for `reverse=True + from_user` (breaks Telegram's ~10k window!)
                if (
                    added_t > 0
                    and from_user_id
                    and not eff_min_id
                    and not cur_offset_id
                    and start_utc is None
                    and not _primary_fw
                    and hasattr(c.client, "get_messages")
                ):
                    topic_ids_found = [
                        mid_k for mid_k in collected_map.keys()
                        if (target_tid <= 0 or msg_topic_hint.get(mid_k) == int(target_tid))
                    ]
                    oldest_found_id = min(topic_ids_found) if topic_ids_found else 0
                    if oldest_found_id > 1:
                        try:
                            from .batch_helpers import deep_binary_search_oldest_user_msgs
                            bs_msgs, _bs_used, _bs_capped = await deep_binary_search_oldest_user_msgs(
                                c.client,
                                c.chat_id,
                                from_user_id,
                                oldest_found_id,
                                per_topic_cap=per_topic_cap,
                                target_tid=target_tid,
                                include_service=include_service,
                                server_total=topic_server_total,
                                is_skipped_service=_is_skipped_service,
                            )
                            deep_bsearch_used = deep_bsearch_used or _bs_used
                            server_capped = server_capped or _bs_capped
                            if _bs_used and bs_msgs:
                                for old_k in topic_ids_found:
                                    collected_map.pop(old_k, None)
                                for bsm in bs_msgs:
                                    collected_map[int(bsm.id)] = bsm
                                    if target_tid > 0:
                                        msg_topic_hint[int(bsm.id)] = int(target_tid)
                        except FloodWaitError as fw:
                            log.warning("Deep oldest binary-search FloodWait %ss", fw.seconds)
                        except Exception as _bse:
                            log.debug("Deep oldest probe skipped: %s", _bse)
                # Fallback: on some large supergroups Telegram SearchRequest ignores negative add_offset for reverse=True+from_user.
                # Pull ONLY that user's messages newest->oldest (fast server-side filter) and pick the earliest per_topic_cap!
                if added_t == 0 and from_user_id and not _primary_fw:
                    fb_kw: dict[str, Any] = {"from_user": from_user_id, "limit": max(per_topic_cap, 2000)}
                    if target_tid > 0:
                        fb_kw["reply_to"] = int(target_tid)
                    if cur_offset_id:
                        fb_kw["offset_id"] = cur_offset_id
                    elif end_utc is not None:
                        fb_kw["offset_date"] = end_utc
                    fb_list: list[Any] = []
                    try:
                        async for m in c.client.iter_messages(c.chat_id, **fb_kw):
                            if not m:
                                continue
                            if eff_min_id and m.id <= eff_min_id:
                                break
                            if cur_offset_id and m.id >= cur_offset_id:
                                continue
                            m_dt = m.date
                            if m_dt is not None and m_dt.tzinfo is None:
                                m_dt = m_dt.replace(tzinfo=timezone.utc)
                            if start_utc is not None and m_dt is not None and m_dt < start_utc:
                                break
                            if end_utc is not None and m_dt is not None and m_dt >= end_utc:
                                continue
                            if _is_skipped_service(m):
                                continue
                            fb_list.append(m)
                    except FloodWaitError as fw:
                        log.warning("Reverse from_user fallback FloodWait %ss, keeping %d msgs", fw.seconds, len(fb_list))
                    if len(fb_list) >= int(fb_kw["limit"]):
                        fb_truncated = True
                    fb_list.sort(key=lambda x: int(x.id))
                    for m in fb_list[:per_topic_cap]:
                        collected_map[int(m.id)] = m
                        if target_tid > 0:
                            msg_topic_hint[int(m.id)] = int(target_tid)
                        added_t += 1
            notes_r: list[str] = []
            if first_service_note:
                notes_r.append(first_service_note)
            if deep_bsearch_used:
                notes_r.append("глубокий бинарный поиск по max_id от #1")
            if from_user_id:
                notes_r.append(f"поиск по user_id={from_user_id}")
            if server_capped:
                notes_r.append(
                    f"⚠️ достигнут серверный потолок Telegram SearchRequest (~{server_total} сообщ. автора) — истинно первое сообщение может быть старше!"
                )
            elif fb_truncated:
                notes_r.append(
                    f"⚠️ обрезок на {max(per_topic_cap, 2000)} последних сообщений автора — истинно первое может быть старше!"
                )
            _ns = ("; " + "; ".join(notes_r)) if notes_r else ""
            if first_service_note or deep_bsearch_used:
                label = f"{label} (с самого начала{_ns})"
            else:
                label = f"{label} (хронологически с ранних{_ns})"
        else:
            # Stable cursor-based sequential paginated pull (per selected forum topic when multi-topic!)
            for target_tid in fetch_tids:
                cur_off_id_seq = cur_offset_id
                cur_off_date_seq = end_utc if (end_utc is not None and not cur_off_id_seq) else None
                added_t = 0
                for _ in range(160):
                    want = min(200, per_topic_cap - added_t)
                    if want <= 0:
                        break
                    kwargs: dict[str, Any] = {"limit": want}
                    if target_tid > 0:
                        kwargs["reply_to"] = int(target_tid)
                    if cur_off_id_seq:
                        kwargs["offset_id"] = cur_off_id_seq
                    elif cur_off_date_seq is not None:
                        kwargs["offset_date"] = cur_off_date_seq
                    if from_user_id:
                        kwargs["from_user"] = from_user_id
                    try:
                        from ..history_sync import safe_fetch_tg_batch
                        batch, skip_oid, fatal_stop = await safe_fetch_tg_batch(c.client, c.chat_id, kwargs)
                    except FloodWaitError as fw:
                        log.warning("Sequential history FloodWait %ss, keeping %d msgs", fw.seconds, len(collected_map))
                        break
                    if fatal_stop:
                        break
                    if skip_oid is not None:
                        cur_off_id_seq = skip_oid
                        cur_off_date_seq = None
                        continue
                    if not batch:
                        break
                    reached_before = False
                    for m in batch:
                        if not m:
                            continue
                        if mid_floor and m.id <= mid_floor:
                            reached_before = True
                            break
                        m_dt = m.date
                        if m_dt is not None and m_dt.tzinfo is None:
                            m_dt = m_dt.replace(tzinfo=timezone.utc)
                        if start_utc is not None and m_dt is not None and m_dt < start_utc:
                            reached_before = True
                            break
                        if end_utc is not None and m_dt is not None and m_dt >= end_utc:
                            continue
                        if _is_skipped_service(m):
                            continue
                        if int(m.id) not in collected_map:
                            added_t += 1
                        collected_map[int(m.id)] = m
                        if target_tid > 0:
                            msg_topic_hint[int(m.id)] = int(target_tid)
                    cur_off_id_seq = int(batch[-1].id)
                    cur_off_date_seq = None
                    if reached_before or len(batch) < want:
                        break

        # Sort chronologically (oldest -> newest) and enforce max_total cap from the requested side
        collected_sorted = sorted(collected_map.values(), key=lambda x: int(x.id))
        if len(collected_sorted) > max_total:
            collected_sorted = collected_sorted[:max_total] if reverse else collected_sorted[-max_total:]

        if len(collected_sorted) >= max_total and (start_utc is not None or end_utc is not None):
            side_lbl = "ранних" if reverse else "новейших"
            label = f"{label} [достигнут лимит {len(collected_sorted)} {side_lbl}]"

        media_descs: dict[int, str] = {}
        try:
            media_descs = await c.db.get_media_descs_map(c.chat_id, [int(m.id) for m in collected_sorted if m])
        except Exception:
            media_descs = {}
        sender_cache: dict[int, tuple[str, str]] = {}
        if c.db is not None and hasattr(c.db, "get_chat_senders_cache"):
            try:
                sender_cache = await c.db.get_chat_senders_cache(c.chat_id)
            except Exception:
                sender_cache = {}
        bot_cache: dict[int, bool] = {}
        reactor_name_cache: dict[int, str] = {}
        rows: list[dict[str, Any]] = []
        need_local_sender_filter = bool((sender or "").strip() and not from_user_id)
        for m in collected_sorted:
            sid, sname, suname = await self._extract_tg_sender(m, sender_cache)
            if sid and sid not in bot_cache:
                _ms = getattr(m, "sender", None)
                if _ms is not None:
                    bot_cache[sid] = bool(getattr(_ms, "bot", False))
            is_tg_bot = bool(bot_cache.get(sid, False)) if sid else False
            if need_local_sender_filter and name_match_score(sender.strip(), sname, suname) < 0.72:
                continue
            m_dt = m.date
            if m_dt is not None and m_dt.tzinfo is None:
                m_dt = m_dt.replace(tzinfo=timezone.utc)
            dt_loc = m_dt.astimezone(TZ_LOCAL) if m_dt else datetime.now(TZ_LOCAL)
            mk = ""
            fallback_mdesc = ""
            file_name_m = ""
            if m.media:
                doc_m = getattr(m.media, "document", None)
                attrs_m = (getattr(doc_m, "attributes", None) or []) if doc_m else []
                fname_attr = next((a for a in attrs_m if isinstance(a, DocumentAttributeFilename)), None)
                file_name_m = str(getattr(fname_attr, "file_name", "") or "").strip()[:120]
                aud_attr = next((a for a in attrs_m if isinstance(a, DocumentAttributeAudio)), None)
                if m.photo:
                    mk = "photo"
                elif m.voice or (aud_attr is not None and bool(getattr(aud_attr, "voice", False))):
                    mk = "voice"
                elif m.sticker:
                    mk = "sticker"
                elif m.gif:
                    mk = "gif"
                elif m.video:
                    mk = "video"
                elif aud_attr is not None or getattr(m, "audio", None):
                    mk = "audio"
                    perf = str(getattr(aud_attr, "performer", "") or "").strip()[:100] if aud_attr else ""
                    title_a = str(getattr(aud_attr, "title", "") or "").strip()[:120] if aud_attr else ""
                    mparts: list[str] = []
                    if perf and title_a:
                        mparts.append(f"Трек: {perf} — {title_a}")
                    elif title_a:
                        mparts.append(f"Трек: {title_a}")
                    elif perf:
                        mparts.append(f"Исполнитель: {perf}")
                    if file_name_m and file_name_m.lower() not in (f"{perf} - {title_a}".lower(), title_a.lower()):
                        mparts.append(f"[файл: {file_name_m}]")
                    fallback_mdesc = " ".join(mparts).strip()
                elif doc_m is not None:
                    mk = "document"
                    if file_name_m:
                        fallback_mdesc = f"файл: {file_name_m}"
                else:
                    mk = type(m.media).__name__
            elif getattr(m, "action", None) is not None:
                mk = f"service:{type(m.action).__name__}"
            reacts: Any = []
            if getattr(m, "reactions", None):
                rc_map: dict[str, int] = {}
                for rr in (getattr(m.reactions, "results", None) or [])[:10]:
                    em_r = getattr(rr.reaction, "emoticon", None) or "custom"
                    rc_map[em_r] = rc_map.get(em_r, 0) + int(rr.count or 0)
                r_peers: list[dict[str, Any]] = []
                for pr in (getattr(m.reactions, "recent_reactions", None) or [])[:12]:
                    p_uid = int(getattr(getattr(pr, "peer_id", None), "user_id", 0) or 0)
                    p_em = getattr(getattr(pr, "reaction", None), "emoticon", None) or ""
                    if p_uid and p_em:
                        if p_uid in reactor_name_cache:
                            p_nm = reactor_name_cache[p_uid]
                        elif p_uid in sender_cache:
                            sc_nm, sc_un = sender_cache[p_uid]
                            p_nm = sc_nm or (f"@{sc_un}" if sc_un else "")
                            reactor_name_cache[p_uid] = p_nm
                        else:
                            p_nm = (
                                await c.db.resolve_known_user_name(c.chat_id, p_uid)
                                if (c.db and hasattr(c.db, "resolve_known_user_name"))
                                else ""
                            )
                            reactor_name_cache[p_uid] = p_nm
                        r_peers.append({"uid": p_uid, "name": p_nm, "emoji": p_em, "self": bool(me_id and p_uid == me_id)})
                if rc_map or r_peers:
                    reacts = {"counts": rc_map, "peers": r_peers}
            is_own = bool(me_id and sid == me_id) or bool(c.sender.is_own_message(c.chat_id, int(m.id)))
            if is_own and int(m.id) in owner_manual_ids:
                # Typed by Embro by hand from Slavik's account: not Slavik's own words.
                is_own = False
                sid = int(c.settings.owner_id or sid)
                sname = "Embro (с аккаунта Славика)"
            from ..bot_buttons import extract_buttons_from_message, serialize_buttons_json
            mtid = msg_topic_hint.get(int(m.id)) or self._msg_topic_id(m)
            from ..burst_sender import extract_text_with_entity_urls
            rows.append({
                "msg_id": int(m.id),
                "ts": dt_loc.timestamp(),
                "date": dt_loc.isoformat(),
                "date_local": dt_loc.strftime("%Y-%m-%d %H:%M"),
                "sender_id": sid,
                "sender_name": sname,
                "sender_username": suname,
                "username": suname,
                "text": extract_text_with_entity_urls(m)[:900],
                "reply_to_msg_id": real_reply_to_msg_id(m),
                "media_type": mk,
                "media_kind": mk,
                "media_desc": media_descs.get(int(m.id), "") or fallback_mdesc,
                "file_name": file_name_m,
                "buttons_json": serialize_buttons_json(extract_buttons_from_message(m)),
                "is_bot": is_own,
                "is_self": is_own,
                "is_tg_bot": is_tg_bot,
                "reactions": reacts,
                "topic_id": mtid,
                "topic_title": topic_title_map.get(mtid, ""),
            })
            c.verified_msg_ids.add(int(m.id))
        if delta_local_rows:
            merged_by_id: dict[int, dict[str, Any]] = {int(r["msg_id"]): r for r in delta_local_rows}
            for r in rows:
                merged_by_id[int(r["msg_id"])] = r
            rows = sorted(merged_by_id.values(), key=lambda x: int(x["msg_id"]))[-delta_orig_limit:]
            if len(rows) >= delta_orig_limit and "[достигнут лимит" not in label:
                label = f"{label} [достигнут лимит {len(rows)} новейших]"
        return rows, label

    async def _do_chat_digest(
        self,
        period: str = "recent",
        limit: int = 120,
        *,
        date_from: str = "",
        date_to: str = "",
        focus: str = "",
        topic_ids: Any = None,
    ) -> str:
        from .chat_history_digest import run_chat_digest

        return await run_chat_digest(
            self,
            period=period,
            limit=limit,
            date_from=date_from,
            date_to=date_to,
            focus=focus,
            topic_ids=topic_ids,
        )

    async def _do_chat_ant_search(
        self,
        query: str,
        limit: int = 2000,
        period: str = "recent",
        *,
        criteria: Optional[list[str]] = None,
        before_id: int = 0,
        date_from: str = "",
        date_to: str = "",
        sender: str = "",
        topic_ids: Any = None,
    ) -> ScanReport:
        from .chat_history_digest import run_chat_ant_search

        return await run_chat_ant_search(
            self,
            query=query,
            limit=limit,
            period=period,
            criteria=criteria,
            before_id=before_id,
            date_from=date_from,
            date_to=date_to,
            sender=sender,
            topic_ids=topic_ids,
        )

