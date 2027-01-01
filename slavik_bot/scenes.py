"""Read-only reconstruction and explicit human/examiner annotations."""

import asyncio
import json
import math
import re
import time
import zlib

from .analysis_jobs import rows
from .flight import clean, DAY


def technical(trace):
    if trace.get("chat_id", 0) > 0 or trace.get("ts", 0) < time.time() - 14 * DAY:
        for k in (
            "trigger_text",
            "final_text",
            "reasoning_preview",
            "steps_json",
            "recall_json",
            "recall",
            "steps",
        ):
            trace.pop(k, None)
        if trace.get("error"):
            trace["error"] = "error"
    trace.pop("reasoning_preview", None)
    return trace


async def page(
    db, *, chat_id=0, after=0, through=None, limit=100, version="", category="", since=0, until=0, pending=True
):
    filters = ["id>?"]
    args = [after]
    if through is None:
        through = (await rows(db, "SELECT coalesce(max(id),0) n FROM turn_traces"))[0]["n"]
    filters.append("id<=?")
    args.append(through)
    for key, value in (
        ("chat_id=", chat_id),
        ("bot_version=", version),
        ("trigger_kind=", category),
        ("ts>=", since),
        ("ts<", until),
    ):
        if value:
            filters.append(key + "?")
            args.append(value)
    if pending:
        filters.append("id NOT IN (SELECT trace_id FROM review_coverage)")
    n = max(1, min(200, limit))
    items = await rows(
        db, "SELECT * FROM turn_traces WHERE " + " AND ".join(filters) + " ORDER BY id LIMIT ?", *args, n + 1
    )
    turns = [technical(db._hydrate_turn_trace_row(t)) for t in items[:n]]
    for t in turns:
        for k in list(t):
            if k.endswith("_json"):
                del t[k]
    return dict(
        through=through,
        next_after=turns[-1]["id"] if len(items) > n else None,
        turns=await asyncio.to_thread(clean, turns),
    )


def unpack(spans):
    result = []
    for r in spans:
        raw = r.pop("data")
        r.pop("slot")
        if not result or result[-1]["id"] != r["id"]:
            result.append(dict(r, parts=[]))
        if raw:
            result[-1]["parts"].append(json.loads(zlib.decompress(raw)))
    for r in result:
        parts = r.pop("parts")
        if len(parts) >= 2 and r["kind"] == "model.input":
            r["data"] = dict(parts[0], tools=parts[1], messages=parts[2:])
        else:
            r["data"] = parts[0] if parts else None
    return result


def task_summary(spans, delivery, started):
    """Separate observable actions from conclusions that need a human review."""
    steps, signals, progress, drafts, requirements = [], [], set(), [], []
    queued = reacted = False
    result = None
    for s in spans:
        kind = s["kind"]
        d = s["data"] if isinstance(s.get("data"), dict) else {}
        if kind.startswith("tool."):
            action = (d.get("args") or {}).get("action")
            state = d.get("status")
            queued |= state == "queued"
            if kind == "tool.chat_update":
                progress.update(d.get("sent_ids") or [])
            if kind == "tool.analysis_job" and action in ("amend", "add_source", "compare"):
                requirements.append({"change": d["args"], "status": state, "verified": None})
                if s["ok"] == 0:
                    signals.append("amendment_failed")
        elif kind == "style.edit":
            drafts.append(d)
        elif kind == "ledger":
            reacted |= bool(d.get("reactions"))
        elif kind == "answer.result":
            result = d
        elif kind == "art.selected" and d.get("qa"):
            requirements.append({"visual_qa": d["qa"], "verified": None})
        elif kind == "started" and d.get("trigger"):
            requirements.append({"request": d["trigger"], "verified": None})
        if kind.startswith(("tool.", "art.", "analysis.", "answer.", "voice.")) or kind in (
                "started", "context", "style.edit", "ledger", "research.step", "model.output"):
            steps.append(dict(at_ms=round(1000*(s["ts"]-started)), kind=kind,
                              status=d.get("status"), ok=s["ok"], ms=s["ms"], job=s["job_id"]))
    delivered = [r for r in delivery if r["msg_id"] not in progress]
    if any(r["verified"] == 0 for r in delivery):
        signals.append("destination_mismatch")
    if result and not delivered and not queued and not reacted:
        if result.get("final") and not result.get("suppressed"):
            signals.append("no_receipt")
        if drafts:
            signals.append("draft_without_delivery")
    def delay(rows):
        return max(0, round(1000*(min(r["ts"] for r in rows)-started))) if rows else None

    return dict(stages=steps, signals=signals, requirements=requirements, edits=drafts, final=result,
                first_receipt_ms=delay(delivery), first_non_progress_ms=delay(delivered),
                queued_without_receipt=queued and not delivered, reacted=reacted)


async def scene(db, ref, chat_id=0, before=30, after=15):
    ref = ref.strip()
    match = re.fullmatch(r"(?:https?://)?t\.me/(c/\d+|[\w]+)/(?:\d+/)?(\d+)(?:\?.*)?", ref)
    if match:
        name, mid = match.groups()
        if name.startswith("c/"):
            chat_id = int("-100" + name[2:])
        else:
            chats = await rows(db, "SELECT chat_id FROM chats WHERE lower(username)=lower(?)", name)
            if len(chats) != 1:
                return None
            chat_id = chats[0]["chat_id"]
        ref = "msg:" + mid
    if ref.startswith("msg:") and ref[4:].isdigit():
        mid = int(ref[4:])
        hits = await rows(
            db,
            """SELECT turn_id,0 AS priority FROM delivery_receipts WHERE chat_id=? AND msg_id=?
            UNION ALL SELECT turn_id,2 FROM task_runs WHERE chat_id=? AND msg_id=?
            UNION ALL SELECT turn_id,CASE WHEN trigger_kind='art_bg' THEN 3 ELSE 1 END
            FROM turn_traces WHERE chat_id=? AND trigger_msg_id=? AND turn_id!='' ORDER BY priority LIMIT 1""",
            chat_id,
            mid,
            chat_id,
            mid,
            chat_id,
            mid,
        )
        if not hits:
            return None
        ref = hits[0]["turn_id"]
    turn = await db.get_turn_trace_by_turn_id(ref)
    if not turn and ref.lstrip("#").isdigit():
        found = await rows(db, "SELECT * FROM turn_traces WHERE id=?", ref.lstrip("#"))
        if found:
            turn = db._hydrate_turn_trace_row(found[0])
    tid = (turn or {}).get("turn_id") or ref
    runs = await rows(
        db, "SELECT * FROM task_runs WHERE turn_id=? OR task_id=? ORDER BY turn_id=? DESC,ts", tid, tid, tid
    )
    if not turn and not runs:
        return None
    run = runs[0] if runs else {}
    cid = (turn or run)["chat_id"]
    mid = (turn or {}).get("trigger_msg_id") or run.get("msg_id", 0)
    tid = run.get("turn_id", tid)
    task = run.get("task_id", tid)
    ts = (turn or run)["ts"]
    cutoff = time.time() - 14 * DAY
    detail = cid < 0 and ts >= cutoff
    data = {
        "turn": technical(turn or {}),
        "turn_id": tid,
        "task_id": task,
        "chat_id": cid,
        "msg_id": mid,
        "source": "captured"
        if detail and run and not run["incomplete"]
        else "partial"
        if detail
        else "metrics",
        "timeline": [],
        "spans": [],
    }
    data["recorder"] = {r["key"]: r["value"] for r in await rows(db, "SELECT * FROM recorder_stats")}
    data["tasks"] = await rows(
        db, "SELECT * FROM task_runs WHERE task_id=? AND chat_id=? ORDER BY ts", task, cid
    )
    data["delivery"] = await rows(
        db,
        """SELECT * FROM delivery_receipts WHERE chat_id=? AND
        (turn_id=? OR turn_id IN (SELECT turn_id FROM task_runs WHERE task_id=?))""",
        cid,
        tid,
        task,
    )
    data["usage"] = await rows(
        db,
        """SELECT subsystem,model,input_tokens,cached_tokens,output_tokens,
        reasoning_tokens,latency_ms,ok,cost_usd,cost_rub FROM model_usage_log WHERE turn_id=? AND chat_id=?""",
        tid,
        cid,
    )
    if data["tasks"]:
        data["elapsed_ms"] = int(
            1000 * max(0, max([d["ts"] for d in data["delivery"]] + [ts]) - data["tasks"][0]["ts"])
        )
    proofs = [d["verified"] for d in data["delivery"]]
    data["outcome"] = dict(
        executed=bool(turn),
        artifact_created=None,
        requirements_verified=None,
        delivered=True if proofs else None,
        delivery_verified=False if 0 in proofs else True if proofs and all(proofs) else None,
        issues=(turn or {}).get("tool_errors_count", 0),
    )
    if not detail:
        data["turn"] = {
            k: v
            for k, v in data["turn"].items()
            if not k.endswith("_json") and k not in ("trigger_text", "final_text", "steps", "recall", "error")
        }
        return data
    raw = await rows(
        db,
        """SELECT s.*,c.slot,b.data FROM trace_spans s LEFT JOIN context_snapshots c
        USING(span_id) LEFT JOIN trace_blobs b USING(hash) WHERE s.turn_id=? ORDER BY s.id,c.slot""",
        tid,
    )
    data["spans"] = await asyncio.to_thread(unpack, raw)
    data["review"] = task_summary(data["spans"], data["delivery"],
                                  data["tasks"][0]["ts"] if data["tasks"] else ts)
    data["usage_by_model"] = await rows(
        db, """SELECT subsystem,model,count(*) calls,sum(input_tokens) inputs,sum(output_tokens) outputs,
               sum(cached_tokens) cached,sum(latency_ms) ms,sum(cost_usd) usd,sum(cost_rub) rub
               FROM model_usage_log WHERE chat_id=? AND (turn_id=? OR turn_id IN
               (SELECT turn_id FROM task_runs WHERE task_id=? AND chat_id=?)) GROUP BY subsystem,model""",
        cid, tid, task, cid)
    if any(s["artifact_id"] for s in data["spans"]):
        data["outcome"]["artifact_created"] = True
    if turn:
        data["legacy_steps_incomplete"] = False
        try:
            json.loads(turn.get("steps_json", "[]"))
        except ValueError:
            data["legacy_steps_incomplete"] = True
    data["edits"] = await rows(
        db,
        "SELECT msg_id,old_text,new_text,edited_at FROM message_edits WHERE chat_id=? AND msg_id=? AND edited_at>=?",
        cid,
        mid,
        cutoff,
    )
    data["art"] = await rows(
        db,
        """SELECT a.* FROM art_generations a JOIN delivery_receipts d
        USING(chat_id,msg_id) WHERE a.chat_id=? AND d.turn_id=? AND a.created_at>=?""",
        cid,
        tid,
        cutoff,
    )
    data["feedback"] = await rows(
        db, "SELECT * FROM chat_feedback WHERE turn_id=? AND chat_id=? ORDER BY ts", tid, cid
    )
    data["decisions"] = await rows(db, "SELECT * FROM decision_log WHERE turn_id=? AND chat_id=?", tid, cid)
    data["grades"] = await rows(db, "SELECT * FROM scene_evaluations WHERE turn_id=? ORDER BY id DESC", tid)
    tail = next((s["data"]["tail"] for s in data["spans"] if s["kind"] == "context" and s["data"]), None)
    query = """SELECT msg_id,thread_id,ts,sender_name,reply_to_msg_id,text,media_type,media_desc,is_bot
        FROM messages WHERE chat_id=? AND ts>=? AND msg_id"""
    left = await rows(
        db, query + "<=? ORDER BY msg_id DESC LIMIT ?", cid, cutoff, mid, max(1, min(before + 1, 301))
    )
    right = await rows(db, query + ">? ORDER BY msg_id LIMIT ?", cid, cutoff, mid, max(0, min(after, 300)))
    for msg in left[::-1] + right:
        msg["in_tail"] = msg["msg_id"] in tail if tail is not None else None
        data["timeline"].append(msg)
    return await asyncio.to_thread(clean, data)


async def compare(db, chat_id=0, since=0):
    items = await rows(
        db,
        """SELECT bot_version,trigger_kind,total_ms,tool_errors_count,cost_usd,
        id IN (SELECT trace_id FROM review_coverage) reviewed FROM turn_traces
        WHERE (?=0 OR chat_id=?) AND ts>=? ORDER BY total_ms""",
        chat_id,
        chat_id,
        since,
    )
    groups = {}
    for item in items:
        groups.setdefault((item["bot_version"], item["trigger_kind"]), []).append(item)
    result = []
    for (version, kind), group in groups.items():
        n = len(group)
        result.append(
            dict(
                version=version,
                kind=kind,
                n=n,
                reviewed=sum(i["reviewed"] for i in group),
                tool_errors=sum(i["tool_errors_count"] for i in group),
                estimated_usd=round(sum(i["cost_usd"] for i in group), 4),
                **{f"p{p}_ms": group[math.ceil(n * p / 100) - 1]["total_ms"] for p in (50, 90, 95)},
            )
        )
    return sorted(result, key=lambda x: -x["n"])


async def get_ai_reviewer_status(self, *, chat_id: int | None = None) -> dict:
    """Compute unreviewed turns/anomalies watermark & whether Antigravity should be called."""
    thr_turns = max(5, min(500, int(float(await self.get_setting("ai_review_threshold_turns", "25") or 25))))
    thr_anom = max(1, min(100, int(float(await self.get_setting("ai_review_threshold_anomalies", "6") or 6))))
    dm_enabled = int(float(await self.get_setting("ai_review_dm_enabled", "1") or 1))
    last_dm_ts = float(await self.get_setting("ai_review_last_dm_ts", "0") or 0.0)

    cid_q = int(chat_id) if (chat_id is not None and int(chat_id) != 0) else None
    if cid_q is not None:
        cur_r = await self.bg_ro_conn.execute(
            "SELECT * FROM ai_reviews WHERE chat_id IN (?, 0) ORDER BY id DESC LIMIT 1",
            (cid_q,),
        )
    else:
        cur_r = await self.bg_ro_conn.execute("SELECT * FROM ai_reviews ORDER BY id DESC LIMIT 1")
    last_row = await cur_r.fetchone()
    last_rev = self._hydrate_ai_review(last_row) if last_row else None
    watermark_id = int(last_rev["to_trace_id"]) if last_rev else 0

    if cid_q is not None:
        cur_c = await self.bg_ro_conn.execute(
            """
            SELECT COUNT(*) AS n,
                   SUM(CASE WHEN anomaly_score >= 20 OR error != '' THEN 1 ELSE 0 END) AS anom,
                   SUM(CASE WHEN error != '' THEN 1 ELSE 0 END) AS errs,
                   MAX(id) AS max_id,
                   MIN(id) AS min_id
            FROM turn_traces
            WHERE id NOT IN (SELECT trace_id FROM review_coverage) AND chat_id = ?
            """,
            (cid_q,),
        )
    else:
        cur_c = await self.bg_ro_conn.execute(
            """
            SELECT COUNT(*) AS n,
                   SUM(CASE WHEN anomaly_score >= 20 OR error != '' THEN 1 ELSE 0 END) AS anom,
                   SUM(CASE WHEN error != '' THEN 1 ELSE 0 END) AS errs,
                   MAX(id) AS max_id,
                   MIN(id) AS min_id
            FROM turn_traces
            WHERE id NOT IN (SELECT trace_id FROM review_coverage)
            """,
        )
    rc = await cur_c.fetchone()
    unrev_turns = int((rc["n"] if rc else 0) or 0)
    unrev_anom = int((rc["anom"] if rc else 0) or 0)
    unrev_errs = int((rc["errs"] if rc else 0) or 0)
    max_tid = int((rc["max_id"] if rc else 0) or watermark_id)
    min_tid = int((rc["min_id"] if rc else 0) or 0)

    if min_tid:
        watermark_id = min_tid - 1
    reasons: list[str] = []
    if unrev_turns >= thr_turns:
        reasons.append(f"накопилось {unrev_turns}/{thr_turns} новых ходов")
    if unrev_anom >= thr_anom:
        reasons.append(f"накопилось {unrev_anom}/{thr_anom} подозрительных/нерациональных ходов")
    needs_review = bool(reasons)

    scope_hint = f" по чату {cid_q}" if cid_q is not None else " по всем чатам"
    prompt_cmd = (
        f"Проведи качественное ИИ-ревью Славика{scope_hint}: накопилось {unrev_turns} ходов "
        f"(аномалий: {unrev_anom}, ошибок: {unrev_errs}, trace_id {min_tid or watermark_id}..{max_tid}). "
        "Забери пакет через scripts/ai_review_cli.py export --scenes, оцени рациональность тулов, память, токены, Decision-1 и запиши вердикт обратно через submit."
    )
    return {
        "needs_review": needs_review,
        "reasons": reasons,
        "unreviewed_turns": unrev_turns,
        "unreviewed_anomalies": unrev_anom,
        "unreviewed_errors": unrev_errs,
        "watermark_trace_id": watermark_id,
        "latest_trace_id": max_tid,
        "threshold_turns": thr_turns,
        "threshold_anomalies": thr_anom,
        "dm_enabled": bool(dm_enabled),
        "last_dm_ts": last_dm_ts,
        "prompt_for_antigravity": prompt_cmd,
        "last_review": last_rev,
    }
