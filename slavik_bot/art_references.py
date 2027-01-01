"""ArtPipeline layer: ArtReferences."""
from __future__ import annotations

from hashlib import sha256

from .art_spec import format_cast_line, generation_cast
from .art_base import (
    Any,
    AvatarCatalog,
    AvatarUnavailable,
    DocumentAttributeSticker,
    Image,
    ImageOps,
    MessageMediaDocument,
    MessageMediaPhoto,
    ORDER_CONTEXT_LINES,
    Optional,
    Path,
    Sequence,
    TelegramClient,
    _ArtRefs,
    _clean_ref_desc,
    _order_line,
    _reference_gaps,
    _reference_gaps_en,
    _sniff_image_mime,
    asyncio,
    io,
    is_bot_generated_media_item,
    is_bot_generated_message,
    load_avatar,
    log,
    name_match_score,
    re,
    ru_to_lat,
    time,
)
from .art_originals import ArtOriginals


class ArtReferences(ArtOriginals):
    async def find_chat_visual_refs(
        self,
        client: Optional[TelegramClient],
        chat_id: int,
        query: str,
        *,
        sender_hint: str = "",
        media_kind: str = "all",
        limit: int = 3,
        download: bool = True,
        min_prob: float = 0.42,
        include_self_generated: bool = True,
        appearance: str = "",
        verify_canon: bool = False,
        ref_type: str = "any",
        shared_pool: Optional[dict[str, Any]] = None,
        max_score_candidates: int = 48,
        skip_live_tg_recent: bool = False,
        anchor_vault_ids: Sequence[int] = (),
    ) -> list[dict[str, Any]]:
        """Visual Reference Hunter (strictly scoped to THIS chat_id!):
        Searches across the ENTIRE chat history by name AND/OR appearance (Cyrillic->Latin translit + vector recall).
        Labels provenance transparently (original human upload vs bot-generated past art) without silently hiding data
        by default, so the AI decides based on conversational context. Optionally inspects top candidates on real pixels."""
        q = (query or "").strip()
        app_s = (appearance or "").strip()
        rt = str(ref_type or "any").strip().lower()
        if rt not in ("canon", "fanart", "any"):
            rt = "any"
        if not q and not app_s:
            return []
        if not q:
            q = app_s
        search_combo = f"{q} {app_s}".strip() if app_s else q
        orig_candidates: list[dict[str, Any]] = []
        gen_candidates: list[dict[str, Any]] = []
        seen_vault_ids: set[int] = set()
        seen_msg_ids: set[int] = set()
        sh_low = (sender_hint or "").strip().lstrip("@").lower()

        anchor_ids = dict.fromkeys(int(v) for v in anchor_vault_ids if int(v) > 0)
        anchor_order = {vid: i for i, vid in enumerate(anchor_ids)} if rt != "fanart" else {}
        score_cap = max(12, min(96, int(max_score_candidates or 48)))

        def _push_cand(cand: dict[str, Any]) -> None:
            if cand.get("is_self_generated"):
                gen_candidates.append(cand)
            else:
                orig_candidates.append(cand)

        def _add_vault_row(v: dict[str, Any]) -> None:
            vid = int(v.get("id") or 0)
            if vid <= 0 or vid in seen_vault_ids:
                return
            is_self_gen = is_bot_generated_media_item(v, bot_name=self.settings.bot_name)
            if is_self_gen and not include_self_generated:
                return
            mk = (v.get("media_kind") or "").lower()
            if media_kind != "all" and media_kind not in mk:
                return
            if sh_low and sh_low not in f"{v.get('sender_name','')} {v.get('tags','')} {v.get('title','')}".lower():
                return
            fp = str(v.get("file_path") or "")
            if not fp or not Path(fp).is_file():
                return
            seen_vault_ids.add(vid)
            src_mid = int(v.get("source_msg_id") or 0)
            if src_mid > 0:
                seen_msg_ids.add(src_mid)
            src_tag = (
                "🖌️ СВОЙ ПРОШЛЫЙ АРТ Славика"
                if is_self_gen
                else f"ОРИГИНАЛ {mk} | от: {v.get('sender_name') or '?'}"
            )
            vis_clean = _clean_ref_desc(v.get("vision_desc") or "", max_len=300)
            note_s = re.sub(r"\s+", " ", str(v.get("note") or "")).strip()[:100]
            title_s = re.sub(r"\s+", " ", str(v.get("title") or "")).strip()[:90]
            tags_s = re.sub(r"\s+", " ", str(v.get("tags") or "")).strip()[:80]
            desc = (
                f"[ГАЛЕРЕЯ #{vid} | {src_tag}] "
                f"{title_s}"
                + (f" | теги: {tags_s}" if tags_s else "")
                + (f" | ЧТО НА КАРТИНКЕ: {vis_clean}" if vis_clean else "")
                + (f" | заметка: {note_s}" if note_s and note_s not in title_s else "")
            ).strip()
            search_text = f"{title_s} {tags_s} {vis_clean} {note_s} {v.get('sender_name') or ''}".strip()
            _push_cand({
                "source": "vault",
                "vault_id": vid,
                "is_anchor": vid in anchor_order,
                "msg_id": src_mid,
                "file_path": fp,
                "mime_type": v.get("mime_type") or "image/jpeg",
                "is_self_generated": is_self_gen,
                "label": ("[КАНОН-ЯКОРЬ] " if vid in anchor_ids else "") + desc[:480],
                "search_text": search_text,
            })

        def _add_db_msg_row(m: dict[str, Any]) -> None:
            mid = int(m.get("msg_id") or 0)
            if mid <= 0 or mid in seen_msg_ids:
                return
            is_self_gen = is_bot_generated_message(m)
            if is_self_gen and not include_self_generated:
                return
            mt = (m.get("media_type") or "").lower()
            if media_kind == "sticker" and "стикер" not in mt and "sticker" not in mt:
                return
            if media_kind == "photo" and "фото" not in mt and "photo" not in mt and "картин" not in mt:
                return
            if sh_low and sh_low not in f"{m.get('sender_name','')} {m.get('sender_username','')}".lower():
                return
            seen_msg_ids.add(mid)
            src_tag = (
                "🖌️ СВОЙ ПРОШЛЫЙ АРТ Славика"
                if is_self_gen
                else f"ОРИГИНАЛ {mt} | от: {m.get('sender_name') or '?'} (@{m.get('sender_username') or ''})"
            )
            md_clean = _clean_ref_desc(m.get("media_desc") or "", max_len=280)
            txt_s = re.sub(r"\s+", " ", str(m.get("text") or "")).strip()[:140]
            desc = (
                f"[ЧАТ #{mid} | {src_tag}] "
                + (f"подпись: {txt_s} | " if txt_s else "")
                + (f"ЧТО НА КАРТИНКЕ: {md_clean}" if md_clean else "(описания нет)")
            ).strip()
            search_text = f"{txt_s} {md_clean} {m.get('sender_name') or ''} {m.get('sender_username') or ''}".strip()
            _push_cand({
                "source": "msg",
                "msg_id": mid,
                "is_self_generated": is_self_gen,
                "label": desc[:480],
                "search_text": search_text,
            })

        async def _read(label, fetch, *args, **kwargs):
            try:
                return (await fetch(*args, **kwargs)) or []
            except Exception as exc:
                log.debug("Ref hunter %s unavailable: %s", label, exc)
                return []

        async def _vault_rows(ids):
            rows = await asyncio.gather(*(
                _read("vault item", self.db.get_media_item_for_chat, vid, chat_id)
                for vid in dict.fromkeys(ids) if vid > 0
            ))
            return [v for v in rows if v and int(v.get("chat_id") or 0) in (chat_id, 0)]

        async def _sighting_rows():
            if getattr(self.db, "conn", None) is None:
                return []
            from .visual_identity import sightings, brief
            seen = await sightings(self.db, chat_id, query=q, limit=6)
            rows = await asyncio.gather(*(
                _read("sighting", self.db.get_message_by_id, chat_id, sight["msg_id"]) for sight in seen
            ))
            return [dict(row, media_desc=brief([sight]) + " " + (row.get("media_desc") or ""))
                    for sight, row in zip(seen, rows) if row]

        async def _vector_rows():
            if not hasattr(self.vec_mem, "hybrid_search"):
                return []
            res = await self.vec_mem.hybrid_search(chat_id, search_combo, kinds=["vault"], limit=15, use_rerank=False)
            return await _vault_rows(int(h.get("ref_id") or 0) for h in (res.get("hits") or []))

        async def _search_vault(text, n):
            if not text:
                return []
            return await self.db.search_media_vault(
                text, limit=n, chat_id=chat_id, exclude_generated=not include_self_generated, strict_chat_id=True,
            )

        async def _search_db(text, n):
            if not text:
                return []
            return await self.db.search_media_messages_for_chat(
                chat_id, text, limit=n, exclude_bot=not include_self_generated,
            )

        async def _search_tg(tok):
            return [m async for m in client.iter_messages(chat_id, search=tok, limit=12)]

        async def _add_tg(m):
            if not m or not m.media or int(m.id) in seen_msg_ids:
                return
            is_self_tg = is_bot_generated_message(m)
            if is_self_tg and not include_self_generated:
                return
            is_ph = isinstance(m.media, MessageMediaPhoto)
            is_st = False
            st_info = ""
            if isinstance(m.media, MessageMediaDocument) and m.media.document:
                attrs = m.media.document.attributes or []
                st_attr = next((a for a in attrs if isinstance(a, DocumentAttributeSticker)), None)
                if st_attr:
                    is_st = True
                    ss = getattr(st_attr, "stickerset", None)
                    ss_id = getattr(ss, "short_name", "") or getattr(ss, "id", "")
                    st_info = f"стикер {getattr(st_attr, 'alt', '')} pack={ss_id}"
            if not is_ph and not is_st:
                return
            if media_kind == "sticker" and not is_st:
                return
            if media_kind == "photo" and not is_ph:
                return
            snd = getattr(m, "sender", None)
            if snd is None:
                snd = await m.get_sender()
            sn = f"{getattr(snd, 'first_name', '') or ''} {getattr(snd, 'last_name', '') or ''}".strip() if snd else ""
            su = getattr(snd, "username", "") or "" if snd else ""
            if sh_low and sh_low not in f"{sn} {su}".lower():
                return
            seen_msg_ids.add(int(m.id))
            kind_s = "стикер" if is_st else "фото"
            src_tag = "🖌️ СВОЙ ПРОШЛЫЙ АРТ" if is_self_tg else f"ОРИГИНАЛ {kind_s} | от: {sn or '?'} (@{su})"
            raw_t = re.sub(r"\s+", " ", str(getattr(m, "raw_text", "") or "")).strip()[:160]
            desc = f"[ЧАТ #{m.id} | {src_tag}] {st_info} {raw_t}".strip()
            _push_cand({
                "source": "msg",
                "msg_id": int(m.id),
                "tg_msg": m,
                "is_self_generated": is_self_tg,
                "label": desc[:480],
                "search_text": f"{st_info} {raw_t} {sn} {su}".strip(),
            })

        async def _add_telegram_rows(rows):
            for msg in rows or ():
                try:
                    await _add_tg(msg)
                except Exception as exc:
                    log.debug("Ref hunter TG message unavailable: %s", exc)

        tokens = {}
        if client is not None:
            stop = {"нарисуй", "сделай", "стикер", "фото", "картинка", "образ", "персонаж"}
            for word in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}", q):
                if word.lower() in stop:
                    continue
                for token in (word, ru_to_lat(word)):
                    if token and len(token) >= 3:
                        tokens.setdefault(token.casefold(), token)
                if len(tokens) >= 3:
                    break

        # Gather concurrently but merge in source order, independent of RPC completion order.
        extra_query = app_s if app_s.casefold() != q.casefold() else ""
        anchors, sights, vault, vectors, messages, extra_v, extra_m, *live = await asyncio.gather(
            _read("anchors", _vault_rows, anchor_ids),
            _read("sightings", _sighting_rows),
            _read("vault", _search_vault, search_combo, 30),
            _read("vectors", _vector_rows),
            _read("messages", _search_db, search_combo, 25),
            _read("appearance vault", _search_vault, extra_query, 20),
            _read("appearance messages", _search_db, extra_query, 15),
            *(_read("TG search", _search_tg, tok) for tok in list(tokens.values())[:3]),
        )
        for row in anchors:
            _add_vault_row(row)
        for row in sights:
            _add_db_msg_row(row)
        for rows in (vault, extra_v, vectors):
            for row in rows:
                _add_vault_row(row)
        for rows in (messages, extra_m):
            for row in rows:
                _add_db_msg_row(row)
        for rows in live:
            await _add_telegram_rows(rows)

        targeted_orig_count = len(orig_candidates)
        if targeted_orig_count < max(16, int(limit) * 4):
            pool = shared_pool if shared_pool is not None else {}
            lock = pool.setdefault("_lock", asyncio.Lock())
            async with lock:
                # Never reuse another chat's rows, even if a caller recycles its dictionary.
                if pool.setdefault("_chat_id", chat_id) != chat_id:
                    pool = pool.setdefault("_other_chats", {}).setdefault(chat_id, {})
                missing = {
                    "recent_vault": lambda: self.db.list_chat_media_only(
                        chat_id, limit=50, exclude_generated=not include_self_generated),
                    "recent_db_msgs": lambda: self.db.list_media_messages_for_chat(
                        chat_id, limit=50, exclude_bot=not include_self_generated),
                }
                reads = {key: _read(key, fetch) for key, fetch in missing.items() if key not in pool}
                pool.update(zip(reads, await asyncio.gather(*reads.values())))
            for row in pool["recent_vault"]:
                _add_vault_row(row)
            for row in pool["recent_db_msgs"]:
                _add_db_msg_row(row)
            if client is not None and not skip_live_tg_recent and len(orig_candidates) < score_cap:
                async with lock:
                    if "recent_tg_msgs" not in pool:
                        pool["recent_tg_msgs"] = await _read(
                            "recent TG", lambda: client.get_messages(chat_id, limit=60),
                        )
                await _add_telegram_rows(pool["recent_tg_msgs"])

        reserve = max(score_cap - 8, int(score_cap * 0.8))
        generated = gen_candidates[:score_cap - min(len(orig_candidates), reserve)]
        candidates = orig_candidates[:score_cap - len(generated)] + generated
        if not candidates:
            return []

        # Score visual candidates via Google gemini-decision-2 (with OpenCode Go fallback)!
        ranked: list[tuple[dict[str, Any], float]] = []
        decision_succeeded = False
        if self.llm.settings.google_genai_api_keys or self.llm.settings.opencode_go_api_key:
            try:
                labels = [c["label"] for c in candidates]
                if rt == "fanart":
                    score_q = (
                        f"Ищем ФАНАРТЫ, ПАРОДИИ, AU-переодевания, мемы или фанатские перерисовки для «{q}»"
                        + (f" (внешность/детали: «{app_s}»)" if app_s else "")
                        + (f" (от участника {sender_hint})" if sender_hint else "")
                        + ". Ставь высокий балл (0.75–1.0) именно фанатским перерисовкам, пародиям, AU-костюмам, комиксам и мемам по этому персонажу; "
                        "занижай (<0.35) стандартные чистые базовые портреты и посторонние скриншоты."
                    )
                elif rt == "canon":
                    score_q = (
                        f"Ищем чистый ОРИГИНАЛЬНЫЙ/КАНОНИЧНЫЙ визуальный образ для «{q}»"
                        + (f" с внешностью: «{app_s}»" if app_s else "")
                        + (f" (от участника {sender_hint})" if sender_hint else "")
                        + ". Отдавай приоритет (0.75–1.0) чистым оригинальным портретам, стикерам и спрайтам самого персонажа; "
                        "занижай (<0.35) очевидные пародии, AU-переодевания, шумные посторонние сюжетные сцены и прошлые сгенерированные арты."
                    )
                else:
                    # rt == "any": NEUTRAL relevance scoring (never suppresses fanarts OR canons — AI decides!)
                    score_q = (
                        f"Оцени визуальную релевантность этой картинки для запроса: «{q}»"
                        + (f" (внешность/детали: «{app_s}»)" if app_s else "")
                        + (f" (от участника {sender_hint})" if sender_hint else "")
                        + ". Ставь высокий балл (0.70–1.0) ВСЕМ картинкам, реально изображающим целевого персонажа/объект/сцену "
                        "(как чистым оригиналам/канонам, так и фанатартам, пародиям, мемам и прошлым артам с этим персонажем); "
                        "занижай (<0.35) только посторонние изображения и скриншоты не по теме."
                    )
                _fb_ap: list[str] = []
                _allow_nsfw_ap = False
                try:
                    _cr = await self.db.get_chat(chat_id) or {}
                    _allow_nsfw_ap = bool(_cr.get("allow_nsfw", 0))
                    _am = _cr.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                    _mm = _cr.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
                    for _x in (_am, _mm):
                        if _x and str(_x) not in _fb_ap:
                            _fb_ap.append(str(_x))
                except Exception:
                    pass
                scored, _ = await self.llm.score_chat_chunks(
                    labels, score_q, model="gemini-decision-2", batch_size=12, fallback_models=_fb_ap, allow_nsfw=_allow_nsfw_ap
                )
                decision_succeeded = True
                for idx_c, prob in scored:
                    cand = candidates[idx_c]
                    if prob >= min_prob or (cand.get("is_anchor") and prob >= min_prob - 0.1):
                        ranked.append((cand, float(prob)))
            except Exception as e:
                log.debug("Gemini Decision ref scoring fallback: %s", e)

        # Lexical fallback ONLY if Decision scoring failed or is not configured (matches clean search_text, no boilerplate!)
        if not ranked and not decision_succeeded:
            raw_toks = [t for t in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}", search_combo.lower().replace("ё", "е")) if t not in ("стикер", "арт", "сделай", "нарисуй", "стиле", "для")]
            tok_sets: list[list[str]] = []
            for t in raw_toks:
                vs = [t]
                if len(t) >= 6:
                    vs.append(t[:-1])
                elif len(t) == 5 and t[-1] in "аяеиоуыюь":
                    vs.append(t[:-1])
                lt = ru_to_lat(t)
                if lt and lt != t and len(lt) >= 3:
                    vs.append(lt)
                    if len(lt) >= 6:
                        vs.append(lt[:-1])
                tok_sets.append(vs)
            for c in candidates:
                low_l = str(c.get("search_text") or c["label"]).lower().replace("ё", "е")
                hits = sum(1 for vs in tok_sets if any(v in low_l for v in vs))
                if hits > 0 or c.get("is_anchor"):
                    ranked.append((c, min(0.95, 0.30 + 0.12 * hits)))
            ranked.sort(key=lambda x: (x[1], 0 if x[0].get("is_self_generated") else 1), reverse=True)

        # Preserve the actual probability, even when a registry anchor takes priority.
        if anchor_order:
            ranked.sort(key=lambda pair: anchor_order.get(pair[0].get("vault_id"), len(anchor_order)))
        lim_n = max(1, min(8, int(limit)))
        # When verify_canon=True, inspect a wider pool (up to 8 tiles) BEFORE slicing to lim_n so text-rank #4 canon isn't missed!
        pool_n = max(lim_n, min(8, lim_n * 2)) if verify_canon else lim_n
        # Prevent Slavik's own past generated arts from crowding out original chat uploads (at most 1 self-art when originals exist, 0 for rt=='canon')
        orig_ranked = [x for x in ranked if not x[0].get("is_self_generated")]
        gen_ranked = [x for x in ranked if x[0].get("is_self_generated")]
        if orig_ranked:
            max_gen = 0 if rt == "canon" else min(1, max(0, pool_n - len(orig_ranked)) + (1 if gen_ranked and gen_ranked[0][1] > orig_ranked[0][1] + 0.05 else 0))
            if max_gen > 0 and len(orig_ranked) >= pool_n and not orig_ranked[pool_n - 1][0].get("is_anchor"):
                selected_ranked = orig_ranked[: pool_n - 1] + gen_ranked[:1]
            else:
                selected_ranked = (orig_ranked[:pool_n] + gen_ranked[: max(0, pool_n - len(orig_ranked))])[:pool_n]
        else:
            selected_ranked = ranked[:pool_n]
        need_bytes = bool(download or verify_canon)
        results: list[dict[str, Any]] = []
        for cand, prob in selected_ranked:
            results.append({
                "source": cand["source"],
                "vault_id": cand.get("vault_id", 0),
                "msg_id": cand.get("msg_id", 0),
                "prob": round(prob, 4),
                "label": cand["label"],
                "is_self_generated": bool(cand.get("is_self_generated", False)),
            })
        judge_blobs: list[tuple[int, bytes]] = []
        if need_bytes and selected_ranked:
            # 1) Batch-fetch missing Telegram message objects in ONE RPC instead of N sequential round-trips.
            batch_msgs: dict[int, Any] = {}
            if client is not None:
                missing_mids = list(dict.fromkeys(
                    int(cand["msg_id"])
                    for cand, _ in selected_ranked
                    if cand["source"] == "msg"
                    and cand.get("msg_id")
                    and not cand.get("tg_msg")
                    and self._get_cached_ref_bytes(chat_id, int(cand["msg_id"])) is None
                ))
                if missing_mids:
                    try:
                        fetched = await client.get_messages(chat_id, ids=missing_mids)
                        if isinstance(fetched, list):
                            for m_f in fetched:
                                if m_f is not None and getattr(m_f, "id", None):
                                    batch_msgs[int(m_f.id)] = m_f
                        elif fetched is not None and getattr(fetched, "id", None):
                            batch_msgs[int(fetched.id)] = fetched
                    except Exception:
                        pass

            # 2) Download & deduplicate blobs concurrently (bounded concurrency=4) and warm shared bundle for art_bg.
            sem = asyncio.Semaphore(4)

            async def _load_one(r_idx: int, cand: dict[str, Any]) -> tuple[int, bytes, str]:
                async with sem:
                    raw_b = b""
                    mime_b = "image/jpeg"
                    try:
                        if cand["source"] == "vault" and cand.get("file_path") and Path(cand["file_path"]).is_file():
                            raw_b = await asyncio.to_thread(Path(cand["file_path"]).read_bytes)
                            mime_b = cand.get("mime_type") or _sniff_image_mime(raw_b) or "image/jpeg"
                        elif cand["source"] == "msg" and client is not None and cand.get("msg_id"):
                            mid_c = int(cand["msg_id"])
                            m_obj = cand.get("tg_msg") or batch_msgs.get(mid_c)
                            raw_b, mime_b = await self._fetch_ref_bytes_dedup(client, chat_id, mid_c, tg_msg=m_obj)
                    except Exception:
                        raw_b = b""
                    return r_idx, raw_b, mime_b

            loaded_blobs = await asyncio.gather(*(_load_one(i, c) for i, (c, _) in enumerate(selected_ranked)))
            for r_idx, raw_b, mime_b in sorted(loaded_blobs, key=lambda x: x[0]):
                if raw_b and _sniff_image_mime(raw_b):
                    if download:
                        results[r_idx]["bytes"] = raw_b
                        results[r_idx]["mime"] = mime_b
                    if verify_canon:
                        judge_blobs.append((r_idx, raw_b))

        # Optional 1-call Vision Contact-Sheet Inspector: reports factual pixel observations & canon vs fanart tags!
        if verify_canon and judge_blobs and hasattr(self.llm, "vision_describe"):
            try:
                from .ref_engine import RefEngine

                _cr_v = await self.db.get_chat(chat_id) or {}
                _v_mdl = (
                    _cr_v.get("vision_model_override")
                    or await self.db.get_setting("vision_model", self.settings.default_chat_model)
                )
                reng = RefEngine(self.db, self.llm)
                ent_must = app_s
                ent_not = ""
                try:
                    ent_row = await reng.resolve_visual_entity(chat_id, q)
                    if ent_row:
                        if ent_row.get("must_have"):
                            ent_must = f"{app_s}; {ent_row['must_have']}".strip("; ") if app_s else str(ent_row["must_have"])
                        ent_not = str(ent_row.get("not_to_confuse_with") or "")
                except Exception:
                    pass
                judged = await reng.judge_candidates_pixels(
                    candidates=[{"idx": r_idx, "bytes": blob, "label": results[r_idx]["label"][:120]} for r_idx, blob in judge_blobs],
                    target_character=q,
                    must_have=ent_must,
                    not_to_confuse_with=ent_not,
                    namespace="canon_vs_fanart",
                    model=_v_mdl,
                )
                v_map: dict[int, dict[str, Any]] = {}
                for grp in (judged.get("exact_matches") or []) + (judged.get("rejected") or []):
                    if "idx" in grp:
                        v_map[int(grp["idx"])] = grp
                if rt == "fanart":
                    _rank_ord = {"FANART_OR_GENDERBEND": 0, "EXACT_MATCH": 1, "NOT_FOUND": 2, "WRONG_TEXT": 3, "WRONG_CHARACTER": 4, "CAPTION_ONLY_TRAP": 4}
                elif rt == "canon":
                    _rank_ord = {"EXACT_MATCH": 0, "FANART_OR_GENDERBEND": 1, "NOT_FOUND": 2, "WRONG_TEXT": 3, "WRONG_CHARACTER": 4, "CAPTION_ONLY_TRAP": 4}
                else:
                    # rt == "any": keep BOTH clean originals and fanarts at top tier (0), only demote off-topic/wrong character!
                    _rank_ord = {"EXACT_MATCH": 0, "FANART_OR_GENDERBEND": 0, "NOT_FOUND": 1, "WRONG_TEXT": 2, "WRONG_CHARACTER": 3, "CAPTION_ONLY_TRAP": 3}
                for r_idx, item in enumerate(results):
                    vj = v_map.get(r_idx)
                    if not vj:
                        continue
                    vd = str(vj.get("verdict") or "NOT_FOUND")
                    if vd == "EXACT_MATCH" and item["source"] == "msg" and not item["is_self_generated"]:
                        try:
                            from .visual_identity import learn_matched_label
                            await learn_matched_label(self.db, chat_id, item["msg_id"], q, vj)
                        except Exception as exc:
                            log.debug("visual reference memory skipped: %s", exc)
                    sn = str(vj.get("style_note") or vj.get("reason") or "").strip()[:160]
                    item["canon_verdict"] = vd
                    if vd == "EXACT_MATCH":
                        badge = "[✅ ВИЗУАЛЬНОЕ СОВПАДЕНИЕ]"
                    elif vd == "FANART_OR_GENDERBEND":
                        badge = "[🎨 ФАНАРТ/AU/ПАРОДИЯ]" if rt in ("fanart", "any") else "[🎨 ФАНАРТ/AU/ПАРОДИЯ — НЕ канон!]"
                    elif vd == "CAPTION_ONLY_TRAP":
                        badge = "[⚠️ ТЕКСТ ТОЛЬКО В ПОДПИСИ]"
                    elif vd in ("WRONG_CHARACTER", "WRONG_TEXT"):
                        badge = "[❌ ДРУГОЙ ПЕРСОНАЖ/НЕ ПО ТЕМЕ]"
                    else:
                        badge = "[ℹ️ СОВПАДЕНИЕ НЕ ПОДТВЕРЖДЕНО]"
                    note_s = f" (глазами: {sn})" if sn else ""
                    item["label"] = f"{badge}{note_s} | {item['label']}"
                results.sort(
                    key=lambda it: (
                        _rank_ord.get(str(it.get("canon_verdict") or ""), 2),
                        -float(it.get("prob") or 0.0),
                    )
                )
            except Exception as je:
                log.debug("find_chat_visual_refs verify_canon skipped: %s", je)

        return results[:lim_n]

    def _avatar_catalog(self, client, chat_id):
        epoch = getattr(self.memory_engine, "get_memory_epoch", (0, 0))
        return AvatarCatalog(client, chat_id, privacy_epoch=epoch)

    async def _fetch_avatar(self, client, ref, *, catalog=None, entry=None):
        try:
            cat = catalog or AvatarCatalog(client, 0)
            uid, pid, raw, mime, meta = await cat.resolve(f"avatar:{ref}")
            if entry is not None:
                entry.update(photo_id=pid, user_id=uid, source_chat_id=cat.scope_chat_id, index=meta["index"])
            return raw, mime
        except AvatarUnavailable as exc:
            if entry is not None:
                entry.update(exc.fact)
            return None

    async def load_recorded_ref(self, client: Any, chat_id: int, entry: dict[str, Any]) -> Optional[tuple[bytes, str]]:
        """The picture behind one saved reference of a past art (`refs_json`), so scripts/art_replay.py can repeat the order."""
        from . import art_pipeline as _facade

        kind = str(entry.get("kind") or "")
        if kind == "chat_msg":
            mid = int(entry.get("msg_id") or 0)
            cached = await asyncio.to_thread(self.load_art_original_sync, chat_id, mid)
            if cached:
                return cached
            m = await client.get_messages(chat_id, ids=mid) if mid else None
            if not (m and m.media):
                return None
            raw, mime = await _facade.download_best_visual(client, m, max_bytes=16_000_000)
            return (raw, _sniff_image_mime(raw) or mime or "image/jpeg") if raw else None
        if kind == "avatar":
            if "photo_id" in entry or entry.get("gallery"):
                if not entry.get("user_id") or not (entry.get("photo_id") or entry.get("gallery")):
                    raise AvatarUnavailable()
                return await load_avatar(self._avatar_catalog(client, chat_id), entry)
            for q in (entry.get("username"), entry.get("name")):
                who = await self.resolve_participant_in_chat(client, chat_id, str(q)) if q else None
                if who:
                    return await self._fetch_avatar(client, who[0])
        return None

    async def _get_chat_roster(self, client: TelegramClient, chat_id: int, limit: int = 25) -> list[dict[str, Any]]:
        """Collect active participants of THIS chat (recent messages + live Telegram members)."""
        roster: dict[int, dict[str, Any]] = {}
        try:
            recent = await self.db.get_recent_messages(chat_id, limit=250)
            for m in reversed(recent):
                uid = int(m.get("sender_id") or 0)
                if uid <= 0 or uid in roster:
                    continue
                roster[uid] = {
                    "user_id": uid,
                    "name": (m.get("sender_name") or str(uid))[:64],
                    "username": (m.get("sender_username") or "")[:40],
                    "is_bot": bool(m.get("is_bot")),
                }
                if len(roster) >= limit:
                    break
        except Exception:
            pass
        if len(roster) < limit:
            try:
                parts = await client.get_participants(chat_id, limit=min(60, limit * 2))
                for u in (parts or []):
                    uid = int(getattr(u, "id", 0) or 0)
                    if uid <= 0 or uid in roster:
                        continue
                    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip() or str(uid)
                    roster[uid] = {
                        "user_id": uid,
                        "name": fn[:64],
                        "username": (getattr(u, "username", "") or "")[:40],
                        "is_bot": bool(getattr(u, "bot", False)),
                    }
                    if len(roster) >= limit:
                        break
            except Exception:
                pass
        return list(roster.values())

    async def resolve_participant_in_chat(
        self, client: TelegramClient, chat_id: int, query: str
    ) -> Optional[tuple[int, str, str]]:
        """Resolve a participant name / Cyrillic transliteration / Russian declension / @username in THIS chat."""
        q = (query or "").strip()
        if not q:
            return None

        # Self check ("Славик", "Slavik")
        q_low = q.lstrip("@").lower()
        if q == "bot" or q_low in ("славик", "славика", "славику", "slavik", "slavik_sweet", "тебя", "твоя ава", "твою аву", "себя"):
            try:
                me = await client.get_me()
                if me:
                    fn = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip() or "Славик"
                    return int(me.id), fn, (getattr(me, "username", "") or "")
            except Exception:
                pass

        best_score = 0.0
        best_hit: Optional[tuple[int, str, str]] = None

        def _consider(uid: int, name: str, uname: str) -> None:
            nonlocal best_score, best_hit
            if uid <= 0:
                return
            sc = float(uid == int(q)) if q.isdecimal() else name_match_score(q, name, uname)
            if sc > best_score:
                best_score = sc
                best_hit = (uid, name or str(uid), uname or "")

        # 1. Recent messages in THIS chat (fast & exact!)
        try:
            recent = await self.db.get_recent_messages(chat_id, limit=300)
            seen: set[int] = set()
            for m in reversed(recent):
                uid = int(m.get("sender_id") or 0)
                if uid <= 0 or uid in seen:
                    continue
                seen.add(uid)
                _consider(uid, m.get("sender_name") or "", m.get("sender_username") or "")
            if best_score >= 0.86 and best_hit:
                return best_hit
        except Exception:
            pass

        # 2. Live Telegram participants in THIS chat (original + transliterated search + full top-120 scan)
        try:
            tried_queries = []
            for sq in (q.lstrip("@"), ru_to_lat(q.lstrip("@"))):
                sq = sq.strip()
                if sq and sq not in tried_queries:
                    tried_queries.append(sq)
            for sq in tried_queries:
                parts = await client.get_participants(chat_id, search=sq, limit=15)
                for u in (parts or []):
                    uid = int(getattr(u, "id", 0) or 0)
                    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                    _consider(uid, fn, getattr(u, "username", "") or "")
            if best_score < 0.80:
                parts_all = await client.get_participants(chat_id, limit=120)
                for u in (parts_all or []):
                    uid = int(getattr(u, "id", 0) or 0)
                    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                    _consider(uid, fn, getattr(u, "username", "") or "")
        except Exception:
            pass

        if best_score >= 0.72 and best_hit:
            return best_hit

        # 3. Fallback: entity_aliases strictly scoped to THIS chat (normalized, LIKE-escaped, validity-checked)
        try:
            from .memory_engine.engine import _norm_alias
            ql = _norm_alias(q)
            if ql and self.db.conn is not None:
                esc_ql = ql.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                cur_a = await self.db.conn.execute(
                    """SELECT user_id, display, alias_norm FROM entity_aliases
                       WHERE chat_id = ? AND (valid_to IS NULL OR valid_to > ?)
                         AND alias_norm LIKE ? ESCAPE '\\'
                       LIMIT 20""",
                    (int(chat_id), time.time(), f"%{esc_ql}%"),
                )
                best_al: Optional[tuple[float, int, str]] = None
                for row_a in await cur_a.fetchall():
                    uid_a = int(row_a["user_id"] or 0)
                    if uid_a <= 0:
                        continue
                    disp_a = str(row_a["display"] or row_a["alias_norm"] or q)
                    sc_a = max(name_match_score(q, disp_a), name_match_score(q, str(row_a["alias_norm"] or "")))
                    if sc_a >= 0.72 and (best_al is None or sc_a > best_al[0]):
                        best_al = (sc_a, uid_a, disp_a)
                if best_al is not None:
                    return best_al[1], best_al[2], ""
        except Exception:
            pass
        return None

    async def _download_safe_ref_url(
        self, url: str, *, allow_nsfw: bool = False, label: str = "ref_url"
    ) -> Optional[tuple[bytes, str]]:
        """Download a public image URL via SSRF-safe safe_get with retries & Origin Referer fallback (#2708)."""
        from . import art_pipeline as _facade

        from urllib.parse import urlsplit
        from .social_media import social_download_headers

        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")):
            return None
        origin = ""
        try:
            sp = urlsplit(u)
            if sp.scheme and sp.netloc:
                origin = f"{sp.scheme}://{sp.netloc}/"
        except Exception:
            origin = ""
        soc_hdrs = dict(social_download_headers(u) or {})
        soc_hdrs.setdefault("Accept", "image/webp,image/png,image/jpeg,*/*;q=0.8")
        header_variants: list[dict[str, str]] = [
            soc_hdrs,
            {
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                "Accept": "image/webp,image/png,image/jpeg,*/*;q=0.8",
                **({"Referer": origin} if origin else {}),
            },
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                "Accept": "image/png,image/jpeg,image/webp,*/*;q=0.8",
            },
        ]
        last_reason = "unknown"
        for attempt, hdrs in enumerate(header_variants):
            try:
                ir = await _facade.safe_get(u, max_bytes=16_000_000, timeout=15.0, headers=hdrs)
            except Exception as exc:
                last_reason = f"{type(exc).__name__}: {str(exc)[:100]}"
                if attempt < len(header_variants) - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
                continue
            if not ir.is_success:
                last_reason = f"HTTP {ir.status_code}"
                if attempt < len(header_variants) - 1 and ir.status_code in (403, 429, 500, 502, 503, 504):
                    await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                break
            if ir.truncated or len(ir.content) < 256:
                last_reason = f"truncated={ir.truncated} bytes={len(ir.content)}"
                break
            ct = _sniff_image_mime(ir.content) or (
                ir.content_type if ir.content_type in ("image/jpeg", "image/png", "image/webp") else ""
            )
            if ct in ("image/jpeg", "image/png", "image/webp"):
                return ir.content, ct
            # Transcode Pillow-decodable image formats (GIF/BMP/TIFF/AVIF) cleanly to PNG instead of failing
            try:
                def _convert_other_image(raw_in: bytes) -> Optional[bytes]:
                    with Image.open(io.BytesIO(raw_in)) as im_o:
                        im_o.seek(0)
                        im_t = ImageOps.exif_transpose(im_o)
                        buf_o = io.BytesIO()
                        im_t.convert("RGBA" if im_t.mode in ("RGBA", "LA", "P") else "RGB").save(buf_o, format="PNG")
                        return buf_o.getvalue()

                converted = await asyncio.to_thread(_convert_other_image, ir.content)
                if converted:
                    return converted, "image/png"
            except Exception:
                pass
            last_reason = f"unsupported mime={ir.content_type!r}"
            break
        log.warning("Art ref URL download failed (%s) %s -> %s", label, u[:120], last_reason)
        return None

    async def order_context(self, chat_id: int, ask: Optional[dict[str, Any]] = None, *, thread_id: int = 0,
                            seen_out: Optional[set[int]] = None) -> str:
        """The person's own words and the talk right before the order, as the chat saw it (facts, no judgement)."""
        ask = dict(ask or {})
        ask_mid = int(ask.get("msg_id") or 0)
        try:
            rows = await self.db.get_recent_messages(int(chat_id), limit=60, thread_id=int(thread_id or 0) or None)
        except Exception:
            rows = []
        if ask_mid:
            rows = [r for r in rows if int(r.get("msg_id") or 0) <= ask_mid]
        rows = rows[-ORDER_CONTEXT_LINES:]
        seen = {int(r.get("msg_id") or 0) for r in rows}
        if seen_out is not None:
            seen_out.update(seen)
        lines = [ln for ln in (_order_line(r, mark=bool(ask_mid) and int(r.get("msg_id") or 0) == ask_mid) for r in rows) if ln]
        ask_text = re.sub(r"\s+", " ", str(ask.get("text") or "")).strip()[:600]
        if ask_text and (not ask_mid or ask_mid not in seen):
            lines.append(f"{str(ask.get('author') or '?')[:28]}: {ask_text}   ← ЗАКАЗ")
        reply_to = int(ask.get("reply_to") or 0)
        if reply_to and reply_to not in seen:
            try:
                r_row = await self.db.get_message_by_id(int(chat_id), reply_to)
            except Exception:
                r_row = None
            r_line = _order_line(r_row) if r_row else ""
            if r_line:
                lines.insert(0, f"(заказ отвечает на это сообщение) {r_line}")
        return "\n".join(lines)

    @staticmethod
    def _filter_used_ref_entries(
        ref_entries: list[dict[str, Any]],
        *,
        scene_prompt: str = "",
        ref_notes: str = "",
    ) -> list[dict[str, Any]]:
        """Drop ref slots explicitly marked unused/ignored by the Art Director or ref_notes from public `📎 Референсы:`."""
        if not ref_entries:
            return []
        ignored_slots: set[int] = set()
        for src_text in (scene_prompt or "", ref_notes or ""):
            for line in src_text.splitlines():
                ln = line.strip()
                if not ln:
                    continue
                low = ln.lower()
                # Match "Image 3: IGNORE all / not used / unused / do not use" when there is NO "TAKE:" on that line
                m_slot = re.search(r"(?:image|реф(?:еренс)?)\s*#?(\d+)", low)
                if not m_slot:
                    continue
                slot_num = int(m_slot.group(1))
                has_take = bool(re.search(r"\btake\s*:", low))
                explicit_unused = bool(
                    re.search(
                        r"\b(?:unused|not\s+used|do\s+not\s+use|ignore\s+(?:completely|all|entirely|this\s+ref)|skip\s+this\s+ref)\b"
                        r"|не\s+использовать|игнорировать\s+полностью|не\s+брать|лишний\s+реф",
                        low,
                    )
                )
                if explicit_unused and not has_take:
                    ignored_slots.add(slot_num)
        if not ignored_slots:
            return list(ref_entries)
        return [e for e in ref_entries if int(e.get("slot") or 0) not in ignored_slots]

    async def _get_visible_media_for_job(
        self, media_id: int, chat_id: int, allowed_chat_ids: Sequence[int] = ()
    ) -> Optional[dict[str, Any]]:
        item = await self.db.get_media_item_for_chat(int(media_id), int(chat_id))
        if item is not None:
            return item
        if allowed_chat_ids and hasattr(self.db, "get_media_item"):
            cand = await self.db.get_media_item(int(media_id))
            if cand is not None:
                ic = int(cand.get("chat_id") or 0)
                if ic < 0 and ic in {int(x) for x in allowed_chat_ids}:
                    return cand
        return None

    async def _resolve_participant_across_chats(
        self, client: Any, primary_chat_id: int, pname: str, allowed_chat_ids: Sequence[int] = ()
    ) -> Optional[tuple[int, str, str]]:
        search_cids = list(dict.fromkeys([int(primary_chat_id), *(int(x) for x in (allowed_chat_ids or ()) if int(x) < 0)]))
        for scid in search_cids[:12]:
            try:
                hit = await self.resolve_participant_in_chat(client, scid, str(pname))
                if hit:
                    return hit
            except Exception:
                continue
        return None

    async def _assemble_references(
        self, client, chat_id, user_id, user_name, *, ref_msg_ids, ref_media_ids, ref_urls, extra_ref_paths,
        participant_names, include_sender_avatar, edit_mode, ref_notes_clean, allow_nsfw,
        inputs=(), ref_msg_chat_map=None, allowed_chat_ids=(), participant_chat_id=0, ref_msg_pairs=None,
    ):
        """Materialize selected sources in logical order before direction, cropping or route packing."""
        from . import art_pipeline as _facade

        _ref_cmap = ref_msg_chat_map or {}
        pairs = ref_msg_pairs or [(int(_ref_cmap.get(int(m), chat_id)), int(m)) for m in ref_msg_ids or ()]
        _allowed_rcids = allowed_chat_ids
        allowed = {chat_id, *(allowed_chat_ids or ())}
        if any(cid not in allowed for cid, _ in pairs):
            raise PermissionError("reference chat outside allowed scope")
        # Collect exact visual context of every explicit reference BEFORE Prompt Master runs,
        # caching DB rows so we never query them twice!
        pre_ref_context: list[str] = []
        cached_msg_rows: dict[tuple[int, int], Optional[dict[str, Any]]] = {}
        cached_vault_rows: dict[int, Optional[dict[str, Any]]] = {}
        cached_art = {}
        for _src_cid_m, mid in pairs:
            try:
                mr = await self.db.get_message_by_id(_src_cid_m, int(mid))
                cached_msg_rows[_src_cid_m, mid] = mr
                if getattr(self.db,"conn",None):
                    from .visual_identity import brief
                    from .analysis_jobs import rows
                    identities=await rows(self.db,"SELECT * FROM visual_sightings WHERE chat_id=? AND msg_id=?",_src_cid_m,mid)
                    if identities:
                        pre_ref_context.append(brief(identities))
                art_gen_meta = await self.db.get_art_generation(_src_cid_m, int(mid))
                cached_art[_src_cid_m, mid] = art_gen_meta
                if art_gen_meta:
                    from .tool_domains.batch_helpers import format_art_generation_meta
                    pre_ref_context.append(
                        f"чат {_src_cid_m} сообщ.#{int(mid)} (прошлый сгенерированный арт Славика — ПОЛНЫЕ МЕТАДАННЫЕ): "
                        + format_art_generation_meta(art_gen_meta, max_req=800, max_prompt=900)
                    )
                elif mr:
                    md_c = _clean_ref_desc(mr.get("media_desc") or "", max_len=500)
                    txt_c = re.sub(r"\s+", " ", str(mr.get("text") or "")).strip()[:140]
                    src_s = "прошлый арт Славика" if is_bot_generated_message(mr) else f"от {mr.get('sender_name') or '?'}"
                    pre_ref_context.append(
                        f"чат {_src_cid_m} сообщ.#{int(mid)} ({src_s}): {txt_c}" + (f" | на картинке: {md_c}" if md_c else "")
                    )
                else:
                    pre_ref_context.append(f"чат {_src_cid_m} сообщ.#{int(mid)} (картинка из чата)")
            except Exception:
                pass
        for mv_id in (ref_media_ids or []):
            try:
                it = await self._get_visible_media_for_job(int(mv_id), chat_id, _allowed_rcids)
                cached_vault_rows[int(mv_id)] = it
                if it:
                    vd_c = _clean_ref_desc(it.get("vision_desc") or "", max_len=260)
                    vt_c = re.sub(r"\s+", " ", str(it.get("title") or "")).strip()[:90]
                    src_s = "прошлый арт Славика" if is_bot_generated_media_item(it, bot_name=self.settings.bot_name) else f"оригинал от {it.get('sender_name') or '?'}"
                    pre_ref_context.append(
                        f"сейф#{int(mv_id)} ({src_s}, {vt_c})" + (f" | на картинке: {vd_c}" if vd_c else "")
                    )
            except Exception:
                pass
        for rurl in (ref_urls or []):
            pre_ref_context.append(f"веб-реф ({str(rurl)[:80]})")
        for ep in (extra_ref_paths or []):
            pre_ref_context.append(f"локальный файл ({Path(ep).name[:60]})")

        ref_images: list[tuple[bytes, str]] = []
        ref_labels: list[str] = []       # rich labels for Prompt Master & Visual QA
        gen_ref_labels: list[str] = []   # concise, clean English labels for the image generator
        ref_sources: list[str] = []
        ref_entries: list[dict[str, Any]] = []

        # 1. Explicit agent-selected visual refs FIRST
        slots: list[int] = []
        slot_n = 0

        def _slot_directive(slot_num: int, own_art: bool = False) -> str:
            if edit_mode and slot_num == 1:
                return "BASE IMAGE TO EDIT — visibly apply the requested edits cleanly, redrawing affected regions/backgrounds as needed while keeping the rest consistent."
            if edit_mode:
                return "ADDITIONAL REFERENCE — extract only the requested character/object/style detail to insert/apply into Image #1."
            if own_art:
                return "EARLIER RENDER — take only identity, outfit or style as the scene asks. Draw a new pose, camera angle, framing and layout."
            if ref_notes_clean:
                return "REFERENCE IMAGE — follow the scene instructions for what to preserve from this image."
            return "CHARACTER/STYLE REFERENCE — preserve recognizable face, hair, outfit and design in a fresh scene."

        for _src_cid_m, mid in pairs:
            slot_n += 1
            try:
                raw_m: Optional[bytes] = None
                sniffed: Optional[str] = None
                m: Any = None
                # v32.0 / v37.4: Prefer native-format cached original OR warm ref bundle from find_chat_references!
                cached_orig = await asyncio.to_thread(self.load_art_original_sync, _src_cid_m, int(mid))
                cached_bundle = None if cached_orig else self._get_cached_ref_bytes(_src_cid_m, int(mid))
                if cached_orig:
                    raw_m, sniffed = cached_orig
                    try:
                        m = await client.get_messages(_src_cid_m, ids=int(mid))
                    except Exception:
                        m = None
                elif cached_bundle:
                    raw_m, sniffed = cached_bundle
                else:
                    raw_m, sniffed = await self._fetch_ref_bytes_dedup(client, _src_cid_m, int(mid))
                    if not raw_m:
                        m = await client.get_messages(_src_cid_m, ids=int(mid))
                        if m and m.media:
                            raw_m, _m_mime = await _facade.download_best_visual(client, m, max_bytes=16_000_000)
                            sniffed = _sniff_image_mime(raw_m or b"") or _m_mime
                if raw_m and sniffed and sniffed.startswith("image/") and len(raw_m) < 16_000_000:
                    mcap = re.sub(r"\s+", " ", str(getattr(m, "raw_text", "") or "")).strip()[:80]
                    mr_db = cached_msg_rows.get((_src_cid_m, mid))
                    if mr_db is None and (_src_cid_m, mid) not in cached_msg_rows:
                        mr_db = await self.db.get_message_by_id(_src_cid_m, int(mid))
                    if (_src_cid_m, mid) not in cached_art:
                        cached_art[_src_cid_m, mid] = await self.db.get_art_generation(_src_cid_m, int(mid))
                    art_gen_m = cached_art[_src_cid_m, mid]
                    if edit_mode and slot_n == 1:
                        if art_gen_m:
                            orig_req_m = re.sub(r"\s+", " ", str(art_gen_m.get("raw_request") or "")).strip()[:520]
                            scene = art_gen_m.get("scene_prompt") or ""
                            cast = generation_cast(art_gen_m.get("plan") or {}, scene)
                            orig_prm_m = scene[:4000]
                            if cast and not all(format_cast_line(member) in orig_prm_m for member in cast):
                                orig_prm_m += "\nCAST:\n" + "\n".join(map(format_cast_line, cast))
                            desc_part = (
                                f" [PREVIOUS GENERATION PLAN (verify against actual pixels — pixels win if they differ)"
                                f" — request: {orig_req_m} | scene: {orig_prm_m}]"
                            )
                        else:
                            desc_part = ""
                    elif art_gen_m:
                        orig_req_m = re.sub(r"\s+", " ", str(art_gen_m.get("raw_request") or "")).strip()[:520]
                        orig_prm_m = re.sub(r"\s+", " ", str(art_gen_m.get("scene_prompt") or "")).strip()[:520]
                        desc_part = f" [ORIGINAL GENERATION METADATA — request: {orig_req_m} | scene: {orig_prm_m}]"
                    else:
                        md_vis = _clean_ref_desc((mr_db or {}).get("media_desc") or "", max_len=360)
                        desc_part = f" [depicts: {md_vis}]" if md_vis else (f" [{mcap}]" if mcap else "")
                    dir_s = _slot_directive(slot_n, own_art=bool(art_gen_m))
                    ref_images.append((raw_m, sniffed))
                    slots.append(slot_n)
                    ref_sources.append(f"dm#{mid}" if _src_cid_m > 0 else f"chat:{_src_cid_m}#{mid}")
                    ref_entries.append({
                        "kind": "chat_msg",
                        "msg_id": int(mid),
                        "chat_id": _src_cid_m,
                        "label": str((mr_db or {}).get("sender_name") or "")[:24],
                    })
                    ref_labels.append(f"Reference image #{slot_n} (chat {_src_cid_m} msg #{int(mid)}{desc_part}) — {dir_s}")
                    gen_ref_labels.append(f"Reference image #{slot_n} (chat msg #{int(mid)}): {dir_s}")
            except Exception as e:
                log.debug("ref msg %s skipped: %s", mid, e)

        for mv_id in (ref_media_ids or []):
            slot_n += 1
            item = cached_vault_rows.get(int(mv_id))
            if item is None and int(mv_id) not in cached_vault_rows:
                item = await self._get_visible_media_for_job(int(mv_id), chat_id, _allowed_rcids)
            if item and item.get("file_path") and Path(item["file_path"]).is_file():
                p = Path(item["file_path"])
                raw_v = await asyncio.to_thread(p.read_bytes)
                mime_m = _sniff_image_mime(raw_v) or item.get("mime_type") or ("image/png" if p.suffix.lower() == ".png" else "image/jpeg")
                if raw_v and mime_m.startswith("image/"):
                    ref_images.append((raw_v, mime_m))
                    slots.append(slot_n)
                    v_title = re.sub(r"\s+", " ", str(item.get("title") or p.name)).strip()[:60]
                    v_vis = _clean_ref_desc(item.get("vision_desc") or "", max_len=220)
                    ref_sources.append(f"сейф#{int(mv_id)} ({v_title[:35]})")
                    ref_entries.append({
                        "kind": "vault",
                        "media_id": int(mv_id),
                        "source_msg_id": int(item.get("source_msg_id") or 0),
                        "chat_id": int(item.get("chat_id") or chat_id),
                        "title": v_title[:35],
                    })
                    desc_part = "" if (edit_mode and slot_n == 1) else (f" [depicts: {v_vis}]" if v_vis else f" [{v_title}]")
                    dir_s = _slot_directive(slot_n, own_art=is_bot_generated_media_item(item, bot_name=self.settings.bot_name))
                    ref_labels.append(f"Reference image #{slot_n} (vault #{int(mv_id)}{desc_part}) — {dir_s}")
                    gen_ref_labels.append(f"Reference image #{slot_n} (vault #{int(mv_id)}): {dir_s}")

        for rurl in (ref_urls or []):
            slot_n += 1
            got_r = await self._download_safe_ref_url(str(rurl), allow_nsfw=allow_nsfw, label="explicit_ref_url")
            if got_r:
                ref_images.append(got_r)
                slots.append(slot_n)
                ref_sources.append(f"веб-реф ({str(rurl)[:60]})")
                ref_entries.append({"kind": "web_url", "url": str(rurl).strip()})
                dir_s = _slot_directive(slot_n)
                ref_labels.append(f"Reference image #{slot_n} (verified web visual reference) — {dir_s}")
                gen_ref_labels.append(f"Image #{slot_n}: {dir_s}")
            else:
                # Keep Prompt Master strictly truthful: remove failed URL from pre_ref_context (#2708)
                _bad_tag = f"веб-реф ({str(rurl)[:80]})"
                pre_ref_context = [x for x in pre_ref_context if x != _bad_tag]

        for ep in (extra_ref_paths or []):
            slot_n += 1
            if Path(ep).is_file():
                p = Path(ep)
                raw_e = await asyncio.to_thread(p.read_bytes)
                mime_e = _sniff_image_mime(raw_e) or ("image/png" if p.suffix.lower() == ".png" else ("image/webp" if p.suffix.lower() == ".webp" else "image/jpeg"))
                ref_images.append((raw_e, mime_e))
                slots.append(slot_n)
                ref_sources.append(f"файл {p.name}")
                ref_entries.append({"kind": "file", "name": p.name})
                dir_s = _slot_directive(slot_n)
                ref_labels.append(f"Reference image #{slot_n} (curated image {p.name}) — {dir_s}")
                gen_ref_labels.append(f"Image #{slot_n}: {dir_s}")


        catalog = self._avatar_catalog(client, chat_id)
        seen = set()
        photos = set()
        digests = set()
        uids = [user_id] if user_id else []

        def duplicate_avatar(entry, raw):
            uid, pid = entry.get("user_id"), entry.get("photo_id")
            digest = sha256(raw).hexdigest()
            duplicate = (pid and pid in photos) or digest in digests
            if uid:
                seen.add(uid)
                if uid not in uids:
                    uids.append(uid)
            if pid:
                photos.add(pid)
            digests.add(digest)
            return duplicate

        for item in inputs or ():
            slot_n += 1
            entry = dict(item)
            if entry["kind"] == "vault" and int(entry.get("chat_id") or entry.get("source_chat_id") or chat_id) not in allowed:
                raise PermissionError("vault chat outside allowed scope")
            if entry["kind"] == "avatar":
                if int(entry.get("source_chat_id", chat_id)) != chat_id:
                    raise AvatarUnavailable("avatar_scope_mismatch")
                raw, mime = await load_avatar(catalog, entry)
                # Distinct explicitly pinned photos of one user are legitimate.
                if duplicate_avatar(entry, raw):
                    continue
                source = f"аватар {entry['name']}"
            else:
                raw = entry.pop("data")
                mime = _sniff_image_mime(raw)
                if not mime:
                    raise ValueError("unavailable: " + entry["name"])
                source = entry["name"]
            ref_images.append((raw, mime))
            slots.append(slot_n)
            ref_sources.append(source)
            ref_entries.append(entry)
            ref_labels.append(f"Reference image #{slot_n} ({source})")
            gen_ref_labels.append(ref_labels[-1])
        gaps = _reference_gaps(slot_n, slots, edit_mode)
        gaps_en = _reference_gaps_en(slot_n, slots, reindexed=True)
        if gaps:
            pre_ref_context.insert(0, gaps)

        unresolved: list[str] = []
        reasons: dict[str, str] = {}
        names = list(dict.fromkeys(str(p).strip() for p in (participant_names or []) if str(p).strip()))
        for pn in (["sender"] if include_sender_avatar else []) + names:
            who = ((user_id, user_name, "") if pn == "sender" else
                   await self._resolve_participant_across_chats(client, participant_chat_id or chat_id, pn, () if participant_chat_id else allowed_chat_ids))
            if not who:
                unresolved.append(pn)
                reasons[pn] = "not_found_in_chat"
                continue
            uid, name, username = who
            if uid in seen:
                continue
            seen.add(uid)
            if uid not in uids:
                uids.append(uid)
            entry = dict(kind="avatar", user_id=uid, name=name, username=username)
            av = await self._fetch_avatar(client, uid, catalog=catalog, entry=entry)
            if not av:
                unresolved.append(name or pn)
                # The catalog names a flood wait or a forgotten person itself; its bare "unavailable" means Telegram returned no photo.
                why = str(entry.get("reason") or "unavailable")
                reasons[name or pn] = "no_profile_photo" if why == "unavailable" else why
                continue
            # Participant identities remain distinct even with matching profile
            # pictures. Only coalesce aliases of explicit inputs across paths.
            if entry.get("photo_id") in photos or (digests and sha256(av[0]).hexdigest() in digests):
                continue
            slot_n += 1
            ref_images.append(av)
            ref_entries.append(entry)
            slots.append(slot_n)
            ref_sources.append(f"аватар {name}")
            ref_labels.append(f"Reference image #{slot_n} is the Telegram avatar of {name}.")
            gen_ref_labels.append(f"Image #{slot_n}: character appearance reference for {name}")
        for entry, slot in zip(ref_entries, slots):
            entry["slot"] = slot
        loaded = [e["name"] for e in ref_entries if e["kind"] == "avatar"]
        pre_ref_context.extend(f"Аватар участника чата «{nm}» (реально загружен)" for nm in loaded)
        pre_ref_context.extend(f"Аватар недоступен: {nm} ({reasons[nm]})" for nm in unresolved)
        if gaps:
            ref_sources.append(gaps)
        return _ArtRefs(ref_images, ref_labels, gen_ref_labels, ref_entries, slots, ref_sources, pre_ref_context,
                        gaps, gaps_en, loaded, unresolved, uids, names, reasons, requested_count=slot_n)
