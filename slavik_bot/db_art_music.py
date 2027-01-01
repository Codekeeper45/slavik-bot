"""Database layer: DbArtMusic."""
from __future__ import annotations

from uuid import uuid4

from .db_base import (
    Any,
    Optional,
    Sequence,
    is_bot_generated_media_item,
    is_bot_generated_message,
    json,
    time,
)
from .db_vault import DbVault


class DbArtMusic(DbVault):
    # ---- v9.6.8: Generated Art Metadata & Live Message Reactions ----
    @staticmethod
    def _dumps_bounded_list(items: Sequence[Any], max_chars: int, *, drop_oldest: bool = False) -> str:
        """Serialize a JSON array guaranteeing valid JSON <= max_chars (never slices mid-JSON!)."""
        lst = list(items or [])
        while lst:
            raw = json.dumps(lst, ensure_ascii=False, default=str)
            if len(raw) <= max_chars:
                return raw
            if drop_oldest:
                lst.pop(0)
            else:
                lst.pop()
        return "[]"

    async def art_message_neighbors(self, chat_id, msg_id, thread_id, radius):
        """Adjacent stored replies, including across gaps in Telegram message IDs."""
        params = (chat_id, thread_id, msg_id, radius)
        rows = await self.ro_conn.execute_fetchall(
            """SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND thread_id=? AND msg_id<?
                              ORDER BY msg_id DESC LIMIT ?)
               UNION ALL
               SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND thread_id=? AND msg_id>?
                              ORDER BY msg_id LIMIT ?) ORDER BY msg_id""", params * 2)
        return [dict(r) for r in rows]

    async def save_art_visual_form(self, scope_chat_id: int, subject_id: str, label: str, origin_kind: str,
                                   *, source=None, traits=None, form_id: str = "", status: str = "active") -> str:
        """A new identity variant by default. Updates cannot move a form to another owner."""
        fid = form_id or uuid4().hex
        if hasattr(source, "to_dict"):
            source = source.to_dict()
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute(
                """INSERT INTO art_visual_forms(form_id,scope_chat_id,subject_id,label,origin_kind,
                       source_json,traits_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(form_id) DO UPDATE SET label=excluded.label,origin_kind=excluded.origin_kind,
                       source_json=excluded.source_json,traits_json=excluded.traits_json,status=excluded.status,
                       updated_at=excluded.updated_at
                   WHERE scope_chat_id=excluded.scope_chat_id AND subject_id=excluded.subject_id""",
                (fid, scope_chat_id, str(subject_id), label, origin_kind, json.dumps(source or {}, ensure_ascii=False),
                 json.dumps(traits if traits is not None else [], ensure_ascii=False), status, now, now))
            await self.conn.commit()
            if not cur.rowcount:
                raise ValueError("form_id belongs to a different scope or subject")
        return fid

    async def list_art_visual_forms(self, scope_chat_id, *, subject_ids=None, status="active", limit=50):
        sql, args = "SELECT * FROM art_visual_forms WHERE scope_chat_id=?", [scope_chat_id]
        if subject_ids is not None:
            sql += " AND subject_id IN (SELECT value FROM json_each(?))"
            args.append(json.dumps(list(map(str, subject_ids))))
        if status is not None:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        args.append(-1 if limit is None else max(0, int(limit)))
        return [self._art_json_row(r) for r in await self.ro_conn.execute_fetchall(sql, args)]

    async def archive_art_visual_form(self, form_id: str) -> bool:
        async with self._write_lock:
            cur = await self.conn.execute(
                "UPDATE art_visual_forms SET status='archived',updated_at=? WHERE form_id=? AND status!='archived'",
                (time.time(), form_id))
            await self.conn.commit()
            return bool(cur.rowcount)

    async def save_art_generation(
        self,
        *,
        chat_id: int,
        msg_id: int,
        job_id: str = "",
        kind: str = "photo",
        model: str = "",
        edit_mode: bool = False,
        raw_request: str = "",
        scene_prompt: str = "",
        ref_notes: str = "",
        refs: Optional[Sequence[Any]] = None,
        participants: Optional[Sequence[str]] = None,
        qa_verdict: str = "",
        plan: Optional[dict[str, Any]] = None,
        source_msg_id: int = 0,
        parent_art_msg_id: int = 0,
        chain_spec: Optional[Sequence[str]] = None,
        created_at_origin: float = 0.0,
    ) -> bool:
        if int(msg_id or 0) <= 0:
            return False
        from .flight import is_origin_erased_locked
        eff_source_mid = int(source_msg_id or 0)
        if not eff_source_mid and isinstance(plan, dict):
            raw_ask = str(plan.get("ask_msg_id") or "").strip()
            if raw_ask.lstrip("-").isdigit():
                eff_source_mid = int(raw_ask)
        eff_parent_mid = int(parent_art_msg_id or 0)
        refs_s = json.dumps(list(refs or []), ensure_ascii=False, default=str)
        plan_s = json.dumps(plan or {}, ensure_ascii=False)
        parts_s = json.dumps(list(participants or []), ensure_ascii=False)
        chain_s = json.dumps(list(chain_spec or []), ensure_ascii=False)
        async with self._write_lock:
            if await is_origin_erased_locked(
                self.conn, int(chat_id), [int(msg_id), eff_source_mid], created_at=float(created_at_origin or 0.0)
            ):
                return False
            await self.conn.execute(
                """
                INSERT INTO art_generations(
                    chat_id, msg_id, job_id, kind, model, edit_mode,
                    raw_request, scene_prompt, ref_notes, refs_json,
                    participants_json, qa_verdict, created_at, plan_json,
                    source_msg_id, chain_spec_json, parent_art_msg_id
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                    job_id=excluded.job_id,
                    kind=excluded.kind,
                    model=excluded.model,
                    edit_mode=excluded.edit_mode,
                    raw_request=excluded.raw_request,
                    scene_prompt=excluded.scene_prompt,
                    ref_notes=excluded.ref_notes,
                    refs_json=excluded.refs_json,
                    participants_json=excluded.participants_json,
                    qa_verdict=excluded.qa_verdict,
                    plan_json=excluded.plan_json,
                    source_msg_id=excluded.source_msg_id,
                    chain_spec_json=excluded.chain_spec_json,
                    parent_art_msg_id=CASE WHEN excluded.parent_art_msg_id > 0 THEN excluded.parent_art_msg_id ELSE art_generations.parent_art_msg_id END
                """,
                (
                    int(chat_id),
                    int(msg_id),
                    str(job_id or "")[:64],
                    str(kind or "photo")[:32],
                    str(model or "")[:80],
                    1 if edit_mode else 0,
                    str(raw_request or "")[:12000],
                    str(scene_prompt or "")[:24000],
                    str(ref_notes or "")[:6000],
                    refs_s,
                    parts_s,
                    str(qa_verdict or "")[:1600],
                    time.time(),
                    plan_s,
                    eff_source_mid,
                    chain_s,
                    eff_parent_mid,
                ),
            )
            await self.conn.commit()
            return True

    async def save_art_spec(
        self, *, chat_id: int, spec, job_id: str = "", revision: int | None = None,
        parent_spec_id: str | None = None, source_msg_id: int = 0, delivered_msg_id: int = 0,
        observed=None, created_at_origin: float = 0.0,
    ) -> str | None:
        from .flight import is_origin_erased_locked
        data = dict(spec) if isinstance(spec, dict) else spec.to_dict()
        sid = data.get("spec_id") or uuid4().hex
        job_id = job_id or data.get("job_id") or sid
        revision = revision if revision is not None else data.get("revision", 1)
        parent = parent_spec_id or data.get("parent_spec_id")
        async with self._write_lock:
            if await is_origin_erased_locked(self.conn, chat_id, [source_msg_id, delivered_msg_id],
                                             created_at=created_at_origin):
                return None
            # A retry of the same revision must preserve existing children's links.
            cur = await self.conn.execute(
                "SELECT spec_id FROM art_specs WHERE chat_id=? AND job_id=? AND revision=?",
                (chat_id, job_id, revision))
            old = await cur.fetchone()
            if old:
                sid = old[0]
            data.update(spec_id=sid, job_id=job_id, revision=revision, parent_spec_id=parent)
            await self.conn.execute(
                """INSERT INTO art_specs(spec_id,chat_id,job_id,revision,parent_spec_id,source_msg_id,
                   delivered_msg_id,schema_version,spec_json,observed_json,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(chat_id,job_id,revision) DO UPDATE SET
                   parent_spec_id=excluded.parent_spec_id, source_msg_id=excluded.source_msg_id,
                   delivered_msg_id=excluded.delivered_msg_id, schema_version=excluded.schema_version,
                   spec_json=excluded.spec_json, observed_json=excluded.observed_json""",
                (sid, chat_id, job_id, revision, parent, source_msg_id, delivered_msg_id,
                 data.get("schema_version", 2), json.dumps(data, ensure_ascii=False),
                 json.dumps(observed, ensure_ascii=False), time.time()))
            await self.conn.commit()
            return sid

    @staticmethod
    def _art_json_row(row):
        if row is None:
            return None
        data = dict(row)
        for key in tuple(data):
            if key.endswith("_json"):
                data[key[:-5]] = json.loads(data[key] or "null")
        return data

    async def get_art_spec(self, spec_id: str):
        cur = await self.ro_conn.execute("SELECT * FROM art_specs WHERE spec_id=?", (spec_id,))
        return self._art_json_row(await cur.fetchone())

    async def get_art_spec_by_delivery(self, chat_id: int, delivered_msg_id: int):
        cur = await self.ro_conn.execute(
            """SELECT * FROM art_specs WHERE chat_id=? AND delivered_msg_id=?
               ORDER BY created_at DESC, revision DESC LIMIT 1""", (chat_id, delivered_msg_id))
        return self._art_json_row(await cur.fetchone())

    async def save_art_attempt(
        self, *, chat_id: int, job_id: str, stage: str, status: str, revision: int = 1,
        attempt_id: str = "", requested_model: str = "", actual_model: str = "",
        started_at: float | None = None, finished_at: float | None = None,
        input_manifest=None, result=None, qa_report=None, error_code: str = "", artifact_id: str = "",
        source_msg_id: int = 0, delivered_msg_id: int = 0, created_at_origin: float = 0.0,
    ) -> str | None:
        from .flight import is_origin_erased_locked
        aid = attempt_id or uuid4().hex
        async with self._write_lock:
            if await is_origin_erased_locked(self.conn, chat_id, [source_msg_id, delivered_msg_id],
                                             created_at=created_at_origin):
                return None
            await self.conn.execute(
                """INSERT INTO art_attempts(attempt_id,chat_id,job_id,revision,stage,requested_model,
                   actual_model,status,started_at,finished_at,input_manifest_json,result_json,
                   qa_report_json,error_code,artifact_id,source_msg_id,delivered_msg_id)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(attempt_id) DO NOTHING""",
                (aid, chat_id, job_id, revision, stage, requested_model, actual_model, status,
                 started_at if started_at is not None else time.time(), finished_at,
                 json.dumps(input_manifest, ensure_ascii=False), json.dumps(result, ensure_ascii=False),
                 json.dumps(qa_report, ensure_ascii=False), error_code, artifact_id, source_msg_id, delivered_msg_id))
            await self.conn.commit()
            return aid

    async def list_art_attempts(self, chat_id: int, job_id: str, *, revision: int | None = None):
        cur = await self.ro_conn.execute(
            """SELECT * FROM art_attempts WHERE chat_id=? AND job_id=? AND (? IS NULL OR revision=?)
               ORDER BY started_at, rowid""", (chat_id, job_id, revision, revision))
        return [self._art_json_row(row) for row in await cur.fetchall()]

    async def upsert_art_job_state(
        self,
        *,
        chat_id: int,
        job_id: str,
        stage: str,
        revision: int = 1,
        execution_key: str = "",
        spec_id: str | None = None,
        artifact_id: str | None = None,
        delivery_key: str | None = None,
        delivered_msg_id: int | None = None,
        quota_state: str | None = None,
    ) -> None:
        ekey = execution_key or f"{int(chat_id)}:{job_id}:{int(revision)}"
        async with self._write_lock:
            await self.conn.execute(
                """INSERT INTO art_job_state(job_id, chat_id, revision, execution_key, stage, spec_id,
                   artifact_id, delivery_key, delivered_msg_id, quota_state, updated_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(chat_id, job_id, revision) DO UPDATE SET
                   stage=excluded.stage,
                   spec_id=COALESCE(excluded.spec_id, art_job_state.spec_id),
                   artifact_id=COALESCE(excluded.artifact_id, art_job_state.artifact_id),
                   delivery_key=COALESCE(excluded.delivery_key, art_job_state.delivery_key),
                   delivered_msg_id=COALESCE(excluded.delivered_msg_id, art_job_state.delivered_msg_id),
                   quota_state=COALESCE(excluded.quota_state, art_job_state.quota_state),
                   updated_at=excluded.updated_at""",
                (
                    str(job_id), int(chat_id), int(revision), str(ekey), str(stage),
                    spec_id, artifact_id, delivery_key,
                    int(delivered_msg_id) if delivered_msg_id else None,
                    quota_state, time.time(),
                ),
            )
            await self.conn.commit()

    async def get_art_job_state(self, chat_id: int, job_id: str, *, revision: int | None = None) -> dict[str, Any] | None:
        if revision is not None:
            cur = await self.ro_conn.execute(
                "SELECT * FROM art_job_state WHERE chat_id=? AND job_id=? AND revision=?",
                (int(chat_id), str(job_id), int(revision)),
            )
        else:
            cur = await self.ro_conn.execute(
                "SELECT * FROM art_job_state WHERE chat_id=? AND job_id=? ORDER BY revision DESC, updated_at DESC LIMIT 1",
                (int(chat_id), str(job_id)),
            )
        row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def list_active_art_job_states(self, chat_id: int, *, limit: int = 20) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            """SELECT * FROM art_job_state WHERE chat_id=?
               AND stage NOT IN ('delivered', 'settled', 'failed', 'cancelled')
               ORDER BY updated_at DESC LIMIT ?""",
            (int(chat_id), int(limit)),
        )
        return [dict(r) for r in await cur.fetchall()]

    async def upsert_art_series_page(
        self,
        *,
        series_id: str,
        chat_id: int,
        page_index: int,
        status: str,
        revision: int = 1,
        spec_id: str | None = None,
        artifact_id: str | None = None,
        delivered_msg_id: int | None = None,
    ) -> None:
        async with self._write_lock:
            await self.conn.execute(
                """INSERT INTO art_series_pages(series_id, chat_id, page_index, revision, spec_id,
                   status, artifact_id, delivered_msg_id, updated_at)
                   VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(series_id, page_index, revision) DO UPDATE SET
                   spec_id=COALESCE(excluded.spec_id, art_series_pages.spec_id),
                   status=excluded.status,
                   artifact_id=COALESCE(excluded.artifact_id, art_series_pages.artifact_id),
                   delivered_msg_id=COALESCE(excluded.delivered_msg_id, art_series_pages.delivered_msg_id),
                   updated_at=excluded.updated_at""",
                (
                    str(series_id), int(chat_id), int(page_index), int(revision),
                    spec_id, str(status), artifact_id,
                    int(delivered_msg_id) if delivered_msg_id else None,
                    time.time(),
                ),
            )
            await self.conn.commit()

    async def list_art_series_pages(self, series_id: str) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM art_series_pages WHERE series_id=? ORDER BY page_index ASC, revision DESC",
            (str(series_id),),
        )
        return [dict(r) for r in await cur.fetchall()]

    def _hydrate_art_gen(self, row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            d["refs"] = json.loads(d.get("refs_json") or "[]")
        except Exception:
            d["refs"] = []
        try:
            d["participants"] = json.loads(d.get("participants_json") or "[]")
        except Exception:
            d["participants"] = []
        d["edit_mode"] = bool(d.get("edit_mode"))
        try:
            plan_d = json.loads(d.get("plan_json") or "{}")
            d["plan"] = plan_d if isinstance(plan_d, dict) else {}
        except Exception:
            d["plan"] = {}
        try:
            cs = json.loads(d.get("chain_spec_json") or "[]")
            d["chain_spec"] = cs if isinstance(cs, list) else []
        except Exception:
            d["chain_spec"] = []
        return d

    async def get_art_generation(self, chat_id: int, msg_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM art_generations WHERE chat_id = ? AND msg_id = ?",
            (int(chat_id), int(msg_id)),
        )
        row = await cur.fetchone()
        return self._hydrate_art_gen(row) if row else None

    async def list_recent_art_generations(self, chat_id: int, limit: int = 4) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM art_generations WHERE chat_id = ? ORDER BY msg_id DESC LIMIT ?",
            (int(chat_id), max(1, min(40, int(limit or 4)))),
        )
        rows = [self._hydrate_art_gen(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    # ---- v29.5: Google Lyria 4 Music Studio Tracks & Multi-Turn Chains ----
    @staticmethod
    def _hydrate_music_track(row: Any) -> dict[str, Any]:
        d = dict(row)
        try:
            msgs = json.loads(d.get("messages_json") or "[]")
            d["messages"] = msgs if isinstance(msgs, list) else []
        except Exception:
            d["messages"] = []
        return d

    async def save_music_track(
        self,
        *,
        chat_id: int,
        msg_id: int = 0,
        user_id: int = 0,
        parent_track_id: int = 0,
        turn_number: int = 1,
        model: str = "openrouter/google/lyria-4",
        mode: str = "generate",
        title: str = "",
        prompt: str = "",
        song_plan: str = "",
        audio_path: str = "",
        mime_type: str = "audio/mpeg",
        duration_sec: float = 0.0,
        ref_summary: str = "",
        messages: Optional[Sequence[dict[str, Any]]] = None,
        cost_usd: float = 0.1,
    ) -> int:
        msgs_json = json.dumps(list(messages or ()), ensure_ascii=False, default=str)
        async with self._write_lock:
            cur = await self.conn.execute(
                """INSERT INTO music_tracks
                   (chat_id, msg_id, user_id, parent_track_id, turn_number, model, mode,
                    title, prompt, song_plan, audio_path, mime_type, duration_sec,
                    ref_summary, messages_json, cost_usd, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    int(chat_id),
                    int(msg_id or 0),
                    int(user_id or 0),
                    int(parent_track_id or 0),
                    max(1, int(turn_number or 1)),
                    str(model or "openrouter/google/lyria-4")[:80],
                    str(mode or "generate")[:48],
                    str(title or "")[:140],
                    str(prompt or "")[:1600],
                    str(song_plan or "")[:8000],
                    str(audio_path or "")[:500],
                    str(mime_type or "audio/mpeg")[:48],
                    round(float(duration_sec or 0.0), 2),
                    str(ref_summary or "")[:240],
                    msgs_json,
                    round(float(cost_usd or 0.0), 6),
                    time.time(),
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def get_music_track(
        self, chat_id: int, *, track_id: int = 0, msg_id: int = 0
    ) -> Optional[dict[str, Any]]:
        if track_id and int(track_id) > 0:
            cur = await self.ro_conn.execute(
                "SELECT * FROM music_tracks WHERE chat_id = ? AND id = ?",
                (int(chat_id), int(track_id)),
            )
        elif msg_id and int(msg_id) > 0:
            cur = await self.ro_conn.execute(
                "SELECT * FROM music_tracks WHERE chat_id = ? AND msg_id = ? ORDER BY id DESC LIMIT 1",
                (int(chat_id), int(msg_id)),
            )
        else:
            return None
        row = await cur.fetchone()
        return self._hydrate_music_track(row) if row else None

    async def list_recent_music_tracks(self, chat_id: int, limit: int = 6) -> list[dict[str, Any]]:
        cur = await self.ro_conn.execute(
            "SELECT * FROM music_tracks WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (int(chat_id), max(1, min(30, int(limit or 6)))),
        )
        rows = [self._hydrate_music_track(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows

    async def count_music_tracks_since(
        self, chat_id: int, since_ts: float, *, user_id: int = 0
    ) -> int:
        if user_id and int(user_id) > 0:
            cur = await self.ro_conn.execute(
                "SELECT COUNT(*) FROM music_tracks WHERE chat_id = ? AND user_id = ? AND created_at >= ?",
                (int(chat_id), int(user_id), float(since_ts)),
            )
        else:
            cur = await self.ro_conn.execute(
                "SELECT COUNT(*) FROM music_tracks WHERE chat_id = ? AND created_at >= ?",
                (int(chat_id), float(since_ts)),
            )
        row = await cur.fetchone()
        return int(row[0] or 0) if row else 0

    async def attach_art_originals(self, chat_id: int, gens: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Trace each generated picture back to the sources that were not drawn by Slavik himself.

        A chain of follow-ups (art -> art -> art) keeps only its nearest parent in `refs`, so the original is
        several hops away. `gen["originals"]` = [{"art", "notes", "refs"}], nearest picture first.
        """
        cid = int(chat_id)
        for gen in gens or []:
            groups: list[dict[str, Any]] = []
            seen = {int(gen.get("msg_id") or 0)}
            queue = [gen]
            while queue and len(seen) <= 12:
                cur = queue.pop(0)
                found: list[dict[str, Any]] = []
                for ref in cur.get("refs") or []:
                    if not isinstance(ref, dict):
                        continue
                    kind = str(ref.get("kind") or "")
                    parent = 0
                    if kind == "chat_msg":
                        parent = int(ref.get("msg_id") or 0)
                        if parent and not await self.get_art_generation(cid, parent):
                            if not is_bot_generated_message(await self.get_message_by_id(cid, parent)):
                                found.append(ref)
                            continue
                    elif kind == "vault":
                        item = await self.get_media_item_for_chat(int(ref.get("media_id") or 0), cid)
                        if item and not is_bot_generated_media_item(item):
                            found.append(ref)
                            continue
                        parent = int((item or {}).get("source_msg_id") or 0)
                    elif kind in ("web_url", "avatar"):
                        found.append(ref)
                    if parent and parent not in seen:
                        seen.add(parent)
                        older = await self.get_art_generation(cid, parent)
                        if older:
                            queue.append(older)
                if found:
                    groups.append({"art": int(cur.get("msg_id") or 0), "notes": str(cur.get("ref_notes") or ""), "refs": found})
            gen["originals"] = groups
        return gens

    async def resolve_known_user_name(self, chat_id: int, user_id: int) -> str:
        """Fast 0-RPC lookup of a participant's display name from local SQLite messages."""
        uid = int(user_id or 0)
        if uid <= 0:
            return ""
        cur = await self.ro_conn.execute(
            """
            SELECT sender_name, sender_username FROM messages
            WHERE chat_id = ? AND sender_id = ? AND sender_name != ''
            ORDER BY ts DESC LIMIT 1
            """,
            (int(chat_id), uid),
        )
        row = await cur.fetchone()
        if not row:
            cur = await self.ro_conn.execute(
                """
                SELECT sender_name, sender_username FROM messages
                WHERE sender_id = ? AND sender_name != ''
                ORDER BY ts DESC LIMIT 1
                """,
                (uid,),
            )
            row = await cur.fetchone()
        if not row:
            return ""
        sn = str(row["sender_name"] or "").strip()
        if sn and sn != str(uid):
            return sn[:42]
        un = str(row["sender_username"] or "").strip()
        return f"@{un}" if un else ""
