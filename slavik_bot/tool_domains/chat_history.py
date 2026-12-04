from __future__ import annotations

from ._shared import *  # noqa: F401,F403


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
        _return_stats: bool = False,
    ) -> Any:
        hard_cap = 2000 if (deep or max_return > 150) else 200
        lim = max(1, min(hard_cap, int(limit or 40)))
        scan_cap = max(lim, 1500) if deep else lim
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
        if queries and isinstance(queries, list):
            for x in queries[:5]:
                sx = str(x or "").strip()
                if sx and sx not in q_list:
                    q_list.append(sx)
        if q_clean:
            if not regex and not exact and "|" in q_clean:
                for part in q_clean.split("|")[:5]:
                    sp = part.strip()
                    if sp and sp not in q_list:
                        q_list.append(sp)
            elif q_clean not in q_list:
                q_list.insert(0, q_clean)
        q_list = q_list[:5]

        start_dt, end_dt, _ = self._resolve_time_bounds(period=period, date_from=date_from, date_to=date_to)
        start_ts = start_dt.timestamp() if start_dt else None
        end_ts = end_dt.timestamp() if end_dt else None
        has_time_filter = start_dt is not None or end_dt is not None

        # Resolve sender (supports Cyrillic translit & Russian declensions like "Ареле" -> Arele!)
        from_user_id: Optional[int] = None
        if sender.strip():
            try:
                uid_res, _, _ = await self._resolve_user(sender.strip())
                if uid_res:
                    from_user_id = int(uid_res)
            except Exception:
                from_user_id = None

        results: list[dict[str, Any]] = []
        seen_ids: set[int] = set()
        sender_cache: dict[int, tuple[str, str]] = {}

        def _sender_ok(sid: int, sname: str, suname: str) -> bool:
            if not sender.strip():
                return True
            if from_user_id and sid == from_user_id:
                return True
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
                    return bool(getattr(m_obj, "document", None))
            return mf in (mk or "").lower()

        async def _get_sender_fast(m_obj: Any) -> tuple[int, str, str]:
            return await self._extract_tg_sender(m_obj, sender_cache)

        # 1. Local SQLite search (fast supplement for cached vision/voice media_desc — NEVER blocks live Telegram search!)
        if mf == "all" and q_list and not regex and not exact and not reverse:
            for q_sub in q_list:
                db_hits = await self.ctx.db.search_messages(self.ctx.chat_id, q_sub, sender_filter="", limit=min(lim, 80))
                for h in db_hits:
                    mid = int(h["msg_id"])
                    if mid in seen_ids or (bid and mid >= bid) or (mid_floor and mid <= mid_floor):
                        continue
                    h_tid = int(h.get("thread_id") or 0)
                    if sel_topics and len(sel_topics) > 0 and h_tid not in sel_topics:
                        continue
                    ts_val = float(h.get("ts") or 0)
                    if not _time_ok(ts_val):
                        continue
                    sid_h = int(h.get("sender_id") or 0)
                    sn_h = "Админ чата" if sid_h == 0 or str(h.get("sender_name") or "").strip() == "0" else (h.get("sender_name") or str(sid_h))
                    if not _sender_ok(sid_h, sn_h, h.get("sender_username") or ""):
                        continue
                    hay = f"{h.get('text') or ''} {h.get('media_desc') or ''}"
                    if not self._text_matches(hay, q_sub, exact=exact, regex=regex, case_sensitive=case_sensitive):
                        continue
                    seen_ids.add(mid)
                    dt_str = datetime.fromtimestamp(ts_val, TZ_LOCAL).strftime("%Y-%m-%d %H:%M") if ts_val else ""
                    results.append(
                        {
                            "msg_id": mid,
                            "sender_id": sid_h,
                            "sender": sn_h,
                            "username": h.get("sender_username") or "",
                            "text": (h.get("text") or "")[:320],
                            "media_type": h.get("media_type") or "",
                            "media_desc": (h.get("media_desc") or "")[:160],
                            "ts": int(ts_val),
                            "date_local": dt_str,
                            "topic_id": h_tid,
                            "topic_title": topic_title_map.get(h_tid, ""),
                        }
                    )

        # 2. Live Telegram server-side search (ALWAYS runs! Scans ENTIRE chat history across months/years!)
        # Even if regex=True was passed with a plain literal word (e.g. "мурк"), use it as Telegram server prefix search first!
        regex_is_plain_words = bool(regex and q_list and all(re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9_\- ]{2,}", qt) for qt in q_list))
        can_server_search = bool(self.ctx.client and (not regex or regex_is_plain_words))
        hit_server_cap = False
        if can_server_search:
            tl_filter = {
                "photo": InputMessagesFilterPhotos(),
                "document": InputMessagesFilterDocument(),
                "voice": InputMessagesFilterVoice(),
                "video": InputMessagesFilterVideo(),
            }.get(mf)
            search_terms = q_list if q_list else [""]
            if deep or reverse:
                per_term_lim = max(scan_cap, 1500) if len(search_terms) == 1 else max(350, 1600 // len(search_terms))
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

                    async def _run_iter(kw: dict[str, Any], local_media_filter: bool, _tid_hint: int = target_tid, _elim: int = eff_term_lim) -> int:
                        nonlocal hit_server_cap
                        added_here = 0
                        scanned_here = 0
                        async for m in self.ctx.client.iter_messages(self.ctx.chat_id, **kw):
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
                            raw_t = m.raw_text or ""
                            if q_term and not self._text_matches(raw_t, q_term, exact=exact, regex=regex, case_sensitive=case_sensitive):
                                continue
                            seen_ids.add(m.id)
                            self.ctx.verified_msg_ids.add(int(m.id))
                            dt_loc = m_dt.astimezone(TZ_LOCAL) if m_dt else None
                            mtid = _tid_hint or self._msg_topic_id(m)
                            results.append(
                                {
                                    "msg_id": m.id,
                                    "sender_id": sid,
                                    "sender": sname,
                                    "username": suname,
                                    "text": raw_t[:320],
                                    "media_type": type(m.media).__name__ if m.media else "",
                                    "media_desc": "",
                                    "ts": int(ts_val),
                                    "date_local": dt_loc.strftime("%Y-%m-%d %H:%M") if dt_loc else "",
                                    "topic_id": mtid,
                                    "topic_title": topic_title_map.get(mtid, ""),
                                }
                            )
                            added_here += 1
                            if not deep and not reverse and len(search_terms) == 1 and len(iter_topic_targets) == 1 and added_here >= lim:
                                hit_server_cap = True
                                break
                            if added_here >= _elim:
                                hit_server_cap = True
                                break
                        if scanned_here >= _elim:
                            hit_server_cap = True
                        return added_here

                    try:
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
                        found_local.append(
                            {
                                "msg_id": mid,
                                "sender_id": int(r.get("sender_id") or 0),
                                "sender": r.get("sender_name") or str(r.get("sender_id")),
                                "username": r.get("sender_username") or "",
                                "text": (r.get("text") or "")[:320],
                                "media_type": r.get("media_kind") or r.get("media_type") or "",
                                "media_desc": (r.get("media_desc") or "")[:180],
                                "ts": int(r.get("ts") or 0),
                                "date_local": r.get("date_local") or "",
                            }
                        )
                        if len(results) + len(found_local) >= scan_cap:
                            break
                    return found_local

                extra_hits = await asyncio.wait_for(asyncio.to_thread(_scan_sync), timeout=8.0)
                results.extend(extra_hits)
            except Exception as e:
                log.debug("Range exact scan partial error: %s", e)

        results.sort(key=lambda x: x["msg_id"])

        # Compute full aggregate stats BEFORE truncating for LLM display (crucial for "сколько людей за всё время"!)
        sender_counts: dict[str, int] = {}
        for r in results:
            lbl = f"{r['sender']}" + (f" (@{r['username']})" if r.get("username") else "")
            sender_counts[lbl] = sender_counts.get(lbl, 0) + 1
        top_senders = sorted(sender_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]
        search_stats = {
            "total_matched": len(results),
            "unique_senders": len(sender_counts),
            "top_senders": top_senders,
            "oldest_id": results[0]["msg_id"] if results else 0,
            "oldest_date": results[0].get("date_local", "") if results else "",
            "newest_id": results[-1]["msg_id"] if results else 0,
            "newest_date": results[-1].get("date_local", "") if results else "",
            "hit_cap": hit_server_cap or len(results) >= scan_cap,
            "deep": deep,
            "reverse": reverse,
        }
        self._last_search_stats = search_stats

        ret_cap = max_return if max_return > 0 else lim
        if len(results) > ret_cap:
            if reverse:
                results = results[:ret_cap]
            else:
                # Keep both oldest (earliest in chat history!) and newest so full-history surveys never drop the beginning!
                half = ret_cap // 2
                results = results[:half] + results[-(ret_cap - half):]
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
        for m in matches:
            sk = m["sender"] + (f" (@{m['username']})" if m.get("username") else "")
            sender_counts[sk] = sender_counts.get(sk, 0) + 1
            tk = m.get("topic_title") or (f"Топик #{m['topic_id']}" if m.get("topic_id") else "Общий")
            topic_counts[tk] = topic_counts.get(tk, 0) + 1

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
            "unique_matched_messages": len(matches),
            "server_totals": server_totals,
            "hit_cap": len(matches) >= cap,
            "oldest": ({"msg_id": matches[0]["msg_id"], "date": matches[0]["date_local"], "sender": matches[0]["sender"]} if matches else None),
            "newest": ({"msg_id": matches[-1]["msg_id"], "date": matches[-1]["date_local"], "sender": matches[-1]["sender"]} if matches else None),
            "top_senders": [{"sender": k, "count": v} for k, v in top_senders],
            "top_topics": [{"topic": k, "count": v} for k, v in top_topics],
            "samples": uniq_samples,
        }

    async def _do_check_my_quota(self, target_user: str = "sender") -> str:
        """Read-only quota inspector safe for ANY chat participant."""
        c = self.ctx
        if c.quotas is None:
            return "Менеджер лимитов сейчас не инициализирован."
        tu = str(target_user or "sender").strip()
        uid = c.sender_id
        dname = c.sender_name
        if tu and tu.lower() not in ("sender", "me", "self", "я", "мой", "свой"):
            try:
                r_uid, r_name, _ = await self._resolve_user(tu)
                if r_uid:
                    uid = int(r_uid)
                    dname = r_name or tu
            except Exception:
                pass
        return await c.quotas.format_user_status_plain(c.chat_id, uid, display_name=dname, include_chat_budget=True)

    async def _do_chat_read_context(self, msg_id: int, before: int = 8, after: int = 8) -> list[dict[str, Any]]:
        """Pocket_bitik-style gap-safe context reader: uses offset_id / min_id+reverse (survives deleted msg gaps!)
        AND fetches the replied-to parent message even if it sits far earlier in history."""
        mid = int(msg_id or 0)
        if not mid:
            return []
        b = max(1, min(30, int(before or 8)))
        a = max(1, min(30, int(after or 8)))
        out: list[dict[str, Any]] = []
        sender_cache: dict[int, tuple[str, str]] = {}
        try:
            before_msgs: list[Any] = []
            async for m in self.ctx.client.iter_messages(self.ctx.chat_id, offset_id=mid, limit=b):
                if m:
                    before_msgs.append(m)
            target_msg = await self.ctx.client.get_messages(self.ctx.chat_id, ids=mid)
            after_msgs: list[Any] = []
            async for m in self.ctx.client.iter_messages(self.ctx.chat_id, min_id=mid, reverse=True, limit=a):
                if m:
                    after_msgs.append(m)

            all_msgs = list(reversed(before_msgs)) + ([target_msg] if target_msg else []) + after_msgs
            seen_ids = {int(m.id) for m in all_msgs if m}

            # Pull parent message if target replies to something outside the immediate window
            parent_id = getattr(target_msg, "reply_to_msg_id", None) if target_msg else None
            if parent_id and int(parent_id) not in seen_ids:
                try:
                    pm = await self.ctx.client.get_messages(self.ctx.chat_id, ids=int(parent_id))
                    if pm:
                        all_msgs.insert(0, pm)
                        seen_ids.add(int(pm.id))
                except Exception:
                    pass

            all_msgs.sort(key=lambda x: int(x.id))
            for m in all_msgs:
                if not m:
                    continue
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
                out.append(
                    {
                        "msg_id": m.id,
                        "date_local": dt_loc.strftime("%Y-%m-%d %H:%M") if dt_loc else "",
                        "sender": sname,
                        "username": suname,
                        "reply_to": getattr(m, "reply_to_msg_id", None) or getattr(getattr(m, "reply_to", None), "reply_to_msg_id", None),
                        "text": (m.raw_text or "")[:420],
                        "has_media": bool(m.media),
                        "media_type": type(m.media).__name__ if m.media else "",
                        "is_target": (int(m.id) == mid),
                    }
                )
        except Exception as e:
            log.debug("chat_read_context live error: %s", e)
        if not out:
            try:
                async with self.ctx.db.conn.execute(
                    """SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts
                       FROM (
                         SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts
                         FROM messages WHERE chat_id=? AND msg_id <= ? ORDER BY msg_id DESC LIMIT ?
                       )
                       UNION
                       SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts
                       FROM (
                         SELECT msg_id, sender_name, sender_username, reply_to_msg_id, text, media_type, ts
                         FROM messages WHERE chat_id=? AND msg_id > ? ORDER BY msg_id ASC LIMIT ?
                       )
                       ORDER BY msg_id ASC""",
                    (self.ctx.chat_id, mid, b + 1, self.ctx.chat_id, mid, a),
                ) as cur:
                    db_rows = await cur.fetchall()
                for r in db_rows:
                    dt_loc = datetime.fromtimestamp(float(r[6] or 0), TZ_LOCAL) if r[6] else None
                    out.append({
                        "msg_id": int(r[0]),
                        "date_local": dt_loc.strftime("%Y-%m-%d %H:%M") if dt_loc else "",
                        "sender": str(r[1] or ""),
                        "username": str(r[2] or ""),
                        "reply_to": r[3],
                        "text": str(r[4] or "")[:420],
                        "has_media": bool(r[5]),
                        "media_type": str(r[5] or ""),
                        "is_target": (int(r[0]) == mid),
                    })
            except Exception as dbe:
                log.debug("chat_read_context DB fallback error: %s", dbe)
        return out

    async def _do_batch_inspect_chat_images(
        self,
        message_ids: list[int],
        media_ids: list[int],
        question: str = "",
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
        vis_mdl = self.ctx.chat.get("vision_model_override") or await self.ctx.db.get_setting(
            "aux_model", self.ctx.settings.default_aux_model
        )
        base_q = (question or "").strip() or "Подробно опиши каждое подписанное изображение: кто/что на нём, стиль, текст и отличия."
        q = (
            f"На изображении пронумерованные кадры: {', '.join(l for l, _ in labeled)}. "
            f"Разбери КАЖДЫЙ подписанный кадр отдельно (указывая его метку [#id] или [V-id]).\nЗадача: {base_q}"
        )
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        desc = await self.ctx.llm.vision_describe(sheet_bytes, mime_type=sheet_mime, prompt=q, model=vis_mdl, allow_nsfw=allow_nsfw)
        return "Статус загрузки:\n" + "\n".join(notes) + "\n\nРезультат Vision (1 батч-вызов):\n" + (desc or "Не удалось описать.")

    async def _do_inspect_image(self, target: int | str, question: str = "", *, media_id: int = 0) -> str:
        raw: Optional[bytes] = None
        mime = "image/jpeg"
        mid_inspected = 0
        anim_meta: dict[str, Any] = {}
        vault_fallback_note = ""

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
                    vault_fallback_note = f"(Открыто из медиа-сейфа media_id={mid}; в следующий раз передавай media_id={mid}.)\n"
                else:
                    return f"В сообщении #{mid} нет медиа."
            if raw is None and msg and msg.media:
                if isinstance(msg.media, MessageMediaDocument) and msg.media.document:
                    dm, dsize = msg_mime_and_size(msg)
                    if dm in ("image/png", "image/webp", "image/jpeg"):
                        mime = dm
                        raw = await self._download_msg_media(msg, max_bytes=16_000_000)
                    else:
                        # Video / GIF / silent MP4 / animated sticker: extract 3 keyframes (start/mid/end) + metadata!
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
        vis_mdl = self.ctx.chat.get("vision_model_override") or await self.ctx.db.get_setting(
            "aux_model", self.ctx.settings.default_aux_model
        )
        base_q = question.strip()
        target_hint_s = f"{base_q} {target if isinstance(target, str) else ''}"
        is_chart_request = bool(
            re.search(
                r"(?:график|чарт|диаграм|радар|таблиц|хитмап|инфографик|шкал|легенд|ось|оси|столбц|цифр|chart|graph|plot|radar|table|heatmap|donut|bar|race|stat|metric|score|рейтинг)",
                target_hint_s,
                re.I,
            )
        )
        chart_precision = (
            " Если на картинке есть график, радар-чарт, диаграмма, таблица или хитмап — "
            "ОБЯЗАТЕЛЬНО сначала выпиши сырые числа/позиции для каждой модели/серии и каждой оси или столбца, "
            "точно проверь привязку цветов легенды и явно укажи направление шкалы (больше = лучше или хуже), чтобы не перепутать местами."
            if is_chart_request
            else ""
        )
        anim_note = ""
        if anim_meta and int(anim_meta.get("frames_extracted") or 0) > 1:
            anim_note = (
                f" Это контакт-лист из {anim_meta['frames_extracted']} ключевых кадров видео/GIF слева направо "
                "(начало → середина → финал). Тёмные верхние полосы с подписями «КАДР 1/3 · ...», «КАДР 2/3 · ...», «КАДР 3/3 · ...» — "
                "это наша служебная разметка контакт-листа, НЕ часть самого видео/GIF (не упоминай их как элементы видео!). "
                "Опиши визуальный стиль, динамику изменений между кадрами, даты/числа/лидеров на каждом кадре и заметные перестановки."
            )
        q = (base_q + anim_note + chart_precision) if base_q else (
            "Подробно и точно опиши изображение: сцена, люди/персонажи (внешность, одежда, эмоции, поза), стиль и весь видимый текст." + anim_note + chart_precision
        )
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        vis_kw: dict[str, Any] = {"mime_type": mime, "prompt": q, "model": vis_mdl}
        if allow_nsfw:
            vis_kw["allow_nsfw"] = True
        if isinstance(self.ctx.llm, LLMClient):
            vis_kw["fallback_models"] = await self._search_fallback_models()
        desc = await self.ctx.llm.vision_describe(raw, **vis_kw)
        meta_hdr = format_video_meta_header(anim_meta) if anim_meta else ""
        art_gen_hdr = ""
        if mid_inspected > 0 and self.ctx.db is not None and hasattr(self.ctx.db, "get_art_generation"):
            try:
                ag = await self.ctx.db.get_art_generation(self.ctx.chat_id, mid_inspected)
                if ag:
                    from .batch_helpers import format_art_generation_meta
                    art_gen_hdr = "[Метаданные генерации этого арта Славика]\n" + format_art_generation_meta(ag, max_req=700, max_prompt=800)
            except Exception:
                pass
        hdr_combined = "\n".join(x for x in (art_gen_hdr, meta_hdr) if x)
        full_desc = f"{hdr_combined}\n\n{desc}".strip() if (hdr_combined and desc) else (desc or hdr_combined)
        if full_desc and mid_inspected > 0 and self.ctx.db is not None:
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
        if full_desc:
            return f"{vault_fallback_note}{full_desc}"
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
                    "reactions": _r.get("reactions_json") or [],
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
                fb_truncated = False
                server_total = 0
                deep_bsearch_used = False
                server_capped = False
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
                    server_total = int(getattr(_it, "total", 0) or 0)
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
                            bs_msgs, deep_bsearch_used, server_capped = await deep_binary_search_oldest_user_msgs(
                                c.client,
                                c.chat_id,
                                from_user_id,
                                oldest_found_id,
                                per_topic_cap=per_topic_cap,
                                target_tid=target_tid,
                                include_service=include_service,
                                server_total=server_total,
                                is_skipped_service=_is_skipped_service,
                            )
                            if deep_bsearch_used and bs_msgs:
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
                        batch = list(await c.client.get_messages(c.chat_id, **kwargs) or [])
                    except FloodWaitError as fw:
                        log.warning("Sequential history FloodWait %ss, keeping %d msgs", fw.seconds, len(collected_map))
                        break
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
            if m.media:
                mk = (
                    "photo" if m.photo else (
                        "voice" if m.voice else (
                            "sticker" if m.sticker else (
                                "gif" if m.gif else (
                                    "video" if m.video else type(m.media).__name__
                                )
                            )
                        )
                    )
                )
            elif getattr(m, "action", None) is not None:
                mk = f"service:{type(m.action).__name__}"
            reacts: Any = []
            if getattr(m, "reactions", None):
                rc_map: dict[str, int] = {}
                for rr in (getattr(m.reactions, "results", None) or [])[:10]:
                    em_r = getattr(rr.reaction, "emoticon", None) or "custom"
                    rc_map[em_r] = int(rr.count or 0)
                r_peers: list[dict[str, Any]] = []
                for pr in (getattr(m.reactions, "recent_reactions", None) or [])[:12]:
                    p_uid = int(getattr(getattr(pr, "peer_id", None), "user_id", 0) or 0)
                    p_em = getattr(getattr(pr, "reaction", None), "emoticon", None) or ""
                    if p_uid and p_em:
                        p_nm = await c.db.resolve_known_user_name(c.chat_id, p_uid) if (c.db and hasattr(c.db, "resolve_known_user_name")) else ""
                        r_peers.append({"uid": p_uid, "name": p_nm, "emoji": p_em, "self": bool(me_id and p_uid == me_id)})
                if rc_map or r_peers:
                    reacts = {"counts": rc_map, "peers": r_peers}
            is_own = bool(me_id and sid == me_id) or bool(c.sender.is_own_message(c.chat_id, int(m.id)))
            mtid = msg_topic_hint.get(int(m.id)) or self._msg_topic_id(m)
            rows.append({
                "msg_id": int(m.id),
                "ts": dt_loc.timestamp(),
                "date": dt_loc.isoformat(),
                "date_local": dt_loc.strftime("%Y-%m-%d %H:%M"),
                "sender_id": sid,
                "sender_name": sname,
                "sender_username": suname,
                "username": suname,
                "text": (m.raw_text or "")[:900],
                "reply_to_msg_id": m.reply_to.reply_to_msg_id if m.reply_to else None,
                "media_type": mk,
                "media_kind": mk,
                "media_desc": media_descs.get(int(m.id), ""),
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
        start_dt, end_dt, _ = self._resolve_time_bounds(period=period, date_from=date_from, date_to=date_to)
        rows, label = await self._fetch_tg_history(period=period, date_from=date_from, date_to=date_to, limit=limit, topic_ids=topic_ids)
        if not rows:
            db_rows = await self.ctx.db.get_recent_messages(self.ctx.chat_id, limit=min(250, int(limit or 120)))
            if start_dt is not None or end_dt is not None:
                s_ts = start_dt.timestamp() if start_dt else 0.0
                e_ts = end_dt.timestamp() if end_dt else float("inf")
                rows = [r for r in db_rows if s_ts <= float(r.get("ts") or 0) < e_ts]
            else:
                rows = db_rows
            if not rows:
                return f"За период «{label}» в этом чате сообщений не найдено."

        formatted: list[str] = []
        for r in rows:
            tm = r.get("date_local") or datetime.fromtimestamp(float(r.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
            who = "Славик (ты)" if r.get("is_bot") else (r.get("sender_name") or str(r.get("sender_id") or "?"))
            tt = f" [Раздел: {r['topic_title']}]" if r.get("topic_title") else ""
            txt = (r.get("text") or "").replace("\n", " ").strip()
            mk = r.get("media_kind") or r.get("media_type") or ""
            md = (r.get("media_desc") or "").replace("\n", " ").strip()[:220]
            if md:
                m_tag = f" [{mk or 'медиа'}: {md}]"
            else:
                m_tag = f" [{mk}]" if mk and not txt else (f" [+{mk}]" if mk else "")
            if txt or m_tag:
                formatted.append(f"[#{r['msg_id']} {tm}]{tt} {who}:{m_tag} {txt[:260]}".strip())

        if not formatted:
            return f"За период «{label}» нет текстовых сообщений."

        # If small enough and no special focus, return exact lines directly
        joined_all = "\n".join(formatted)
        if not focus.strip() and len(formatted) <= 85 and len(joined_all) <= 13000:
            return f"Реальная история чата из Telegram ({label}, всего {len(formatted)} сообщ.):\n" + joined_all

        # Split into readable chunks; if focus is set over large history, let gemini-decision-1 pick top chunks!
        chunks: list[str] = []
        cur_buf: list[str] = []
        cur_len = 0
        chunk_char_cap = 8000 if focus.strip() else 16000
        for line in formatted:
            if cur_len + len(line) > chunk_char_cap and cur_buf:
                chunks.append("\n".join(cur_buf))
                cur_buf = []
                cur_len = 0
            cur_buf.append(line)
            cur_len += len(line) + 1
        if cur_buf:
            chunks.append("\n".join(cur_buf))

        use_chunks = chunks[:6]
        scout_note = ""
        if focus.strip() and len(chunks) > 3:
            try:
                scored, smeta = await self.ctx.llm.score_chat_chunks(
                    chunks, focus.strip(), model="gemini-decision-1", fallback_models=await self._search_fallback_models()
                )
                picked = [idx for idx, prob in scored if prob >= 0.25][:5] or [idx for idx, _ in scored[:3]]
                picked.sort()
                use_chunks = [chunks[i] for i in picked]
                scout_note = f" (отбор по фокусу «{focus.strip()}» через {smeta['model']}: {len(use_chunks)}/{len(chunks)} кусков)"
            except Exception as e:
                log.warning("Digest focus scout fallback: %s", e)

        aux_mdl = self.ctx.chat.get("aux_model_override") or await self.ctx.db.get_setting(
            "aux_model", self.ctx.settings.default_aux_model
        )
        n_ch = len(use_chunks)

        async def _summarize_chunk(idx_c: int, ch_txt: str) -> str:
            focus_clause = f" Особый фокус на теме: «{focus.strip()}»." if focus.strip() else ""
            chunk_valid_ids = {int(x) for x in re.findall(r"\[#(\d+)\s", ch_txt)}
            p_prompt = (
                f"Сделай подробную фактическую выжимку части {idx_c}/{n_ch} реального лога Telegram-чата за «{label}».{focus_clause}\n"
                "Укажи: ключевые темы/события по хронологии, кто участвовал (точные имена), мемы, споры, арты, договорённости, интересные цитаты и #msg_id. "
                "Используй ТОЛЬКО реальные #msg_id из лога ниже — НИКОГДА не выдумывай и не угадывай номера сообщений! Ничего не выдумывай, опирайся строго на лог.\n\n"
                + ch_txt
            )
            try:
                res = await self.ctx.llm.chat_complete(
                    [{"role": "user", "content": p_prompt}],
                    model=aux_mdl,
                    temperature=0.15,
                    reasoning_effort="none",
                    max_tokens=900,
                    session_key="chat_digest",
                )
                body = (res.get("content") or "").strip()
                if body:
                    body, dropped_ids = _sanitize_llm_msg_ids(body, chunk_valid_ids)
                    if dropped_ids:
                        emit_event(
                            "aux_hallucinated_msg_ids",
                            chat_id=self.ctx.chat_id,
                            turn_id=self.ctx.turn_id,
                            ok=False,
                            data={"tool": "get_chat_digest", "chunk": idx_c, "dropped_ids": dropped_ids[:12]},
                        )
                    return f"--- Часть {idx_c}/{n_ch} ---\n" + body
            except Exception as e:
                log.warning("Digest chunk %d/%d failed: %s", idx_c, n_ch, e)
            lines_ch = ch_txt.splitlines()
            snippet = "\n".join(lines_ch[:15] + (["..."] + lines_ch[-15:] if len(lines_ch) > 30 else lines_ch[15:]))
            return f"--- Часть {idx_c}/{n_ch} (фрагмент) ---\n" + snippet

        partials = list(await asyncio.gather(*(_summarize_chunk(i, ch) for i, ch in enumerate(use_chunks, 1))))
        first_tm = rows[0].get("date_local") or ""
        last_tm = rows[-1].get("date_local") or ""
        return (
            f"Полная сводка реальной истории чата из Telegram за «{label}»{scout_note} "
            f"(прочитано {len(formatted)} сообщений, с {first_tm} по {last_tm}):\n\n"
            + "\n\n".join(partials)
        )

    async def _do_chat_ant_search(
        self,
        query: str,
        limit: int = 600,
        period: str = "recent",
        *,
        date_from: str = "",
        date_to: str = "",
        sender: str = "",
        topic_ids: Any = None,
    ) -> str:
        """Gemini Decision 1 Scout + deep extractor over up to 1500 real Telegram messages + all-time server & vector candidates!"""
        lim = max(50, min(1500, int(limit or 600)))
        start_dt, end_dt, _ = self._resolve_time_bounds(period=period, date_from=date_from, date_to=date_to)
        rows, label = await self._fetch_tg_history(
            period=period, date_from=date_from, date_to=date_to, limit=lim, sender=sender, parallel=True, topic_ids=topic_ids
        )
        if not rows:
            db_rows = await self.ctx.db.get_recent_messages(self.ctx.chat_id, limit=min(250, lim))
            if start_dt is not None or end_dt is not None:
                s_ts = start_dt.timestamp() if start_dt else 0.0
                e_ts = end_dt.timestamp() if end_dt else float("inf")
                rows = [r for r in db_rows if s_ts <= float(r.get("ts") or 0) < e_ts]
            else:
                rows = db_rows

        # Blend older all-time candidates from Telegram server search & HybridVectorMemory (Pocket_bitik style!)
        # so semantic search isn't blind to messages older than the recent window!
        if period in ("", "recent") and not date_from and not date_to and (query or "").strip():
            existing_ids = {int(r["msg_id"]) for r in rows}
            extra_rows: list[dict[str, Any]] = []
            # 1) Server-side keyword candidates across ENTIRE history (up to #1!)
            kw_toks = [
                t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{4,}", query)
                if t.lower() not in ("когда", "какие", "какой", "какая", "сколько", "можно", "чтобы", "очень", "просто", "вообще", "здесь", "были", "было", "этом", "чате", "истории", "найди", "поищи", "скажи")
            ][:3]
            if kw_toks:
                try:
                    srv_hits = await self._do_chat_search(
                        queries=kw_toks, sender=sender, limit=40, max_return=40,
                    )
                    for sh in srv_hits:
                        mid = int(sh["msg_id"])
                        if mid not in existing_ids:
                            existing_ids.add(mid)
                            extra_rows.append({
                                "msg_id": mid,
                                "ts": float(sh.get("ts") or 0),
                                "date_local": sh.get("date_local") or "",
                                "sender_id": int(sh.get("sender_id") or 0),
                                "sender_name": sh.get("sender") or "",
                                "sender_username": sh.get("username") or "",
                                "text": sh.get("text") or "",
                                "media_type": sh.get("media_type") or "",
                                "media_desc": sh.get("media_desc") or "",
                                "is_bot": False,
                            })
                except Exception as e:
                    log.debug("ant_search all-time server blend skipped: %s", e)
            # 2) HybridVectorMemory candidates
            if self.ctx.vec_mem is not None:
                try:
                    vres = await self.ctx.vec_mem.hybrid_search(self.ctx.chat_id, query, kinds=["msg"], limit=15)
                    for vh in (vres.get("hits") or []):
                        mid = int(vh.get("ref_id") or 0)
                        if mid and mid not in existing_ids:
                            existing_ids.add(mid)
                            extra_rows.append({
                                "msg_id": mid,
                                "ts": float(vh.get("ts") or 0),
                                "date_local": vh.get("date_local") or "",
                                "sender_id": 0,
                                "sender_name": vh.get("author") or "",
                                "sender_username": "",
                                "text": vh.get("text") or "",
                                "media_type": "",
                                "media_desc": "",
                                "is_bot": False,
                            })
                except Exception as e:
                    log.debug("ant_search vector blend skipped: %s", e)
            if extra_rows:
                rows = sorted(extra_rows + rows, key=lambda x: int(x["msg_id"]))
                label = f"{label} + {len(extra_rows)} давних кандидатов из всей истории"

        # Optional sender filter (Cyrillic<->Latin aware!)
        if sender.strip() and rows:
            uid_f: Optional[int] = None
            try:
                uid_f, _, _ = await self._resolve_user(sender.strip())
            except Exception:
                uid_f = None
            rows = [
                r for r in rows
                if (uid_f and int(r.get("sender_id") or 0) == uid_f)
                or name_match_score(sender.strip(), r.get("sender_name") or "", r.get("sender_username") or "") >= 0.72
            ]

        if not rows:
            return f"За период «{label}»{f' от {sender}' if sender.strip() else ''} доступных сообщений не найдено."

        formatted: list[str] = []
        for r in rows:
            tm = r.get("date_local") or datetime.fromtimestamp(float(r.get("ts") or 0), TZ_LOCAL).strftime("%Y-%m-%d %H:%M")
            who = "Славик (ты)" if r.get("is_bot") else (r.get("sender_name") or str(r.get("sender_id") or "?"))
            txt = (r.get("text") or "").replace("\n", " ").strip()
            mk = r.get("media_kind") or r.get("media_type") or ""
            md = (r.get("media_desc") or "").replace("\n", " ").strip()[:220]
            if md:
                m_tag = f" [{mk or 'медиа'}: {md}]"
            else:
                m_tag = f" [{mk}]" if mk and not txt else (f" [+{mk}]" if mk else "")
            if txt or m_tag:
                formatted.append(f"[#{r['msg_id']} {tm}] {who}:{m_tag} {txt[:280]}".strip())

        if not formatted:
            return f"За период «{label}» текстовых сообщений не найдено."

        # Build overlapping windows (~25 messages per chunk, 3-msg overlap) so Gemini Decision 1 scouts every corner of the chat!
        win_size = 25
        step = 22
        chunks: list[str] = []
        for i in range(0, len(formatted), step):
            seg = formatted[i : i + win_size]
            if seg:
                chunks.append("\n".join(seg))
            if i + win_size >= len(formatted):
                break

        selected_blocks: list[str] = []
        scout_header = ""
        try:
            scored, smeta = await self.ctx.llm.score_chat_chunks(
                chunks, query, model="gemini-decision-1", fallback_models=await self._search_fallback_models()
            )
            try:
                await self.ctx.db.log_audit(
                    chat_id=self.ctx.chat_id,
                    user_id=self.ctx.sender_id,
                    kind="decision_scout",
                    model=smeta["model"],
                    prompt_tokens=smeta["input_tokens"],
                    completion_tokens=0,
                    latency_ms=smeta["latency_ms"],
                    summary=f"q={query[:60]!r} period={label} chunks={len(chunks)} top_p={smeta['top_prob']}",
                )
            except Exception:
                pass

            # Pick chunks with high calibrated probability (plus lexical safety net for exact rare tokens!)
            picked_indices = [idx for idx, prob in scored if prob >= 0.28][:5]
            if not picked_indices and scored and scored[0][1] >= 0.14:
                picked_indices = [idx for idx, _ in scored[:3]]

            # Lexical safety net: if an exact word from query appears in any unpicked chunk, include it too!
            q_toks = [t for t in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{4,}", query.lower())]
            if q_toks and len(picked_indices) < 6:
                for ci, ctxt in enumerate(chunks):
                    if ci in picked_indices:
                        continue
                    clow = ctxt.lower()
                    if any(tk in clow for tk in q_toks):
                        picked_indices.append(ci)
                        if len(picked_indices) >= 6:
                            break

            if not picked_indices:
                return (
                    f"Разведчик {smeta['model']} просканировал {len(formatted)} сообщений за «{label}» "
                    f"({len(chunks)} окон, макс. релевантность {smeta['top_prob']:.2f}) — по запросу «{query}» ничего не найдено."
                )

            prob_by_idx = dict(scored)
            picked_indices.sort()
            for ci in picked_indices:
                selected_blocks.append(f"=== Релевантный фрагмент #{ci+1} (вероятность {prob_by_idx.get(ci, 0.0):.2f}) ===\n{chunks[ci]}")
            scout_header = (
                f"Разведчик {smeta['model']} проверил {len(formatted)} сообщений ({len(chunks)} окон за {smeta['latency_ms']} мс) "
                f"за «{label}» и отобрал {len(picked_indices)} лучших фрагментов (макс. p={smeta['top_prob']:.2f}):\n\n"
            )
        except Exception as e:
            log.warning("Gemini Decision 1 scout fallback to aux_model: %s", e)
            # Graceful fallback if SystemOne is temporarily unreachable
            buf_lines = formatted[-180:]
            selected_blocks = ["\n".join(buf_lines)]
            scout_header = f"Поиск по {len(buf_lines)} сообщениям за «{label}»:\n\n"

        aux_mdl = self.ctx.chat.get("aux_model_override") or await self.ctx.db.get_setting(
            "aux_model", self.ctx.settings.default_aux_model
        )
        blocks_payload = "\n\n".join(selected_blocks)[:34000]
        ant_valid_ids = {int(x) for x in re.findall(r"\[#(\d+)\s", blocks_payload)}
        prompt = (
            f"Перед тобой отобранные фрагменты реального Telegram-чата за «{label}».\n"
            f"Задача: найди и точно выпиши ВСЕ релевантные сообщения по запросу: «{query}».\n"
            "Для каждого пункта укажи: [#msg_id YYYY-MM-DD HH:MM], точного автора и точную суть/цитату (до 12 пунктов, строго по фактам из текста). "
            "Используй ТОЛЬКО реальные #msg_id из фрагментов ниже — НИКОГДА не выдумывай номера сообщений! "
            "Если в фрагментах реально нет ответа на запрос — честно напиши «Ничего не найдено».\n\n"
            + blocks_payload
        )
        from ..llm import is_policy_refusal
        fb_chain = [aux_mdl]
        for fm in await self._search_fallback_models():
            if fm not in fb_chain:
                fb_chain.append(fm)
        ext_txt = ""
        last_ext_err: Optional[Exception] = None
        for ext_m in fb_chain:
            try:
                res = await self.ctx.llm.chat_complete(
                    [{"role": "user", "content": prompt}],
                    model=ext_m,
                    temperature=0.1,
                    reasoning_effort="none",
                    max_tokens=850,
                    session_key="ant_search",
                    allow_fallback=False,
                )
                cand_txt = (res.get("content") or "").strip()
                if cand_txt and not is_policy_refusal(cand_txt, is_error=False):
                    ext_txt = cand_txt
                    break
                log.warning("ant_search extractor %s refused/empty, trying next fallback", ext_m)
            except Exception as e_ext:
                last_ext_err = e_ext
                log.warning("ant_search extractor %s failed (%s), trying next fallback", ext_m, str(e_ext)[:140])
        if not ext_txt:
            if last_ext_err is not None:
                return scout_header + "Поиск по этим фрагментам отклонён фильтром моделей (включая основную) — значит не судьба."
            return scout_header + "Ничего не найдено"
        ext_txt, dropped_ant = _sanitize_llm_msg_ids(ext_txt, ant_valid_ids)
        if dropped_ant:
            emit_event(
                "aux_hallucinated_msg_ids",
                chat_id=self.ctx.chat_id,
                turn_id=self.ctx.turn_id,
                ok=False,
                data={"tool": "chat_ant_search", "dropped_ids": dropped_ant[:12]},
            )
        return scout_header + ext_txt

