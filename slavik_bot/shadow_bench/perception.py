"""Single-process paired comparisons. No hooks installed on a production bot."""
import html
import json
import random
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import median

from .perception_catalog import TZ, catalog

MODES = ("full", "no_solution_kb", "no_graph", "no_assoc", "no_portraits", "no_local_dense",
         "with_vec_semantic", "no_glm", "no_golden_replies", "compact_director_tail")


def select(n):
    cases = catalog()
    # Fixed order, prioritise the incident set, calibration and the media/archival controls.
    first = [c for c in cases if c["ids"] or c["peak"] or c["key"] in ("09-01","09-02","09-03","06-02","06-10")]
    rest = [c for c in cases if c not in first]
    random.Random(343).shuffle(rest)
    return (first + rest)[:n]


def materialize(conn, owner, settings, when):
    from .history import manifest
    from ..tool_domains.toster_archive import chat_allowed
    from scripts.replay_history import chain_case

    start = datetime(2026,12,7,tzinfo=TZ).timestamp()
    pairs = [p for p in manifest(conn, start, when+1, owner) if p.get("case") and not p["case"]["is_dm"]
             and p["case"]["sender_id"] and p["case"]["origin_msg_id"]]
    by_id = {p["old"]["id"]: p for p in pairs}
    recent = [p["case"] for p in reversed(pairs) if not p["case"]["trace_only"]]
    if not recent:
        raise ValueError("No recorded group messages for this period")
    result = []
    specs = select(120)
    # Traces adjacent by ID can be unrelated. Keep each available incident when a
    # single chain would splice topics, or when part of a sequence expired.
    for probe in list(specs):
        if len(probe["ids"]) < 2:
            continue
        found = [by_id[k] for k in probe["ids"] if k in by_id]
        try:
            if len(found) == len(probe["ids"]):
                chain_case(found)
                continue
        except ValueError:
            pass
        if found:
            free = [s for s in specs if s["category"] == probe["category"] and not
                    (s["ids"] or s["archive"] or s["peak"])]
            for dest, pair in zip([probe] + free, found):
                dest["ids"] = (pair["old"]["id"],)
    for i, spec in enumerate(specs):
        ids = spec["ids"]
        if spec["peak"]:
            day = (2026, 12, spec["peak"])
            ref = next((p for p in pairs if datetime.fromtimestamp(p["old"]["ts"], TZ).timetuple()[:3] == day
                        and p["old"]["final_text"] and p["case"]["prompts"][0] and not p["old"]["error"]), None)
            ids = [ref["old"]["id"]] if ref else []
        source = [by_id[k] for k in ids if k in by_id]
        case = None
        if source and len(source) == len(ids):
            try:
                case = chain_case(source) if len(source) > 1 else dict(source[0]["case"])
            except ValueError:
                pass
        if case is not None:
            spec["reference"] = [p["old"]["final_text"] for p in source]
            spec["origin"] = "history " + ",".join(map(str, ids))
        else:
            pool = [r for r in recent if not spec["archive"] or chat_allowed(settings, r["chat_id"])]
            if not pool:
                result.append((spec, None))
                continue
            anchor = pool[i % min(len(pool), 100)]
            case = dict(anchor, prompts=spec["prompts"], trigger_media=spec["trigger_media"],
                        reply_to_msg_id=None, decision_gate=False, trigger_kind="direct")
            spec["origin"] = "probe" if not (ids or spec["peak"]) else "probe (history unavailable)"
        if spec["key"] == "06-02":
            # Prefer the original clue to a synthetic "latest" puzzle. Drop its entire
            # future, including the host's correction and any conversation about it.
            clue = conn.execute("""SELECT * FROM messages WHERE msg_id=799209
                    AND lower(ltrim(sender_username,'@'))='chess_lady0' AND text<>''""").fetchone()
            if clue and chat_allowed(settings, clue["chat_id"]):
                case = dict(case, origin_ts=clue["ts"], origin_msg_id=clue["msg_id"],
                            thread_id=clue["thread_id"], chat_id=clue["chat_id"],
                            sender_id=clue["sender_id"], sender_name=clue["sender_name"],
                            sender_username=clue["sender_username"], is_owner=False,
                            prompts=[clue["text"]], reply_to_msg_id=clue["reply_to_msg_id"])
                spec["origin"] = "Chess_Lady0 #799209"
        if spec["archive"]:
            case["checks"] = {**(case.get("checks") or {}), "expected_tools_all": ["toster_archive"]}
        if spec["key"] == "10-04":
            case["checks"] = {**(case.get("checks") or {}), "allow_silent": True}
        spec["prompts"] = case["prompts"]
        spec["trigger_media"] = case.get("trigger_media") or {}
        result.append((spec, case))
    return result


def freeze(path, case):
    from .history import cut_history
    from scripts.replay_history import restore_reactions
    with closing(sqlite3.connect(path)) as conn:
        ts = case["origin_ts"]
        cut_history(conn, case)
        conn.execute("DELETE FROM solution_cards WHERE max(created_at,updated_at,verified_at)>=?", (ts,))
        conn.execute("DELETE FROM settings WHERE updated_at>=? AND key NOT IN "
                   "('style_coach_prompt','style_coach_enabled','style_coach_model','style_coach_mode',"
                   "'style_coach_intensity','chat_model','reasoning_effort','aux_model')", (ts,))
        restore_reactions(conn, case["chat_id"], ts)
        conn.commit()


async def semantic(engine, result):
    """Supplement S1 with cosine neighbours from the eligible local-chat subset only."""
    import numpy as np
    from ..vector_memory import EMBED_DIM
    query = await engine.vec_mem._get_query_vector(result.query)
    if query is None:
        return {"available": False, "reason": "embedding unavailable"}
    items = await engine._load_eligible_items_map(result.chat_id)
    cur = await engine.ro_conn.execute(
        "SELECT ref_id, vec FROM vec_index WHERE chat_id=? AND kind='memory_item' AND dim=? AND vec IS NOT NULL",
        (result.chat_id, EMBED_DIM))
    scores = []
    for key, blob in await cur.fetchall():
        if key not in items or len(blob) != 2 * EMBED_DIM or items[key]["family"] not in ("atomic","experience","culture","situation"):
            continue
        v = np.frombuffer(blob, dtype=np.float16).astype(np.float32)
        sim = float(v @ query / max(float(np.linalg.norm(v)), 1e-9))
        if np.isfinite(sim):
            scores.append((sim, key))
    added = []
    for sim, key in sorted(scores, reverse=True)[:5]:
        ref = f"M-{key}"
        if ref not in result.shown_refs:
            added.append(key)
            result.shown_refs.append(ref)
            result.rendered_dynamic_block += f"\n• [{ref}] {items[key]['statement'][:180]}"
    return dict(available=bool(scores), candidates=len(scores), added=added)


async def install(bot, mode, stats):
    """Only invoked by the historical mock runner on its disposable database."""
    from ..memory_engine.associations import AssociationResult
    if mode not in MODES or not bot._historical_shadow:
        raise ValueError("unknown or non-shadow experiment")
    engine = bot.memory_engine
    await engine.ensure_schema()
    engine._prefer_bg_cold_dense = False
    # Native vec_semantic is isolated cleanly to `with_vec_semantic` mode during ablation exams
    # (prevents silent drift across non-semantic modes and eliminates double-injection).
    engine._disable_vec_semantic = (mode != "with_vec_semantic")
    engine._force_vec_semantic = (mode == "with_vec_semantic")
    if mode == "no_graph":
        await bot.db.conn.execute("DELETE FROM memory_edges")
        await bot.db.conn.commit()
    elif mode == "no_glm":
        await bot.db.set_setting("style_coach_enabled","0")
    elif mode == "no_local_dense":
        async def absent(*args, **kwargs):
            return False
        engine._ensure_local_dense_built = absent
        engine.local_dense.score_chat = lambda *a, **kw: []
    elif mode in ("no_solution_kb","no_golden_replies","no_assoc"):
        async def empty(*args, **kwargs):
            stats["suppressed"] = stats.get("suppressed", 0) + 1
            return AssociationResult() if mode == "no_assoc" else []
        if mode == "no_assoc":
            bot.associations.surface_associations = empty
        elif mode == "no_solution_kb":
            bot.db.search_solution_cards = empty
        else:
            bot.db.get_top_liked_bot_replies = empty
    elif mode == "no_portraits":
        engine._shadow_without_portraits = True
    elif mode == "compact_director_tail":
        bot._shadow_compact = True
    elif mode == "with_vec_semantic":
        recall = engine.recall_system1

        async def observed_recall(**kwargs):
            result = await recall(**kwargs)
            tr = getattr(result, "trace", None) or {}
            vs = tr.get("vec_sem_stats") or {}
            observation = dict(
                available=bool(vs.get("available", False)),
                candidates=int(vs.get("candidates") or 0),
                added=list(tr.get("vec_semantic_ids") or []),
                reason=str(vs.get("skipped_reason") or ""),
            )
            stats.setdefault("semantic", []).append(observation)
            return result
        engine.recall_system1 = observed_recall


def report(root, rows):
    def write(name, content):
        tmp = root / (name + ".tmp")
        tmp.write_text(content, encoding="utf8")
        tmp.replace(root / name)
    write("results.json", json.dumps(rows, ensure_ascii=False, indent=1))
    esc = html.escape
    sections = []
    summary = []
    for mode in MODES:
        group = [r for r in rows if r["mode"] == mode]
        if not group:
            continue
        good = [r for r in group if r["status"] == "review"]
        summary.append(f"<li>{mode} · для оценки {len(good)}/{len(group)} · медиана {median([r['latency_ms'] for r in good] or [0]):.0f} мс</li>")
    for spec in select(120):
        group = [r for r in rows if r["key"] == spec["key"]]
        if not group:
            continue
        first = group[0]
        random.Random(spec["key"]).shuffle(group)
        blocks = []
        for i, r in enumerate(group):
            body = "\n".join(str(t.get("final_text") or "∅") for t in r.get("records", []))
            body = body or r.get("output_preview") or r.get("error") or "∅"
            blocks.append(f"<p><b>{i+1}.</b> {esc(body) if r['status'] != 'unavailable' else 'Недоступно'}</p>")
        trace = "\n".join(f"{i+1}. {r['mode']} · {r['status']} · {r.get('tools',[])}" for i,r in enumerate(group))
        trace += "\n" + "\n".join(first.get("reference",[]))
        context = "\n".join(first["prompts"]) + "\n" + (first["trigger_media"].get("media_desc") or "")
        sections.append(f"<section><h2>{spec['key']} · {esc(spec['category'])}</h2>{esc(first.get('origin',''))}<pre>{esc(context)}</pre>"
                        + "".join(blocks) + f"<details><summary>Режимы, инструменты и старый ответ</summary><pre>{esc(trace)}</pre></details></section>")
    write("report.html", '<!doctype html><meta charset=utf-8><title>Славик · 34.3</title><style>body{max-width:920px;margin:auto;font:17px/1.5 system-ui;padding:20px;color:#14363a}pre,p{white-space:pre-wrap;overflow-wrap:anywhere}section{border-top:1px solid #abb;margin:2em 0}summary{cursor:pointer}</style><h1>Слепое сравнение</h1><p>Оцените факт, последнюю поправку, цель, тон и оригинальность. Отправки смоделированы. Статус review означает, что требуется оценка человеком.</p><ul>' + "".join(summary) + "</ul>" + "".join(sections))
