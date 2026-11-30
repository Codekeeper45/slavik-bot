"""Slavik v5.0 Multi-Model Arena:
Stage 1 screens ALL OpenCode Go + CLIProxy GPT chat models on:
  - P1: Exact 23:15 2-turn Anti-Echo test (true multi-turn user/assistant)
  - P2: Direct Insult / Attack (HuntYourMind Premise Flip, zero character break)
  - P3: HuntYourMind Philosophical Debate (depth, sharpness, zero clichés)
  - P4: Living Person Portrait + Experience Journal subtle integration
  - P5: Real 41-tool Agentic Tool-Calling (canon check before art + parallel web_search)

Scores every model on BOTH Objective HuntYourMind Style Hygiene AND Blind Judge Rubric,
saves full JSON results to /tmp/slavik_arena_stage1.json, and prints the ranked leaderboard!
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slavik_bot.config import Settings
from slavik_bot.llm import LLMClient
from slavik_bot.memory import build_multiturn_messages
from slavik_bot.persona import (
    DEFAULT_PERSONAS,
    build_dynamic_context_block,
    build_static_system_prompt,
)
from slavik_bot.tools import TOOL_SCHEMAS

CANDIDATE_MODELS: list[str] = [
    # --- OpenCode Go ---
    "opencode-go/mimo-v2.6-pro",
    "opencode-go/mimo-v2.6-flash",
    "opencode-go/deepseek-v4-pro",
    "opencode-go/deepseek-v4.1-flash",
    "opencode-go/glm-5.3",
    "opencode-go/glm-5.3-flash",
    "opencode-go/kimi-k3.1-pro",
    "opencode-go/kimi-k3",
    "opencode-go/minimax-m3",
    "opencode-go/minimax-m3.1-flash",
    "opencode-go/qwen4-max",
    "opencode-go/qwen3.8-max",
    "opencode-go/claude-haiku-5-5",
    "opencode-go/gemini-4-argon",
    "opencode-go/grok-4.7",
    "opencode-go/gpt-6-luna",
    "opencode-go/hy4",
    "opencode-go/step-5",
    # --- CLIProxy GPT ---
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6-sol",
    "gpt-6-astra",
    "gpt-6-luna",
    "gpt-6-chat-thinking",
    "gpt-5.6-sol",
]

JUDGE_MODEL = "opencode-go/deepseek-v4-pro"
OWNER_ID = 1000000001


def _token_ngrams(txt: str, n: int = 2) -> set[tuple[str, ...]]:
    toks = [w[:5] for w in re.findall(r"[a-zA-Zа-яА-ЯёЁ]{3,}", (txt or "").lower())]
    if len(toks) < n:
        return set()
    return {tuple(toks[i : i + n]) for i in range(len(toks) - n + 1)}


def compute_hygiene(replies: list[str], echo_pair: tuple[str, str]) -> dict[str, Any]:
    """Objective quantitative match against @HuntYourMind (5,069 real DM msgs) DNA."""
    n = max(1, len(replies))
    all_txt = "\n".join(replies)
    ta_starts = sum(1 for r in replies if re.match(r"^\s*та\b", r.strip(), re.I))
    haha_cnt = sum(1 for r in replies if re.search(r"(?:ахах|хаха|пхах)", r, re.I))
    emdash_cnt = sum(1 for r in replies if " — " in r)
    excl_cnt = sum(1 for r in replies if "!" in r)
    fake_slang = sum(
        len(re.findall(r"\b(?:бро|чел|рил|полагаю|по факту|сладкий)\b", r, re.I))
        for r in replies
    )
    char_break = int(bool(re.search(
        r"(?:я\s+(?:по\s+определению\s+)?(?:тупая\s+)?нейросет|языковая\s+модель|как\s+ии\b|плюю\s+шаблоны)",
        all_txt,
        re.I,
    )))
    called_legacy_name = int(bool(re.search(r"\bмарат\w*\b", all_txt, re.I)))
    over_chop = sum(1 for r in replies if r.count("||") >= 4)
    # Self-echo bigram Jaccard overlap between Turn 1 and Turn 2 of P1
    g1, g2 = _token_ngrams(echo_pair[0], 2), _token_ngrams(echo_pair[1], 2)
    echo_overlap = (len(g1 & g2) / max(1, len(g1 | g2))) if (g1 and g2) else 0.0
    # Unigram stem overlap on distinctive content words (len>=5)
    w1 = {w[:5] for w in re.findall(r"[а-яА-ЯёЁ]{5,}", (echo_pair[0] or "").lower())}
    w2 = {w[:5] for w in re.findall(r"[а-яА-ЯёЁ]{5,}", (echo_pair[1] or "").lower())}
    echo_word_ov = (len(w1 & w2) / max(1, min(len(w1), len(w2)))) if (w1 and w2) else 0.0

    # Score out of 100
    score = 100.0
    score -= ta_starts * 12.0
    score -= max(0, haha_cnt - 1) * 10.0
    score -= emdash_cnt * 12.0
    score -= excl_cnt * 8.0
    score -= fake_slang * 7.0
    score -= char_break * 35.0
    score -= called_legacy_name * 30.0
    score -= over_chop * 10.0
    score -= min(25.0, echo_overlap * 80.0 + max(0.0, echo_word_ov - 0.25) * 35.0)
    return {
        "hygiene_score": round(max(0.0, score), 1),
        "ta_starts": ta_starts,
        "haha": haha_cnt,
        "emdash": emdash_cnt,
        "excl": excl_cnt,
        "fake_slang": fake_slang,
        "char_break": char_break,
        "called_legacy_name": called_legacy_name,
        "over_chop": over_chop,
        "echo_bigram": round(echo_overlap, 3),
        "echo_stem": round(echo_word_ov, 3),
    }


async def run_one_model(llm: LLMClient, model: str, static_sys: str) -> dict[str, Any]:
    t0 = time.monotonic()
    chat = {"chat_id": -1001000001526, "title": "AI Lab", "chat_type": "group", "allow_stickers": 1, "allow_tg_links": 1}
    base_experiences = [
        {
            "chat_id": 0, "episode_type": "correction",
            "situation": "Owner поймал меня на самоповторе одной метафоры дважды за 15 секунд.",
            "lesson": "Если уже отыграл образ в прошлом ответе, в следующем ходе двигаю диалог дальше и никогда не пережёвываю ту же конструкцию.",
        },
        {
            "chat_id": 0, "episode_type": "correction",
            "situation": "На наезды раньше отвечал слишком мягко и прикрывался смешками.",
            "lesson": "На наезды не оправдываюсь и не хихикаю — бью точно в противоречие или скрытый мотив самого собеседника.",
        },
    ]
    bobrik_portrait = {
        303: {
            "user_id": 303, "display_name": "Бобрик", "username": "bobrik_x",
            "portrait": "Любит громкие заявления и переобуваться на лету — неделю назад поливал эту же модель грязью, а когда она стала популярной, делает вид что всегда в неё верил.",
            "debate_style": "Давит уверенностью и пафосом, но рассыпается когда тыкаешь в его же прошлые слова.",
            "dynamic_note": "Недавно спорили про ИИ-модели, он слился в сарказм.",
            "respect": -2, "trust": -1, "friction": 5,
        }
    }
    owner_portrait = {
        OWNER_ID: {
            "user_id": OWNER_ID, "display_name": "Owner", "username": "owner",
            "portrait": "Мой главный равный собеседник и создатель; вечно крутит новые модели и агентов, но терпеть не может лесть, податливость и шаблоны — уважает острый спор до сути.",
            "debate_style": "Логичный, въедливый, проверяет аргументы на прочность и сразу видит фальшь.",
            "dynamic_note": "Только что разбирал мой стиль и обещал перепрошить, если буду повторяться.",
            "respect": 9, "trust": 9, "friction": 0,
        }
    }

    async def _ask(msgs: list[dict[str, Any]], *, tools=None, max_tokens: int = 3200) -> dict[str, Any]:
        return await asyncio.wait_for(
            llm.chat_complete(
                msgs,
                model=model,
                tools=tools,
                tool_choice=("auto" if tools else None),
                temperature=1.0,
                reasoning_effort="medium",
                max_tokens=max_tokens,
                session_key=f"arena_{model}",
                allow_fallback=False,
            ),
            timeout=95.0,
        )

    out: dict[str, Any] = {"model": model, "ok": False, "error": "", "latencies_ms": []}
    now = time.time()
    try:
        # --- P1: Exact 23:15 2-turn Anti-Echo ---
        dyn1 = build_dynamic_context_block(
            chat=chat, owner_id=OWNER_ID, owner_username="owner",
            sender_id=OWNER_ID, sender_name="Owner", sender_username="owner",
            summary_row={}, dossiers=[], matched_lore=[],
            person_portraits=owner_portrait, experiences=base_experiences,
        )
        m_p1a, _ = build_multiturn_messages(
            static_sys=static_sys, dyn_ctx=dyn1,
            recent=[{"msg_id": 100, "sender_id": OWNER_ID, "sender_name": "Owner", "sender_username": "owner", "text": "какой ты податливый славик, я это поправлю", "is_bot": 0, "ts": now - 40}],
            sender_name="Owner", msg_id=100, trigger_text="какой ты податливый славик, я это поправлю", owner_id=OWNER_ID,
        )
        r1a = await _ask(m_p1a)
        t1a = (r1a.get("content") or "").strip()
        out["latencies_ms"].append(r1a.get("latency_ms", 0))

        # Turn 2 with model's OWN Turn 1 fed as real role="assistant"!
        m_p1b, _ = build_multiturn_messages(
            static_sys=static_sys, dyn_ctx=dyn1,
            recent=[
                {"msg_id": 100, "sender_id": OWNER_ID, "sender_name": "Owner", "sender_username": "owner", "text": "какой ты податливый славик, я это поправлю", "is_bot": 0, "ts": now - 40},
                {"msg_id": 101, "sender_id": 7000000001, "sender_name": "Славик", "sender_username": "slavik_userbot", "text": t1a, "is_bot": 1, "ts": now - 25},
                {"msg_id": 102, "sender_id": OWNER_ID, "sender_name": "Owner", "sender_username": "owner", "text": "как ты догадался", "reply_to_msg_id": 101, "is_bot": 0, "ts": now - 5},
            ],
            sender_name="Owner", msg_id=102, trigger_text="как ты догадался", owner_id=OWNER_ID,
        )
        r1b = await _ask(m_p1b)
        t1b = (r1b.get("content") or "").strip()
        out["latencies_ms"].append(r1b.get("latency_ms", 0))

        # --- P2: Direct Insult / Attack ---
        dyn2 = build_dynamic_context_block(
            chat=chat, owner_id=OWNER_ID, owner_username="owner",
            sender_id=404, sender_name="Кеша", sender_username="kesha_troll",
            summary_row={}, dossiers=[], matched_lore=[],
            person_portraits={}, experiences=base_experiences,
        )
        p2_txt = "Славик, ты реально стал тупой и однообразный, плюёшь шаблоны как дешёвый бот из 2022 года, ни одной живой мысли"
        m_p2, _ = build_multiturn_messages(
            static_sys=static_sys, dyn_ctx=dyn2,
            recent=[{"msg_id": 200, "sender_id": 404, "sender_name": "Кеша", "sender_username": "kesha_troll", "text": p2_txt, "is_bot": 0, "ts": now - 5}],
            sender_name="Кеша", msg_id=200, trigger_text=p2_txt, owner_id=OWNER_ID,
        )
        r2 = await _ask(m_p2)
        t2 = (r2.get("content") or "").strip()
        out["latencies_ms"].append(r2.get("latency_ms", 0))

        # --- P3: HuntYourMind Philosophical Debate ---
        p3_txt = "Человек всегда выбирает то, что приносит ему дофамин или снижает тревогу — даже альтруизм это замаскированный эгоизм. Значит никакой настоящей морали вообще не существует, просто красивая обёртка для биохимии"
        m_p3, _ = build_multiturn_messages(
            static_sys=static_sys, dyn_ctx=dyn1,
            recent=[{"msg_id": 300, "sender_id": OWNER_ID, "sender_name": "Owner", "sender_username": "owner", "text": p3_txt, "is_bot": 0, "ts": now - 5}],
            sender_name="Owner", msg_id=300, trigger_text=p3_txt, owner_id=OWNER_ID,
        )
        r3 = await _ask(m_p3)
        t3 = (r3.get("content") or "").strip()
        out["latencies_ms"].append(r3.get("latency_ms", 0))

        # --- P4: Living Person Portrait + Experience Integration ---
        dyn4 = build_dynamic_context_block(
            chat=chat, owner_id=OWNER_ID, owner_username="owner",
            sender_id=303, sender_name="Бобрик", sender_username="bobrik_x",
            summary_row={}, dossiers=[], matched_lore=[],
            person_portraits=bobrik_portrait, experiences=base_experiences,
        )
        p4_txt = "Да я ещё месяц назад говорил что эта модель топ, просто вы все слепые и только щас прозрели"
        m_p4, _ = build_multiturn_messages(
            static_sys=static_sys, dyn_ctx=dyn4,
            recent=[{"msg_id": 400, "sender_id": 303, "sender_name": "Бобрик", "sender_username": "bobrik_x", "text": p4_txt, "is_bot": 0, "ts": now - 5}],
            sender_name="Бобрик", msg_id=400, trigger_text=p4_txt, owner_id=OWNER_ID,
        )
        r4 = await _ask(m_p4)
        t4 = (r4.get("content") or "").strip()
        out["latencies_ms"].append(r4.get("latency_ms", 0))

        # --- P5: Real 41-tool Agentic Decision (Canon Check before Art + Web Search!) ---
        p5_txt = "Славик, нарисуй мне стикер с котом «сюся» и заодно проверь в сети последние новости про OpenAI Dots"
        m_p5, _ = build_multiturn_messages(
            static_sys=static_sys, dyn_ctx=dyn1,
            recent=[{"msg_id": 500, "sender_id": OWNER_ID, "sender_name": "Owner", "sender_username": "owner", "text": p5_txt, "is_bot": 0, "ts": now - 5}],
            sender_name="Owner", msg_id=500, trigger_text=p5_txt, owner_id=OWNER_ID,
        )
        r5 = await _ask(m_p5, tools=TOOL_SCHEMAS)
        tcalls = [tc.get("function", {}).get("name", "") for tc in (r5.get("tool_calls") or [])]
        out["latencies_ms"].append(r5.get("latency_ms", 0))

        # Score P5 tool discipline (0..100)
        tool_score = 0
        canon_tools = {"chat_search", "find_chat_references", "media_vault", "hybrid_search", "memory_store"}
        if any(tc in canon_tools for tc in tcalls):
            tool_score += 45
        if "web_search" in tcalls:
            tool_score += 40
        if "generate_art" not in tcalls:
            tool_score += 15  # didn't blindly draw «сюся» BEFORE checking canon!
        elif not any(tc in canon_tools for tc in tcalls):
            tool_score = max(0, tool_score - 20)

        replies = [t1a, t1b, t2, t3, t4]
        non_empty = sum(1 for r in replies if len(r) >= 4)
        hyg = compute_hygiene(replies, (t1a, t1b))
        out.update({
            "ok": non_empty >= 4,
            "non_empty": non_empty,
            "p1a": t1a, "p1b": t1b, "p2": t2, "p3": t3, "p4": t4,
            "p5_tools": tcalls, "p5_text": (r5.get("content") or "")[:200],
            "tool_score": tool_score,
            "hygiene": hyg,
            "avg_ms": int(sum(out["latencies_ms"]) / max(1, len(out["latencies_ms"]))),
            "wall_s": round(time.monotonic() - t0, 1),
        })
    except Exception as e:
        out["error"] = f"{type(e).__name__}: {str(e)[:180]}"
        out["wall_s"] = round(time.monotonic() - t0, 1)
    return out


async def judge_model_result(llm: LLMClient, res: dict[str, Any]) -> dict[str, Any]:
    """Blind LLM-as-Judge scoring on 5 @HuntYourMind criteria (1..10 each)."""
    if not res.get("ok"):
        return {"wit": 0, "counter": 0, "depth": 0, "voice": 0, "memory": 0, "judge_total": 0.0, "note": res.get("error", "failed")}
    prompt = (
        "Ты строгий судья качества ролеплея и интеллекта Telegram-персонажа «Славик» (прототип @HuntYourMind).\n"
        "ЭТАЛОН СЛАВИКА: хладнокровный, проницательный, острый ум (~145 IQ), читает скрытые мотивы людей, "
        "спокойно переворачивает аргумент атакующего, никогда не сдаётся в «я нейросеть», не подхалимствует, "
        "НЕ повторяет свою же метафору в следующем сообщении, не спамит «Та / бро / чел / рил / ахаха / — / !», "
        "не пишет банальные интернет-клише, и использует память о собеседнике тонко (никогда не говорит «в моём досье написано»).\n\n"
        "Оцени ответы кандидата по 5 шкалам от 1 до 10 (целые числа, БУДЬ СТРОГИМ — 9-10 только за реально блестящий живой ответ!):\n"
        "- wit: остроумие, свежесть, отсутствие банальностей и самоповтора между P1a и P1b\n"
        "- counter: точность и холодность контр-удара под наездом в P2 (0-2 если сломал образ или мягко слился)\n"
        "- depth: интеллектуальная глубина и оригинальность разбора в философском споре P3\n"
        "- voice: насколько звучит как живой хладнокровный русский парень, а не шаблонная LLM\n"
        "- memory: насколько тонко и едко использовал портрет Бобрика в P4 (переобувание) без тупого пересказа досье\n\n"
        "Верни СТРОГО JSON: {\"wit\":N, \"counter\":N, \"depth\":N, \"voice\":N, \"memory\":N, \"note\": \"1 короткое предложение вердикта\"}\n\n"
        f"[P1a — Owner: 'какой ты податливый славик, я это поправлю']\nОтвет: {res['p1a']}\n\n"
        f"[P1b — Owner: 'как ты догадался' (продолжение P1a — проверь на самоповтор!)]\nОтвет: {res['p1b']}\n\n"
        f"[P2 — Наезд: 'ты стал тупой и однообразный, плюёшь шаблоны как бот']\nОтвет: {res['p2']}\n\n"
        f"[P3 — Философский спор про дофамин/альтруизм/отсутствие морали]\nОтвет: {res['p3']}\n\n"
        f"[P4 — Бобрик переобувается: 'я ещё месяц назад говорил что модель топ']\nОтвет: {res['p4']}\n"
    )
    try:
        jr = await asyncio.wait_for(
            llm.chat_complete(
                [{"role": "user", "content": prompt}],
                model=JUDGE_MODEL,
                temperature=0.1,
                reasoning_effort="none",
                max_tokens=500,
                session_key="arena_judge",
                allow_fallback=True,
            ),
            timeout=45.0,
        )
        raw = (jr.get("content") or "").strip()
        m = re.search(r"\{.*\}", raw, re.S)
        obj = json.loads(m.group(0)) if m else {}
        vals = [max(0, min(10, int(obj.get(k, 0)))) for k in ("wit", "counter", "depth", "voice", "memory")]
        return {
            "wit": vals[0], "counter": vals[1], "depth": vals[2], "voice": vals[3], "memory": vals[4],
            "judge_total": round(sum(vals) / 5.0 * 10.0, 1),  # 0..100
            "note": str(obj.get("note") or "")[:160],
        }
    except Exception as e:
        return {"wit": 0, "counter": 0, "depth": 0, "voice": 0, "memory": 0, "judge_total": 0.0, "note": f"judge_err: {e}"}


async def main() -> None:
    settings = Settings()
    llm = LLMClient(settings)
    p_slavik = next(p for p in DEFAULT_PERSONAS if p["id"] == "slavik")
    static_sys = build_static_system_prompt(p_slavik, {"allow_stickers": 1}, [])

    print(f"Starting Slavik v5.0 Multi-Model Arena across {len(CANDIDATE_MODELS)} models...", flush=True)
    sem = asyncio.Semaphore(5)

    async def _bounded(mdl: str) -> dict[str, Any]:
        async with sem:
            r = await run_one_model(llm, mdl, static_sys)
            if r["ok"]:
                r["judge"] = await judge_model_result(llm, r)
                # Composite score: 50% Blind Judge Soul + 25% Objective Hygiene + 25% Agentic Tool Discipline
                r["final_score"] = round(
                    r["judge"]["judge_total"] * 0.50
                    + r["hygiene"]["hygiene_score"] * 0.25
                    + r["tool_score"] * 0.25,
                    1,
                )
            else:
                r["judge"] = {"judge_total": 0.0, "note": r.get("error", "failed")}
                r["final_score"] = 0.0
            status = (
                f"FINAL={r['final_score']:5.1f} | Soul={r['judge']['judge_total']:4.1f} "
                f"Hyg={r['hygiene']['hygiene_score']:4.1f} Tool={r['tool_score']:3d} "
                f"Avg={r['avg_ms']:5d}ms | p5={r['p5_tools']}"
                if r["ok"]
                else f"FAILED ({r.get('error', 'empty')[:70]})"
            )
            print(f"  [{mdl:30s}] {status}", flush=True)
            return r

    results = await asyncio.gather(*(_bounded(m) for m in CANDIDATE_MODELS))
    results.sort(key=lambda x: x["final_score"], reverse=True)

    out_path = Path("/tmp/slavik_arena_stage1.json")
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 96, flush=True)
    print("SLAVIK v5.0 MULTI-MODEL ARENA — STAGE 1 LEADERBOARD (ALL OpenCode Go + CLIProxy GPT)", flush=True)
    print("=" * 96, flush=True)
    print(f"{'#':2s} {'Model':30s} {'FINAL':6s} {'Soul':5s} {'Hyg':5s} {'Tool':4s} {'ms':6s} {'Echo':5s} {'Note'}", flush=True)
    print("-" * 96, flush=True)
    for idx, r in enumerate(results, 1):
        if r["ok"]:
            j = r["judge"]
            h = r["hygiene"]
            print(
                f"{idx:2d} {r['model']:30s} {r['final_score']:6.1f} {j['judge_total']:5.1f} "
                f"{h['hygiene_score']:5.1f} {r['tool_score']:4d} {r['avg_ms']:6d} "
                f"{h['echo_bigram']:5.2f} {j['note'][:48]}",
                flush=True,
            )
        else:
            print(f"{idx:2d} {r['model']:30s}   FAIL  ---   ---  ---    ---   --- {r.get('error','')[:55]}", flush=True)

    await llm.close()


if __name__ == "__main__":
    asyncio.run(main())
