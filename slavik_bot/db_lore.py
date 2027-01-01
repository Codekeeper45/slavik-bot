"""Database layer: DbLore."""
from __future__ import annotations

from .db_base import Any, Optional, _norm_text, asyncio, json, re, time
from .db_core import DbCore


class DbLore(DbCore):
    # ---- Lore / Fandom ----
    async def upsert_lore(
        self, slug: str, title: str, aliases: str, content: str, image_path: str = "", scope: str = "global"
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO lore(slug, title, aliases, content, image_path, scope, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    title=excluded.title, aliases=excluded.aliases, content=excluded.content,
                    image_path=CASE WHEN excluded.image_path != '' THEN excluded.image_path ELSE lore.image_path END,
                    scope=excluded.scope, updated_at=excluded.updated_at
                """,
                (slug, title, aliases, content, image_path, scope, time.time()),
            )
            await self.conn.commit()
            self._lore_cache_ver += 1
            self._lore_cache = None

    async def list_lore(self, *, raw: bool = False) -> list[dict[str, Any]]:
        if self._lore_cache is None:
            async with self._lore_load_lock:
                while self._lore_cache is None:
                    version = self._lore_cache_ver
                    async with self.ro_conn.execute("SELECT * FROM lore ORDER BY title ASC") as cur:
                        rows = await cur.fetchall()
                    if version == self._lore_cache_ver:
                        self._lore_cache = [dict(r) for r in rows]
        rows = [dict(r) for r in self._lore_cache]
        if not raw and self.v35_mode != "off":
            from .persona import project_self_lore
            return project_self_lore(rows)
        return rows

    async def list_lore_for_chat(self, chat_id: int) -> list[dict[str, Any]]:
        """Strictly chat-scoped lore list (global + this chat only; never leaks DM or other groups)."""
        rows = await self.list_lore()
        return [r for r in rows if self._lore_visible(r, int(chat_id))]

    async def delete_lore(self, slug: str) -> None:
        async with self._write_lock:
            await self.conn.execute("DELETE FROM lore WHERE slug = ?", (slug,))
            await self.conn.commit()
            self._lore_cache_ver += 1
            self._lore_cache = None

    async def get_lore(self, slug: str, *, raw: bool = False) -> Optional[dict[str, Any]]:
        if not raw and self.v35_mode != "off" and slug.startswith("self_"):
            return next((r for r in await self.list_lore() if r["slug"] == slug), None)
        cur = await self.ro_conn.execute("SELECT * FROM lore WHERE slug = ?", (slug,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def find_lore_by_title(self, title: str, scope: str) -> Optional[dict[str, Any]]:
        """Same-title note in the same scope -> update instead of piling up duplicates."""
        want = _norm_text(title)
        if not want:
            return None
        cur = await self.ro_conn.execute("SELECT * FROM lore WHERE scope = ?", (scope,))
        for r in await cur.fetchall():
            if _norm_text(r["title"]) == want:
                return dict(r)
        return None

    @staticmethod
    def _lore_visible(row: dict[str, Any], chat_id: Optional[int]) -> bool:
        if chat_id is None:
            return True
        scope = (row.get("scope") or "global").strip()
        return scope in ("global", "", f"chat_{chat_id}")

    @staticmethod
    def _lore_key_variants(key: str) -> set[str]:
        """Generate normalized + Russian case-stemmed forms for a lore key (e.g. 'мита' -> {'мита', 'мит'}, 'еда' -> {'еда', 'ед'})."""
        k = (key or "").strip().lower().replace("ё", "е")
        if len(k) < 3:
            return set()
        out = {k}
        if " " not in k:
            if len(k) >= 4:
                for suf in ("ами", "ями", "ого", "его", "ому", "ему", "ов", "ев", "ей", "ом", "ем", "ой", "ам", "ям", "ах", "ях", "ую", "юю", "а", "я", "у", "ю", "е", "и", "ы"):
                    if k.endswith(suf) and len(k) - len(suf) >= 3:
                        out.add(k[: -len(suf)])
                        break
                # Strip trailing digits on game/version acronyms (e.g. rdr2 -> rdr)
                m_dig = re.match(r"^([a-zа-я]{3,})\d+$", k)
                if m_dig:
                    out.add(m_dig.group(1))
            elif len(k) == 3 and k[-1] in ("а", "я", "у", "ю", "е", "и", "ы"):
                # 3-char Russian nouns like «еда»/«еду»/«еде» share 2-char stem «ед» (whole-word only, never substring!)
                out.add(k[:-1])
        return out

    async def search_lore(
        self,
        text: str,
        limit: int = 6,
        chat_id: Optional[int] = None,
        kind: str = "all",
        *,
        focus_text: str = "",
        cooldown_slugs: Optional[set[str]] = None,
        all_rows: Optional[list[dict[str, Any]]] = None,
        raw: bool = False,
    ) -> list[dict[str, Any]]:
        """Scored keyword + Russian-stemmed lore match (trigger-weighted, word-bounded, optional cooldown).

        Supports 2-char domain acronyms (`nw`, `fw`, `7d`, `1m`, `3m`, `nb`, `ai`, `ии`, `рп`, `ау`) via exact
        whole-word matching while ignoring trivial 2-char stopwords, and boosts chat-local lore over global lore.
        kind: "all" | "community" (everything except Slavik's own `self_*` entries) | "self" (only those)."""
        rows = all_rows if all_rows is not None and not raw else await self.list_lore(raw=raw)
        if not rows:
            return []
        if len(rows) >= 24:
            return await asyncio.to_thread(
                self._score_lore_rows_sync,
                rows,
                text,
                limit,
                chat_id,
                kind,
                focus_text,
                cooldown_slugs,
            )
        return self._score_lore_rows_sync(rows, text, limit, chat_id, kind, focus_text, cooldown_slugs)

    @classmethod
    def _score_lore_rows_sync(
        cls,
        all_rows: list[dict[str, Any]],
        text: str,
        limit: int,
        chat_id: Optional[int],
        kind: str,
        focus_text: str,
        cooldown_slugs: Optional[set[str]],
    ) -> list[dict[str, Any]]:
        _STOP_2 = frozenset({
            "на", "по", "из", "от", "до", "за", "но", "да", "не", "ни", "ли", "же", "бы",
            "то", "ну", "ты", "вы", "мы", "он", "ее", "их", "им", "ей", "во", "ко", "со",
            "об", "аж", "уж", "ох", "ах", "эх", "ха", "хе", "хи", "ок", "че", "чо", "шо",
            "ok", "in", "on", "at", "to", "of", "or", "is", "it", "be", "as", "by", "an",
            "if", "no", "so", "up", "we", "he", "me", "my", "do", "go", "hi", "ya", "ha",
        })
        low = (text or "").lower().replace("ё", "е")
        focus_low = (focus_text or "").lower().replace("ё", "е")
        raw_words = [w for w in re.findall(r"[a-zа-я0-9]{2,}", low) if len(w) >= 3 or w not in _STOP_2]
        words = set(raw_words)
        focus_words = (
            {w for w in re.findall(r"[a-zа-я0-9]{2,}", focus_low) if len(w) >= 3 or w not in _STOP_2}
            if focus_low
            else set()
        )

        def _stems_of(ws: set[str]) -> set[str]:
            st: set[str] = set(ws)
            for w in ws:
                if len(w) >= 3:
                    st.update(cls._lore_key_variants(w))
            return st

        word_stems = _stems_of(words)
        focus_stems = _stems_of(focus_words) if focus_words else set()
        raw_tokens_stems = [
            (cls._lore_key_variants(w) | {w}) if len(w) >= 3 else {w}
            for w in raw_words
        ]
        cd = cooldown_slugs or set()

        def _phrase_matches(phrase: str, hay: str) -> bool:
            # Strict word-boundary check so «раньше ты» never matches «раньше тыкву»
            if re.search(rf"(?<![a-zа-я0-9]){re.escape(phrase)}(?![a-zа-я0-9])", hay):
                return True
            # Inflected multi-word phrase match (e.g. «пицца с ананасами» matches «пиццу с ананасами»)
            p_toks = [t for t in re.findall(r"[a-zа-я0-9]+", phrase) if len(t) >= 3]
            if len(p_toks) >= 2 and len(raw_tokens_stems) >= len(p_toks):
                p_vars = [cls._lore_key_variants(pt) | {pt} for pt in p_toks]
                for i in range(len(raw_tokens_stems)):
                    if not (p_vars[0] & raw_tokens_stems[i]):
                        continue
                    # Allow up to 1 short preposition between content words (e.g. «с», «в», «на»)
                    matched_seq = True
                    cur = i
                    for pv in p_vars[1:]:
                        found_next = False
                        for step in (1, 2):
                            if cur + step < len(raw_tokens_stems) and (pv & raw_tokens_stems[cur + step]):
                                cur += step
                                found_next = True
                                break
                        if not found_next:
                            matched_seq = False
                            break
                    if matched_seq:
                        return True
            return False

        local_scope = f"chat_{int(chat_id)}" if chat_id is not None else ""
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in all_rows:
            if not cls._lore_visible(r, chat_id):
                continue
            slug = str(r["slug"] or "")
            if slug in cd:
                continue
            is_self = slug.startswith("self_")
            if (kind == "self" and not is_self) or (kind == "community" and is_self):
                continue
            raw_keys = [slug.lower(), str(r["title"] or "").lower()] + [
                a.strip().lower() for a in (r["aliases"] or "").split(",") if a.strip()
            ]
            score = 0.0
            for rk in raw_keys:
                kn = rk.replace("ё", "е").strip()
                if len(kn) < 2 or (len(kn) == 2 and kn in _STOP_2):
                    continue
                if " " in kn or not re.fullmatch(r"[a-zа-я0-9]+", kn):
                    if focus_low and _phrase_matches(kn, focus_low):
                        score += 6.0
                    elif _phrase_matches(kn, low):
                        score += 3.5
                    continue
                if len(kn) == 2:
                    # Exact whole-word acronym match only (never stemmed or substring!)
                    if focus_words and kn in focus_words:
                        score += 4.0
                    elif kn in words:
                        score += 1.8
                    continue
                kvars = cls._lore_key_variants(kn)
                in_focus = bool(focus_words and (kn in focus_words or (kvars & focus_stems)))
                in_all = (kn in words) or bool(kvars & word_stems)
                if in_focus:
                    score += 4.0 if kn in focus_words else 3.0
                elif in_all:
                    score += 1.8 if kn in words else 1.2
            if score > 0.0:
                if slug.startswith("self_note_"):
                    score += 1.5  # Evolved personal opinions rank slightly above static seed on the same topic
                if local_scope and str(r.get("scope") or "").strip() == local_scope:
                    score += 2.2  # Chat-specific domain/catalog lore outranks generic global entries on match
                scored.append((score, r))
        scored.sort(key=lambda x: (-x[0], str(x[1].get("title") or "")))
        return [r for _, r in scored[:limit]]

    async def get_top_liked_bot_replies(self, chat_id: int, limit: int = 5, days: int = 21) -> list[dict[str, Any]]:
        """Phase 5 feedback loop («что зашло»): retrieve Slavik's best-received replies in this chat."""
        cutoff = time.time() - max(1, int(days)) * 86400.0
        positive_emojis = {"🔥", "😂", "🤣", "❤", "❤️", "👏", "🤝", "⚡", "🤩", "💯", "👍", "😁", "💀", "😆", "🗿"}
        cur = await self.ro_conn.execute(
            """SELECT msg_id, text, reactions_json, ts FROM messages
               WHERE chat_id = ? AND +is_bot = 1 AND +ts >= ? AND reactions_json != ''
                 AND length(trim(COALESCE(text, ''))) BETWEEN 8 AND 260
               ORDER BY +ts DESC LIMIT 160""",  # `+`: the index of reacted messages is the shortest
            (int(chat_id), cutoff),
        )
        scored: list[tuple[float, dict[str, Any]]] = []
        for r in await cur.fetchall():
            txt = str(r["text"] or "").strip()
            if not txt or txt.startswith(("📎", "Лимит на сегодня", "Притормози немного")):
                continue
            try:
                rx = json.loads(r["reactions_json"] or "{}")
            except Exception:
                rx = {}
            pos = 0
            neg = 0
            if isinstance(rx, dict):
                counts_map = rx.get("counts") if isinstance(rx.get("counts"), dict) else rx
                for em, val in counts_map.items():
                    if str(em) in ("peers", "updated_at"):
                        continue
                    cnt = int(val) if isinstance(val, int) else (len(val) if isinstance(val, list) else 1)
                    if str(em) in positive_emojis:
                        pos += max(1, cnt)
                    elif str(em) in {"👎", "💩", "🤮", "🖕"}:
                        neg += max(1, cnt)
            elif isinstance(rx, list):
                for item in rx:
                    if isinstance(item, dict):
                        em = str(item.get("emoji") or "")
                        cnt = int(item.get("count") or 1)
                        if em in positive_emojis:
                            pos += max(1, cnt)
                        elif em in {"👎", "💩", "🤮", "🖕"}:
                            neg += max(1, cnt)
            if pos > neg and pos >= 1:
                recency = 0.5 + 0.5 * max(0.0, min(1.0, (float(r["ts"]) - cutoff) / (days * 86400.0)))
                scored.append((pos * recency, {"msg_id": int(r["msg_id"]), "text": txt, "likes": pos, "pos": pos, "ts": float(r["ts"])}))
        scored.sort(key=lambda x: -x[0])
        return [x[1] for x in scored[:limit]]
