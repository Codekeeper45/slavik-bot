"""Database layer: DbTraces."""
from __future__ import annotations

from .db_base import Any, Optional, Sequence, _serialize_steps_json, json, time
from .db_core import DbCore


class DbTraces(DbCore):
    # ---- v3/v8.7/v8.8: Enriched Turn Traces, Usage Metering, Snapshots, Evals & AI Reviews ----
    async def save_turn_trace(
        self,
        *,
        chat_id: int,
        user_id: int,
        trigger_msg_id: int,
        model: str,
        steps: list[dict[str, Any]],
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        total_ms: int,
        error: str = "",
        turn_id: str = "",
        trigger_kind: str = "direct",
        trigger_text: str = "",
        final_text: str = "",
        sent_msg_ids: Optional[list[int]] = None,
        recall_summary: Optional[dict[str, Any]] = None,
        decision_score: Optional[float] = None,
        reasoning_preview: str = "",
        suppressed_reason: str = "",
        llm_rounds: int = 0,
        tool_calls_count: int = 0,
        tool_errors_count: int = 0,
        duplicate_tool_calls: int = 0,
        reasoning_tokens: int = 0,
        recall_ms: int = 0,
        llm_ms: int = 0,
        tools_ms: int = 0,
        cost_usd: float = 0.0,
        cost_rub: float = 0.0,
        bot_version: str = "",
        flags: Optional[list[str]] = None,
        anomaly_score: int = 0,
        efficiency: Optional[dict[str, Any]] = None,
        phases: Optional[dict[str, Any]] = None,
        operation_id: str = "",
        delivery_kind: str = "dialogue",
        delivery_revision: int = 1,
        delivery_group_id: str = "",
        source_msg_id: int = 0,
    ) -> int:
        from .flight import record, clean, save_receipts
        from .telemetry import current_turn_id
        import uuid
        turn_id = turn_id or uuid.uuid4().hex[:16]
        reasoning_preview = ""
        delivery_steps = steps
        if chat_id > 0:
            trigger_text = final_text = ""
            # Preserve strictly non-PII diagnostic counters for DM observability (0 text/quotes/ids!)
            _rc_src = recall_summary if isinstance(recall_summary, dict) else {}
            recall_summary = {
                "redacted_dm": True,
                "mode": str(_rc_src.get("mode") or ""),
                "elapsed_ms": float(_rc_src.get("elapsed_ms") or 0.0),
                "timed_out": bool(_rc_src.get("timed_out", False)),
                "graph_skipped_deadline": bool(_rc_src.get("graph_skipped_deadline", False)),
                "admitted_count": int(_rc_src.get("admitted_count") or len(_rc_src.get("admitted_ids") or ())),
                "author_lessons_lifted": int(_rc_src.get("author_lessons_lifted") or 0),
                "dossiers_hit": int(_rc_src.get("dossiers_hit") or 0),
                "lex_candidates": int(_rc_src.get("lex_candidates") or 0),
                "dense_candidates": int(_rc_src.get("dense_candidates") or 0),
            } if _rc_src else {"redacted_dm": True}
            steps = [{k:s[k] for k in ("tool","step","ms","ok","out_len") if k in s} for s in steps]
            if isinstance(phases, dict):
                phases = dict(phases)
                motifs = phases.pop("overused_motifs", None)
                if motifs is not None:
                    phases["overused_motifs_count"] = len(motifs) if isinstance(motifs, (list, tuple)) else 0
            error = "error" if error else ""
        else:
            steps, trigger_text, final_text, recall_summary, error = clean([steps,trigger_text,final_text,recall_summary,error])
        if current_turn_id() == turn_id:
            record("turn.final", dict(steps=steps, text=final_text, recall=recall_summary, phases=phases),
                   ms=total_ms, ok=not error)
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO turn_traces(
                    ts, chat_id, user_id, trigger_msg_id, model, steps_json,
                    prompt_tokens, cached_tokens, completion_tokens, total_ms, error,
                    turn_id, trigger_kind, trigger_text, final_text, sent_msg_ids_json,
                    recall_json, decision_score, reasoning_preview, suppressed_reason,
                    llm_rounds, tool_calls_count, tool_errors_count, duplicate_tool_calls,
                    reasoning_tokens, recall_ms, llm_ms, tools_ms, cost_usd, cost_rub,
                    bot_version, flags_json, anomaly_score, efficiency_json, phases_json
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(), int(chat_id), int(user_id), int(trigger_msg_id), (model or "")[:80],
                    _serialize_steps_json(steps, max_chars=24000),
                    int(prompt_tokens), int(cached_tokens), int(completion_tokens), int(total_ms), (error or "")[:300],
                    str(turn_id or "")[:40],
                    str(trigger_kind or "direct")[:32],
                    str(trigger_text or ""),
                    str(final_text or "")[:4000],
                    json.dumps([int(x) for x in (sent_msg_ids or ())]),
                    json.dumps(recall_summary or {}, ensure_ascii=False, default=str),
                    (float(decision_score) if decision_score is not None else None),
                    str(reasoning_preview or "")[:1500],
                    str(suppressed_reason or "")[:64],
                    int(llm_rounds or 0),
                    int(tool_calls_count or 0),
                    int(tool_errors_count or 0),
                    int(duplicate_tool_calls or 0),
                    int(reasoning_tokens or 0),
                    int(recall_ms or 0),
                    int(llm_ms or 0),
                    int(tools_ms or 0),
                    round(float(cost_usd or 0.0), 6),
                    round(float(cost_rub or 0.0), 4),
                    str(bot_version or "")[:24],
                    json.dumps(list(flags or ()), ensure_ascii=False)[:600],
                    int(anomaly_score or 0),
                    json.dumps(efficiency or {}, ensure_ascii=False, default=str)[:1200],
                    json.dumps(phases or {}, ensure_ascii=False, default=str, separators=(",", ":")),
                ),
            )
            await save_receipts(
                self.conn, chat_id, turn_id, sent_msg_ids, delivery_steps, requester_id=user_id,
                operation_id=operation_id, source_msg_id=source_msg_id or trigger_msg_id,
                delivery_kind=delivery_kind, delivery_group_id=delivery_group_id,
                delivery_revision=delivery_revision,
            )
            await self.conn.commit()
            from .memory_engine.outcome_window import notify_receipts
            await notify_receipts(self, chat_id, sent_msg_ids)
            return int(cur.lastrowid or 0)

    @staticmethod
    def _hydrate_turn_trace_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        for jcol, key, fallback in (
            ("steps_json", "steps", []),
            ("sent_msg_ids_json", "sent_msg_ids", []),
            ("recall_json", "recall", {}),
            ("flags_json", "flags", []),
            ("efficiency_json", "efficiency", {}),
            ("phases_json", "phases", {}),
        ):
            try:
                d[key] = json.loads(d.get(jcol) or json.dumps(fallback))
            except Exception:
                d[key] = fallback
        return d

    async def list_turn_traces(
        self,
        limit: int = 40,
        chat_id: Optional[int] = None,
        trigger_kind: str = "",
        only_anomalies: bool = False,
        since_id: int = 0,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(int(chat_id))
        if (trigger_kind or "").strip():
            where.append("trigger_kind = ?")
            params.append(trigger_kind.strip()[:32])
        if only_anomalies:
            where.append("(anomaly_score >= 20 OR error != '')")
        if int(since_id or 0) > 0:
            where.append("id > ?")
            params.append(int(since_id))
        w_sql = ("WHERE " + " AND ".join(where)) if where else ""
        params.append(max(1, min(300, int(limit or 40))))
        cur = await self.ro_conn.execute(
            f"SELECT * FROM turn_traces {w_sql} ORDER BY id DESC LIMIT ?",
            params,
        )
        return [self._hydrate_turn_trace_row(r) for r in await cur.fetchall()]

    async def search_turn_traces(
        self,
        chat_id: int,
        *,
        before_id: int,
        msg_id: int = 0,
        words: Sequence[str] = (),
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        """Turns older than `before_id` that sent or answered `msg_id`, or mention any of `words` (newest first)."""
        ors: list[str] = []
        params: list[Any] = [int(chat_id), int(before_id)]
        if int(msg_id or 0) > 0:
            ors.append("(trigger_msg_id = ? OR sent_msg_ids_json LIKE ?)")
            params += [int(msg_id), f"%{int(msg_id)}%"]
        blob = "(trigger_text || ' ' || final_text || ' ' || steps_json)"
        for w in [str(x).strip() for x in words if str(x).strip()][:6]:
            # SQLite LIKE folds only ASCII case: try the word as typed and capitalised
            ors.append(f"({blob} LIKE ? OR {blob} LIKE ?)")
            params += [f"%{w}%", f"%{w[:1].upper() + w[1:]}%"]
        if not ors:
            return []
        params.append(max(1, min(100, int(limit or 40))))
        cur = await self.ro_conn.execute(
            f"SELECT * FROM turn_traces WHERE chat_id = ? AND id < ? AND ({' OR '.join(ors)}) ORDER BY id DESC LIMIT ?",
            params,
        )
        return [self._hydrate_turn_trace_row(r) for r in await cur.fetchall()]

    async def get_turn_trace_by_turn_id(self, turn_id: str) -> Optional[dict[str, Any]]:
        tid = str(turn_id or "").strip()
        if not tid:
            return None
        cur = await self.ro_conn.execute("SELECT * FROM turn_traces WHERE turn_id = ? ORDER BY id DESC LIMIT 1", (tid,))
        r = await cur.fetchone()
        return self._hydrate_turn_trace_row(r) if r else None

    async def find_turn_by_sent_msg_id(self, chat_id: int, bot_msg_id: int) -> Optional[dict[str, Any]]:
        """Locate the turn_trace that sent `bot_msg_id` (used for post-restart reaction/reply attribution)."""
        mid = int(bot_msg_id or 0)
        if mid <= 0:
            return None
        hit = await (await self.ro_conn.execute("""SELECT d.turn_id,d.ts,d.thread_id,t.trigger_kind
            FROM delivery_receipts d LEFT JOIN turn_traces t ON t.turn_id=d.turn_id
            WHERE d.chat_id=? AND d.msg_id=?""",(chat_id, mid))).fetchone()
        if hit:
            return await self.get_turn_trace_by_turn_id(hit["turn_id"]) or dict(hit)
        cur = await self.ro_conn.execute(
            "SELECT * FROM turn_traces WHERE chat_id = ? AND sent_msg_ids_json LIKE ? ORDER BY id DESC LIMIT 10",
            (int(chat_id), f"%{mid}%"),
        )
        for r in await cur.fetchall():
            d = self._hydrate_turn_trace_row(r)
            if mid in [int(x) for x in (d.get("sent_msg_ids") or ())]:
                return d
        return None

    async def log_decision(
        self,
        *,
        subsystem: str,
        decision: str,
        chat_id: int = 0,
        thread_id: int = 0,
        msg_id: int = 0,
        user_id: int = 0,
        turn_id: str = "",
        score: Optional[float] = None,
        threshold: Optional[float] = None,
        model: str = "",
        latency_ms: int = 0,
        reason: str = "",
        input_state: str = "",
        meta: Optional[dict[str, Any]] = None,
    ) -> int:
        if self.conn is None:
            return 0
        from .telemetry import current_scope
        scope = current_scope()
        if scope["chat_id"] == chat_id and scope["msg_id"] == msg_id:
            turn_id = turn_id or scope["turn_id"]
            from .flight import record
            record("decision",dict(subsystem=subsystem,input=input_state,decision=decision,score=score,meta=meta),
                   ms=latency_ms,sources=(meta or {}).get("recent_msg_ids") or ())
        if chat_id > 0:
            reason = input_state = ""
            meta = {}
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO decision_log(
                    ts, chat_id, thread_id, msg_id, user_id, turn_id, subsystem,
                    decision, score, threshold, model, latency_ms, reason, input_state, meta_json
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(), int(chat_id or 0), int(thread_id or 0), int(msg_id or 0),
                    int(user_id or 0), str(turn_id or "")[:40], str(subsystem or "")[:48],
                    str(decision or "")[:48],
                    (float(score) if score is not None else None),
                    (float(threshold) if threshold is not None else None),
                    str(model or "")[:80], int(latency_ms or 0),
                    str(reason or "")[:240],
                    str(input_state or "")[:3200],
                    json.dumps(meta or {}, ensure_ascii=False, default=str)[:4000],
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def link_decision_turn(self, decision_id: int, turn_id: str) -> None:
        if self.conn is None or not decision_id or not turn_id:
            return
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE decision_log SET turn_id = ? WHERE id = ?",
                (str(turn_id)[:40], int(decision_id)),
            )
            await self.conn.commit()

    async def list_decisions(
        self,
        *,
        limit: int = 50,
        chat_id: Optional[int] = None,
        subsystem: str = "",
        turn_id: str = "",
        decision: str = "",
        since_ts: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(int(chat_id))
        if (subsystem or "").strip():
            where.append("subsystem = ?")
            params.append(subsystem.strip()[:48])
        if (turn_id or "").strip():
            where.append("turn_id = ?")
            params.append(turn_id.strip()[:40])
        if (decision or "").strip():
            where.append("decision = ?")
            params.append(decision.strip()[:48])
        if since_ts is not None and float(since_ts) > 0:
            where.append("ts >= ?")
            params.append(float(since_ts))
        w_sql = ("WHERE " + " AND ".join(where)) if where else ""
        params.append(max(1, min(300, int(limit or 50))))
        cur = await self.bg_ro_conn.execute(f"SELECT * FROM decision_log {w_sql} ORDER BY id DESC LIMIT ?", params)
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["meta"] = json.loads(d.get("meta_json") or "{}")
            except Exception:
                d["meta"] = {}
            out.append(d)
        return out

    async def log_chat_feedback(
        self,
        *,
        chat_id: int,
        feedback_kind: str,
        thread_id: int = 0,
        turn_id: str = "",
        trigger_kind: str = "",
        bot_msg_id: int = 0,
        actor_user_id: int = 0,
        actor_name: str = "",
        sentiment: str = "neutral",
        emoji: str = "",
        followup_msg_id: int = 0,
        delay_sec: Optional[float] = 0.0,
        preview: str = "",
        meta: Optional[dict[str, Any]] = None,
    ) -> int:
        if self.conn is None:
            return 0
        if chat_id > 0:
            actor_name = preview = emoji = sentiment = ""
            meta = {}
        if bot_msg_id and (not turn_id or not thread_id):
            receipt = await (await self.conn.execute("SELECT * FROM delivery_receipts WHERE chat_id=? AND msg_id=?",
                                                       (chat_id,bot_msg_id))).fetchone()
            if receipt:
                turn_id = turn_id or receipt["turn_id"]
                thread_id = thread_id or receipt["thread_id"]
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO chat_feedback(
                    ts, chat_id, thread_id, turn_id, trigger_kind, bot_msg_id, actor_user_id, actor_name,
                    feedback_kind, sentiment, emoji, followup_msg_id, delay_sec, preview, meta_json
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(), int(chat_id), int(thread_id or 0), str(turn_id or "")[:40],
                    str(trigger_kind or "")[:32], int(bot_msg_id or 0), int(actor_user_id or 0),
                    str(actor_name or "")[:80],
                    str(feedback_kind or "")[:40], str(sentiment or "neutral")[:24],
                    str(emoji or "")[:16], int(followup_msg_id or 0),
                    round(float(delay_sec or 0.0), 2),
                    str(preview or "")[:400],
                    json.dumps(meta or {}, ensure_ascii=False, default=str)[:2000],
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def list_chat_feedback(
        self,
        *,
        limit: int = 100,
        chat_id: Optional[int] = None,
        turn_id: str = "",
        bot_msg_id: int = 0,
        feedback_kind: str = "",
        since_ts: Optional[float] = None,
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(int(chat_id))
        if (turn_id or "").strip():
            where.append("turn_id = ?")
            params.append(turn_id.strip()[:40])
        if int(bot_msg_id or 0) > 0:
            where.append("bot_msg_id = ?")
            params.append(int(bot_msg_id))
        if (feedback_kind or "").strip():
            where.append("feedback_kind = ?")
            params.append(feedback_kind.strip()[:40])
        if since_ts is not None and float(since_ts) > 0:
            where.append("ts >= ?")
            params.append(float(since_ts))
        w_sql = ("WHERE " + " AND ".join(where)) if where else ""
        params.append(max(1, min(500, int(limit or 100))))
        cur = await self.bg_ro_conn.execute(f"SELECT * FROM chat_feedback {w_sql} ORDER BY id DESC LIMIT ?", params)
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["meta"] = json.loads(d.get("meta_json") or "{}")
            except Exception:
                d["meta"] = {}
            out.append(d)
        return out

    async def get_behavior_summary(
        self, *, chat_id: Optional[int] = None, since_ts: float = 0.0, hours: Optional[float] = None
    ) -> dict[str, Any]:
        """Aggregate behavioral analytics across turn_traces, decision_log, and chat_feedback."""
        eff_since = float(since_ts or 0.0)
        if eff_since <= 0.0 and hours is not None and float(hours) > 0:
            eff_since = time.time() - float(hours) * 3600.0
        where_t = ["ts >= ?"]
        params_t: list[Any] = [eff_since]
        if chat_id is not None:
            where_t.append("chat_id = ?")
            params_t.append(int(chat_id))
        w_sql = " AND ".join(where_t)

        cur_tt = await self.bg_ro_conn.execute(
            f"""SELECT trigger_kind, COUNT(*) AS n,
                       SUM(CASE WHEN error != '' THEN 1 ELSE 0 END) AS errs,
                       SUM(CASE WHEN suppressed_reason = 'silent_opt_out' THEN 1 ELSE 0 END) AS silent_n,
                       AVG(total_ms) AS avg_ms,
                       SUM(prompt_tokens) AS pt, SUM(cached_tokens) AS ct
                FROM turn_traces WHERE {w_sql} GROUP BY trigger_kind""",
            params_t,
        )
        by_trigger: dict[str, dict[str, Any]] = {}
        tot_turns = tot_pt = tot_ct = 0
        for r in await cur_tt.fetchall():
            tk = str(r["trigger_kind"] or "direct")
            n = int(r["n"] or 0)
            pt = int(r["pt"] or 0)
            ct = int(r["ct"] or 0)
            tot_turns += n
            tot_pt += pt
            tot_ct += ct
            by_trigger[tk] = {
                "turns": n,
                "errors": int(r["errs"] or 0),
                "silent_opt_outs": int(r["silent_n"] or 0),
                "avg_ms": round(float(r["avg_ms"] or 0.0), 1),
                "cache_hit_pct": round(100.0 * ct / max(1, pt), 1) if pt else 0.0,
            }

        cur_dec = await self.bg_ro_conn.execute(
            f"""SELECT subsystem, decision, COUNT(*) AS n, AVG(score) AS avg_score, AVG(latency_ms) AS avg_ms
                FROM decision_log WHERE {w_sql} GROUP BY subsystem, decision""",
            params_t,
        )
        decisions_agg: dict[str, dict[str, Any]] = {}
        for r in await cur_dec.fetchall():
            sub = str(r["subsystem"] or "unknown")
            dec = str(r["decision"] or "unknown")
            decisions_agg.setdefault(sub, {})[dec] = {
                "count": int(r["n"] or 0),
                "avg_score": round(float(r["avg_score"]), 3) if r["avg_score"] is not None else None,
                "avg_ms": round(float(r["avg_ms"] or 0.0), 1),
            }
        # v11.0 Telemetry accuracy: explicitly separate provider_cooldown/error from meaningful silence!
        ctx_dec = decisions_agg.get("context_ai") or {}
        meaningful_reply = int((ctx_dec.get("reply") or {}).get("count") or 0)
        meaningful_skip = int((ctx_dec.get("skip") or {}).get("count") or 0)
        provider_cooldown_n = int((ctx_dec.get("provider_cooldown") or {}).get("count") or 0)
        provider_error_n = int((ctx_dec.get("provider_error") or {}).get("count") or 0) + int((ctx_dec.get("error") or {}).get("count") or 0)
        meaningful_total = meaningful_reply + meaningful_skip
        decisions_agg["context_ai_health"] = {
            "meaningful_replies": meaningful_reply,
            "meaningful_silences": meaningful_skip,
            "provider_cooldowns": provider_cooldown_n,
            "provider_errors": provider_error_n,
            "effective_reply_rate_pct": round(100.0 * meaningful_reply / meaningful_total, 1) if meaningful_total > 0 else 0.0,
        }

        cur_fb = await self.bg_ro_conn.execute(
            f"""SELECT feedback_kind, sentiment, trigger_kind, COUNT(*) AS n
                FROM chat_feedback WHERE {w_sql} GROUP BY feedback_kind, sentiment, trigger_kind""",
            params_t,
        )
        feedback_agg: list[dict[str, Any]] = []
        fb_by_kind: dict[str, int] = {}
        for r in await cur_fb.fetchall():
            fk = str(r["feedback_kind"])
            cnt = int(r["n"] or 0)
            fb_by_kind[fk] = fb_by_kind.get(fk, 0) + cnt
            feedback_agg.append({
                "feedback_kind": fk,
                "sentiment": str(r["sentiment"]),
                "trigger_kind": str(r["trigger_kind"]),
                "count": cnt,
            })

        cur_auto = await self.bg_ro_conn.execute(
            f"""SELECT turn_id FROM turn_traces
                WHERE {w_sql} AND turn_id != ''
                  AND trigger_kind IN ('context_ai', 'spontaneous')
                  AND suppressed_reason != 'silent_opt_out'""",
            params_t,
        )
        auto_tids = {str(r["turn_id"]) for r in await cur_auto.fetchall()}
        engaged_tids: set[str] = set()
        if auto_tids:
            ph_a = ",".join("?" for _ in auto_tids)
            cur_eng = await self.bg_ro_conn.execute(
                f"""SELECT DISTINCT turn_id FROM chat_feedback
                    WHERE turn_id IN ({ph_a})
                      AND (feedback_kind = 'reply_to_bot'
                           OR (feedback_kind = 'reaction' AND sentiment IN ('positive', 'funny')))""",
                list(auto_tids),
            )
            engaged_tids = {str(r["turn_id"]) for r in await cur_eng.fetchall()}

        return {
            "total_turns": tot_turns,
            "overall_cache_hit_pct": round(100.0 * tot_ct / max(1, tot_pt), 1) if tot_pt else 0.0,
            "by_trigger": by_trigger,
            "decisions": decisions_agg,
            "feedback": feedback_agg,
            "feedback_by_kind": fb_by_kind,
            "autonomous_engagement": {
                "autonomous_turns": len(auto_tids),
                "engaged_turns": len(engaged_tids),
                "rate_pct": round(100.0 * len(engaged_tids) / len(auto_tids), 1) if auto_tids else 0.0,
            },
        }

    # ---- v3: Self-Growing Skill Drafts ----
    async def create_skill_draft(
        self,
        *,
        slug: str,
        title: str,
        description: str,
        markdown: str,
        source_chat_id: int = 0,
        proposed_by: int = 0,
    ) -> int:
        now = time.time()
        async with self._write_lock:
            cur = await self.conn.execute(
                "INSERT INTO skill_drafts(slug, title, description, markdown, source_chat_id, proposed_by, status, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (slug[:48], title[:120], description[:300], markdown[:12000], int(source_chat_id), int(proposed_by), now, now),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def get_skill_draft(self, draft_id: int) -> Optional[dict[str, Any]]:
        cur = await self.ro_conn.execute("SELECT * FROM skill_drafts WHERE id = ?", (int(draft_id),))
        r = await cur.fetchone()
        return dict(r) if r else None

    async def list_skill_drafts(self, status: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
        if status:
            cur = await self.ro_conn.execute(
                "SELECT * FROM skill_drafts WHERE status = ? ORDER BY id DESC LIMIT ?", (status, int(limit))
            )
        else:
            cur = await self.ro_conn.execute("SELECT * FROM skill_drafts ORDER BY id DESC LIMIT ?", (int(limit),))
        return [dict(r) for r in await cur.fetchall()]

    async def set_skill_draft_status(self, draft_id: int, status: str, markdown: Optional[str] = None) -> None:
        async with self._write_lock:
            if markdown is not None:
                await self.conn.execute(
                    "UPDATE skill_drafts SET status = ?, markdown = ?, updated_at = ? WHERE id = ?",
                    (status[:24], markdown[:12000], time.time(), int(draft_id)),
                )
            else:
                await self.conn.execute(
                    "UPDATE skill_drafts SET status = ?, updated_at = ? WHERE id = ?",
                    (status[:24], time.time(), int(draft_id)),
                )
            await self.conn.commit()

    async def get_user_dialog_exchanges_with_bot(
        self, chat_id: int, user_id: int, limit: int = 24
    ) -> list[dict[str, Any]]:
        """Return chronological messages where this user spoke or Slavik replied directly to them."""
        cur = await self.ro_conn.execute(
            """SELECT m.msg_id, m.sender_id, m.sender_name, m.text, m.media_desc, m.is_bot, m.reply_to_msg_id, m.ts
               FROM messages m
               WHERE m.chat_id = ?
                 AND (
                   m.sender_id = ?
                   OR (
                     m.is_bot = 1
                     AND m.reply_to_msg_id IN (
                       SELECT msg_id FROM messages WHERE chat_id = ? AND sender_id = ? ORDER BY ts DESC LIMIT 80
                     )
                   )
                 )
               ORDER BY m.ts DESC LIMIT ?""",
            (int(chat_id), int(user_id), int(chat_id), int(user_id), int(limit)),
        )
        rows = [dict(r) for r in await cur.fetchall()]
        rows.reverse()
        return rows
