"""Version evolution timeline & 5-pillar capability scoring (0..100) for Slavik Control Panel.

Each historical milestone is grounded directly in git commits of `slavik_bot` (v2.1 -> v9.0),
scored across five fixed-weight pillars summing strictly to 100:
  - capabilities   (max 22): tools, sandbox SDK, art/RefEngine, voice/TTS/STT, web, games
  - architecture   (max 20): PromptAssembler KV-cache, Harness, tool_domains, Panel v2, OpenWiki
  - memory_search  (max 20): Memory 3.0 Eq.1-5, System 1 SLA, active agency, Federation, SQLite-first
  - reliability    (max 20): fail-closed MediaEgressGate, #msg_id 4-layer, netguard SSRF, locks, exams
  - efficiency     (max 18): KV-cache hit, compacted schemas, S2 scope/cache, direct STT, budget hygiene

The latest milestone (current release) is live-modulated by real runtime telemetry and
Slavik Exam pass rate so regressions visibly dip the live score and improvements raise it.
"""
from __future__ import annotations

from typing import Any, Optional

from .telemetry import get_bot_version

TARGET_VERSION = "v10.0"
TARGET_SCORE = 100.0

PILLAR_SPECS: tuple[dict[str, Any], ...] = (
    {"key": "capabilities", "label": "Возможности", "max": 22.0, "color": "var(--series-1)"},
    {"key": "architecture", "label": "Архитектура", "max": 20.0, "color": "var(--series-4)"},
    {"key": "memory_search", "label": "Память / Поиск", "max": 20.0, "color": "var(--series-8)"},
    {"key": "reliability", "label": "Надёжность", "max": 20.0, "color": "var(--series-5)"},
    {"key": "efficiency", "label": "Эффективность", "max": 18.0, "color": "var(--series-6)"},
)

# Grounded directly in `git log` commits of slavik_bot (2026-11-28 -> 2026-12-03).
# `axis_label` is shown on the X-axis only for major milestone anchors (prevents clutter).
EVOLUTION_MILESTONES: tuple[dict[str, Any], ...] = (
    {
        "version": "v2.1",
        "axis_label": "2.1",
        "date": "28.11.2026",
        "commit": "abcd118",
        "major": True,
        "summary": "Базовый юзербот Telethon, первая песочница, медиа-сейф и базовые лимиты",
        "pillars": {"capabilities": 6.5, "architecture": 4.5, "memory_search": 3.5, "reliability": 5.0, "efficiency": 4.0},
    },
    {
        "version": "v2.5",
        "axis_label": "",
        "date": "29.11.2026",
        "commit": "3fce2a5",
        "major": False,
        "summary": "Нативные цитаты Telegram, +16 функций Sandbox SDK, /skills, игнор-лист и 5ч окно квот",
        "pillars": {"capabilities": 9.2, "architecture": 6.0, "memory_search": 5.0, "reliability": 7.2, "efficiency": 5.0},
    },
    {
        "version": "v3.0",
        "axis_label": "3.0 Ядро",
        "date": "29.11.2026",
        "commit": "e9dcc28",
        "major": True,
        "summary": "Гибридная память, MediaEgressGate, игры чата, авто-STT, стикеры @Stickers, SkillsForge",
        "pillars": {"capabilities": 12.2, "architecture": 7.8, "memory_search": 7.4, "reliability": 10.0, "efficiency": 6.2},
    },
    {
        "version": "v3.6",
        "axis_label": "",
        "date": "29.11.2026",
        "commit": "1c9b122",
        "major": False,
        "summary": "Gemini TTS, Pinterest, глубокий поиск истории, кликабельные #msg_id и базовая телеметрия",
        "pillars": {"capabilities": 14.2, "architecture": 9.2, "memory_search": 8.6, "reliability": 11.8, "efficiency": 7.6},
    },
    {
        "version": "v4.2",
        "axis_label": "4.2 Веб",
        "date": "30.11.2026",
        "commit": "6693203",
        "major": True,
        "summary": "Tavily веб-стек, форумы, строгие лимиты чатов, авто-Vision графиков и анти-дубль",
        "pillars": {"capabilities": 15.8, "architecture": 10.6, "memory_search": 9.4, "reliability": 12.8, "efficiency": 8.6},
    },
    {
        "version": "v4.9",
        "axis_label": "",
        "date": "30.11.2026",
        "commit": "dfff9e9",
        "major": False,
        "summary": "Промпт-диета, 41-туловый прогон, эпистемический контроль и чистка жёстких костылей",
        "pillars": {"capabilities": 16.4, "architecture": 11.4, "memory_search": 10.2, "reliability": 13.4, "efficiency": 9.8},
    },
    {
        "version": "v5.0",
        "axis_label": "5.0 Душа",
        "date": "01.12.2026",
        "commit": "9b6afd5",
        "major": True,
        "summary": "Душа HuntYourMind, DeepSeek v4.1-flash (88% кэш), когнитивный опыт и анти-эхо",
        "pillars": {"capabilities": 16.8, "architecture": 12.0, "memory_search": 11.2, "reliability": 13.8, "efficiency": 11.0},
    },
    {
        "version": "v5.1",
        "axis_label": "",
        "date": "01.12.2026",
        "commit": "27b0b19",
        "major": False,
        "summary": "Чистый Harness (TurnLedger), slavik-sandbox:v5, KV-стабильный PromptAssembler",
        "pillars": {"capabilities": 17.3, "architecture": 14.0, "memory_search": 12.2, "reliability": 14.8, "efficiency": 12.2},
    },
    {
        "version": "v6.0",
        "axis_label": "6.0 Память 3",
        "date": "01.12.2026",
        "commit": "5a085fa",
        "major": True,
        "summary": "Память 3.0 (Eq.1–5), кросс-чат федерация, RefEngine 2.0, Panel v2 и System 2",
        "pillars": {"capabilities": 18.8, "architecture": 15.8, "memory_search": 16.4, "reliability": 15.8, "efficiency": 12.8},
    },
    {
        "version": "v7.0",
        "axis_label": "7.0 Панель",
        "date": "01.12.2026",
        "commit": "d14dedf",
        "major": True,
        "summary": "Минималист-панель (Light Paper / Dark Graphite), Decision-1, тарифы и 3-кадровый Vision",
        "pillars": {"capabilities": 19.6, "architecture": 17.2, "memory_search": 16.8, "reliability": 16.6, "efficiency": 13.4},
    },
    {
        "version": "v8.0",
        "axis_label": "8.0 Рефы",
        "date": "02.12.2026",
        "commit": "7a587f8",
        "major": True,
        "summary": "44 тула, Fish Audio s2.1 TTS, MediaWiki/Fandom канон-рефы и живой прогресс chat_update",
        "pillars": {"capabilities": 20.6, "architecture": 17.4, "memory_search": 17.2, "reliability": 17.2, "efficiency": 13.8},
    },
    {
        "version": "v8.6",
        "axis_label": "",
        "date": "02.12.2026",
        "commit": "def18b1",
        "major": False,
        "summary": "Agent Freedom, 4-слойная валидация #msg_id, биллинг автономии на владельца и 18+ контур",
        "pillars": {"capabilities": 20.8, "architecture": 17.6, "memory_search": 17.6, "reliability": 18.2, "efficiency": 14.2},
    },
    {
        "version": "v8.8",
        "axis_label": "8.8 Телем.",
        "date": "02.12.2026",
        "commit": "8d49af5",
        "major": True,
        "summary": "Сквозная телеметрия, биллинг ₽/$, Экзамен и ИИ-Оценщик (вскрыты баги STT/recall/снапшотов)",
        "pillars": {"capabilities": 21.0, "architecture": 17.8, "memory_search": 17.0, "reliability": 17.8, "efficiency": 13.0},
    },
    {
        "version": "v9.0",
        "axis_label": "9.0",
        "date": "03.12.2026",
        "commit": "e4d148b",
        "major": True,
        "summary": "Конституция, chat_analytics, Memory SLA <50ms + merge/resolve, прямой STT, tool_domains/, OpenWiki",
        "pillars": {"capabilities": 21.3, "architecture": 18.7, "memory_search": 19.0, "reliability": 19.2, "efficiency": 16.4},
    },
)


def rank_for_score(score: float) -> dict[str, str]:
    s = float(score or 0.0)
    if s >= 94.0:
        return {"grade": "S+", "title": "Комбайн", "label": "S+ · Комбайн"}
    if s >= 90.0:
        return {"grade": "S", "title": "Автономный", "label": "S · Автономный"}
    if s >= 82.0:
        return {"grade": "A", "title": "Продвинутый", "label": "A · Продвинутый"}
    if s >= 70.0:
        return {"grade": "B", "title": "Рабочий", "label": "B · Рабочий"}
    if s >= 55.0:
        return {"grade": "C", "title": "Базовый", "label": "C · Базовый"}
    return {"grade": "D", "title": "Ранняя сборка", "label": "D · Ранняя сборка"}


def _sum_pillars(pillars: dict[str, float]) -> float:
    return round(sum(float(pillars.get(p["key"]) or 0.0) for p in PILLAR_SPECS), 1)


def _clamp_pillar(key: str, val: float) -> float:
    mx = next((p["max"] for p in PILLAR_SPECS if p["key"] == key), 20.0)
    return round(max(0.0, min(mx, float(val))), 1)


def compute_evolution_payload(
    *,
    live_benchmark: Optional[dict[str, Any]] = None,
    latest_eval: Optional[dict[str, Any]] = None,
    latest_review: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Build version-by-version evolution timeline + 5-pillar scoring payload (0..100)."""
    points: list[dict[str, Any]] = []
    for idx, m in enumerate(EVOLUTION_MILESTONES):
        pillars = {p["key"]: _clamp_pillar(p["key"], m["pillars"].get(p["key"], 0.0)) for p in PILLAR_SPECS}
        is_latest = idx == len(EVOLUTION_MILESTONES) - 1
        live_adjustments: list[str] = []

        if is_latest:
            # Live-modulate the latest milestone softly using verified live Exam + current-version telemetry
            # (strictly capped adjustments so the score stays grounded in real capabilities + real health).
            cur_ver = get_bot_version() or m["commit"]
            if latest_eval and str(latest_eval.get("status") or "") == "done":
                ev_score = float(latest_eval.get("overall_score") or 100.0)
                if ev_score < 100.0:
                    pen = round((100.0 - ev_score) * 0.06, 1)
                    pillars["reliability"] = _clamp_pillar("reliability", pillars["reliability"] - pen)
                    live_adjustments.append(f"Экзамен {ev_score:.0f}% (−{pen} надёжн.)")

            if live_benchmark:
                subs = {s.get("key"): s for s in (live_benchmark.get("subsystems") or [])}
                core_m = (subs.get("core_llm") or {}).get("metrics") or {}
                mem_m = (subs.get("memory_graph") or {}).get("metrics") or {}
                n_turns = int(core_m.get("turns") or 0)
                if n_turns >= 5:
                    err_rate = int(core_m.get("errors") or 0) / max(1, n_turns)
                    if err_rate > 0.02:
                        pen_e = round(min(2.5, err_rate * 15.0), 1)
                        pillars["reliability"] = _clamp_pillar("reliability", pillars["reliability"] - pen_e)
                        live_adjustments.append(f"ошибки {err_rate * 100:.1f}% (−{pen_e})")
                    cache_pct = float(core_m.get("cache_hit_pct") or 0.0)
                    if cache_pct >= 75.0:
                        pillars["efficiency"] = _clamp_pillar("efficiency", pillars["efficiency"] + 0.3)
                    elif cache_pct > 0 and cache_pct < 45.0:
                        pillars["efficiency"] = _clamp_pillar("efficiency", pillars["efficiency"] - 1.2)
                        live_adjustments.append(f"кэш {cache_pct:.0f}% (−1.2)")

                recalls = int(mem_m.get("recalls") or 0)
                rec_p95 = float(mem_m.get("p95_ms") or 0.0)
                if recalls >= 5 and rec_p95 > 80.0:
                    pen_m = round(min(1.4, (rec_p95 - 80.0) / 160.0), 1)
                    if pen_m >= 0.2:
                        pillars["memory_search"] = _clamp_pillar("memory_search", pillars["memory_search"] - pen_m)
                        live_adjustments.append(f"recall p95={rec_p95:.0f}ms (−{pen_m})")

            # If a newer AI review exists specifically for THIS latest commit, gently blend its signal
            if latest_review and str(latest_review.get("bot_version") or "") == cur_ver:
                ai_sc = float(latest_review.get("overall_score") or 0.0)
                if 0.0 < ai_sc < 80.0:
                    pen_ai = round(min(3.0, (80.0 - ai_sc) * 0.10), 1)
                    pillars["efficiency"] = _clamp_pillar("efficiency", pillars["efficiency"] - pen_ai)
                    live_adjustments.append(f"AI-ревью {ai_sc:.0f}/100 (−{pen_ai})")

        total = _sum_pillars(pillars)
        rank = rank_for_score(total)
        points.append(
            {
                "version": m["version"],
                "axis_label": m["axis_label"],
                "date": m["date"],
                "commit": (get_bot_version() or m["commit"]) if is_latest else m["commit"],
                "major": bool(m["major"]),
                "summary": m["summary"],
                "score": total,
                "rank": rank,
                "pillars": pillars,
                "is_current": is_latest,
                "live_adjustments": live_adjustments if is_latest else [],
            }
        )

    first = points[0]
    current = points[-1]
    delta_from_start = round(float(current["score"]) - float(first["score"]), 1)
    pillar_bars = [
        {
            "key": p["key"],
            "label": p["label"],
            "score": float(current["pillars"].get(p["key"]) or 0.0),
            "max": float(p["max"]),
            "pct": round(100.0 * float(current["pillars"].get(p["key"]) or 0.0) / max(1.0, float(p["max"])), 1),
            "color": p["color"],
        }
        for p in PILLAR_SPECS
    ]

    return {
        "current": current,
        "first_version": first["version"],
        "delta_from_start": delta_from_start,
        "target_version": TARGET_VERSION,
        "target_score": TARGET_SCORE,
        "pillars": pillar_bars,
        "points": points,
    }
