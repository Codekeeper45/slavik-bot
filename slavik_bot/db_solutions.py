"""Database layer: DbSolutions."""
from __future__ import annotations

from .db_base import Any, Optional, re, time
from .db_lore import DbLore


class DbSolutions(DbLore):
    # ---- Solution Cards (non-obvious verified workarounds & decay/debunk) ----
    async def upsert_solution_card(
        self,
        *,
        slug: str,
        scope: str,
        problem_signature: str,
        non_obvious_fix: str,
        why_it_works: str = "",
        gotchas: str = "",
        tags: str = "",
        source_kind: str = "chat_proven",
        source_ref: str = "",
        status: str = "active",
        outdated_reason: str = "",
        confirmations: int = 1,
    ) -> int:
        now = time.time()
        sl = re.sub(r"[^a-z0-9_:-]+", "_", str(slug or "").strip().lower())[:100]
        if not sl:
            sl = f"sol_{int(now)}_{abs(hash(problem_signature)) % 100000}"
        sc = str(scope or "global").strip()[:64]
        async with self._write_lock:
            cur = await self.conn.execute("SELECT id, confirmations FROM solution_cards WHERE slug = ?", (sl,))
            row = await cur.fetchone()
            if row:
                new_conf = max(int(row["confirmations"] or 1), int(confirmations or 1))
                await self.conn.execute(
                    """UPDATE solution_cards
                       SET scope=?, problem_signature=?, non_obvious_fix=?, why_it_works=?, gotchas=?,
                           tags=?, source_kind=?, source_ref=?, status=?, outdated_reason=?,
                           confirmations=?, verified_at=?, updated_at=?
                       WHERE id=?""",
                    (
                        sc, str(problem_signature)[:280], str(non_obvious_fix)[:900],
                        str(why_it_works or "")[:360], str(gotchas or "")[:360],
                        str(tags or "")[:300], str(source_kind or "chat_proven")[:32],
                        str(source_ref or "")[:240], str(status or "active")[:24],
                        str(outdated_reason or "")[:300], new_conf, now, now, int(row["id"]),
                    ),
                )
                await self.conn.commit()
                return int(row["id"])
            cur2 = await self.conn.execute(
                """INSERT INTO solution_cards(
                       slug, scope, problem_signature, non_obvious_fix, why_it_works, gotchas,
                       tags, source_kind, source_ref, status, outdated_reason, confirmations,
                       created_at, verified_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    sl, sc, str(problem_signature)[:280], str(non_obvious_fix)[:900],
                    str(why_it_works or "")[:360], str(gotchas or "")[:360],
                    str(tags or "")[:300], str(source_kind or "chat_proven")[:32],
                    str(source_ref or "")[:240], str(status or "active")[:24],
                    str(outdated_reason or "")[:300], max(1, int(confirmations or 1)),
                    now, now, now,
                ),
            )
            await self.conn.commit()
            return int(cur2.lastrowid or 0)

    async def mark_solution_card_outdated(
        self, slug_or_id: str | int, reason: str, *, chat_id: Optional[int] = None
    ) -> bool:
        now = time.time()
        async with self._write_lock:
            if isinstance(slug_or_id, int) or str(slug_or_id).isdigit():
                if chat_id is not None:
                    cur = await self.conn.execute(
                        "UPDATE solution_cards SET status='outdated', outdated_reason=?, updated_at=? WHERE id=? AND scope IN ('global', ?)",
                        (str(reason or "")[:300], now, int(slug_or_id), f"chat_{int(chat_id)}"),
                    )
                else:
                    cur = await self.conn.execute(
                        "UPDATE solution_cards SET status='outdated', outdated_reason=?, updated_at=? WHERE id=?",
                        (str(reason or "")[:300], now, int(slug_or_id)),
                    )
            else:
                cur = await self.conn.execute(
                    "UPDATE solution_cards SET status='outdated', outdated_reason=?, updated_at=? WHERE slug=?",
                    (str(reason or "")[:300], now, str(slug_or_id).strip()),
                )
            await self.conn.commit()
            return int(cur.rowcount or 0) > 0

    async def confirm_solution_card(self, card_id: int) -> bool:
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute(
                "UPDATE solution_cards SET confirmations = confirmations + 1, status='active', verified_at=?, updated_at=? WHERE id=?",
                (now, now, int(card_id)),
            )
            await self.conn.commit()
            return int(cur.rowcount or 0) > 0

    async def list_solution_cards(
        self, *, chat_id: Optional[int] = None, include_outdated: bool = True, limit: int = 50
    ) -> list[dict[str, Any]]:
        lim = max(1, min(200, int(limit or 50)))
        clauses: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            clauses.append("scope IN ('global', ?)")
            params.append(f"chat_{int(chat_id)}")
        if not include_outdated:
            clauses.append("status = 'active'")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        cur = await self.ro_conn.execute(
            f"SELECT * FROM solution_cards{where} ORDER BY CASE WHEN scope='global' THEN 1 ELSE 0 END, confirmations DESC, updated_at DESC LIMIT ?",
            (*params, lim),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def search_solution_cards(
        self,
        text: str,
        *,
        chat_id: Optional[int] = None,
        limit: int = 4,
        include_outdated: bool = True,
    ) -> list[dict[str, Any]]:
        """Word/stem-scored scoped lookup over `solution_cards` (chat-local boosted over global, zero cross-chat leaks)."""
        from .solution_kb import card_terms
        query = card_terms(text)
        if not query:
            return []
        groups = [{w} | self._lore_key_variants(w) for w in query]

        rows = await self.list_solution_cards(chat_id=chat_id, include_outdated=include_outdated, limit=200)
        scored: list[tuple[float, dict[str, Any]]] = []
        local_scope = f"chat_{int(chat_id)}" if chat_id is not None else ""
        for r in rows:
            blob_tags = f"{r.get('problem_signature','')} {r.get('tags','')}".lower().replace("ё", "е")
            blob_body = f"{r.get('non_obvious_fix','')} {r.get('why_it_works','')} {r.get('gotchas','')}".lower().replace("ё", "е")
            tag_tokens = set(re.findall(r"[a-zа-я0-9]{2,}", blob_tags))
            body_tokens = set(re.findall(r"[a-zа-я0-9]{2,}", blob_body))
            tag_stems = set(tag_tokens)
            for t in tag_tokens:
                if len(t) >= 4:
                    tag_stems.update(self._lore_key_variants(t))
            body_stems = set(body_tokens)
            for t in body_tokens:
                if len(t) >= 4:
                    body_stems.update(self._lore_key_variants(t))
            hits_tag = sum(bool(g & tag_stems) for g in groups)
            hits_body = sum(bool(g & body_stems) for g in groups if not g & tag_stems)
            if not hits_tag or hits_tag + hits_body < 2:
                continue
            score = hits_tag * 3.0 + hits_body * 1.1
            if local_scope and r.get("scope") == local_scope:
                score += 2.5
            score += min(2.0, 0.3 * float(r.get("confirmations") or 1))
            if r.get("status") == "outdated":
                score *= 0.85  # Still surface outdated cards with warning when problem strongly matches!
            scored.append((score, r))
        scored.sort(key=lambda kv: -kv[0])
        return [r for s, r in scored[:max(1, int(limit or 4))] if s >= 3.0]
