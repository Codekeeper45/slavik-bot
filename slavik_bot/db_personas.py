"""Database layer: DbPersonas."""
from __future__ import annotations

from .db_base import Any, Optional, time
from .db_core import DbCore


class DbPersonas(DbCore):
    # ---- Personas ----
    async def upsert_persona(
        self,
        pid: str,
        name: str,
        description: str,
        system_prompt: str,
        burst_enabled: int = 1,
        max_burst: int = 3,
        temperature: float = 0.85,
        is_default: int = 0,
        voice_id: str = "",
        tts_provider: str = "",
        *,
        overwrite_voice: bool = False,
    ) -> None:
        voice_sql = (
            "voice_id=excluded.voice_id, tts_provider=excluded.tts_provider,"
            if overwrite_voice
            else (
                "voice_id=CASE WHEN excluded.voice_id != '' THEN excluded.voice_id ELSE personas.voice_id END,\n"
                "                tts_provider=CASE WHEN excluded.tts_provider != '' THEN excluded.tts_provider ELSE personas.tts_provider END,"
            )
        )
        async with self._write_lock:
            await self.conn.execute(
                f"""
                INSERT INTO personas(id, name, description, system_prompt, burst_enabled, max_burst, temperature, is_default, voice_id, tts_provider, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name, description=excluded.description, system_prompt=excluded.system_prompt,
                    burst_enabled=excluded.burst_enabled, max_burst=excluded.max_burst,
                    temperature=excluded.temperature, is_default=excluded.is_default,
                    {voice_sql}
                    updated_at=excluded.updated_at
                """,
                (pid, name, description, system_prompt, burst_enabled, max_burst, temperature, is_default, voice_id or "", tts_provider or "", time.time()),
            )
            await self.conn.commit()

    async def get_persona(self, pid: str) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM personas WHERE id = ?", (pid,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def list_personas(self) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM personas ORDER BY is_default DESC, name ASC")
        return [dict(r) for r in await cur.fetchall()]

    # ---- Audit & Diagnostics ----
    async def log_audit(
        self,
        kind: str,
        chat_id: int = 0,
        user_id: int = 0,
        model: str = "",
        prompt_tokens: int = 0,
        cached_tokens: int = 0,
        completion_tokens: int = 0,
        latency_ms: int = 0,
        summary: str = "",
        error: str = "",
    ) -> None:
        if chat_id > 0:
            summary, error = "", "error" if error else ""
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO audit_log(ts, chat_id, user_id, kind, model, prompt_tokens, cached_tokens, completion_tokens, latency_ms, summary, error)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(), chat_id, user_id, kind, model,
                    prompt_tokens, cached_tokens, completion_tokens, latency_ms,
                    summary[:400], error[:400],
                ),
            )
            await self.conn.execute(
                "DELETE FROM audit_log WHERE id NOT IN (SELECT id FROM audit_log ORDER BY id DESC LIMIT 1000)"
            )
            await self.conn.commit()

    async def get_audit_log(self, limit: int = 60) -> list[dict[str, Any]]:
        cur = await self.bg_ro_conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in await cur.fetchall()]

    async def get_stats_summary(self) -> dict[str, Any]:
        now = time.time()
        day_ago = now - 86400
        cur1 = await self.bg_ro_conn.execute(
            "SELECT count(*) as cnt, COALESCE(sum(prompt_tokens),0) as pt, COALESCE(sum(cached_tokens),0) as cat, "
            "COALESCE(sum(completion_tokens),0) as ct, COALESCE(avg(latency_ms),0) as avg_ms "
            "FROM audit_log WHERE ts >= ? AND kind = 'chat_reply'",
            (day_ago,),
        )
        r1 = dict(await cur1.fetchone())
        pt = int(r1["pt"] or 0)
        cat = int(r1["cat"] or 0)
        cache_hit_pct = round((cat / pt) * 100, 1) if pt > 0 else 0.0

        cur2 = await self.bg_ro_conn.execute("SELECT count(*) as c FROM chats WHERE enabled = 1")
        enabled_chats = (await cur2.fetchone())["c"]
        try:
            cur3 = await self.bg_ro_conn.execute(
                "SELECT count(*) as c FROM memory_items WHERE status IN ('active', 'cooling') AND superseded_by_id IS NULL"
            )
            mem_cnt = int((await cur3.fetchone())["c"])
        except Exception:
            mem_cnt = 0
        cur4 = await self.bg_ro_conn.execute("SELECT count(*) as c FROM stickers WHERE approved = 1")
        stickers_cnt = (await cur4.fetchone())["c"]
        cur5 = await self.bg_ro_conn.execute("SELECT count(*) as c FROM lore")
        lore_cnt = (await cur5.fetchone())["c"]
        cur5b = await self.bg_ro_conn.execute("SELECT count(*) as c FROM media_vault")
        mv_cnt = (await cur5b.fetchone())["c"]

        # Breakdown by model in last 24h
        cur6 = await self.bg_ro_conn.execute(
            "SELECT model, count(*) as calls, COALESCE(sum(prompt_tokens),0) as pt, COALESCE(sum(cached_tokens),0) as cat, "
            "COALESCE(sum(completion_tokens),0) as ct, COALESCE(avg(latency_ms),0) as avg_ms "
            "FROM audit_log WHERE ts >= ? AND model != '' GROUP BY model ORDER BY calls DESC",
            (day_ago,),
        )
        by_model = [dict(r) for r in await cur6.fetchall()]
        db_size_mb = round(self.path.stat().st_size / (1024 * 1024), 2) if self.path.exists() else 0.0

        return {
            "replies_24h": r1["cnt"],
            "prompt_tokens_24h": pt,
            "cached_tokens_24h": cat,
            "cache_hit_pct": cache_hit_pct,
            "completion_tokens_24h": int(r1["ct"] or 0),
            "avg_latency_ms_24h": int(r1["avg_ms"] or 0),
            "enabled_chats": enabled_chats,
            "memory_items_count": mem_cnt,
            "stickers_count": stickers_cnt,
            "lore_count": lore_cnt,
            "media_vault_count": mv_cnt,
            "db_size_mb": db_size_mb,
            "by_model": by_model,
        }

    # ---- v3: Media Safety Persistent Cache (SHA-256 + Perceptual dHash) ----
    async def get_media_safety_cache(
        self, sha256: str, *, dhash: str = "", max_hamming: int = 4
    ) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM media_safety_cache WHERE sha256 = ?", (sha256,))
        row = await cur.fetchone()
        if row:
            r = dict(row)
            r["safe"] = bool(r["safe"])
            return r
        if dhash and len(dhash) == 16:
            cur2 = await self.ro_conn.execute("SELECT * FROM media_safety_cache WHERE dhash = ? LIMIT 1", (dhash,))
            row2 = await cur2.fetchone()
            if row2:
                r = dict(row2)
                r["safe"] = bool(r["safe"])
                return r
            # Near-duplicate perceptual match (Hamming <= max_hamming) over recent 1000 cached items
            cur3 = await self.ro_conn.execute(
                "SELECT * FROM media_safety_cache WHERE length(dhash) = 16 ORDER BY updated_at DESC LIMIT 1000"
            )
            try:
                dh_int = int(dhash, 16)
                for rr in await cur3.fetchall():
                    if (dh_int ^ int(rr["dhash"], 16)).bit_count() <= max_hamming:
                        r = dict(rr)
                        r["safe"] = bool(r["safe"])
                        return r
            except ValueError:
                pass
        return None

    async def save_media_safety_cache(
        self,
        *,
        sha256: str,
        dhash: str,
        safe: bool,
        category: str,
        score: float,
        model: str,
        reason: str,
        frames_checked: int = 1,
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """
                INSERT INTO media_safety_cache(sha256, dhash, safe, category, score, model, reason, frames_checked, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(sha256) DO UPDATE SET
                    dhash=excluded.dhash, safe=excluded.safe, category=excluded.category,
                    score=excluded.score, model=excluded.model, reason=excluded.reason,
                    frames_checked=excluded.frames_checked, updated_at=excluded.updated_at
                """,
                (sha256, dhash or "", 1 if safe else 0, category[:60], float(score), model[:80], reason[:240], int(frames_checked), time.time()),
            )
            await self.conn.commit()
