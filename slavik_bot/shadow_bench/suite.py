"""Extensible JSON Benchmark Registry & `promote-trace` helper for Shadow Bench.

Loads all living test cases from `benchmarks/cases/*.json` (Tier A regressions,
Tier B transfer traps, Tier C unseen frontier tasks, Tier D implicit tool activation
across all 11 functional tool groups + negative controls) and lets Owner / Antigravity
promote any real production trace into a permanent regression test with one command.
"""
from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_CASES_DIR = REPO_ROOT / "benchmarks" / "cases"
DEFAULT_FIXTURES_DIR = REPO_ROOT / "benchmarks" / "fixtures"

TOOL_GROUPS: dict[str, str] = {
    "chat_search": "1. Поиск и хронология чата",
    "analytics_digest": "2. Дайджесты и аналитика чата",
    "memory_agency": "3. Активная Память 3.0 и GDPR",
    "web_factcheck": "4. Веб-поиск, фактчекинг и ссылки",
    "refs_vision": "5. Референсы и Vision (глаза)",
    "art_stickers": "6. Арты, стикеры и видео-мемы",
    "sandbox_python": "7. Docker-песочница Python и файлы",
    "voice_vault": "8. Голос (TTS) и Медиа-сейф",
    "social_reminders": "9. Соц-действия и напоминания",
    "quotas_games_rbac": "10. Квоты, игры и права (RBAC)",
    "negative_controls": "11. Анти-перетуловка (0 лишних тулов)",
}

SUITE_PROFILES: dict[str, str] = {
    "smoke": "Smoke · Быстрый срез (~15–25 ключевых кейсов)",
    "regressions": "Исторические регрессии (Tier A · в родных чатах)",
    "field": "Полевые испытания (Golden · Tier F · реальный опыт)",
    "gauntlet": "Omni-Gauntlet v2 (новые примитивы, хаос-треды, марафоны · Tier G)",
    "implicit": "Косвенная активация инструментов (11 групп · Tier D)",
    "frontier": "Аналоги и новые сложные задачи (Tier B + C)",
    "insider": "Инсайдер чата (База знаний 2.0, семантика, анти-банальность, изоляция · Tier K)",
    "full": "Полный прогон всех кейсов (A + B + C + D + F + G + K)",
}

TIER_ORDER = {"A": 0, "F": 1, "G": 2, "K": 3, "B": 4, "C": 5, "D": 6}


def load_benchmark_cases(
    cases_dir: Optional[Path] = None,
    *,
    suite: Optional[str] = None,
    tier: Optional[str] = None,
    tool_group: Optional[str] = None,
    chat_id: Optional[int] = None,
    case_ids: Optional[list[str]] = None,
    max_cases: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Load and filter benchmark cases from `benchmarks/cases/*.json`."""
    cdir = Path(cases_dir) if cases_dir else DEFAULT_CASES_DIR
    all_cases: list[dict[str, Any]] = []
    if cdir.is_dir():
        for fp in sorted(cdir.glob("*.json")):
            raw = json.loads(fp.read_text(encoding="utf-8"))
            file_tier = str(raw.get("tier") or "").upper()
            for item in raw.get("cases") or []:
                c = dict(item)
                c["tier"] = str(c.get("tier") or file_tier or "C").upper()
                c["source_file"] = fp.name
                c.setdefault("tags", [])
                c.setdefault("checks", {})
                c.setdefault("context_mode", "at_tip")
                c.setdefault("tool_group", "web_factcheck")
                all_cases.append(c)

    all_cases.sort(key=lambda x: (TIER_ORDER.get(x["tier"], 9), str(x.get("case_id") or "")))

    out = all_cases
    s_norm = (suite or "").strip().lower()
    if s_norm and s_norm != "full":
        if s_norm == "smoke":
            out = [c for c in out if "smoke" in (c.get("tags") or [])]
        elif s_norm == "regressions":
            out = [c for c in out if c["tier"] == "A" or "regressions" in (c.get("tags") or [])]
        elif s_norm == "field":
            out = [c for c in out if c["tier"] == "F" or "field" in (c.get("tags") or [])]
        elif s_norm == "gauntlet":
            out = [c for c in out if c["tier"] == "G" or "gauntlet" in (c.get("tags") or [])]
        elif s_norm == "implicit":
            out = [c for c in out if c["tier"] == "D" or "implicit" in (c.get("tags") or [])]
        elif s_norm == "frontier":
            out = [c for c in out if c["tier"] in ("B", "C") or "frontier" in (c.get("tags") or [])]
        elif s_norm == "insider":
            out = [c for c in out if c["tier"] == "K" or "insider" in (c.get("tags") or [])]
        else:
            out = [c for c in out if s_norm in (c.get("tags") or [])]

    if tier:
        t_up = str(tier).strip().upper()
        out = [c for c in out if c["tier"] == t_up]

    if tool_group:
        g_norm = str(tool_group).strip().lower()
        out = [c for c in out if str(c.get("tool_group") or "").lower() == g_norm]

    if chat_id is not None and int(chat_id) != 0:
        out = [c for c in out if int(c.get("chat_id") or 0) == int(chat_id)]

    if case_ids:
        wanted = {x.strip() for x in case_ids if x and x.strip()}
        out = [c for c in out if str(c.get("case_id") or "") in wanted]

    if max_cases is not None and int(max_cases) > 0:
        out = out[: int(max_cases)]

    return out


def catalog_summary(cases_dir: Optional[Path] = None) -> dict[str, Any]:
    """Return full benchmark catalog metadata for Admin Panel & CLI."""
    cases = load_benchmark_cases(cases_dir)
    tier_counts = dict(sorted(Counter(c["tier"] for c in cases).items()))
    group_counts = dict(Counter(c.get("tool_group") or "other" for c in cases))
    chat_counts: dict[str, dict[str, Any]] = {}
    for c in cases:
        cid = str(c.get("chat_id") or 0)
        entry = chat_counts.setdefault(cid, {"chat_id": int(c.get("chat_id") or 0), "title": c.get("chat_title") or cid, "count": 0})
        entry["count"] += 1

    suite_counts = {
        k: len(load_benchmark_cases(cases_dir, suite=k))
        for k in SUITE_PROFILES
    }
    return {
        "total_cases": len(cases),
        "tier_counts": tier_counts,
        "suite_profiles": SUITE_PROFILES,
        "suite_counts": suite_counts,
        "tool_groups": [
            {"key": k, "label": lbl, "count": group_counts.get(k, 0)}
            for k, lbl in TOOL_GROUPS.items()
        ],
        "chats": sorted(chat_counts.values(), key=lambda x: -x["count"]),
        "cases": [
            {
                "case_id": c["case_id"],
                "tier": c["tier"],
                "tool_group": c.get("tool_group"),
                "tags": c.get("tags") or [],
                "title": c.get("title"),
                "chat_id": c.get("chat_id"),
                "chat_title": c.get("chat_title"),
                "context_mode": c.get("context_mode"),
                "dual_context_eligible": bool(c.get("dual_context_eligible")),
                "origin_trace_id": c.get("origin_trace_id"),
                "origin_msg_id": c.get("origin_msg_id"),
                "prompts_count": len(c.get("prompts") or []),
                "pass_rubric": c.get("pass_rubric") or "",
            }
            for c in cases
        ],
    }


def promote_trace_to_case(
    prod_db_path: Path,
    *,
    trace_id: int,
    case_id: str,
    title: str,
    pass_rubric: str,
    tool_group: str = "web_factcheck",
    expected_tools_any: Optional[list[str]] = None,
    forbidden_tools: Optional[list[str]] = None,
    cases_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Promote a real production trace from `slavik.db` into `benchmarks/cases/tier_a_regressions.json`."""
    conn = sqlite3.connect(f"file:{Path(prod_db_path).resolve()}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        tr = conn.execute("SELECT * FROM turn_traces WHERE id=?", (int(trace_id),)).fetchone()
        if not tr:
            raise ValueError(f"turn_traces id={trace_id} not found")
        cid = int(tr["chat_id"] or 0)
        mid = int(tr["trigger_msg_id"] or 0)
        uid = int(tr["user_id"] or 0)
        ch = conn.execute("SELECT title FROM chats WHERE chat_id=?", (cid,)).fetchone()
        chat_title = str(ch["title"]) if ch and ch["title"] else f"Chat {cid}"
        msg = conn.execute("SELECT sender_name, text, reply_to_msg_id FROM messages WHERE chat_id=? AND msg_id=?", (cid, mid)).fetchone() if mid else None
        sender_name = str(msg["sender_name"]) if msg and msg["sender_name"] else f"User {uid}"
        prompt_text = str(tr["trigger_text"] or (msg["text"] if msg else "") or "").strip()
        if not prompt_text:
            raise ValueError(f"Trace #{trace_id} has empty trigger_text")
    finally:
        conn.close()

    cdir = Path(cases_dir) if cases_dir else DEFAULT_CASES_DIR
    target_file = cdir / "tier_a_regressions.json"
    data = json.loads(target_file.read_text(encoding="utf-8")) if target_file.exists() else {"suite_version": 1, "tier": "A", "cases": []}
    if any(c.get("case_id") == case_id for c in data.get("cases") or []):
        raise ValueError(f"Case '{case_id}' already exists in {target_file.name}")

    new_case: dict[str, Any] = {
        "case_id": case_id,
        "tier": "A",
        "tool_group": tool_group if tool_group in TOOL_GROUPS else "web_factcheck",
        "tags": ["regressions", "tier_a", "promoted"],
        "title": title,
        "chat_id": cid,
        "chat_title": chat_title,
        "context_mode": "at_msg_id" if mid > 0 else "at_tip",
        "dual_context_eligible": mid > 0,
        "origin_trace_id": int(trace_id),
        "origin_msg_id": mid,
        "sender_id": uid,
        "sender_name": sender_name,
        "is_owner": False,
        "prompts": [prompt_text],
        "checks": {
            **({"expected_tools_any": list(expected_tools_any)} if expected_tools_any else {}),
            **({"forbidden_tools": list(forbidden_tools)} if forbidden_tools else {}),
            "max_tool_calls": 6,
        },
        "pass_rubric": pass_rubric,
    }
    data.setdefault("cases", []).append(new_case)
    target_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return new_case
