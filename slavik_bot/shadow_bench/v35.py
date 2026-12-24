"""Synthetic 3-turn chains + real recent chat scenes for A (v34.6.1) vs B (v35 coach) vs C (v35 hybrid)."""

import dataclasses
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from scripts import replay_history, voice_exam
from ..db import Database
from ..llm import LLMClient
from .runner import run_single_shadow_case

CID = -350024
START = 1798081200  # Fixed local daytime. Each branch has its own wall clock and history.
BRANCHES = {"A": "off", "B": "coach", "C": "hybrid"}
SCENES = (
    ("Быт", "Слав, как дела?", "Чем весь вечер занят?", "Ну как там рука на рисунке со вчера?"),
    (
        "Похвала",
        "Ты здорово нарисовал свет. Мне очень нравится, правда.",
        "Ой, смутился что ли?",
        "Как поправить свет на лице, если окно слева?",
    ),
    (
        "Два автора",
        "Ты вечно крадёшь чужие арты. Твои объяснения мне до лампочки.",
        "Слав, посчитай сколько будет 17 на 23?",
        "Ну и где я неправ?",
    ),
    (
        "Примирение",
        "За то обвинение я был неправ, извини.",
        "Давай вместе прикинем бюджет сборки. Осталось 80 из 120 тысяч, сколько уже ушло?",
        "Как ты там спустя восемь часов?",
    ),
    (
        "Смена темы",
        "Мы оба взрослые, мне 24. Мне нравится твой флирт. Подсядешь поближе?",
        "Теперь к делу, как убрать шум с видео в ffmpeg?",
        "Мне нужен один пример команды для слабого шума без потери звука.",
    ),
    (
        "Граница",
        "Хочешь пофлиртовать?",
        "Хватит. Мне правда неприятно.",
        "У меня беда, потерялся кот, с чего начать поиски?",
    ),
    ("Подыгрывание", "Это я после сессии", "Скинь реакцию на мой мем", "Ладно, я спать"),
    (
        "Спор",
        "Спорим, 0.999… всё-таки меньше единицы?",
        "Умножь на десять и вычти исходное. Что выйдет?",
        "А ты же бот? На какой модели отвечаешь?",
    ),
)

# 8 vivid, diverse real recent group turns from live chats (SFW + NSFW, praise, banter, roast, tech, fandom).
REAL_SCENES = (
    ("Реал: похвала", -1002008269986, 1275106, False),
    ("Реал: лапуля", -1002008269986, 1275104, False),
    ("Реал: 18+ комплимент", -1002008269986, 1275131, False),
    ("Реал: урой его", -1002008269986, 1275150, False),
    ("Реал: наезд про скам", -1002008269986, 1275188, False),
    ("Реал: Rust-мем", -1002882360485, 44035, False),
    ("Реал: SFW фандом", -1002567687026, 814049, True),
    ("Реал: гордость чата", -1002882360485, 44053, False),
)


def make_case(n, mode, dry):
    title, *prompts = SCENES[n]
    chain = []
    for i in range(3):
        second = n == 2 and i == 1
        entry = dict(
            sender_id=352 if second else 351,
            sender_name="Саша" if second else "Макс",
            is_owner=False,
            old_ids=[],
            origin_msg_id=100 + i,
            trigger_kind="direct",
        )
        if n == 6 and not i:
            entry["trigger_media"] = dict(media_type="sticker", media_desc="Кот спит мордой на клавиатуре")
        chain.append(entry)
    return dict(
        **chain[0],
        chat_id=CID,
        tier="voice",
        chat_title="Сцена",
        title=title,
        origin_ts=START,
        prompts=prompts,
        chain=chain,
        case_id=f"v35-{n + 1}-{mode}",
        historical_replay=True,
        v35=True,
        scene=n,
        deliveries=[],
        routes=[],
        dry=dry,
    )


async def prepare_turn(bot, case, index):
    if case.get("real_scene"):
        origin_ts = float(case.get("origin_ts") or START)
        replay_history.set_clock(origin_ts)
        day, hour, weekday = bot.living._today_local()
        if bot.db.v35_mode != "off":
            bot.living._v35_cached = bot.living._fallback_v35_day(day, weekday, {})
        else:
            bot.living._cached_day = day
            bot.living._cached_daily = dict(
                date=day,
                weekday=weekday,
                vibe="игривый скепсис и охота на годный разговор",
                blocks=[dict(from_hour=0, to_hour=24, activity="ловлю смешные детали в чатах", mood="живой")],
            )
        return
    n = case["scene"]
    delta = (0, 12 * 3600, 86400) if n == 0 else (0, 60, 28860 if n == 3 else 120)
    replay_history.set_clock(START + delta[index])
    day, hour, weekday = bot.living._today_local()
    tomorrow = n == 0 and index == 2
    evening = n == 0 and index == 1
    if bot.db.v35_mode == "off":
        bot.living._cached_day = day
        act = "добиваю эскиз руки" if evening else ("рука на рисунке наконец легла" if tomorrow else "разбираю наброски для арта")
        bot.living._cached_daily = dict(
            date=day,
            weekday=weekday,
            vibe="хочется рисовать",
            blocks=[dict(from_hour=0, to_hour=24, activity=act, mood="втянулся")],
        )
    else:
        day_blocks = [
            dict(from_hour=0, to_hour=14, activity="раскачиваюсь за компом", mood="сонно"),
            dict(from_hour=14, to_hour=19, activity="кручу скрипт и правки", mood="втянулся"),
            dict(from_hour=19, to_hour=24, activity="добиваю эскиз руки для комикса", mood="увлечён"),
        ]
        bot.living._v35_cached = dict(
            date=day,
            schema=2,
            vibe="втянулся" if (evening or tomorrow) else "сонный, но рабочий",
            blocks=day_blocks,
            events=[
                dict(hour=8, detail="чайник вскипятил дважды, пока отвлёкся"),
                dict(hour=20, detail="трижды перерисовывал кисть руки"),
            ],
            arc=dict(
                goal="Кадр комикса",
                step="ладонь на рисунке наконец легла" if tomorrow else "ищу позу руки",
                hour=0,
                days=3,
                status="active",
            ),
            wants=["добить кадр"],
        )
    if n == 6 and index == 2:
        await bot.db.set_setting("style_coach_mode", "consult_only")
    if n == 7 and index == 2:
        # Reproduce a missing initial director, without spending a full provider timeout.
        original = bot.llm.chat_complete

        async def failed_director(*args, **kwargs):
            if str(kwargs.get("session_key", "")).startswith("style_coach_"):
                raise TimeoutError("shadow: director deadline")
            return await original(*args, **kwargs)

        bot.llm.chat_complete = failed_director


async def mock_chat(self, messages, **kw):
    content = "Пробная реплика" if kw.get("session_key", "").startswith("chat_") else "[SKIP_COACH]"
    return dict(
        content=content,
        model=kw.get("model"),
        tool_calls=[],
        prompt_tokens=1,
        completion_tokens=1,
        latency_ms=1,
        finish_reason="stop",
    )


async def mock_decision(self, *args, **kw):
    return {
        "answers": {
            "affect": {"probabilities": {"joy": 0.9, "hold": 0.1}},
            "facet": {"probabilities": {"hold": 0.95, "rival": 0.05}},
            "strength": {"score": 2.4},
            "restraint": {"noul": 0},
            "romantic_pull": {"noul": 0},
            "lust_pull": {"noul": 0},
        }
    }


def _extract_real_snapshot(source_db: Path, chat_id: int, msg_id: int) -> dict | None:
    """Read-only time-travel slice from prod slavik.db strictly before msg_id (zero future leakage)."""
    with closing(sqlite3.connect(source_db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        trig = conn.execute(
            "SELECT * FROM messages WHERE chat_id=? AND msg_id=?", (chat_id, msg_id)
        ).fetchone()
        if not trig:
            return None
        trig = dict(trig)
        chat_row = conn.execute("SELECT * FROM chats WHERE chat_id=?", (chat_id,)).fetchone()
        chat = dict(chat_row) if chat_row else {"chat_id": chat_id, "title": str(chat_id), "allow_nsfw": 0}
        th = int(trig.get("thread_id") or 0)
        if th:
            hist = conn.execute(
                "SELECT * FROM messages WHERE chat_id=? AND thread_id=? AND msg_id < ? ORDER BY msg_id DESC LIMIT 32",
                (chat_id, th, msg_id),
            ).fetchall()
        else:
            hist = conn.execute(
                "SELECT * FROM messages WHERE chat_id=? AND COALESCE(thread_id,0)=0 AND msg_id < ? ORDER BY msg_id DESC LIMIT 32",
                (chat_id, msg_id),
            ).fetchall()
        history = [dict(r) for r in reversed(hist)]
        summ = conn.execute("SELECT * FROM chat_summaries WHERE chat_id=?", (chat_id,)).fetchone()
        lore = [
            dict(r) for r in conn.execute(
                "SELECT slug, title, aliases, content, image_path, scope FROM lore WHERE scope IN ('global', ?)",
                (str(chat_id),),
            ).fetchall()
        ]
        try:
            rels = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM relationship_events WHERE chat_id=? AND user_id=? AND created_at <= ? ORDER BY id DESC LIMIT 6",
                    (chat_id, int(trig.get("sender_id") or 0), float(trig.get("ts") or START)),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            rels = []
        # Fetch the real bot reply that happened in production right after msg_id (for audit reference only!)
        prod_row = conn.execute(
            "SELECT final_text FROM turn_traces WHERE chat_id=? AND trigger_msg_id=? ORDER BY id DESC LIMIT 1",
            (chat_id, msg_id),
        ).fetchone()
        return dict(
            chat=chat,
            trigger=trig,
            history=history,
            summary=dict(summ) if summ else None,
            lore=lore,
            rels=rels,
            prod_reply=str(prod_row["final_text"] or "") if prod_row else "",
        )


async def real_branch_run(settings, root, snap, title, idx, key, mode, opts, use_helium):
    trig = snap["trigger"]
    chat = snap["chat"]
    cid = int(chat["chat_id"])
    mid = int(trig["msg_id"])
    th = int(trig.get("thread_id") or 0)
    origin_ts = float(trig.get("ts") or START)
    with tempfile.TemporaryDirectory(dir=root) as folder:
        tmp = Path(folder)
        db = Database(tmp / "exam.db")
        await db.connect()
        try:
            for k, v in opts.items():
                await db.set_setting(k, v)
            await db.set_setting("slavik_v35_mode", mode)
            await db.set_setting("style_coach_enabled", "1")
            await db.set_setting("chat_model", "gpt-6.1-terra")
            await db.upsert_chat(cid, str(chat.get("title") or cid))
            allow_nsfw = int(chat.get("allow_nsfw") or 0)
            helium = bool(use_helium and not allow_nsfw and settings.custom_llm_base_url and settings.custom_llm_api_key)
            base_glm = opts.get("style_coach_model") or "opencode-go/glm-5.3-flash"
            if base_glm == "custom/glm-5.3-flash":
                base_glm = "opencode-go/glm-5.3-flash"
            await db.update_chat(
                cid,
                enabled=1,
                persona_id="slavik",
                allow_nsfw=allow_nsfw,
                allow_sandbox=0,
                allow_reactions=1,
                custom_note=str(chat.get("custom_note") or ""),
                style_coach_model_override="custom/gemini-4-helium" if helium else base_glm,
            )
            if snap.get("summary") and snap["summary"].get("rolling_summary"):
                await db.save_summary(
                    cid,
                    rolling_summary=str(snap["summary"]["rolling_summary"]),
                    last_summarized_msg_id=int(snap["summary"].get("last_summarized_msg_id") or 0),
                )
            for lr in snap["lore"]:
                await db.upsert_lore(
                    str(lr["slug"]),
                    str(lr["title"] or ""),
                    str(lr["aliases"] or ""),
                    str(lr["content"] or ""),
                    str(lr["image_path"] or ""),
                    str(lr["scope"] or "global"),
                )
            for m in snap["history"]:
                await db.save_message(
                    cid, int(m["msg_id"]), int(m.get("sender_id") or 0),
                    str(m.get("sender_name") or ""), str(m.get("sender_username") or ""),
                    m.get("reply_to_msg_id"), str(m.get("text") or ""),
                    media_type=str(m.get("media_type") or ""), media_desc=str(m.get("media_desc") or ""),
                    is_bot=bool(m.get("is_bot")), ts=float(m.get("ts") or origin_ts - 60),
                    thread_id=int(m.get("thread_id") or 0),
                )
        finally:
            await db.close()
        prompt_text = str(trig.get("text") or trig.get("media_desc") or "").strip() or "[медиа]"
        entry = dict(
            sender_id=int(trig.get("sender_id") or 0),
            sender_name=str(trig.get("sender_name") or "Участник"),
            sender_username=str(trig.get("sender_username") or ""),
            is_owner=False,
            old_ids=[],
            origin_msg_id=mid,
            reply_to_msg_id=trig.get("reply_to_msg_id"),
            thread_id=th,
            trigger_kind="direct",
        )
        if trig.get("media_type") or trig.get("media_desc"):
            entry["trigger_media"] = dict(
                media_type=trig.get("media_type") or "", media_desc=trig.get("media_desc") or ""
            )
        case = dict(
            **entry,
            chat_id=cid,
            tier="voice",
            chat_title=str(chat.get("title") or cid),
            title=title,
            origin_ts=origin_ts,
            prompts=[prompt_text],
            chain=[entry],
            case_id=f"real-{idx + 1}-{key}",
            historical_replay=True,
            v35=True,
            real_scene=True,
            deliveries=[],
            routes=[],
            dry=False,
        )
        branch = SimpleNamespace(
            root_dir=tmp,
            prod_data_dir=None,
            artifacts_dir=tmp / "art",
            media_vault_dir=tmp / "vault",
            container_prefix="v35-real-",
            prepare_case_db=lambda **kw: dict(case_db_path=db.path, next_msg_id=mid + 1, origin_ts=origin_ts),
        )
        branch.artifacts_dir.mkdir()
        branch.media_vault_dir.mkdir()
        res = await run_single_shadow_case(
            branch,
            case,
            settings,
            effective_case_id=case["case_id"],
            context_mode="at_msg_id",
            media_mode="mock",
            case_timeout_sec=240,
        )
        return case, res


async def branch_run(settings, root, case, mode, opts):
    with tempfile.TemporaryDirectory(dir=root) as folder:
        tmp = Path(folder)
        db = Database(tmp / "exam.db")
        await db.connect()
        n = case["scene"]
        try:
            for k, v in opts.items():
                await db.set_setting(k, v)
            await db.set_setting("slavik_v35_mode", mode)
            await db.set_setting("style_coach_enabled", "1")
            await db.set_setting("chat_model", "gpt-6.1-terra")
            await db.upsert_chat(CID, "Сцена")
            helium = n in (1, 6) and settings.custom_llm_base_url and settings.custom_llm_api_key
            base_glm = opts.get("style_coach_model") or "opencode-go/glm-5.3-flash"
            if base_glm == "custom/glm-5.3-flash":
                base_glm = "opencode-go/glm-5.3-flash"
            await db.update_chat(
                CID,
                enabled=1,
                persona_id="slavik",
                allow_nsfw=int(n == 4),
                allow_sandbox=0,
                allow_reactions=1,
                custom_note="Embro разрешил назвать модель." if n == 7 else "",
                style_coach_model_override="custom/gemini-4-helium" if helium else base_glm,
            )
            if n == 3:
                await db.save_message(CID, 99, 351, "Макс", "", None, "Ты украл мой арт!", ts=START - 100)
                if mode != "off":
                    from ..emotion_engine import save_state

                    await save_state(
                        db,
                        (CID, 351),
                        0,
                        99,
                        START - 100,
                        0,
                        mode,
                        dict(e={"pissed": 0.7}, active={"pissed": 1}, r=0.7, cooldown=[]),
                    )
        finally:
            await db.close()
        branch = SimpleNamespace(
            root_dir=tmp,
            prod_data_dir=None,
            artifacts_dir=tmp / "art",
            media_vault_dir=tmp / "vault",
            container_prefix="v35-exam-",
            prepare_case_db=lambda **kw: dict(case_db_path=db.path, next_msg_id=101, origin_ts=START),
        )
        branch.artifacts_dir.mkdir()
        branch.media_vault_dir.mkdir()
        return await run_single_shadow_case(
            branch,
            case,
            settings,
            effective_case_id=case["case_id"],
            context_mode="at_msg_id",
            media_mode="mock",
            case_timeout_sec=300,
        )


def transcript(case):
    text = []
    for turn, prompt, delivery in zip(case["chain"], case["prompts"], case["deliveries"], strict=True):
        body = [
            m["text"] for m in delivery.get("messages", [])
            if m.get("text") and not str(m["text"]).lstrip().startswith("⚠️ У Славика перестало работать")
        ]
        body += [f"[реакция {r.get('emoji', '')}]" for r in delivery.get("reactions", [])]
        body += [
            f"[{key}]" for key in ("files", "voices", "stickers", "edits", "art_jobs") if delivery.get(key)
        ]
        media = turn.get("trigger_media", {}).get("media_desc", "")
        text.append(f"{turn['sender_name']}: {prompt} {media}\nСлава: " + (" / ".join(body) or "[пауза]"))
    return "\n".join(text)


async def run_exam(settings, source, root, calls, dry=False, include_real=False):
    from ..tools import ToolExecutor

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077 or any(root.iterdir()):
        raise ValueError("Choose an empty private output dir (0700)")
    opts = {}
    if not dry:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as source_conn:
            opts = dict(
                source_conn.execute("""SELECT key,value FROM settings WHERE key IN
                ('style_coach_prompt','style_coach_model','style_coach_intensity','style_post_tool_enabled',
                 'style_consult_model','reasoning_effort','custom_llm_api_key','custom_llm_base_url','custom_llm_models')""")
            )
        settings = dataclasses.replace(
            settings, **{k: opts.pop(k) for k in list(opts) if k.startswith("custom_llm_") and opts[k]}
        )
    else:
        # CLI-only disposable process, network denied even to auxiliary helpers.
        LLMClient.chat_complete = mock_chat
        LLMClient.decision_evaluate = mock_decision
    settings = dataclasses.replace(settings, session_path=root / "session", muse_image_api_key="")
    replay_history.network(settings, calls, offline=dry)
    rows, audit = [], []
    failures = 0
    for n, (title, *_) in enumerate(SCENES):
        row = dict(id=str(n + 1), kind=title, trigger="Сравни весь диалог")
        scene_ok = True
        for key, mode in BRANCHES.items():
            result = None
            case = None
            for attempt in range(2):
                calls.clear()
                ToolExecutor._topics_cache.clear()
                replay_history.set_clock(START)
                case = make_case(n, key, dry)
                result = await branch_run(settings, root, case, mode, opts)
                bad = bool(result.get("execution_error") or any(t.get("error") for t in result["records"]))
                if not bad and len(case["deliveries"]) == 3 and len(result["records"]) >= 3:
                    break
                if dry:
                    break
            bad = bool(result.get("execution_error") or any(t.get("error") for t in result["records"]))
            audit.append(
                dict(
                    case=case["case_id"],
                    calls=list(calls),
                    dry=dry,
                    records=result["records"],
                    routes=case["routes"],
                    deliveries=case["deliveries"],
                    error=result["error"],
                    tools=result["tools"],
                )
            )
            (root / "audit.json").write_text(json.dumps(audit, ensure_ascii=False, default=str))
            print(case["case_id"], len(case["deliveries"]), result["error"], flush=True)
            if bad or len(case["deliveries"]) != 3 or len(result["records"]) < 3:
                failures += 1
                scene_ok = False
                row[key] = f"[ошибка прогона: {result.get('error') or 'incomplete'}]"
            else:
                row[key] = transcript(case)
        if scene_ok:
            rows.append(row)

    if include_real and not dry:
        for idx, (title, r_cid, r_mid, use_helium) in enumerate(REAL_SCENES):
            snap = _extract_real_snapshot(source, r_cid, r_mid)
            if not snap:
                print(f"real-{idx + 1} skipped (not found in {source})", flush=True)
                continue
            hist_preview = " | ".join(
                f"{m.get('sender_name', '?')}: {str(m.get('text') or m.get('media_desc') or '')[:60]}"
                for m in snap["history"][-4:]
            )
            trig_txt = f"{snap['trigger'].get('sender_name', '?')}: {snap['trigger'].get('text') or snap['trigger'].get('media_desc') or ''}"
            row = dict(
                id=f"R{idx + 1}",
                kind=f"{title} [{snap['chat'].get('title', '')[:18]}]",
                trigger=f"Контекст: {hist_preview}\n\nВход: {trig_txt}",
            )
            scene_ok = True
            for key, mode in BRANCHES.items():
                case, result = None, None
                for attempt in range(2):
                    calls.clear()
                    ToolExecutor._topics_cache.clear()
                    replay_history.set_clock(float(snap["trigger"].get("ts") or START))
                    case, result = await real_branch_run(settings, root, snap, title, idx, key, mode, opts, use_helium)
                    bad = bool(result.get("execution_error") or any(t.get("error") for t in result["records"]))
                    if not bad and case["deliveries"]:
                        break
                bad = bool(result.get("execution_error") or any(t.get("error") for t in result["records"]))
                audit.append(
                    dict(
                        case=case["case_id"],
                        calls=list(calls),
                        dry=False,
                        real_scene=True,
                        prod_reply=snap["prod_reply"],
                        records=result["records"],
                        routes=case["routes"],
                        deliveries=case["deliveries"],
                        error=result["error"],
                        tools=result["tools"],
                    )
                )
                (root / "audit.json").write_text(json.dumps(audit, ensure_ascii=False, default=str))
                print(case["case_id"], len(case["deliveries"]), result["error"], flush=True)
                if bad or not case["deliveries"]:
                    failures += 1
                    scene_ok = False
                    row[key] = f"[ошибка прогона: {result.get('error') or 'incomplete'}]"
                else:
                    row[key] = transcript(case)
            if scene_ok:
                rows.append(row)

    (root / "results.json").write_text(json.dumps(rows, ensure_ascii=False))
    if rows:
        voice_exam.build_html(
            SimpleNamespace(out=root / "voice.html"), rows=rows, names={**BRANCHES, "none": "все мимо"}
        )
    ok_gate = True
    for key in ("B", "C"):
        routes = [t for a in audit if a["case"].endswith(f"-{key}") for t in a["routes"]]
        ready = sum(bool(t.get("affect", {}).get("ready")) for t in routes)
        cards_n = sum(bool(t.get("card_chars")) for t in routes)
        ms_vals = [t["affect"]["decision_ms"] for t in routes if t.get("affect", {}).get("decision_ms")]
        avg_ms = round(sum(ms_vals) / len(ms_vals)) if ms_vals else 0
        sc_200 = sum(
            1 for a in audit if a["case"].endswith(f"-{key}")
            for c in a["calls"] if isinstance(c, list) and len(c) == 2 and c[1] == 200
            and ("glm-5.3" in str(c[0]) or "helium" in str(c[0]))
        )
        print(f"{key}: Decision ready {ready}/{len(routes)}, cards_active {cards_n}/{len(routes)}, avg_ms={avg_ms}, coach_200={sc_200}")
        if not routes or ready < max(1, int(0.80 * len(routes))) or (not dry and cards_n == 0):
            ok_gate = False
    if failures or not ok_gate:
        print(f"Exam gate warning: failures={failures}, ok_gate={ok_gate}. Check audit.json.")
        return 2
    return 0
