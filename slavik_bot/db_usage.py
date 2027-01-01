"""Database layer: DbUsage."""
from __future__ import annotations

from .db_base import Any, Optional, json, time
from .db_core import DbCore


class DbUsage(DbCore):
    # ---- v8.8: Universal Model Usage, Cost Analytics, Benchmark Snapshots, Evals & Antigravity AI Reviews ----

    async def get_pricing_config(self) -> dict[str, Any]:
        from .pricing import merge_pricing_config
        raw = await self.get_setting("pricing_config_json", "")
        return merge_pricing_config(raw)

    async def set_pricing_config(self, cfg: dict[str, Any]) -> dict[str, Any]:
        from .pricing import merge_pricing_config
        merged = merge_pricing_config(cfg)
        await self.set_setting("pricing_config_json", json.dumps(merged, ensure_ascii=False))
        return merged

    async def log_model_usage(
        self,
        *,
        subsystem: str,
        model: str,
        operation: str = "",
        error_kind: str = "",
        http_status: Optional[int] = None,
        chat_id: int = 0,
        user_id: int = 0,
        turn_id: str = "",
        input_tokens: int = 0,
        cached_tokens: int = 0,
        output_tokens: int = 0,
        reasoning_tokens: int = 0,
        images_count: int = 0,
        latency_ms: int = 0,
        ok: bool = True,
        error: str = "",
        cost_usd: Optional[float] = None,
        cost_rub: Optional[float] = None,
        bot_version: str = "",
    ) -> int:
        if self.conn is None:
            return 0
        if chat_id > 0 and error:
            error = "error"
        if cost_usd is None or cost_rub is None:
            # Pre-execution rejections (e.g. HTTP 402/401/403/429 with 0 tokens & 0 images) must not bill phantom per_request costs.
            if not ok and int(input_tokens or 0) <= 0 and int(output_tokens or 0) <= 0 and int(images_count or 0) <= 0:
                c_usd, c_rub = 0.0, 0.0
            else:
                from .pricing import estimate_usage_cost
                pcfg = await self.get_pricing_config()
                c_usd, c_rub = estimate_usage_cost(
                    model=model,
                    input_tokens=input_tokens,
                    cached_tokens=cached_tokens,
                    output_tokens=output_tokens,
                    images=images_count,
                    pricing_cfg=pcfg,
                )
            if cost_usd is None:
                cost_usd = c_usd
            if cost_rub is None:
                cost_rub = c_rub
        if not bot_version:
            from .telemetry import get_bot_version
            bot_version = get_bot_version()
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO model_usage_log(
                    ts, chat_id, user_id, turn_id, subsystem, model,
                    input_tokens, cached_tokens, output_tokens, reasoning_tokens,
                    images_count, latency_ms, ok, error, cost_usd, cost_rub, bot_version, operation, error_kind, http_status
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(), int(chat_id or 0), int(user_id or 0), str(turn_id or "")[:40],
                    str(subsystem or "main_llm")[:32], str(model or "")[:96],
                    max(0, int(input_tokens or 0)), max(0, int(cached_tokens or 0)),
                    max(0, int(output_tokens or 0)), max(0, int(reasoning_tokens or 0)),
                    max(0, int(images_count or 0)), max(0, int(latency_ms or 0)),
                    1 if ok else 0, str(error or "")[:240],
                    round(float(cost_usd or 0.0), 6), round(float(cost_rub or 0.0), 4),
                    str(bot_version or "")[:24], operation[:64], error_kind[:64], http_status,
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def get_model_usage_analytics(
        self,
        *,
        chat_id: Optional[int] = None,
        hours: float = 24.0,
    ) -> dict[str, Any]:
        """Psikom-style multi-model/subsystem usage, token, RPM/TPM & cost (RUB/USD) histogram."""
        from datetime import datetime, timedelta, timezone
        from .pricing import estimate_usage_cost

        tz_loc = timezone(timedelta(hours=5))
        h = max(0.5, min(24.0 * 30.0, float(hours or 24.0)))
        now = time.time()
        since_ts = now - h * 3600.0
        pcfg = await self.get_pricing_config()

        where = ["ts >= ?"]
        params: list[Any] = [since_ts]
        if chat_id is not None:
            where.append("chat_id = ?")
            params.append(int(chat_id))
        w_sql = " AND ".join(where)

        cur = await self.bg_ro_conn.execute(
            f"SELECT * FROM model_usage_log WHERE {w_sql} ORDER BY ts ASC LIMIT 12000",
            params,
        )
        rows = [dict(r) for r in await cur.fetchall()]
        source = "model_usage_log"

        if not rows:
            source = "backfill_traces"
            cur_t = await self.bg_ro_conn.execute(
                f"SELECT ts, chat_id, model, prompt_tokens, cached_tokens, completion_tokens, total_ms, error FROM turn_traces WHERE {w_sql} ORDER BY ts ASC LIMIT 3000",
                params,
            )
            for r in await cur_t.fetchall():
                m = str(r["model"] or "unknown")
                pt = int(r["prompt_tokens"] or 0)
                cat = int(r["cached_tokens"] or 0)
                ct = int(r["completion_tokens"] or 0)
                cu, cr = estimate_usage_cost(model=m, input_tokens=pt, cached_tokens=cat, output_tokens=ct, pricing_cfg=pcfg)
                rows.append({
                    "ts": float(r["ts"] or 0),
                    "chat_id": int(r["chat_id"] or 0),
                    "subsystem": "main_llm",
                    "model": m,
                    "input_tokens": pt,
                    "cached_tokens": cat,
                    "output_tokens": ct,
                    "reasoning_tokens": 0,
                    "images_count": 0,
                    "latency_ms": int(r["total_ms"] or 0),
                    "ok": 0 if (r["error"] or "").strip() else 1,
                    "cost_usd": cu,
                    "cost_rub": cr,
                })
            cur_d = await self.bg_ro_conn.execute(
                f"SELECT ts, chat_id, subsystem, model, latency_ms, decision, input_state FROM decision_log WHERE {w_sql} ORDER BY ts ASC LIMIT 3000",
                params,
            )
            for r in await cur_d.fetchall():
                m = str(r["model"] or "gemini-decision-1")
                est_in = max(200, len(str(r["input_state"] or "")) // 3)
                cu, cr = estimate_usage_cost(model=m, input_tokens=est_in, output_tokens=12, pricing_cfg=pcfg)
                rows.append({
                    "ts": float(r["ts"] or 0),
                    "chat_id": int(r["chat_id"] or 0),
                    "subsystem": "decision_1" if str(r["subsystem"] or "") == "context_ai" else str(r["subsystem"] or "decision_1"),
                    "model": m,
                    "input_tokens": est_in,
                    "cached_tokens": 0,
                    "output_tokens": 12,
                    "reasoning_tokens": 0,
                    "images_count": 0,
                    "latency_ms": int(r["latency_ms"] or 0),
                    "ok": 0 if str(r["decision"] or "") == "error" else 1,
                    "cost_usd": cu,
                    "cost_rub": cr,
                })

        n_buckets = 12 if h <= 12 else (24 if h <= 48 else (14 if h <= 168 else 15))
        span = max(60.0, h * 3600.0)
        b_size = span / n_buckets
        buckets: list[dict[str, Any]] = []
        for bi in range(n_buckets):
            b_mid = since_ts + (bi + 0.5) * b_size
            lbl = datetime.fromtimestamp(b_mid, tz_loc).strftime("%H:%M" if h <= 48 else "%d.%m")
            buckets.append({
                "label": lbl,
                "ts": round(since_ts + bi * b_size, 1),
                "requests": 0,
                "errors": 0,
                "tokens": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                "cost_usd": 0.0,
                "cost_rub": 0.0,
                "by_model_rub": {},
                "by_model_tokens": {},
                "by_model_reqs": {},
                "by_sub_rub": {},
                "by_sub_tokens": {},
                "by_sub_reqs": {},
            })

        by_model: dict[str, dict[str, Any]] = {}
        by_sub: dict[str, dict[str, Any]] = {}
        tot_reqs = tot_errs = tot_in = tot_cat = tot_out = tot_reas = tot_imgs = 0
        tot_usd = tot_rub = 0.0

        for r in rows:
            m = str(r.get("model") or "unknown").strip() or "unknown"
            sub = str(r.get("subsystem") or "main_llm").strip() or "main_llm"
            in_t = int(r.get("input_tokens") or 0)
            cat_t = int(r.get("cached_tokens") or 0)
            out_t = int(r.get("output_tokens") or 0)
            reas_t = int(r.get("reasoning_tokens") or 0)
            imgs = int(r.get("images_count") or 0)
            toks = in_t + out_t
            ok = int(r.get("ok") if r.get("ok") is not None else 1)
            cu = float(r.get("cost_usd") or 0.0)
            cr = float(r.get("cost_rub") or 0.0)
            if cu == 0.0 and (toks > 0 or imgs > 0):
                cu, cr = estimate_usage_cost(
                    model=m, input_tokens=in_t, cached_tokens=cat_t, output_tokens=out_t, images=imgs, pricing_cfg=pcfg
                )

            tot_reqs += 1
            if not ok:
                tot_errs += 1
            tot_in += in_t
            tot_cat += cat_t
            tot_out += out_t
            tot_reas += reas_t
            tot_imgs += imgs
            tot_usd += cu
            tot_rub += cr

            for agg_map, key in ((by_model, m), (by_sub, sub)):
                st = agg_map.setdefault(key, {
                    "name": key, "requests": 0, "errors": 0,
                    "input_tokens": 0, "cached_tokens": 0, "output_tokens": 0,
                    "reasoning_tokens": 0, "total_tokens": 0, "images": 0,
                    "cost_usd": 0.0, "cost_rub": 0.0, "_lat_sum": 0,
                })
                st["requests"] += 1
                if not ok:
                    st["errors"] += 1
                st["input_tokens"] += in_t
                st["cached_tokens"] += cat_t
                st["output_tokens"] += out_t
                st["reasoning_tokens"] += reas_t
                st["total_tokens"] += toks
                st["images"] += imgs
                st["cost_usd"] += cu
                st["cost_rub"] += cr
                st["_lat_sum"] += int(r.get("latency_ms") or 0)

            ts_v = float(r.get("ts") or since_ts)
            bi = min(n_buckets - 1, max(0, int((ts_v - since_ts) / b_size)))
            bk = buckets[bi]
            bk["requests"] += 1
            if not ok:
                bk["errors"] += 1
            bk["tokens"] += toks
            bk["input_tokens"] += in_t
            bk["cached_tokens"] += cat_t
            bk["output_tokens"] += out_t
            bk["reasoning_tokens"] += reas_t
            bk["cost_usd"] += cu
            bk["cost_rub"] += cr
            bk["by_model_rub"][m] = round(bk["by_model_rub"].get(m, 0.0) + cr, 4)
            bk["by_model_tokens"][m] = bk["by_model_tokens"].get(m, 0) + toks
            bk["by_model_reqs"][m] = bk["by_model_reqs"].get(m, 0) + 1
            bk["by_sub_rub"][sub] = round(bk["by_sub_rub"].get(sub, 0.0) + cr, 4)
            bk["by_sub_tokens"][sub] = bk["by_sub_tokens"].get(sub, 0) + toks
            bk["by_sub_reqs"][sub] = bk["by_sub_reqs"].get(sub, 0) + 1

        for bk in buckets:
            bk["cost_usd"] = round(bk["cost_usd"], 5)
            bk["cost_rub"] = round(bk["cost_rub"], 3)

        def _finalize_agg(agg_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
            out_l = []
            for item in sorted(agg_map.values(), key=lambda x: (-x["cost_rub"], -x["total_tokens"])):
                reqs = max(1, item["requests"])
                item["avg_ms"] = int(item.pop("_lat_sum", 0) / reqs)
                item["cost_usd"] = round(item["cost_usd"], 5)
                item["cost_rub"] = round(item["cost_rub"], 3)
                item["avg_rub_per_req"] = round(item["cost_rub"] / reqs, 4)
                item["cache_pct"] = round(100.0 * item["cached_tokens"] / max(1, item["input_tokens"]), 1) if item["input_tokens"] else 0.0
                out_l.append(item)
            return out_l

        models_list = _finalize_agg(by_model)
        subs_list = _finalize_agg(by_sub)
        minutes = max(1.0, h * 60.0)
        tot_toks = tot_in + tot_out
        main_sub = next((s for s in subs_list if s["name"] == "main_llm"), None)

        return {
            "source": source,
            "hours": h,
            "chat_id": chat_id,
            "summary": {
                "total_requests": tot_reqs,
                "total_errors": tot_errs,
                "total_tokens": tot_toks,
                "input_tokens": tot_in,
                "cached_tokens": tot_cat,
                "output_tokens": tot_out,
                "reasoning_tokens": tot_reas,
                "images_count": tot_imgs,
                "cache_hit_pct": round(100.0 * tot_cat / max(1, tot_in), 1) if tot_in else 0.0,
                "total_cost_usd": round(tot_usd, 4),
                "total_cost_rub": round(tot_rub, 2),
                "rpm": round(tot_reqs / minutes, 2),
                "tpm": round(tot_toks / minutes, 1),
                "avg_rub_per_main_call": round(main_sub["avg_rub_per_req"], 3) if main_sub else 0.0,
                "usd_to_rub": float(pcfg.get("usd_to_rub") or 95.0),
            },
            "by_model": models_list,
            "by_subsystem": subs_list,
            "buckets": buckets,
            "pricing": pcfg,
        }

    async def save_benchmark_snapshot(
        self,
        *,
        chat_id: int = 0,
        window_hours: float = 24.0,
        bot_version: str = "",
        overall_index: Optional[float] = None,
        grade: str = "—",
        subsystems: Optional[dict[str, Optional[float]]] = None,
        turns_count: int = 0,
        anomalies_count: int = 0,
        total_tokens: int = 0,
        total_cost_rub: float = 0.0,
        ai_review_score: Optional[float] = None,
        note: str = "",
    ) -> int:
        if self.conn is None:
            return 0
        if not bot_version:
            from .telemetry import get_bot_version
            bot_version = get_bot_version()
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO benchmark_snapshots(
                    ts, chat_id, window_hours, bot_version, overall_index, grade,
                    subsystems_json, turns_count, anomalies_count, total_tokens,
                    total_cost_rub, ai_review_score, note
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(), int(chat_id or 0), float(window_hours or 24.0),
                    str(bot_version or "")[:24],
                    (float(overall_index) if overall_index is not None else None),
                    str(grade or "—")[:4],
                    json.dumps(subsystems or {}, ensure_ascii=False),
                    int(turns_count or 0), int(anomalies_count or 0),
                    int(total_tokens or 0), round(float(total_cost_rub or 0.0), 3),
                    (float(ai_review_score) if ai_review_score is not None else None),
                    str(note or "")[:200],
                ),
            )
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    async def list_benchmark_snapshots(
        self,
        *,
        chat_id: int = 0,
        hours: float = 168.0,
        limit: int = 240,
    ) -> list[dict[str, Any]]:
        since_ts = time.time() - max(1.0, float(hours or 168.0)) * 3600.0
        cur = await self.bg_ro_conn.execute(
            """
            SELECT * FROM benchmark_snapshots
            WHERE chat_id = ? AND ts >= ?
            ORDER BY ts ASC LIMIT ?
            """,
            (int(chat_id or 0), since_ts, max(1, min(500, int(limit or 240)))),
        )
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = dict(r)
            try:
                d["subsystems"] = json.loads(d.get("subsystems_json") or "{}")
            except Exception:
                d["subsystems"] = {}
            out.append(d)
        return out

    async def save_eval_run(
        self,
        *,
        bot_version: str,
        mode: str,
        status: str,
        total_cases: int,
        passed_cases: int,
        overall_score: float,
        total_ms: int,
        total_tokens: int = 0,
        total_cost_rub: float = 0.0,
        category_scores: Optional[dict[str, Any]] = None,
        summary: str = "",
        meta: Optional[dict[str, Any]] = None,
        cases: Optional[list[dict[str, Any]]] = None,
    ) -> int:
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO eval_runs(
                    ts, bot_version, mode, status, total_cases, passed_cases,
                    overall_score, total_ms, total_tokens, total_cost_rub,
                    category_scores_json, summary, meta_json
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(), str(bot_version or "")[:24], str(mode or "deterministic")[:24],
                    str(status or "done")[:24], int(total_cases), int(passed_cases),
                    round(float(overall_score or 0.0), 1), int(total_ms or 0),
                    int(total_tokens or 0), round(float(total_cost_rub or 0.0), 4),
                    json.dumps(category_scores or {}, ensure_ascii=False),
                    str(summary or "")[:600],
                    json.dumps(meta or {}, ensure_ascii=False, default=str)[:32000],
                ),
            )
            run_id = int(cur.lastrowid or 0)
            for c in (cases or ()):
                await self.conn.execute(
                    """
                    INSERT INTO eval_case_results(
                        run_id, case_id, category, title, passed, score, latency_ms,
                        prompt_tokens, completion_tokens, llm_rounds, tool_calls_count,
                        tools_json, detail, output_preview, error
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id, str(c.get("case_id") or "")[:64], str(c.get("category") or "")[:40],
                        str(c.get("title") or "")[:160], 1 if c.get("passed") else 0,
                        round(float(c.get("score") or 0.0), 1), int(c.get("latency_ms") or 0),
                        int(c.get("prompt_tokens") or 0), int(c.get("completion_tokens") or 0),
                        int(c.get("llm_rounds") or 0), int(c.get("tool_calls_count") or 0),
                        json.dumps(c.get("tools") or [], ensure_ascii=False)[:1000],
                        str(c.get("detail") or "")[:600],
                        str(c.get("output_preview") or "")[:1200],
                        str(c.get("error") or "")[:300],
                    ),
                )
            await self.conn.commit()
            return run_id

    async def list_eval_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        cur = await self.bg_ro_conn.execute(
            "SELECT * FROM eval_runs ORDER BY id DESC LIMIT ?",
            (max(1, min(100, int(limit or 20))),),
        )
        out: list[dict[str, Any]] = []
        for r in await cur.fetchall():
            d = dict(r)
            for jc, k in (("category_scores_json", "category_scores"), ("meta_json", "meta")):
                try:
                    d[k] = json.loads(d.get(jc) or "{}")
                except Exception:
                    d[k] = {}
            out.append(d)
        return out

    async def get_eval_run(self, run_id: int) -> Optional[dict[str, Any]]:
        cur = await self.bg_ro_conn.execute("SELECT * FROM eval_runs WHERE id = ?", (int(run_id),))
        r = await cur.fetchone()
        if not r:
            return None
        d = dict(r)
        for jc, k in (("category_scores_json", "category_scores"), ("meta_json", "meta")):
            try:
                d[k] = json.loads(d.get(jc) or "{}")
            except Exception:
                d[k] = {}
        cur_c = await self.bg_ro_conn.execute(
            "SELECT * FROM eval_case_results WHERE run_id = ? ORDER BY id ASC",
            (int(run_id),),
        )
        cases = []
        for cr in await cur_c.fetchall():
            cd = dict(cr)
            cd["passed"] = bool(cd.get("passed"))
            try:
                cd["tools"] = json.loads(cd.get("tools_json") or "[]")
            except Exception:
                cd["tools"] = []
            cases.append(cd)
        d["cases"] = cases
        return d

    async def update_eval_run_examiner_overlay(
        self,
        run_id: int,
        *,
        case_overrides: list[dict[str, Any]],
        summary: str = "",
        examiner: str = "antigravity",
    ) -> Optional[dict[str, Any]]:
        """Overlay qualitative Chief Examiner (Antigravity) grades onto an existing eval run."""
        existing = await self.get_eval_run(run_id)
        if not existing:
            return None
        ov_map = {str(x.get("case_id") or "").strip(): x for x in (case_overrides or ()) if x.get("case_id")}
        async with self._write_lock:
            for c in existing.get("cases") or []:
                cid = str(c.get("case_id") or "")
                ov = ov_map.get(cid)
                if not ov:
                    continue
                passed = 1 if ov.get("passed") else 0
                sc = round(max(0.0, min(100.0, float(ov.get("score") if ov.get("score") is not None else (100.0 if passed else 0.0)))), 1)
                note = str(ov.get("detail") or ov.get("note") or "").strip()
                err = str(ov.get("error") or "").strip()
                new_detail = f"[{examiner}] {note}" if note else str(c.get("detail") or "")
                await self.conn.execute(
                    "UPDATE eval_case_results SET passed=?, score=?, detail=?, error=? WHERE run_id=? AND case_id=?",
                    (passed, sc, new_detail[:600], (err or str(c.get("error") or ""))[:300], int(run_id), cid),
                )
            cur_c = await self.conn.execute(
                "SELECT category, passed, score FROM eval_case_results WHERE run_id=?",
                (int(run_id),),
            )
            rows = list(await cur_c.fetchall())
            total = len(rows)
            passed_cnt = sum(1 for r in rows if int(r["passed"] or 0))
            overall = round(sum(float(r["score"] or 0.0) for r in rows) / max(1, total), 1) if total else 0.0
            cat_agg: dict[str, dict[str, Any]] = {}
            for r in rows:
                ck = str(r["category"] or "other")
                b = cat_agg.setdefault(ck, {"passed": 0, "total": 0, "_sum": 0.0})
                b["total"] += 1
                b["passed"] += 1 if int(r["passed"] or 0) else 0
                b["_sum"] += float(r["score"] or 0.0)
            cat_scores = {
                k: {"passed": v["passed"], "total": v["total"], "score": round(v["_sum"] / max(1, v["total"]), 1)}
                for k, v in cat_agg.items()
            }
            meta = dict(existing.get("meta") or {})
            meta["examiner_reviewed"] = True
            meta["examiner"] = examiner
            meta["examiner_ts"] = time.time()
            new_sum = summary.strip() or f"{existing.get('summary') or ''} · Проверено {examiner}: {passed_cnt}/{total} ({overall}/100)"
            await self.conn.execute(
                """
                UPDATE eval_runs
                SET passed_cases=?, overall_score=?, category_scores_json=?, summary=?, meta_json=?
                WHERE id=?
                """,
                (
                    passed_cnt,
                    overall,
                    json.dumps(cat_scores, ensure_ascii=False),
                    new_sum[:600],
                    json.dumps(meta, ensure_ascii=False, default=str)[:32000],
                    int(run_id),
                ),
            )
            await self.conn.commit()
        return await self.get_eval_run(run_id)

    async def save_ai_review(
        self,
        *,
        chat_id: int = 0,
        reviewer: str = "antigravity",
        bot_version: str = "",
        reviewed_ids: Optional[list[int]] = None,
        from_trace_id: int = 0,
        to_trace_id: int = 0,
        turns_reviewed: int = 0,
        anomalies_reviewed: int = 0,
        overall_score: float = 0.0,
        auto_index_at_review: Optional[float] = None,
        scores: Optional[dict[str, float]] = None,
        summary: str = "",
        findings: Optional[list[dict[str, Any]]] = None,
        action_items: Optional[list[dict[str, Any]]] = None,
    ) -> int:
        if not bot_version:
            from .telemetry import get_bot_version
            bot_version = get_bot_version()
        selected = sorted(set(int(x) for x in (reviewed_ids or [])))
        if selected:
            from_trace_id,to_trace_id,turns_reviewed=selected[0],selected[-1],len(selected)
        norm_actions: list[dict[str, Any]] = []
        for idx, it in enumerate(action_items or (), 1):
            if not isinstance(it, dict):
                continue
            norm_actions.append({
                "id": str(it.get("id") or f"act_{idx}"),
                "priority": str(it.get("priority") or "P1").upper()[:4],
                "title": str(it.get("title") or "")[:180],
                "detail": str(it.get("detail") or "")[:600],
                "status": str(it.get("status") or "open")[:16],
            })
        async with self._write_lock:
            cur = await self.conn.execute(
                """
                INSERT INTO ai_reviews(
                    ts, chat_id, reviewer, bot_version, from_trace_id, to_trace_id,
                    turns_reviewed, anomalies_reviewed, overall_score, auto_index_at_review,
                    scores_json, summary, findings_json, action_items_json, status
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'completed')
                """,
                (
                    time.time(), int(chat_id or 0), str(reviewer or "antigravity")[:32],
                    str(bot_version or "")[:24], int(from_trace_id or 0), int(to_trace_id or 0),
                    int(turns_reviewed or 0), int(anomalies_reviewed or 0),
                    round(float(overall_score or 0.0), 1),
                    (float(auto_index_at_review) if auto_index_at_review is not None else None),
                    json.dumps(scores or {}, ensure_ascii=False),
                    str(summary or "")[:3000],
                    json.dumps(findings or [], ensure_ascii=False, default=str)[:16000],
                    json.dumps(norm_actions, ensure_ascii=False)[:8000],
                ),
            )
            if from_trace_id and to_trace_id and turns_reviewed:
                covered = await self.conn.execute("""SELECT id FROM turn_traces
                    WHERE id BETWEEN ? AND ? AND (?=0 OR chat_id=?)""",
                    (from_trace_id,to_trace_id,chat_id,chat_id))
                ids = await covered.fetchall()
                if selected:
                    wanted=set(selected)
                    ids=[r for r in ids if r[0] in wanted]
                if len(ids) == turns_reviewed:
                    await self.conn.executemany("INSERT OR IGNORE INTO review_coverage VALUES(?,?)",
                                                [(i[0],cur.lastrowid) for i in ids])
            await self.conn.commit()
            return int(cur.lastrowid or 0)

    @staticmethod
    def _hydrate_ai_review(row: Any) -> dict[str, Any]:
        d = dict(row)
        for jc, k, fb in (
            ("scores_json", "scores", {}),
            ("findings_json", "findings", []),
            ("action_items_json", "action_items", []),
        ):
            try:
                d[k] = json.loads(d.get(jc) or json.dumps(fb))
            except Exception:
                d[k] = fb
        return d

    async def list_ai_reviews(self, *, chat_id: Optional[int] = None, limit: int = 20) -> list[dict[str, Any]]:
        if chat_id is not None and int(chat_id) != 0:
            cur = await self.bg_ro_conn.execute(
                "SELECT * FROM ai_reviews WHERE chat_id IN (?, 0) ORDER BY id DESC LIMIT ?",
                (int(chat_id), max(1, min(100, int(limit or 20)))),
            )
        else:
            cur = await self.bg_ro_conn.execute(
                "SELECT * FROM ai_reviews ORDER BY id DESC LIMIT ?",
                (max(1, min(100, int(limit or 20))),),
            )
        return [self._hydrate_ai_review(r) for r in await cur.fetchall()]

    async def get_ai_review(self, review_id: int) -> Optional[dict[str, Any]]:
        cur = await self.bg_ro_conn.execute("SELECT * FROM ai_reviews WHERE id = ?", (int(review_id),))
        r = await cur.fetchone()
        return self._hydrate_ai_review(r) if r else None

    async def update_ai_review_action_status(self, review_id: int, item_id: str, status: str) -> Optional[dict[str, Any]]:
        rev = await self.get_ai_review(review_id)
        if not rev:
            return None
        st_norm = status if status in ("open", "done", "ignored") else "open"
        items = list(rev.get("action_items") or [])
        found = False
        for it in items:
            if str(it.get("id")) == str(item_id):
                it["status"] = st_norm
                found = True
                break
        if not found:
            return None
        async with self._write_lock:
            await self.conn.execute(
                "UPDATE ai_reviews SET action_items_json = ? WHERE id = ?",
                (json.dumps(items, ensure_ascii=False)[:8000], int(review_id)),
            )
            await self.conn.commit()
        rev["action_items"] = items
        return rev

    async def get_ai_reviewer_status(self, *, chat_id: Optional[int] = None) -> dict[str, Any]:
        from .scenes import get_ai_reviewer_status
        return await get_ai_reviewer_status(self,chat_id=chat_id)
