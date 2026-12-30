"""Phase 2 / 3 / 5 helper module for MemoryEngine:
- Relationship timeline (`relationship_events`) + hysteresis stages (`compute_relationship_stage`)
- Compact relationship brief for StyleCoach & prompts
- Dream run logs (`dream_logs`), item cool-down, and ripe open_loop queries.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

from .equations import AuthorityTier

_REL_STAGE_LABELS: dict[str, str] = {
    "stranger": "почти незнакомы",
    "familiar": "знакомы по чату",
    "ally": "свой в чате",
    "close": "близкий свой человек",
    "rival": "достойный спарринг-партнёр",
    "tense": "напряжённые отношения",
}

_REL_STAGE_POSTURE: dict[str, str] = {
    "stranger": "собраннее и чуть любопытнее, без фамильярности и без «своих» полунамёков",
    "familiar": "на равных, живой интерес без лишней дистанции и без навязчивости",
    "ally": "по-свойски, можно короткие полунамёки на общие мемы и лёгкий подкол",
    "close": "близкий свой — коротко, прямо, без расшаркивания и без подобострастия, можно смело спорить в лицо",
    "rival": "острый спарринг с уважением к сильному аргументу — цепляй по делу, без дешёвого хамства",
    "tense": "коротко, сухо и трезво — без заискивания и без подливания масла в огонь",
}


def _norm_stmt(s: str) -> str:
    return re.sub(r"\W+", " ", str(s or "").lower().replace("ё", "е")).strip()


def _near_dup(a: str, b: str) -> bool:
    from .engine import _same_statement
    return _same_statement(a, b)


def compute_relationship_stage(
    respect: int = 0,
    trust: int = 0,
    friction: int = 0,
    event_count: int = 0,
    *,
    prev_stage: str = "",
    is_owner: bool = False,
) -> tuple[str, str]:
    """Phase 2 relationship stage with hysteresis so single playful jabs never flip a stage abruptly."""
    if is_owner:
        return ("close", "давний друг на равных")
    r = int(respect or 0)
    t = int(trust or 0)
    f = int(friction or 0)
    n = max(0, int(event_count or 0))
    prev = str(prev_stage or "").strip().lower()

    if f >= 6 or (f >= 5 and t <= -2) or (prev == "tense" and f >= 4):
        code = "tense"
    elif (
        (t >= 5 and r >= 3 and f <= 2)
        or (t >= 4 and r >= 2 and n >= 4 and f <= 2)
        or (prev == "close" and t >= 3 and f <= 3)
    ):
        code = "close"
    elif (f >= 3 and r >= 2) or (prev == "rival" and f >= 2 and r >= 1):
        code = "rival"
    elif ((t >= 3 or r >= 3) and f <= 3) or (prev == "ally" and (t >= 2 or r >= 2) and f <= 4):
        code = "ally"
    elif n >= 1 or abs(r) >= 1 or abs(t) >= 1 or f >= 1 or prev in ("familiar", "ally", "close", "rival"):
        code = "familiar"
    else:
        code = "stranger"
    return (code, _REL_STAGE_LABELS[code])


async def _remember_episode(engine, cid, eid, mid, now):
    await engine.conn.execute("""INSERT INTO continuity_history(chat_id,event_id,msg_id,changed_at,previous)
        SELECT chat_id,id,?,?,json_object('unresolved_note',unresolved_note,'note_revision',note_revision,
          'resolved_at',resolved_at,'resolved_by_msg_id',resolved_by_msg_id,'used_at',used_at,'recall_count',recall_count)
        FROM relationship_events WHERE chat_id=? AND id=?""", (mid, now, cid, eid))


async def add_relationship_event(
    engine: Any,
    *,
    chat_id: int,
    user_id: int,
    kind: str,
    summary: str,
    msg_id: int = 0,
    salience: int = 5,
    created_at: Optional[float] = None,
    slavik_action: str = "",
    human_reaction: str = "",
    unresolved_note: str = "",
    reaction_msg_id: int = 0,
    evidence_kind: str = "observation",
    turn_id: str = "",
    bot_msg_ids: Optional[list[int]] = None,
    refs: Optional[list[str]] = None,
    author: str = "slavik",
    status: str = "accepted",
) -> dict[str, Any]:
    await engine.ensure_schema()
    cid = int(chat_id)
    uid = int(user_id or 0)
    clean_sum = re.sub(r"\s+", " ", str(summary or "")).strip()[:240]
    if uid <= 0 or not clean_sum:
        return {"ok": False, "error": "invalid_args"}
    now = float(created_at if created_at is not None else time.time())
    cutoff = await engine.get_erasure_cutoff(cid, uid)
    if cutoff is not None and now <= cutoff:
        return {"ok": False, "skipped": "erased_fence"}
    clean_kind = str(kind or "moment").strip().lower()[:32] or "moment"
    eff_sal = max(1, min(10, int(salience or 5)))
    mid = max(0, int(msg_id or 0))
    rmid = max(0, int(reaction_msg_id or 0))
    c_act = re.sub(r"\s+", " ", str(slavik_action or "")).strip()[:200]
    c_react = re.sub(r"\s+", " ", str(human_reaction or "")).strip()[:200]
    c_unres = re.sub(r"\s+", " ", str(unresolved_note or "")).strip()[:200]
    c_evk = str(evidence_kind or "observation").strip().lower()
    if c_evk not in ("observation", "impression"):
        c_evk = "observation"
    c_tid = str(turn_id or "").strip()[:48]
    c_bmids = json.dumps([int(x) for x in (bot_msg_ids or ()) if int(x or 0) > 0][:8], ensure_ascii=False)
    c_refs = json.dumps([str(x).strip()[:80] for x in (refs or ()) if str(x or "").strip()][:8], ensure_ascii=False)
    c_auth = str(author or "slavik").strip().lower()[:24]
    if c_auth not in ("slavik", "slavik_afterthought", "dream", "code", "extractor", "legacy"):
        c_auth = "slavik"
    c_stat = str(status or "accepted").strip().lower()[:16]
    if c_stat not in ("accepted", "candidate", "archived"):
        c_stat = "accepted"
    async with engine.db._write_lock:
        cur_rec = await engine.conn.execute(
            """SELECT id, msg_id, reaction_msg_id, turn_id, summary, created_at, author, status FROM relationship_events
               WHERE chat_id = ? AND user_id = ? AND created_at >= ?
               ORDER BY created_at DESC LIMIT 24""",
            (cid, uid, now - 86400.0),
        )
        for rr in await cur_rec.fetchall():
            rr_mid = int(rr["msg_id"] or 0)
            rr_rmid = int(rr["reaction_msg_id"] or 0)
            rr_tid = str(rr["turn_id"] or "").strip()
            same_anchor = (
                (mid > 0 and rr_mid > 0 and mid == rr_mid)
                or (rmid > 0 and rr_rmid > 0 and rmid == rr_rmid)
                or (bool(c_tid) and bool(rr_tid) and c_tid == rr_tid)
            )
            text_dup = (mid == 0 or rr_mid == 0 or mid == rr_mid) and _near_dup(str(rr["summary"] or ""), clean_sum)
            if same_anchor or text_dup:
                # Enrich existing episode with newly observed action/reaction/unresolved/refs; promote candidate -> accepted when Slavik/Afterthought writes!
                should_promote = (c_stat == "accepted" and str(rr["status"] or "") == "candidate")
                if c_act or c_react or c_unres or rmid > 0 or c_refs != "[]" or should_promote:
                    if c_unres:
                        await _remember_episode(engine, cid, rr["id"], rmid or mid, now)
                    await engine.conn.execute(
                        """UPDATE relationship_events
                           SET summary = CASE WHEN ? = 'accepted' AND status = 'candidate' THEN ? ELSE summary END,
                               slavik_action = CASE WHEN slavik_action = '' OR (? != '' AND status = 'candidate') THEN ? ELSE slavik_action END,
                               human_reaction = CASE WHEN human_reaction = '' OR (? != '' AND status = 'candidate') THEN ? ELSE human_reaction END,
                               note_revision = note_revision + (? != ''),
                               resolved_at = CASE WHEN ? != '' THEN 0 ELSE resolved_at END,
                               resolved_by_msg_id = CASE WHEN ? != '' THEN 0 ELSE resolved_by_msg_id END,
                               unresolved_note = CASE WHEN ? != '' THEN ? ELSE unresolved_note END,
                               reaction_msg_id = CASE WHEN reaction_msg_id = 0 THEN ? ELSE reaction_msg_id END,
                               refs_json = CASE WHEN refs_json = '[]' AND ? != '[]' THEN ? ELSE refs_json END,
                               turn_id = CASE WHEN turn_id = '' AND ? != '' THEN ? ELSE turn_id END,
                               author = CASE WHEN ? = 'accepted' AND status = 'candidate' THEN ? ELSE author END,
                               status = CASE WHEN ? = 'accepted' THEN 'accepted' ELSE status END
                           WHERE id = ?""",
                        (
                            c_stat, clean_sum,
                            c_act, c_act,
                            c_react, c_react,
                            c_unres, c_unres, c_unres, c_unres, c_unres,
                            rmid,
                            c_refs, c_refs,
                            c_tid, c_tid,
                            c_stat, c_auth,
                            c_stat,
                            int(rr["id"]),
                        ),
                    )
                    await engine.conn.commit()
                return {"ok": True, "deduped": True, "id": int(rr["id"]), "promoted": should_promote}
        cur_ins = await engine.conn.execute(
            """INSERT INTO relationship_events(
                   chat_id, user_id, kind, summary, msg_id, salience, created_at,
                   slavik_action, human_reaction, unresolved_note, reaction_msg_id, evidence_kind,
                   turn_id, bot_msg_ids_json, refs_json, author, status
               ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                cid, uid, clean_kind, clean_sum, mid, eff_sal, now,
                c_act, c_react, c_unres, rmid, c_evk,
                c_tid, c_bmids, c_refs, c_auth, c_stat,
            ),
        )
        new_id = int(cur_ins.lastrowid or 0)
        await engine.conn.execute(
            """DELETE FROM relationship_events
               WHERE chat_id = ? AND user_id = ? AND status = ? AND id NOT IN (
                   SELECT id FROM relationship_events
                   WHERE chat_id = ? AND user_id = ? AND status = ?
                   ORDER BY CASE WHEN author = 'legacy' THEN 1 ELSE 0 END, salience DESC, created_at DESC LIMIT 40
               )""",
            (cid, uid, c_stat, cid, uid, c_stat),
        )
        await engine.conn.commit()
    return {"ok": True, "id": new_id, "chat_id": cid, "user_id": uid, "kind": clean_kind, "evidence_kind": c_evk, "author": c_auth, "status": c_stat}


_REL_TOK_RE = re.compile(r"[a-zа-яё0-9]{4,}", flags=re.I)
_REL_STOPWORDS: frozenset[str] = frozenset({
    "просто", "вообще", "короче", "кстати", "только", "сейчас", "потому", "почему", "можно",
    "нужно", "славик", "славика", "славику", "будет", "через", "когда", "может", "ладно", "вроде",
    "кажется", "знаешь", "думаю", "теперь", "больше", "меньше", "очень", "лучше", "хуже",
    "сделать", "сделал", "скажи", "сказал", "говорит", "ответ", "вопрос", "время", "чате", "люди",
    "есть", "было", "были", "быть", "тебя", "меня", "него", "себя", "тебе", "себе", "чтобы",
    "нами", "вами", "надо", "даже", "ведь", "тоже", "хоть", "пока", "чуть", "типа", "прям",
    "если", "хотя", "куда", "сюда", "туда", "всем", "всех", "всей", "этим", "этой", "этих",
    "этом", "этот", "этого", "сама", "сами", "свой", "свою", "свои", "твой", "твою", "твои",
    "наши", "ваши", "один", "одна", "одно", "одни", "одних", "тогда", "который", "будто",
    "значит", "такой", "такая", "такие", "потом", "давай", "привет", "дела", "спасибо", "пасиба",
})


def _episode_query_relevance(ev: dict[str, Any], q_tokens: set[str]) -> float:
    """Zero-LLM lexical overlap in [0.0, 1.0] between current human query tokens and an episode's text."""
    clean_q = {t for t in (q_tokens or ()) if t and t not in _REL_STOPWORDS}
    if not clean_q:
        return 0.0
    blob = f"{ev.get('summary') or ''} {ev.get('slavik_action') or ''} {ev.get('unresolved_note') or ''}".lower().replace("ё", "е")
    ev_toks = [t for t in _REL_TOK_RE.findall(blob) if t not in _REL_STOPWORDS]
    if not ev_toks:
        return 0.0
    # Handle Russian case endings + fleeting-vowel stem alternation (паёк/пайка/пайком -> пак)
    def _fleeting(s: str) -> str:
        t = s[:5] if len(s) >= 5 else s
        if len(t) == 5 and t[-1] in "аеиоуыя":
            t = t[:-1]
        return re.sub(r"[еоий](?=[кнлмрст]$)", "", t) if len(t) >= 4 else t

    ev_f = {_fleeting(t) for t in ev_toks}
    q_f = {_fleeting(t) for t in clean_q}
    hits = len(ev_f & q_f)
    if hits <= 0:
        return 0.0
    return min(1.0, hits / float(max(2, min(len(q_f), 4))))


async def record_episode_use(engine, chat_id: int, event_id: int, bot_msg_id: int) -> bool:
    """One credit per delivered message and episode, including after a cursor retry."""
    async with engine.db._write_lock:
        row = await (await engine.conn.execute("""SELECT m.ts FROM messages m
            JOIN relationship_events e ON e.chat_id=m.chat_id AND e.id=?
            WHERE m.chat_id=? AND m.msg_id=? AND m.is_bot=1 AND m.text!=''
            AND e.status='accepted' AND e.created_at<=m.ts
            AND NOT EXISTS (SELECT 1 FROM continuity_history h WHERE h.event_id=e.id
                AND h.msg_id=m.msg_id AND json_extract(h.previous,'$.delivery')=1)""",
            (event_id, chat_id, bot_msg_id))).fetchone()
        if not row:
            return False
        await engine.conn.execute("""INSERT INTO continuity_history(chat_id,event_id,msg_id,changed_at,previous)
            SELECT chat_id,id,?,?,json_object('delivery',1,'used_at',used_at,'recall_count',recall_count)
            FROM relationship_events WHERE id=?""", (bot_msg_id, time.time(), event_id))
        await engine.conn.execute("""UPDATE relationship_events SET used_at=MAX(used_at,?),
            recall_count=recall_count+1 WHERE id=?""", (row[0], event_id))
        await engine.conn.commit()
        return True


def rank_relationship_episodes(
    rows: list[dict[str, Any]],
    *,
    query: str = "",
    limit: int = 4,
    now_ts: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Rank accepted relationship episodes with Memory 3.1 time decay, contextual relevance, and habituation."""
    from .equations import score_relationship_event

    if not rows:
        return []
    now = float(now_ts if now_ts is not None else time.time())
    q_clean = (query or "").lower().replace("ё", "е")
    q_tokens = set(_REL_TOK_RE.findall(q_clean)) if q_clean.strip() else set()
    has_non_legacy = any(str(r.get("author") or "") != "legacy" for r in rows)

    scored: list[tuple[int, float, float, dict[str, Any]]] = []
    for r in rows:
        is_leg = 1 if str(r.get("author") or "") == "legacy" else 0
        if is_leg and has_non_legacy:
            # Once a user has v13 authored episodes, keep frozen legacy rows out of hot auto-ranking
            # unless explicitly on-topic!
            rel_leg = _episode_query_relevance(r, q_tokens)
            if rel_leg <= 0.0:
                continue
        rel = _episode_query_relevance(r, q_tokens)
        created = float(r.get("created_at") or now)
        age_days = max(0.0, (now - created) / 86400.0)
        lr_ts = float(r.get("used_at") or 0.0)
        lr_age_h = max(0.0, (now - lr_ts) / 3600.0) if lr_ts > 0.0 else None
        has_unres = bool(str(r.get("unresolved_note") or "").strip())
        sc = score_relationship_event(
            salience=int(r.get("salience") or 5),
            kind=str(r.get("kind") or "moment"),
            age_days=age_days,
            query_relevance=rel,
            used_age_hours=lr_age_h,
            recall_count=int(r.get("recall_count") or 0),
            has_unresolved=has_unres,
        )
        scored.append((is_leg, -sc, -created, r))
    scored.sort(key=lambda x: (x[0], x[1], x[2]))
    return [x[3] for x in scored[: max(1, int(limit or 4))]]


async def get_relationship_events(
    engine: Any,
    chat_id: int,
    user_id: int,
    *,
    limit: int = 5,
    include_candidates: bool = False,
    include_legacy_fallback: bool = True,
    query: str = "",
) -> list[dict[str, Any]]:
    await engine.ensure_schema()
    cid = int(chat_id)
    uid = int(user_id or 0)
    if uid <= 0:
        return []
    cutoff = await engine.get_erasure_cutoff(cid, uid)
    lim = max(1, min(30, int(limit or 5)))
    pool_lim = max(lim * 4, 20)
    st_clause = "status IN ('accepted', 'candidate')" if include_candidates else "status = 'accepted'"
    # Prioritize v13 authored episodes (slavik / slavik_afterthought / dream) ahead of frozen legacy rows!
    cur = await engine.ro_conn.execute(
        f"""SELECT id, chat_id, user_id, kind, summary, msg_id, salience, created_at,
                   slavik_action, human_reaction, unresolved_note, reaction_msg_id, evidence_kind,
                   turn_id, bot_msg_ids_json, refs_json, author, status,
                   note_revision, resolved_at, resolved_by_msg_id, used_at,
                   COALESCE(last_recalled_at, 0.0) AS last_recalled_at,
                   COALESCE(recall_count, 0) AS recall_count
            FROM relationship_events
            WHERE chat_id = ? AND user_id = ? AND {st_clause}
              AND (? = 1 OR author != 'legacy')
            ORDER BY CASE WHEN author = 'legacy' THEN 1 ELSE 0 END, created_at DESC LIMIT ?""",
        (cid, uid, 1 if include_legacy_fallback else 0, pool_lim),
    )
    rows = [dict(r) for r in await cur.fetchall()]
    if cutoff is not None:
        rows = [r for r in rows if float(r.get("created_at") or 0.0) > cutoff]
    return rank_relationship_episodes(rows, query=query, limit=lim)


async def list_unresolved_relationship_notes(
    engine: Any,
    chat_id: int,
    *,
    min_age_sec: float = 0.0,
    max_age_sec: float = 7 * 86400.0,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return recent relationship episodes with an explicit non-empty `unresolved_note` (e.g. promises/pending followups)."""
    await engine.ensure_schema()
    cid = int(chat_id)
    now = time.time()
    cur = await engine.ro_conn.execute(
        """SELECT id, chat_id, user_id, kind, summary, msg_id, salience, created_at,
                  slavik_action, human_reaction, unresolved_note, note_revision, resolved_at, resolved_by_msg_id, used_at, recall_count, reaction_msg_id, evidence_kind
           FROM relationship_events
           WHERE chat_id = ? AND unresolved_note != '' AND created_at BETWEEN ? AND ?
           ORDER BY salience DESC, created_at DESC LIMIT ?""",
        (cid, now - float(max_age_sec), now - float(min_age_sec), max(1, min(20, int(limit or 5)))),
    )
    return [dict(r) for r in await cur.fetchall()]


async def get_relationship_event(
    engine: Any,
    chat_id: int,
    event_id: int,
) -> Optional[dict[str, Any]]:
    """Fetch a single grounded relationship episode by ID (used when executing linked proactive promises)."""
    await engine.ensure_schema()
    cid = int(chat_id)
    eid = int(event_id or 0)
    if eid <= 0:
        return None
    cur = await engine.ro_conn.execute(
        """SELECT id, chat_id, user_id, kind, summary, msg_id, salience, created_at,
                  slavik_action, human_reaction, unresolved_note, note_revision, resolved_at, resolved_by_msg_id, used_at, recall_count, reaction_msg_id, evidence_kind
           FROM relationship_events
           WHERE chat_id = ? AND id = ? LIMIT 1""",
        (cid, eid),
    )
    row = await cur.fetchone()
    return dict(row) if row else None


async def resolve_relationship_unresolved_note(engine: Any, *, chat_id: int, event_id: int,
                                                expected_note_revision: Optional[int] = None,
                                                resolved_by_msg_id: int = 0) -> bool:
    await engine.ensure_schema()
    async with engine.db._write_lock:
        now = time.time()
        await _remember_episode(engine, chat_id, event_id, resolved_by_msg_id, now)
        cur = await engine.conn.execute(
            """UPDATE relationship_events SET unresolved_note='', resolved_at=?, resolved_by_msg_id=?,
                note_revision=note_revision+1 WHERE id=? AND chat_id=? AND unresolved_note!=''
                AND note_revision=COALESCE(?,note_revision)""",
            (now, resolved_by_msg_id, event_id, chat_id, expected_note_revision))
        if not cur.rowcount:
            await engine.conn.rollback()
            return False
        await engine.conn.commit()
        return True


async def get_relationship_brief(
    engine: Any,
    chat_id: int,
    user_id: int,
    *,
    owner_id: int = 0,
    limit: int = 4,
    query: str = "",
) -> str:
    await engine.ensure_schema()
    cid = int(chat_id)
    uid = int(user_id or 0)
    if uid <= 0:
        return ""
    is_own = bool(owner_id and uid == int(owner_id))
    portrait = await engine.get_user_portrait(cid, uid)
    events = await get_relationship_events(
        engine, cid, uid, limit=limit, include_candidates=False, include_legacy_fallback=True, query=query
    )
    # Count ALL accepted episodes for accurate familiarity depth (not capped by limit=4!)
    total_ev_cnt = len(events)
    try:
        cur_cnt = await engine.ro_conn.execute(
            "SELECT COUNT(*) AS c FROM relationship_events WHERE chat_id = ? AND user_id = ? AND status = 'accepted'",
            (cid, uid),
        )
        r_cnt = await cur_cnt.fetchone()
        if r_cnt:
            total_ev_cnt = max(total_ev_cnt, int(r_cnt["c"] or 0))
    except Exception:
        pass
    r = int((portrait or {}).get("respect") or 0)
    t = int((portrait or {}).get("trust") or 0)
    f = int((portrait or {}).get("friction") or 0)
    prev_st = str((portrait or {}).get("stage") or "")
    _st_code, st_lbl = compute_relationship_stage(r, t, f, total_ev_cnt, prev_stage=prev_st, is_owner=is_own)
    depth_score = total_ev_cnt + (1 if (portrait and str(portrait.get("dynamic_note") or "").strip()) else 0) + (
        1 if (portrait and str(portrait.get("debate_style") or "").strip()) else 0
    )
    depth_hint = "глубокий общий контекст" if depth_score >= 5 else ("средний контекст" if depth_score >= 2 else "свежее знакомство")
    lines: list[str] = []
    # v13: NEVER inject code-prescribed tone posture (`_REL_STAGE_POSTURE`); share factual history & impression only!
    if is_own or portrait or events:
        lines.append(f"• Знакомство: {st_lbl} [{depth_hint}] (общих эпизодов: {total_ev_cnt})")
    if portrait and str(portrait.get("dynamic_note") or "").strip():
        upd_ts = float(portrait.get("updated_at") or 0.0)
        stale_tag = " (давно, пересматриваемо)" if (upd_ts > 0 and (time.time() - upd_ts) > 14 * 86400.0) else " (пересматриваемо)"
        lines.append(f"• Впечатление Славика{stale_tag}: {str(portrait['dynamic_note']).strip()[:160]}")
    if events:
        ep_parts: list[str] = []
        for ev in events[:limit]:
            s_ev = str(ev.get("summary") or "").strip()[:100]
            if not s_ev:
                continue
            ev_auth = str(ev.get("author") or "")
            if ev_auth == "legacy":
                ev_tag = "[архив]"
            else:
                ev_tag = "[впечатление]" if str(ev.get("evidence_kind") or "") == "impression" else "[наблюдение]"
            mid_s = f" #{int(ev['msg_id'])}" if int(ev.get("msg_id") or 0) > 0 else ""
            bits = [f"{ev_tag} {s_ev}{mid_s}"]
            if str(ev.get("slavik_action") or "").strip():
                bits.append(f"действие: {str(ev['slavik_action']).strip()[:75]}")
            if str(ev.get("human_reaction") or "").strip():
                rmid_s = f" (#{int(ev['reaction_msg_id'])})" if int(ev.get("reaction_msg_id") or 0) > 0 else ""
                bits.append(f"реакция: {str(ev['human_reaction']).strip()[:75]}{rmid_s}")
            if str(ev.get("unresolved_note") or "").strip():
                bits.append(f"незакрыто: {str(ev['unresolved_note']).strip()[:75]}")
            ep_parts.append(" | ".join(bits))
        if ep_parts:
            lines.append("• Общая история: " + "; ".join(ep_parts))
    return "\n".join(lines)


async def cool_down_item(engine: Any, *, chat_id: int, item_id: int, reason: str = "dream_cooldown") -> dict[str, Any]:
    await engine.ensure_schema()
    cid, iid, now = int(chat_id), int(item_id), time.time()
    async with engine.db._write_lock:
        cur = await engine.conn.execute(
            "SELECT id, scope_chat_id, family, status, pinned, authority_tier FROM memory_items WHERE id = ?",
            (iid,),
        )
        row = await cur.fetchone()
        if not row or int(row["scope_chat_id"]) != cid:
            return {"ok": False, "error": "not_found"}
        if row["status"] != "active" or int(row["pinned"] or 0) or int(row["authority_tier"] or 0) >= int(AuthorityTier.ADMIN_POLICY):
            return {"ok": False, "skipped": "protected_or_inactive"}
        await engine.conn.execute(
            "UPDATE memory_items SET status = 'cooling', modified_at = ? WHERE id = ?",
            (now, iid),
        )
        if str(row["family"] or "") == "situation":
            await engine.conn.execute(
                "UPDATE situation_details SET stage = 'cooling' WHERE item_version_id = ?",
                (iid,),
            )
        await engine.conn.commit()
    engine._bump_corpus_rev(cid)
    return {"ok": True, "id": iid, "status": "cooling", "reason": reason}


async def list_ripe_open_loops(
    engine: Any,
    chat_id: int,
    *,
    min_age_sec: float = 12 * 3600.0,
    max_age_sec: float = 7 * 86400.0,
    limit: int = 3,
) -> list[dict[str, Any]]:
    await engine.ensure_schema()
    now = time.time()
    cur = await engine.ro_conn.execute(
        """SELECT id, statement, subject_user_id, salience, authored_at, version_num
           FROM memory_items
           WHERE scope_chat_id = ? AND kind = 'open_loop' AND status = 'active'
             AND superseded_by_id IS NULL AND authored_at BETWEEN ? AND ?
           ORDER BY salience DESC, authored_at DESC LIMIT ?""",
        (int(chat_id), now - float(max_age_sec), now - float(min_age_sec), max(1, min(10, int(limit or 3)))),
    )
    return [dict(r) for r in await cur.fetchall()]


async def record_dream_log(
    engine: Any,
    *,
    chat_id: int,
    dream_date: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    summary_md: str,
    stats: dict[str, Any],
) -> None:
    await engine.ensure_schema()
    async with engine.db._write_lock:
        await engine.conn.execute(
            """INSERT INTO dream_logs(chat_id, dream_date, model, input_tokens, output_tokens, cost_usd, summary_md, stats_json, created_at)
               VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(chat_id, dream_date) DO UPDATE SET
                 model=excluded.model, input_tokens=excluded.input_tokens, output_tokens=excluded.output_tokens,
                 cost_usd=excluded.cost_usd, summary_md=excluded.summary_md,
                 stats_json=excluded.stats_json, created_at=excluded.created_at""",
            (
                int(chat_id),
                str(dream_date)[:16],
                str(model or "")[:80],
                int(input_tokens or 0),
                int(output_tokens or 0),
                float(cost_usd or 0.0),
                str(summary_md or "")[:8000],
                json.dumps(stats or {}, ensure_ascii=False),
                time.time(),
            ),
        )
        await engine.conn.commit()


async def list_dream_logs(engine: Any, chat_id: Optional[int] = None, limit: int = 10) -> list[dict[str, Any]]:
    await engine.ensure_schema()
    lim = max(1, min(50, int(limit or 10)))
    if chat_id is not None:
        cur = await engine.ro_conn.execute(
            "SELECT * FROM dream_logs WHERE chat_id = ? ORDER BY dream_date DESC LIMIT ?",
            (int(chat_id), lim),
        )
    else:
        cur = await engine.ro_conn.execute(
            "SELECT * FROM dream_logs ORDER BY created_at DESC LIMIT ?",
            (lim,),
        )
    out = []
    for r in await cur.fetchall():
        d = dict(r)
        try:
            d["stats"] = json.loads(d.get("stats_json") or "{}")
        except Exception:
            d["stats"] = {}
        out.append(d)
    return out


async def backfill_relationship_events(
    engine: Any,
    chat_id: Optional[int] = None,
    *,
    max_per_chat: int = 80,
) -> dict[str, int]:
    """Idempotently populate `relationship_events` from existing vivid chat events/situations/memes
    so Slavik immediately remembers shared stories and past episodes without waiting for nightly sleep."""
    await engine.ensure_schema()
    cap = max(5, min(200, int(max_per_chat or 80)))
    where_chat = "AND m.scope_chat_id = ?" if chat_id is not None else "AND m.scope_chat_id != 0"
    params: tuple[Any, ...] = (int(chat_id),) if chat_id is not None else ()
    cur = await engine.ro_conn.execute(
        f"""SELECT m.id, m.scope_chat_id, m.family, m.kind, m.subject_user_id, m.statement, m.salience, m.authored_at,
                   COALESCE(
                       NULLIF(m.subject_user_id, 0),
                       (SELECT p.user_id FROM memory_item_people p WHERE p.item_version_id = m.id AND p.user_id > 0 LIMIT 1),
                       (SELECT e.speaker_user_id FROM memory_evidence e WHERE e.item_version_id = m.id AND e.speaker_user_id > 0 LIMIT 1),
                       0
                   ) AS resolved_uid,
                   COALESCE(
                       (SELECT e.msg_id FROM memory_evidence e WHERE e.item_version_id = m.id AND e.msg_id > 0 ORDER BY e.id ASC LIMIT 1),
                       0
                   ) AS resolved_msg_id
            FROM memory_items m
            WHERE m.status IN ('active', 'cooling') AND m.superseded_by_id IS NULL
              AND (
                  m.family IN ('situation', 'culture')
                  OR (m.family = 'atomic' AND m.kind = 'event')
                  OR (m.family = 'experience' AND m.kind IN ('clash', 'win', 'social'))
              )
              {where_chat}
            ORDER BY m.salience DESC, m.authored_at DESC
            LIMIT 2000""",
        params,
    )
    rows = [dict(r) for r in await cur.fetchall()]
    per_chat: dict[int, int] = {}
    scanned = 0
    added = 0
    deduped = 0
    skipped = 0
    for r in rows:
        cid = int(r["scope_chat_id"] or 0)
        uid = int(r["resolved_uid"] or 0)
        if cid == 0 or uid <= 0:
            skipped += 1
            continue
        if per_chat.get(cid, 0) >= cap:
            continue
        scanned += 1
        fam = str(r["family"] or "")
        knd = str(r["kind"] or "")
        if fam == "culture" or knd == "meme":
            ev_kind = "inside_joke"
        elif knd == "clash":
            ev_kind = "debate"
        elif knd == "win":
            ev_kind = "praise"
        else:
            ev_kind = "moment"
        res = await add_relationship_event(
            engine,
            chat_id=cid,
            user_id=uid,
            kind=ev_kind,
            summary=str(r["statement"] or "")[:220],
            msg_id=int(r["resolved_msg_id"] or 0),
            salience=int(r["salience"] or 6),
            created_at=float(r["authored_at"] or time.time()),
        )
        if res.get("ok") and not res.get("deduped"):
            added += 1
            per_chat[cid] = per_chat.get(cid, 0) + 1
        elif res.get("deduped"):
            deduped += 1
        else:
            skipped += 1
    return {"scanned": scanned, "added": added, "deduped": deduped, "skipped": skipped}
