"""Passive Chat Observer (v35.9): Idle-Only Background Information & Lore Learner.

Closes the gap between:
- `afterthought.py` (which only sees turns where Slavik replied — ~1-2% of active group traffic)
- `dream.py` (which runs once per night over a bounded slice)

Design principles:
- Strictly idle-gated (called only from `run_idle_sleep_scheduler` when `active_turns == 0`).
- Zero-cost Python information-density filter discards ~95% of casual flood before any LLM call.
- Uses the cheapest configured `aux_model` (e.g. `custom/deepseek-v4.1-flash-1017`), bounded by
  a daily global cap (default 24 passes/day across all chats) and per-chat 25-min cooldown.
- Strict anti-hallucination verifier: every extracted item MUST cite a real `src_msg_id` (and
  real `user_id` for people facts) present in the exact inspected window; erasure fences are
  honored strictly; all items are written with `share_scope="local"` (zero cross-chat leakage)
  and `AuthorityTier.INFERRED_OR_JOKE` so inferred observations never overwrite confirmed facts.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Sequence

from ..telemetry import emit_event
from .equations import AuthorityTier
from .continuity import BATCH_FORMAT, apply_batch, load_registry, verify_relations, save_relations

log = logging.getLogger("slavik.bg_observer")
TZ_LOCAL = timezone(timedelta(hours=5))

DEFAULT_MIN_NEW_MSGS = 35
DEFAULT_MIN_INTERVAL_SEC = 25 * 60.0
DEFAULT_DAILY_CAP = 24
MAX_WINDOW_FETCH = 160
MAX_PROMPT_LINES = 40
MAX_PEOPLE_PER_PASS = 3
MAX_FACTS_PER_PASS = 4

_URL_RE = re.compile(r"(?:https?://|t\.me/)[^\s<>\"')]+", re.I)
_INFO_CUE_RE = re.compile(
    r"\b(?:кстати|оказывается|вышел|вышла|вышло|релиз|анонс|забанили|разбанили|уволили|"
    r"переехал|новая\s+ав|зовите\s+меня|мой\s+ник|на\s+стриме|в\s+новом\s+патче|"
    r"лор|канон|спойлер|слышали|новост|обновили|слили|подтвердил|официально)\b",
    re.I,
)
_NOISE_ONLY_RE = re.compile(
    r"^(?:[ахахвхпхы]+|лол|кек|ок+|пон+|да+|нет+|ес+|жиза|база|плюс|минус|\++|-+|топ|кайф|найс|спс|пасиба|ага|угу|ого|блин|блять|сука|пиздец|нахуй|хз|лан|ладно|ну|че|чё|ээ+|\.+|\?+|!+|\s)+$",
    re.I,
)
_WORD_RE = re.compile(r"[а-яёa-z0-9]{3,}", re.I)


def _today_local_str() -> str:
    return datetime.now(TZ_LOCAL).strftime("%Y-%m-%d")


def _count_reactions(raw_rx: Any) -> int:
    if not raw_rx:
        return 0
    try:
        obj = json.loads(raw_rx) if isinstance(raw_rx, str) else raw_rx
        if isinstance(obj, dict):
            counts = obj.get("counts") if isinstance(obj.get("counts"), dict) else obj
            return sum(int(v) for v in counts.values() if isinstance(v, (int, float)) and v > 0)
    except Exception:
        return 0
    return 0


def score_message_info_density(row: dict[str, Any]) -> float:
    """Zero-LLM heuristic score of how likely a passive message carries durable info, news, lore, or user facts."""
    if row.get("is_bot"):
        return 0.0
    txt = str(row.get("text") or "").strip()
    mdesc = str(row.get("media_desc") or "").strip()
    mtype = str(row.get("media_type") or "").strip().lower()
    if mtype == "system_quota_notice":
        return 0.0
    if not txt and not mdesc:
        return 0.0
    if txt and _NOISE_ONLY_RE.match(txt) and not mdesc and _count_reactions(row.get("reactions_json")) < 3:
        return 0.0

    score = 0.0
    if txt.startswith("[переслано"):
        score += 4.0
    if _URL_RE.search(txt):
        score += 2.8
    rx_n = _count_reactions(row.get("reactions_json"))
    if rx_n >= 4:
        score += 3.5
    elif rx_n >= 2:
        score += 2.2
    if len(txt) >= 140:
        score += 2.5
    elif len(txt) >= 75:
        score += 1.6
    if _INFO_CUE_RE.search(txt):
        score += 2.0
    if mdesc and len(mdesc) >= 35 and mtype not in ("стикер", "sticker"):
        score += 1.4
    return round(score, 2)


def select_dense_window(
    rows: Sequence[dict[str, Any]],
    *,
    min_signal_score: float = 2.4,
    max_lines: int = MAX_PROMPT_LINES,
) -> tuple[list[dict[str, Any]], int]:
    """Select compact +/-1 context windows around high-signal messages. Returns (selected_rows, high_signal_count)."""
    ordered = list(rows or ())
    if not ordered:
        return [], 0
    scores = [score_message_info_density(r) for r in ordered]
    high_idxs = [i for i, sc in enumerate(scores) if sc >= min_signal_score]
    if not high_idxs:
        return [], 0
    # Prioritize highest-density anchors if there are many
    ranked_anchors = sorted(high_idxs, key=lambda i: (-scores[i], -i))
    chosen_idxs: set[int] = set()
    for idx in ranked_anchors:
        for nb in (idx - 1, idx, idx + 1):
            if 0 <= nb < len(ordered):
                chosen_idxs.add(nb)
        if len(chosen_idxs) >= max_lines:
            break
    selected = [ordered[i] for i in sorted(chosen_idxs)[:max_lines]]
    return selected, len(high_idxs)


def _parse_json_obj(raw: str) -> Optional[dict[str, Any]]:
    s = (raw or "").strip()
    if not s:
        return None
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.S).strip()
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", s)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
    return None


def _tokens_set(text: str) -> set[str]:
    return {w.lower().replace("ё", "е") for w in _WORD_RE.findall(text or "")}


def _is_near_duplicate(candidate: str, existing_texts: Sequence[str]) -> bool:
    c_norm = re.sub(r"\s+", " ", (candidate or "").lower().replace("ё", "е")).strip()
    if not c_norm:
        return True
    c_toks = _tokens_set(c_norm)
    if len(c_toks) < 3:
        return False
    for ex in existing_texts:
        e_norm = re.sub(r"\s+", " ", (ex or "").lower().replace("ё", "е")).strip()
        if not e_norm:
            continue
        if c_norm in e_norm or e_norm in c_norm:
            return True
        e_toks = _tokens_set(e_norm)
        if not e_toks:
            continue
        inter = len(c_toks & e_toks)
        union = len(c_toks | e_toks)
        if union > 0 and (inter / union) >= 0.62:
            return True
    return False


def verify_observer_output(
    parsed: Optional[dict[str, Any]],
    *,
    valid_msg_ids: set[int],
    valid_user_ids: set[int],
    fenced_user_ids: set[int],
    existing_statements: Sequence[str] = (),
) -> tuple[dict[str, Any], dict[str, int]]:
    """Verify every extracted observation against real msg_ids, user_ids, fences, and existing memory."""
    out: dict[str, Any] = {"people": [], "facts_and_memes": [], "pulse_update": ""}
    stats = {"dropped_bad_msg": 0, "dropped_bad_user": 0, "dropped_dup": 0, "kept_people": 0, "kept_facts": 0}
    if not isinstance(parsed, dict):
        return out, stats

    seen_stmts = list(existing_statements or ())

    for raw_p in (parsed.get("people") or [])[: MAX_PEOPLE_PER_PASS * 2]:
        if len(out["people"]) >= MAX_PEOPLE_PER_PASS or not isinstance(raw_p, dict):
            continue
        try:
            mid = int(raw_p.get("src_msg_id") or 0)
            uid = int(raw_p.get("user_id") or 0)
        except (TypeError, ValueError):
            stats["dropped_bad_msg"] += 1
            continue
        if mid not in valid_msg_ids:
            stats["dropped_bad_msg"] += 1
            continue
        if uid <= 0 or uid not in valid_user_ids or uid in fenced_user_ids:
            stats["dropped_bad_user"] += 1
            continue
        fact = re.sub(r"\s+", " ", str(raw_p.get("fact") or "")).strip()[:220]
        if len(fact) < 12 or _is_near_duplicate(fact, seen_stmts):
            stats["dropped_dup"] += 1
            continue
        cues = [str(c).strip()[:40] for c in (raw_p.get("cues") or []) if str(c).strip()][:5]
        out["people"].append({"user_id": uid, "fact": fact, "cues": cues, "src_msg_id": mid})
        seen_stmts.append(fact)
        stats["kept_people"] += 1

    for raw_f in (parsed.get("facts_and_memes") or [])[: MAX_FACTS_PER_PASS * 2]:
        if len(out["facts_and_memes"]) >= MAX_FACTS_PER_PASS or not isinstance(raw_f, dict):
            continue
        try:
            mid = int(raw_f.get("src_msg_id") or 0)
        except (TypeError, ValueError):
            stats["dropped_bad_msg"] += 1
            continue
        if mid not in valid_msg_ids:
            stats["dropped_bad_msg"] += 1
            continue
        fam = str(raw_f.get("family") or "culture").strip().lower()
        if fam not in ("culture", "atomic"):
            fam = "culture"
        stmt = re.sub(r"\s+", " ", str(raw_f.get("statement") or "")).strip()[:240]
        if len(stmt) < 14 or _is_near_duplicate(stmt, seen_stmts):
            stats["dropped_dup"] += 1
            continue
        cues = [str(c).strip()[:40] for c in (raw_f.get("cues") or []) if str(c).strip()][:6]
        out["facts_and_memes"].append({"family": fam, "statement": stmt, "cues": cues, "src_msg_id": mid})
        seen_stmts.append(stmt)
        stats["kept_facts"] += 1

    pulse = re.sub(r"\s+", " ", str(parsed.get("pulse_update") or "")).strip()[:320]
    if len(pulse) >= 18:
        out["pulse_update"] = pulse

    return out, stats


async def _append_bg_log(db: Any, entry: dict[str, Any], *, max_entries: int = 40) -> None:
    try:
        raw = await db.get_setting("bg_learning_recent_json", "[]")
        arr = json.loads(raw or "[]")
        if not isinstance(arr, list):
            arr = []
    except Exception:
        arr = []
    arr.insert(0, entry)
    try:
        await db.set_setting("bg_learning_recent_json", json.dumps(arr[:max_entries], ensure_ascii=False))
    except Exception:
        pass


async def run_passive_chat_observer(
    db: Any,
    memory_engine: Any,
    llm: Any,
    chat_id: int,
    *,
    force: bool = False,
    model_override: str = "",
    min_new_msgs: int = DEFAULT_MIN_NEW_MSGS,
    min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC,
    daily_cap: int = DEFAULT_DAILY_CAP,
) -> dict[str, Any]:
    """Run one idle passive observation pass for `chat_id` over unread non-bot chatter."""
    cid = int(chat_id)
    now = time.time()
    today_s = _today_local_str()

    if not force:
        if str(await db.get_setting("bg_learning_enabled", "1")).strip() == "0":
            return {"ok": True, "skipped": "bg_learning_disabled", "chat_id": cid}
        chat = await db.get_chat(cid)
        if not chat or not int(chat.get("enabled") or 0):
            return {"ok": True, "skipped": "chat_disabled", "chat_id": cid}
        # Respect global daily budget across all chats
        cap_eff = int(await db.get_setting("bg_observer_daily_cap", str(daily_cap)) or daily_cap)
        used_key = f"bg_observer_runs_{today_s}"
        used_today = int(await db.get_setting(used_key, "0") or 0)
        if cap_eff > 0 and used_today >= cap_eff:
            return {"ok": True, "skipped": "daily_cap_reached", "chat_id": cid, "used_today": used_today}
        last_ts = float(await db.get_setting(f"bg_observer_last_ts_{cid}", "0") or 0.0)
        if last_ts > 0 and (now - last_ts) < float(min_interval_sec):
            return {"ok": True, "skipped": "cooldown", "chat_id": cid}
    else:
        chat = await db.get_chat(cid) or {"chat_id": cid, "title": str(cid)}

    await memory_engine.ensure_schema()
    cursor_key = f"bg_observer_cursor_{cid}"
    try:
        cursor_mid = int(await db.get_setting(cursor_key, "0") or 0)
    except (TypeError, ValueError):
        cursor_mid = 0

    since_ts = now - 12 * 3600.0
    cur = await db.ro_conn.execute(
        """
        SELECT msg_id, sender_id, sender_name, reply_to_msg_id, text, media_type, media_desc, reactions_json, ts, is_bot
        FROM messages
        WHERE chat_id = ? AND msg_id > ? AND ts >= ?
        ORDER BY msg_id ASC
        LIMIT ?
        """,
        (cid, cursor_mid, since_ts, MAX_WINDOW_FETCH),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if not rows:
        return {"ok": True, "skipped": "no_new_messages", "chat_id": cid}

    max_mid = max(int(r["msg_id"]) for r in rows)
    non_bot_rows = [r for r in rows if not r.get("is_bot")]

    authors = {row["sender_id"] for row in non_bot_rows if row["sender_id"] > 0}
    bundle = await memory_engine._load_eligible_bundle(cid)
    linked = authors.intersection(bundle.stories_by_user)
    notes = await memory_engine.ro_conn.execute("""SELECT DISTINCT user_id FROM relationship_events
        WHERE chat_id=? AND status='accepted' AND unresolved_note!=''
        AND user_id IN (SELECT value FROM json_each(?))""", (cid, json.dumps(sorted(authors))))
    linked.update(row["user_id"] for row in await notes.fetchall())

    # First-time bootstrap: anchor cursor to recent window without scanning ancient backlog
    if not linked and cursor_mid == 0 and len(non_bot_rows) < min_new_msgs and not force:
        selected_boot, hi_boot = select_dense_window(non_bot_rows)
        if hi_boot < 2:
            await db.set_setting(cursor_key, str(max_mid))
            return {"ok": True, "skipped": "bootstrap_cursor_set", "chat_id": cid}

    selected, high_cnt = select_dense_window(non_bot_rows)
    if linked:
        dense = {r["msg_id"] for r in selected}
        selected = [r for r in non_bot_rows if r["sender_id"] in linked or r["msg_id"] in dense]
        if len(selected) > MAX_PROMPT_LINES:
            selected = selected[:MAX_PROMPT_LINES]
            max_mid = selected[-1]["msg_id"]
    elif not force:
        if len(non_bot_rows) < int(min_new_msgs) and high_cnt < 2:
            return {"ok": True, "skipped": "too_few_signals", "chat_id": cid, "msgs": len(non_bot_rows), "high": high_cnt}
        if high_cnt == 0:
            # Pure casual flood -> advance cursor with ZERO LLM calls!
            await db.set_setting(cursor_key, str(max_mid))
            await db.set_setting(f"bg_observer_last_ts_{cid}", str(now))
            return {"ok": True, "skipped": "zero_signal_flood", "chat_id": cid, "msgs": len(non_bot_rows)}
    elif not selected:
        selected = non_bot_rows[-MAX_PROMPT_LINES:]

    # Respect erasure fences strictly
    fences: dict[int, float] = {}
    try:
        cur_f = await memory_engine.ro_conn.execute(
            "SELECT user_id, MAX(cutoff_ts) AS c FROM memory_erasure_fences WHERE chat_id IN (0, ?) GROUP BY user_id",
            (cid,),
        )
        for fr in await cur_f.fetchall():
            fences[int(fr["user_id"])] = float(fr["c"] or 0.0)
    except Exception:
        pass

    fenced_uids: set[int] = set()
    clean_selected: list[dict[str, Any]] = []
    for r in selected:
        uid = int(r.get("sender_id") or 0)
        cutoff = fences.get(uid, -1.0)
        if cutoff > 0 and float(r.get("ts") or 0.0) <= cutoff:
            fenced_uids.add(uid)
            continue
        clean_selected.append(r)
    if not clean_selected:
        await db.set_setting(cursor_key, str(max_mid))
        await db.set_setting(f"bg_observer_last_ts_{cid}", str(now))
        return {"ok": True, "skipped": "all_fenced", "chat_id": cid}

    valid_msg_ids = {int(r["msg_id"]) for r in clean_selected}
    valid_user_ids = {int(r["sender_id"]) for r in clean_selected if int(r.get("sender_id") or 0) > 0}

    registry = await load_registry(memory_engine, cid, valid_user_ids)
    epochs = await memory_engine.capture_subject_epochs(cid, sorted(registry.people))
    # Pull recent active statements in this chat for deduplication
    existing_stmts: list[str] = []
    try:
        cur_ex = await memory_engine.ro_conn.execute(
            "SELECT statement FROM memory_items WHERE scope_chat_id = ? AND status = 'active' AND kind NOT IN ('open_loop','storyline','operational_skill') AND (family!='experience' OR subject_user_id=0) ORDER BY recorded_at DESC LIMIT 25",
            (cid,),
        )
        existing_stmts = [str(r["statement"] or "") for r in await cur_ex.fetchall() if r["statement"]]
    except Exception:
        pass

    lines: list[str] = []
    for r in clean_selected:
        mid = int(r["msg_id"])
        uid = int(r.get("sender_id") or 0)
        sn = re.sub(r"\s+", " ", str(r.get("sender_name") or "?")).strip()[:28]
        txt = re.sub(r"\s+", " ", str(r.get("text") or "")).strip()[:280]
        md = re.sub(r"\s+", " ", str(r.get("media_desc") or "")).strip()[:120]
        rx_n = _count_reactions(r.get("reactions_json"))
        body = f"{txt} [{r.get('media_type') or 'медиа'}: {md}]".strip() if (txt and md) else (txt or f"[{r.get('media_type') or 'медиа'}: {md}]")
        rx_tag = f" (♥{rx_n})" if rx_n >= 2 else ""
        lines.append(f"#{mid} [uid={uid}] {sn}: {body}{rx_tag}")

    from .outcome_window import claimed
    owned = await claimed(memory_engine, cid, valid_msg_ids)
    existing_block = "\n".join(f"- {s[:140]}" for s in existing_stmts[:15]) or "(пока пусто)"
    chat_title = str((chat or {}).get("title") or cid)[:60]
    prompt = (
        f"Ты фоновый наблюдатель памяти Славика в чате «{chat_title}».\n"
        "Прочитай отобранный фрагмент свежих сообщений и извлеки ТОЛЬКО по-настоящему новую, полезную и долговечную информацию "
        "(новые факты о людях/никах/интересах, новые локальные мемы/лор/события чата, или ключевую новость из пересланного поста).\n"
        "НЕ записывай пустой флуд, разовые шутки без смысла, домыслы или то, что уже есть в памяти.\n"
        "Если ничего нового и стоящего нет — верни пустые массивы и пустой pulse_update!\n\n"
        f"Рабочие форматы обработаны отдельно. Только сюжеты и отношения для сообщений {sorted(owned)}.\n"
        f"УЖЕ В ПАМЯТИ ЧАТА (не дублируй):\n{existing_block}\n\n"
        f"НОВЫЕ СООБЩЕНИЯ:\n" + "\n".join(lines) + "\n\n"
        "Верни ТОЛЬКО валидный JSON без markdown:\n"
        "{\n"
        '  "people": [{"user_id": 123, "fact": "краткий точный факт о человеке на русском", "cues": ["ключ1", "ключ2"], "src_msg_id": 1001}],\n'
        '  "facts_and_memes": [{"family": "culture|atomic", "statement": "краткий факт/мем/событие чата на русском", "cues": ["ключ1"], "src_msg_id": 1002}],\n'
        '  "pulse_update": "1-2 короткие фразы, что главного сегодня обсуждали в чате (или пустая строка)"\n'
        "}\n"
        "Источники фактов и авторы people — из блока НОВЫЕ СООБЩЕНИЯ."
        + BATCH_FORMAT + "\nРеестр участников и открытых сюжетов\n" + registry.render()
    )

    model = (
        (model_override or "").strip()
        or str(await db.get_setting("bg_observer_model", "") or "").strip()
        or str(await db.get_setting("aux_model", "") or "").strip()
        or "custom/deepseek-v4.1-flash-1017"
    )
    t0 = time.monotonic()
    try:
        from ..llm import ihkdev_safety_scope
        with ihkdev_safety_scope(allow_nsfw=bool((chat or {}).get("allow_nsfw")), chat_id=cid):
            res = await llm.chat_complete(
                [{"role": "user", "content": prompt}],
                model=model,
                temperature=0.15,
                max_tokens=700,
                reasoning_effort="none",
                session_key=f"bg_observer_{cid}",
            )
        raw_out = str((res or {}).get("content") or "")
    except Exception as e:
        log.debug("PassiveChatObserver LLM failed chat=%s: %s", cid, e)
        emit_event("bg_observer_run", chat_id=cid, ok=False, data={"error": str(e)[:120], "model": model})
        return {"ok": False, "error": str(e)[:160], "chat_id": cid}

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    parsed = _parse_json_obj(raw_out)
    if parsed is None:
        return {"ok": False, "error": "json_parse_failed", "chat_id": cid}
    if not await memory_engine.epochs_unchanged(cid, epochs):
        return {"ok": True, "skipped": "epochs_changed", "chat_id": cid}
    verified, vstats = verify_observer_output(
        parsed,
        valid_msg_ids=valid_msg_ids,
        valid_user_ids=valid_user_ids,
        fenced_user_ids=fenced_uids,
        existing_statements=existing_stmts,
    )

    applied = {"people": 0, "facts_and_memes": 0, "pulse_updated": 0}
    applied.update(await apply_batch(memory_engine, cid, parsed, registry, valid_msg_ids, epochs))
    relations, refused = verify_relations(parsed, set(registry.people), valid_msg_ids,
                                          {r["msg_id"]: r["sender_id"] for r in clean_selected})
    applied["rejected"] += refused
    applied["relations"] = await save_relations(memory_engine, cid, relations,
        {r["msg_id"]: r["ts"] for r in clean_selected}, epochs, share_scope="local")
    applied = {k: v for k, v in applied.items() if v or k in ("people", "facts_and_memes", "pulse_updated")}
    saved_previews: list[str] = []

    for item in verified["people"]:
        try:
            up = await memory_engine.upsert_memory_item(
                chat_id=cid,
                family="portrait",
                kind="bg_observation",
                subject_user_id=int(item["user_id"]),
                statement=item["fact"],
                associative_cues=item["cues"],
                provenance="inferred",
                authority_tier=int(AuthorityTier.INFERRED_OR_JOKE),
                salience=5,
                source_msg_id=int(item["src_msg_id"]),
                source_event_key=f"bg_obs:{cid}:p:{item['user_id']}:{item['src_msg_id']}",
                snippet=f"bg_observer #{item['src_msg_id']}",
                share_scope="local",
            )
            if up.get("ok"):
                applied["people"] += 1
                saved_previews.append(item["fact"][:100])
        except Exception as pe:
            log.debug("bg_observer person save skipped: %s", pe)

    for item in verified["facts_and_memes"]:
        try:
            up = await memory_engine.upsert_memory_item(
                chat_id=cid,
                family=item["family"],
                kind="bg_observation",
                subject_user_id=0,
                statement=item["statement"],
                associative_cues=item["cues"],
                provenance="inferred",
                authority_tier=int(AuthorityTier.INFERRED_OR_JOKE),
                salience=5,
                source_msg_id=int(item["src_msg_id"]),
                source_event_key=f"bg_obs:{cid}:f:{item['src_msg_id']}:{len(item['statement'])}",
                snippet=f"bg_observer #{item['src_msg_id']}",
                share_scope="local",
            )
            if up.get("ok"):
                applied["facts_and_memes"] += 1
                saved_previews.append(item["statement"][:100])
        except Exception as fe:
            log.debug("bg_observer fact save skipped: %s", fe)

    if verified["pulse_update"]:
        try:
            await db.save_summary(cid, daily_pulse=verified["pulse_update"], pulse_date=today_s)
            applied["pulse_updated"] = 1
        except Exception as pse:
            log.debug("bg_observer pulse save skipped: %s", pse)

    if applied["people"] or applied["facts_and_memes"]:
        try:
            await memory_engine.publish_world_snapshot(cid, force=False)
        except Exception:
            pass
        await _append_bg_log(
            db,
            {
                "kind": "chat_info",
                "ts": now,
                "chat_id": cid,
                "chat_title": chat_title,
                "people": applied["people"],
                "facts": applied["facts_and_memes"],
                "pulse": verified["pulse_update"][:140],
                "samples": saved_previews[:4],
            },
        )

    await db.set_setting(cursor_key, str(max_mid))
    await db.set_setting(f"bg_observer_last_ts_{cid}", str(now))
    if not force:
        used_key = f"bg_observer_runs_{today_s}"
        used_today = int(await db.get_setting(used_key, "0") or 0)
        await db.set_setting(used_key, str(used_today + 1))

    emit_event(
        "bg_observer_run",
        chat_id=cid,
        ok=True,
        ms=elapsed_ms,
        data={"model": model, "msgs": len(non_bot_rows), "selected": len(clean_selected), "applied": applied, "vstats": vstats},
    )
    return {
        "ok": True,
        "chat_id": cid,
        "model": model,
        "ms": elapsed_ms,
        "applied": applied,
        "vstats": vstats,
        "pulse": verified["pulse_update"],
    }
