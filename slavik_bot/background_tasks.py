"""Unified autonomous background task delegation for Slavik (`slavik_bot/background_tasks.py`).

Lets Slavik offload heavy, multi-minute tasks (`toster_archive` full scans/analytics/mashups,
`video_director` montages/dubbing, `generate_music` Lyria 4 tracks/edits, `python_repl` scripts/charts/ffmpeg,
or multi-step research) to an isolated background agent loop so `_chat_lock(chat_id)` is released
immediately and Slavik stays responsive in the chat.

When the background worker finishes, it delivers the result directly back to the originating
chat/topic/reply in Slavik's natural voice (or stays silent if the tool already delivered the
final media cleanly), respecting all permissions, quotas, write-blocks, and cancellation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from . import flight
from .multimodal_turn import MultimodalTurn, ObservationStore, native_for_model
from .project_runtime import OperationController, ProjectRuntime, ProjectSender, Replan
from .project_store import ProjectStore
from .project_artifacts import TelegramTarget, delivery_artifacts
from .resource_governor import MAX_ACTIVE_PROJECTS, ResourceGovernor
from .telemetry import current_turn_id, emit_event, telemetry_scope
from .turn_context import schema

log = logging.getLogger("slavik.bg_tasks")

MAX_BG_WALL_SEC = 1200.0
MAX_BG_STEPS = 40
MAX_BG_TASKS_PER_CHAT = 3
MAX_BG_TASKS_GLOBAL = MAX_ACTIVE_PROJECTS
MAX_BG_CONTEXT_CHARS = 260_000
BG_COMPACT_KEEP_TAIL = 14
MAX_FINALIZE_STEPS = 4
BG_MAX_OUTPUT_TOKENS = 12288
BG_MAX_CONTINUATIONS = 2


def _looks_truncated(content: str, res: dict[str, Any], max_tokens: int) -> bool:
    """Detect whether an LLM response was cut off by max_tokens (handles both finish_reason='length' and Codex empty finish_reason)."""
    txt = (content or "").rstrip()
    if not txt:
        return False
    fr = str((res or {}).get("finish_reason") or "").strip().lower()
    if fr in ("length", "max_tokens", "max_output_tokens", "incomplete"):
        return True
    ct = int((res or {}).get("completion_tokens") or 0)
    if max_tokens > 0 and ct >= max(1, max_tokens - 24):
        open_exp = len(re.findall(r"\[expand\]", txt, re.I))
        close_exp = len(re.findall(r"\[/expand\]", txt, re.I))
        if open_exp > close_exp:
            return True
        if txt[-1] not in ".!?…»\"')]}*`":
            return True
    return False


async def _continue_if_truncated(
    llm: Any,
    messages: list[dict[str, Any]],
    first_content: str,
    first_res: dict[str, Any],
    *,
    model: str,
    temperature: float,
    reasoning_effort: str,
    max_tokens: int,
    session_key: str,
    timeout: float,
    multimodal: Optional[MultimodalTurn] = None,
) -> str:
    """Seamlessly continue an output that hit max_tokens so long reports/investigations never cut off mid-word."""
    acc = (first_content or "").strip()
    if not acc or not _looks_truncated(acc, first_res, max_tokens):
        return acc
    cont_msgs = list(messages)
    cur_res = first_res
    cur_chunk = acc
    for _pass in range(BG_MAX_CONTINUATIONS):
        if not _looks_truncated(cur_chunk, cur_res, max_tokens):
            break
        cont_msgs.append({"role": "assistant", "content": cur_chunk})
        cont_msgs.append({
            "role": "user",
            "content": (
                "Твой предыдущий ответ оборвался из-за лимита длины. "
                "Продолжи СТРОГО с того самого места/слова, где оборвался текст — БЕЗ повторов уже написанного и без вступлений, "
                "до полного логического завершения (если был открыт `[expand]`, обязательно закрой `[/expand]`)."
            ),
        })
        try:
            nxt = await asyncio.wait_for(
                llm.chat_complete(
                    cont_msgs,
                    use_responses=bool(multimodal),
                    multimodal_turn=multimodal,
                    model=model,
                    tools=None,
                    temperature=temperature,
                    reasoning_effort=reasoning_effort,
                    max_tokens=max_tokens,
                    session_key=session_key,
                    allow_empty=False,
                ),
                timeout=max(30.0, timeout),
            )
        except Exception as exc:
            log.warning("Auto-continuation pass %d failed (%s): %s", _pass + 1, session_key, exc)
            break
        nxt_txt = str((nxt or {}).get("content") or "").strip()
        if not nxt_txt:
            break
        # Stitch cleanly: if previous chunk ended mid-word and continuation continues letters, join without extra newline
        if acc and nxt_txt and acc[-1].isalnum() and nxt_txt[0].islower():
            acc = acc + nxt_txt
        elif acc and nxt_txt and not acc.endswith("\n") and nxt_txt.startswith(("•", "-", "*", "**", "Уровень")):
            acc = acc + "\n\n" + nxt_txt
        else:
            acc = acc + ("\n" if not acc.endswith(("\n", " ")) else "") + nxt_txt
        cur_chunk = nxt_txt
        cur_res = nxt
    return acc

_DELIVER_WORKSPACE_SCHEMA = schema(
    "deliver_workspace_media",
    "Отправить в чат готовый файл/медиа из `/workspace` или проектного `/artifacts`, созданный фоновой работой (фото, GIF, видео, кружок, аудио, голосовое, стикер, PDF/документ или альбом из 2–10 фото/видео). "
    "Пути берутся из инвентаря файлов, включая вложенные каталоги.",
    {
        "kind": {"type": "string", "enum": ["photo", "video", "gif", "file", "voice", "sticker", "album"]},
        "path": {"type": "string", "maxLength": 300},
        "paths": {"type": "array", "items": {"type": "string"}, "maxItems": 10},
        "caption": {"type": "string", "maxLength": 1000},
        "as_document": {"type": "boolean"},
        "as_circle": {"type": "boolean"},
        "spoiler": {"type": "boolean"},
        "emoji": {"type": "string", "maxLength": 8},
    },
    ["kind"],
)

_DELIVER_BROWSER_ARTIFACT_SCHEMA = schema(
    "deliver_browser_artifact",
    "Отправить в чат файл или скриншот, скачанный/снятый браузер-субагентом (из списка «АРТЕФАКТЫ БРАУЗЕРА»). "
    "Поддерживает картинки, GIF, видео, PDF и любые документы.",
    {
        "artifact": {"type": "string", "maxLength": 120},
        "caption": {"type": "string", "maxLength": 900},
        "as_file": {"type": "boolean"},
    },
    ["artifact"],
)


def _snapshot_workspace(executor: Any) -> dict[str, tuple[float, int]]:
    """Snapshot top-level files in chat /workspace as {name: (mtime_ns, size)}."""
    if executor is None or getattr(getattr(executor, "ctx", None), "sandbox", None) is None:
        return {}
    try:
        root = executor._ws_root()
        if not root or not root.is_dir():
            return {}
        out: dict[str, tuple[float, int]] = {}
        for p in root.iterdir():
            if not p.is_file():
                continue
            try:
                st = p.stat()
                out[p.name] = (st.st_mtime_ns, st.st_size)
            except OSError:
                continue
        return out
    except Exception:
        return {}


def _diff_unsent_workspace_files(
    executor: Any,
    before: dict[str, tuple[float, int]],
    sent_hashes: set[str],
) -> list[dict[str, Any]]:
    """Return files created or modified in /workspace during the job that have NOT been sent yet."""
    if executor is None or getattr(getattr(executor, "ctx", None), "sandbox", None) is None:
        return []
    try:
        root = executor._ws_root()
        if not root or not root.is_dir():
            return []
    except Exception:
        return []

    candidates: list[tuple[float, Path, int]] = []
    for p in root.iterdir():
        if not p.is_file():
            continue
        name = p.name
        if name.startswith(("tmp_", ".")) or name.endswith(("_clips.json", ".tmp", ".part")):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        prev = before.get(name)
        if prev is None or prev != (st.st_mtime_ns, st.st_size):
            candidates.append((st.st_mtime_ns, p, st.st_size))

    candidates.sort(key=lambda x: -x[0])
    out: list[dict[str, Any]] = []
    for _, p, sz in candidates[:20]:
        if sz <= 0 or sz > 45_000_000:
            continue
        if sent_hashes:
            try:
                h = hashlib.sha256(p.read_bytes()).hexdigest()
                if h in sent_hashes:
                    continue
            except OSError:
                continue
        out.append({"path": f"/workspace/{p.name}", "name": p.name, "bytes": sz, "ext": p.suffix.lower()})
    return out


async def _exec_deliver_workspace_media(executor: Any, args: dict[str, Any]) -> str:
    runtime = getattr(getattr(executor, "ctx", None), "project_runtime", None)
    if not runtime or not runtime.registry:
        return await _deliver_media(executor, args)
    album = str(args.get("kind", "")).strip().lower() == "album"
    paths = args.get("paths") if album else [args.get("path")]
    if not isinstance(paths, list) or (album and not 2 <= len(paths) <= 10):
        raise ValueError("Expected 2–10 album paths")
    refs = []
    for path in paths:
        ref = await runtime.registry.run(runtime.registry.register_file, str(path or ""))
        if ref["delivered"] or ref in refs:
            return json.dumps(dict(ok=False, error="duplicate", artifact_id=ref["artifact_id"],
                                   sent_msg_ids=ref["delivered_msg_ids"]))
        refs.append(ref)
    token = delivery_artifacts.set(tuple(refs))
    try:
        return await _deliver_media(executor, args)
    finally:
        delivery_artifacts.reset(token)


async def _deliver_media(executor, args):
    kind = str(args.get("kind") or "file").strip().lower()
    cap = str(args.get("caption") or "").strip()[:1000]
    if kind == "album":
        paths = [str(p).strip() for p in (args.get("paths") or []) if str(p).strip()][:10]
        if len(paths) < 2:
            return json.dumps({"ok": False, "error": "Для album передай от 2 до 10 путей в paths."}, ensure_ascii=False)
        res = await executor._sandbox_rpc("send_album", {"paths": paths, "caption": cap})
        return json.dumps(res, ensure_ascii=False, default=str)

    path = str(args.get("path") or "").strip()
    if not path:
        return json.dumps({"ok": False, "error": "Укажи path файла в /workspace."}, ensure_ascii=False)
    if not path.startswith(("/workspace/", "/artifacts/")):
        path = "/workspace/" + path.lstrip("/")

    if kind == "photo":
        res = await executor._sandbox_rpc("send_photo", {"path": path, "caption": cap})
    elif kind == "video":
        res = await executor._sandbox_rpc(
            "send_video",
            {
                "path": path,
                "caption": cap,
                "as_document": bool(args.get("as_document", False)),
                "as_circle": bool(args.get("as_circle", False)),
                "spoiler": bool(args.get("spoiler", False)),
            },
        )
    elif kind == "gif":
        ext = Path(path).suffix.lower()
        if ext in (".mp4", ".mov", ".m4v", ".webm"):
            res = await executor._sandbox_rpc("send_video", {"path": path, "caption": cap, "as_gif": True})
        else:
            res = await executor._sandbox_rpc("send_file", {"path": path, "caption": cap, "as_gif": True})
    elif kind == "voice":
        res = await executor._sandbox_rpc("send_file", {"path": path, "caption": cap, "voice_note": True})
    elif kind == "sticker":
        res = await executor._sandbox_rpc(
            "send_sticker_file",
            {"path": path, "emoji": str(args.get("emoji") or "🔥")[:8]},
        )
    else:
        res = await executor._sandbox_rpc(
            "send_file",
            {"path": path, "caption": cap, "as_document": bool(args.get("as_document", False))},
        )
    return json.dumps(res, ensure_ascii=False, default=str)


async def _exec_deliver_browser_artifact(executor: Any, args: dict[str, Any]) -> str:
    from .tool_domains import browser, browser_files

    art_id = str(args.get("artifact") or "").strip()
    if not art_id:
        return json.dumps({"ok": False, "error": "Укажи artifact ID."}, ensure_ascii=False)
    try:
        prefix, _, key = browser.ACCESS.read_text().strip().partition("=")
        if prefix != "CAMOFOX_ACCESS_KEY" or not key:
            return json.dumps({"ok": False, "error": "Браузерное хранилище артефактов недоступно."}, ensure_ascii=False)
        user_scope = browser._scope(executor.ctx, key)
        res = await browser_files.deliver(
            executor,
            user_scope,
            {
                "action": "send",
                "artifact": art_id,
                "send": True,
                "caption": str(args.get("caption") or "")[:900],
                "as_file": bool(args.get("as_file", False)),
            },
        )
        return json.dumps(res, ensure_ascii=False, default=str)
    except Exception as exc:
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}, ensure_ascii=False)

_FORBIDDEN_WORKER_TOOLS = frozenset({
    "project_control",
    "background_task",
    "analysis_job",
    "delivery_target",
    "send_progress_update",
    "manage_self_settings",
})

TOOL_SCHEMA = schema(
    "background_task",
    "Долгое поручение в фоне (полный scan в toster_archive, анализ, монтаж, арты, python_repl). "
    "start: передай в task цель, #msg_id и ожидаемый результат (опц. deliverables — список ожидаемых артефактов). "
    "Воркер сам ответит в чат. status: ход и ID. note: уточнение для job_id, для правки рисунка — art_job_id. cancel: отмена.",
    {
        "action": {"type": "string", "enum": ["start", "status", "note", "cancel"]},
        "task": {"type": "string", "maxLength": 2500},
        "deliverables": {"type": "array", "items": {"type": "string", "maxLength": 160}, "maxItems": 12},
        "note": {"type": "string", "maxLength": 1200},
        "art_job_id": {"type": "string"},
        "focus": {"type": "string", "enum": ["auto", "archive", "video", "music", "sandbox", "research"]},
        "job_id": {"type": "string", "maxLength": 40},
    },
    ["action"],
)


def _norm_task_key(task: str) -> str:
    return re.sub(r"\s+", " ", (task or "").strip().casefold())[:400]


def _compact_tool_messages(
    messages: list[dict[str, Any]],
    max_chars: int = MAX_BG_CONTEXT_CHARS,
    handle_map: Optional[dict[int, str]] = None,
) -> None:
    """Trim old tool outputs in place only when total context exceeds max_chars, keeping res#N pointers."""
    total = sum(len(str(m.get("content") or "")) for m in messages)
    if total <= max_chars or len(messages) <= BG_COMPACT_KEEP_TAIL + 2:
        return
    cutoff = len(messages) - BG_COMPACT_KEEP_TAIL
    for i in range(2, cutoff):
        m = messages[i]
        if m.get("role") != "tool":
            continue
        c = str(m.get("content") or "")
        if len(c) <= 1800:
            continue
        rk = (handle_map or {}).get(i, "")
        rk_hint = f"; полный вывод в {rk} -> get_tool_result(handle='{rk}')" if rk else ""
        m["content"] = c[:1000] + f"\n...[сжато {len(c) - 1400} симв. старого вывода{rk_hint}]...\n" + c[-400:]
        total = sum(len(str(x.get("content") or "")) for x in messages)
        if total <= max_chars:
            break


def _tool_timeout_sec(fn: str, args: dict[str, Any]) -> float:
    if fn == "video_director":
        return 600.0
    if fn == "python_repl":
        return 690.0
    if fn == "toster_archive" and str(args.get("action") or "").strip().lower() in ("mashup", "scan"):
        return 420.0
    if fn == "generate_music":
        return 240.0
    return 150.0


async def slavik_finalize_work_reply(bot: Any, *, chat_id: int, chat=None, **kwargs: Any) -> str:
    """Keep the finalizer, coach and all continuations in the source chat scope."""
    from .llm import ihkdev_safety_scope
    db = getattr(bot, "db", None)
    if not chat and hasattr(db, "get_chat"):
        try:
            chat = await db.get_chat(int(chat_id))
        except Exception:
            return str(kwargs.get("work_result") or "").strip()
    with ihkdev_safety_scope(allow_nsfw=bool((chat or {}).get("allow_nsfw")), chat_id=chat_id):
        return await _finalize_scoped(bot, chat_id=chat_id, chat=chat, **kwargs)


async def _finalize_scoped(
    bot: Any,
    *,
    chat_id: int,
    chat: Optional[dict[str, Any]] = None,
    work_kind: str = "background_task",
    sender_id: int = 0,
    sender_name: str = "",
    trigger_text: str = "",
    task: str = "",
    work_result: str = "",
    thread_id: int = 0,
    reply_to_id: Optional[int] = None,
    already_sent_media: bool = False,
    already_sent_files: Optional[list[str]] = None,
    pending_art_jobs: Optional[list[dict[str, Any]]] = None,
    failed_art_jobs: Optional[list[dict[str, Any]]] = None,
    workspace_files: Optional[list[dict[str, Any]]] = None,
    browser_artifacts: Optional[list[str]] = None,
    browser_screenshot: str = "",
    executor: Any = None,
    allow_delivery_tools: bool = False,
    delivery_state: Optional[dict[str, Any]] = None,
    max_chars_hint: int = 0,
    is_owner: bool = False,
    deliverables: Optional[list[str]] = None,
    elapsed_sec: Optional[float] = None,
    steps_used: Optional[int] = None,
    timed_out: bool = False,
    worker_telemetry_note: str = "",
    origin_reply: Optional[dict[str, Any]] = None,
) -> str:
    """Run Slavik's own finishing turn over a completed background work result.

    Loads Slavik's real full persona (`build_static_system_prompt` with `QUOTE_STYLE_RULES` `[expand]`),
    fresh recent messages from the chat (so Slavik sees what happened while the task ran), and
    optional StyleCoach direction, then drafts the final Telegram reply on Slavik's configured chat
    model and reasoning effort. When `allow_delivery_tools=True` and `executor` is provided, Slavik
    can also directly deliver images, GIFs, videos, audio, documents/PDFs, albums, stickers, or
    browser artifacts produced by the background job. Fails open to `work_result` on any error.
    """
    raw = (work_result or "").strip()
    ws_files = list(workspace_files or [])
    br_arts = list(dict.fromkeys([a for a in [*(browser_artifacts or []), browser_screenshot] if str(a or "").strip()]))
    deliv_list = [str(d).strip()[:160] for d in (deliverables or []) if str(d or "").strip()][:12]
    if (
        not raw
        and not ws_files
        and not br_arts
        and not failed_art_jobs
        and not pending_art_jobs
        and not deliv_list
        and not timed_out and not worker_telemetry_note
    ) or bot is None or getattr(bot, "llm", None) is None:
        return raw

    from .memory import format_history_lines
    from .persona import (
        DEFAULT_PERSONAS,
        self_core_for,
        build_static_system_prompt,
        is_slavik_family_persona,
    )
    from .style_coach import (
        DEFAULT_STYLE_COACH_INTENSITY,
        DEFAULT_STYLE_COACH_MODEL,
        format_style_coach_tail_block,
        generate_style_coach_hint,
    )
    from .tool_domains.schemas import TOOL_SCHEMAS

    db = getattr(bot, "db", None)
    settings = getattr(bot, "settings", None)
    eff_chat = dict(chat or {})
    if db is not None and hasattr(db, "get_chat"):
        try:
            fresh_chat_row = await db.get_chat(int(chat_id))
            if fresh_chat_row:
                eff_chat = dict(fresh_chat_row)
        except Exception:
            pass
    persona = DEFAULT_PERSONAS[0]
    if db is not None and hasattr(db, "get_persona"):
        try:
            persona = await db.get_persona(eff_chat.get("persona_id") or "slavik") or DEFAULT_PERSONAS[0]
        except Exception:
            persona = DEFAULT_PERSONAS[0]

    stickers: list[dict[str, Any]] = []
    if bool(eff_chat.get("allow_stickers", 1)) and db is not None and hasattr(db, "list_stickers"):
        try:
            try:
                stickers = await db.list_stickers(approved_only=True, chat_id=int(chat_id))
            except TypeError:
                stickers = await db.list_stickers(approved_only=True)
        except Exception:
            stickers = []

    recent: list[dict[str, Any]] = []
    if db is not None and hasattr(db, "get_recent_messages"):
        try:
            recent = await db.get_recent_messages(int(chat_id), limit=14, thread_id=(int(thread_id or 0) or None))
        except Exception:
            recent = []

    summary_row: dict[str, Any] = {}
    if db is not None and hasattr(db, "get_summary"):
        try:
            summary_row = await db.get_summary(int(chat_id)) or {}
        except Exception:
            summary_row = {}

    default_mdl = str(getattr(settings, "default_chat_model", "") or "gpt-6.1-terra")
    mdl = str(eff_chat.get("model_override") or "").strip()
    if not mdl and db is not None and hasattr(db, "get_setting"):
        try:
            mdl = str(await db.get_setting("chat_model", default_mdl) or "").strip()
        except Exception:
            mdl = ""
    mdl = mdl or default_mdl

    default_eff = str(getattr(settings, "default_reasoning_effort", "") or "medium")
    effort = default_eff
    if db is not None and hasattr(db, "get_setting"):
        try:
            raw_eff = str(await db.get_setting("reasoning_effort", default_eff) or "").strip().lower()
            if raw_eff in ("none", "minimal", "low", "medium", "high"):
                effort = raw_eff
            elif raw_eff == "auto":
                effort = "medium"
        except Exception:
            pass
    if effort not in ("none", "minimal", "low", "medium", "high"):
        effort = "medium"

    owner_id = int(getattr(settings, "owner_id", 0) or 0)
    static_sys = build_static_system_prompt(persona=persona, chat=eff_chat, stickers=stickers)

    # Optional hidden StyleCoach direction so the finishing turn keeps Slavik's live voice
    sc_tail = ""
    if db is not None and hasattr(db, "get_setting"):
        try:
            sc_on = str(await db.get_setting("style_coach_enabled", "0") or "0").strip() == "1"
            sc_mode = str(await db.get_setting("style_coach_mode", "full") or "full").strip().lower()
            # v38.5: respect `adaptive` and `consult_only` — only run unconditional bg coach in `full` mode!
            if sc_on and sc_mode == "full":
                sc_mdl = (
                    str(eff_chat.get("style_coach_model_override") or "").strip()
                    or str(await db.get_setting("style_coach_model", DEFAULT_STYLE_COACH_MODEL) or "").strip()
                    or DEFAULT_STYLE_COACH_MODEL
                )
                sc_int = (
                    str(eff_chat.get("style_coach_intensity_override") or "").strip()
                    or str(await db.get_setting("style_coach_intensity", DEFAULT_STYLE_COACH_INTENSITY) or "").strip()
                    or DEFAULT_STYLE_COACH_INTENSITY
                )
                sc_prm = str(await db.get_setting("style_coach_prompt", "") or "").strip()
                _bg_is_dm = str(eff_chat.get("chat_type") or "").strip().lower() in ("dm", "private") or int(chat_id) > 0
                sc_res = await generate_style_coach_hint(
                    bot.llm,
                    chat_id=int(chat_id),
                    chat_title=str(eff_chat.get("title") or chat_id),
                    sender_name=sender_name or "участник",
                    trigger_text=f"{trigger_text or task}\n[возвращаешься с готовым результатом работы]",
                    recent_msgs=recent,
                    model=sc_mdl,
                    intensity=sc_int,
                    custom_prompt=sc_prm,
                    allow_nsfw=bool(eff_chat.get("allow_nsfw", 0)),
                    allow_reactions=bool(eff_chat.get("allow_reactions", 1)),
                    is_owner=bool(is_owner or (owner_id and int(sender_id or 0) == owner_id)),
                    is_dm=_bg_is_dm,
                    owner_id=owner_id,
                    reply_preview=(raw or str(ws_files[:3]))[:500],
                    timeout=9.0,
                )
                if sc_res.get("ok") and sc_res.get("hint"):
                    sc_tail = format_style_coach_tail_block(sc_res["hint"], intensity=sc_int, is_dm=_bg_is_dm)
        except Exception as sc_e:
            log.debug("finalize_work StyleCoach skipped: %s", sc_e)

    # Build permission-scoped delivery toolset for Slavik's finishing turn
    fin_ctx = getattr(executor, "ctx", None)
    fin_active = fin_ctx is not None and native_for_model(eff_chat, mdl)
    finalize_tools: list[dict[str, Any]] = []
    if allow_delivery_tools and executor is not None:
        if ws_files:
            finalize_tools.append(_DELIVER_WORKSPACE_SCHEMA)
        if br_arts:
            finalize_tools.append(_DELIVER_BROWSER_ARTIFACT_SCHEMA)
        allowed_std: set[str] = {"send_web_image"}
        if fin_active and any(Path(f["path"]).suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
                              or f.get("kind") in {"image", "photo"} for f in ws_files):
            allowed_std.add("chat_inspect_image")
        if bool(eff_chat.get("allow_stickers", 1)):
            allowed_std.update({"send_sticker", "media_vault"})
        if bool(eff_chat.get("allow_voice", 1)):
            allowed_std.add("send_voice")
        if bool(eff_chat.get("allow_reactions", 1)):
            allowed_std.add("react_to_message")
        for sch in TOOL_SCHEMAS:
            if (sch.get("function") or {}).get("name") in allowed_std:
                finalize_tools.append(sch)
    allowed_fin_names = {str((t.get("function") or {}).get("name") or "") for t in finalize_tools}

    ctx_parts: list[str] = []
    if is_slavik_family_persona(persona):
        ctx_parts.append(self_core_for(db).strip())
    if summary_row.get("rolling_summary"):
        ctx_parts.append("### ПАМЯТЬ ЧАТА\n" + str(summary_row["rolling_summary"])[:900])
    if recent:
        hist_lines = format_history_lines(recent, char_budget=5000, owner_id=owner_id)
        if hist_lines:
            ctx_parts.append("### ПОСЛЕДНИЕ СООБЩЕНИЯ В ЧАТЕ (пока выполнялась работа)\n" + "\n".join(hist_lines[-14:]))

    media_inventory: list[str] = []
    pend_arts = list(pending_art_jobs or [])
    fail_arts = list(failed_art_jobs or [])
    if already_sent_media or already_sent_files:
        sent_desc = ", ".join(already_sent_files[:8]) if already_sent_files else "готовый медиафайл/ответ"
        media_inventory.append(f"УЖЕ ОТПРАВЛЕНО В ЧАТ (НЕ ДУБЛИРУЙ!): {sent_desc}")
    if pend_arts:
        pa_lines = [
            f"- арт #{pa.get('job_id') or '?'} [статус: {pa.get('status') or 'running'}]: «{str(pa.get('raw_request') or '')[:140]}»"
            for pa in pend_arts[:8]
        ]
        media_inventory.append(
            "Арты в работе, доставка пока не подтверждена. Если добавить нечего, можно вернуть SILENT.\n"
            + "\n".join(pa_lines)
        )
    if fail_arts:
        fa_lines = [
            f"- арт #{fa.get('job_id') or '?'} [ошибка]: {str(fa.get('error') or 'сбой')[:180]}"
            for fa in fail_arts[:6]
        ]
        media_inventory.append("СБОИ ДОЧЕРНИХ ГЕНЕРАЦИЙ:\n" + "\n".join(fa_lines))
    if ws_files:
        ws_lines = [f"- {f['path']} ({f['bytes']} Б) {f.get('producer', '')} {f.get('kind', '')}"
                    for f in ws_files]
        media_inventory.append(
            "ГОТОВЫЕ ФАЙЛЫ В /workspace и /artifacts (исходники и результаты, ещё не отправлены)\n" + "\n".join(ws_lines)
        )
    if deliv_list:
        media_inventory.append(
            "ЗАЯВЛЕННЫЕ DELIVERABLES (сверь с фактически отправленным и готовым в /workspace):\n"
            + "\n".join(f"- {d}" for d in deliv_list)
        )
    if elapsed_sec is not None or steps_used is not None or timed_out:
        run_bits: list[str] = []
        if elapsed_sec is not None:
            run_bits.append(f"время={int(elapsed_sec)}с/{int(MAX_BG_WALL_SEC)}с")
        if steps_used is not None:
            run_bits.append(f"шагов={int(steps_used)}/{MAX_BG_STEPS}")
        if timed_out:
            run_bits.append("timed_out=true")
        media_inventory.append("ФАКТЫ ПРОГОНА: " + ", ".join(run_bits))
    if (worker_telemetry_note or "").strip():
        media_inventory.append("ПРОВЕРЕННЫЕ ИНСТРУМЕНТЫ / ОШИБКИ ПРОГОНА:\n" + str(worker_telemetry_note).strip()[:1600])
    if br_arts:
        art_lines = [
            f"- {a}" + (" (скриншот)" if a == browser_screenshot else "")
            for a in br_arts
        ]
        media_inventory.append(
            "АРТЕФАКТЫ БРАУЗЕРА (скачанные файлы/картинки/скриншоты — отправь нужные через `deliver_browser_artifact` "
            "со своей подписью!):\n" + "\n".join(art_lines)
        )

    size_rule = (
        f"- Уложись до {max_chars_hint} символов (чтобы итог и футер охвата влезли одним аккуратным сообщением).\n"
        if max_chars_hint > 0
        else ""
    )
    media_rule = ""
    if pend_arts or fail_arts:
        media_rule += (
            "Статус каждого вложения выше получен после черновика. Сверь с ним выводы. "
            "Сбой рендера сам по себе ничего не говорит о наличии исходников.\n"
        )
    if ws_files or br_arts:
        media_rule += (
            "- Если в блоке вложений выше есть готовые картинки, GIF, видео, PDF, документы или артефакты для пользователя — "
            "ОБЯЗАТЕЛЬНО отправь их через `deliver_workspace_media` / `deliver_browser_artifact` (2–10 картинок можно одним `album`). "
            "Если после отправки с полной подписью отдельный текст не нужен — верни ровно `SILENT`.\n"
        )
    if already_sent_media:
        media_rule += (
            "- Что указано в «УЖЕ ОТПРАВЛЕНО В ЧАТ» — НЕ дублируй! Если дополнительный текст не нужен — верни ровно `SILENT`.\n"
        )

    work_label = {
        "analysis_job": "долгий разбор истории чата",
        "browser_agent": "проверка сайта в браузере",
        "background_task": "состояние поручения",
    }.get(work_kind, "выполненная работа")

    _orig_rep_line = ""
    if isinstance(origin_reply, dict):
        _or_ids = [int(m) for m in (origin_reply.get("msg_ids") or ()) if int(m or 0) > 0][:6]
        _or_txt = str(origin_reply.get("text") or "").strip()[:1200]
        if _or_ids and db is not None and hasattr(db, "get_message_by_id"):
            _live_parts: list[str] = []
            for _oid in _or_ids:
                try:
                    _orow = await db.get_message_by_id(int(chat_id), int(_oid))
                    if _orow and str(_orow.get("text") or "").strip():
                        _live_parts.append(str(_orow["text"]).strip())
                except Exception:
                    pass
            if _live_parts:
                _or_txt = "\n".join(_live_parts)[:1200]
            elif _or_ids and "text" not in origin_reply:
                _or_txt = ""
        if _or_txt:
            _or_id_s = f", {', '.join(f'#{m}' for m in _or_ids)}" if _or_ids else ""
            _orig_rep_line = f"Стартовый ответ основного хода (уже отправлен в чат{_or_id_s}): {_or_txt}\n"

    user_content = (
        ("\n\n".join(ctx_parts) + "\n\n" if ctx_parts else "")
        + f"### ЗАВЕРШАЮЩИЙ ХОД СЛАВИКА ({work_label})\n"
        + (f"Активная модель этого хода: {mdl}\n" if mdl else "")
        + f"Кто просил: {sender_name or 'участник'}"
        + (f" (ответ на #{reply_to_id})" if reply_to_id else "")
        + "\n"
        + (f"Исходный запрос: {(trigger_text or '').strip()[:1200]}\n" if (trigger_text or "").strip() else "")
        + _orig_rep_line
        + (f"Поручение: {task.strip()[:1200]}\n" if (task or "").strip() and task.strip() != (trigger_text or "").strip() else "")
        + (f"\n### ВЛОЖЕНИЯ И МЕДИА ПО ИТОГАМ РАБОТЫ\n" + "\n\n".join(media_inventory) + "\n" if media_inventory else "")
        + (f"\n### ЧЕРНОВИК ИСПОЛНИТЕЛЯ\n{raw[:64000]}\n\n" if raw else "\n")
        + "### ЗАДАЧА ЗАВЕРШАЮЩЕГО ХОДА\n"
        + "- Ты — Славик, и именно ТЫ сейчас возвращаешься в чат с готовым результатом.\n"
        + "- Оформи финальный ответ живо, естественно и в своём стиле (можешь тонко обыграть, что творилось в чате, пока ты собирал).\n"
        + "- Сохрани ВСЕ реальные факты, цифры, имена, кликабельные ссылки `[название](URL)` и номера `#msg_id` из результата выше — ничего не выдумывай и не выкидывай пункты.\n"
        + "- БЕЗ роботских отписок, канцелярита и «судебно-нотариального» тона вроде «не подтверждает ничьего настоящего имени / не установлено на дату / мне переданы не все сообщения / фоновая задача завершена / субагент закончил». Если есть версия или слух из чата с источником — перескажи её по-человечески со ссылкой, прямо отметив, что это версия/слух, а не официальный факт.\n"
        + "- Если ответ длинный (ориентир — от ~700–900 символов, список от 5 пунктов, перечень участников/партий/моментов, разбор) — "
        + "короткий заход/вывод и шутку оставь снаружи, а сам список и подробности сверни в `[expand]...[/expand]`.\n"
        + size_rule
        + media_rule
        + (f"\n{sc_tail}" if sc_tail else "")
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": static_sys},
        {"role": "user", "content": user_content},
    ]

    sent_media_now = False
    sent_ids_now: list[int] = []
    sent_arts_now: list[str] = []
    max_steps = MAX_FINALIZE_STEPS if finalize_tools else 1
    out_text = ""

    fin_turn = MultimodalTurn(ObservationStore()) if fin_active else None
    fin_handles = {}
    try:
        if fin_turn:
            fin_turn.bind_context(fin_ctx, eff_chat, mdl)
        _raw_fin_temp = eff_chat.get("temperature_override")
        if _raw_fin_temp is None:
            _raw_fin_temp = persona.get("temperature")
        fin_temp = float(_raw_fin_temp) if _raw_fin_temp is not None else 0.8
        for step_f in range(max_steps):
            if fin_turn:
                fin_turn.compact(messages, fin_handles, getattr(fin_ctx, "tool_results", {}))
            use_tools = finalize_tools if (finalize_tools and step_f < max_steps - 1) else None
            res = await asyncio.wait_for(
                bot.llm.chat_complete(
                    messages,
                    model=mdl,
                    use_responses=bool(fin_turn),
                    multimodal_turn=fin_turn,
                    tools=use_tools,
                    temperature=fin_temp,
                    reasoning_effort=effort,
                    max_tokens=BG_MAX_OUTPUT_TOKENS,
                    session_key=f"finalize_{work_kind}_{chat_id}",
                    allow_empty=bool(already_sent_media or sent_media_now),
                ),
                timeout=180.0,
            )
            content = str(res.get("content") or "").strip()
            tcalls = (res.get("tool_calls") or []) if use_tools else []
            if not tcalls:
                out_text = await _continue_if_truncated(
                    bot.llm,
                    messages,
                    content,
                    res,
                    model=mdl,
                    multimodal=fin_turn,
                    temperature=fin_temp,
                    reasoning_effort=effort,
                    max_tokens=BG_MAX_OUTPUT_TOKENS,
                    session_key=f"finalize_{work_kind}_{chat_id}",
                    timeout=120.0,
                )
                break

            if fin_turn:
                fin_turn.add_output(res)
                fin_ctx.round_index = step_f
                fin_ctx.native_vision_active = native_for_model(eff_chat, res.get("model") or mdl)
            messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": tcalls,
            })
            for tc in tcalls:
                frames = ()
                fn = str((tc.get("function") or {}).get("name") or "")
                raw_a = (tc.get("function") or {}).get("arguments", "{}")
                try:
                    pa = json.loads(raw_a) if isinstance(raw_a, str) and raw_a.strip() else (raw_a or {})
                    pa = pa if isinstance(pa, dict) else {}
                except json.JSONDecodeError as je:
                    pa = {}
                    tc_out = f"Ошибка: аргументы {fn} — невалидный JSON ({je.msg})."
                else:
                    if fn not in allowed_fin_names:
                        tc_out = f"Инструмент {fn} недоступен на завершающем ходе."
                    elif fn == "deliver_workspace_media":
                        try:
                            tc_out = await asyncio.wait_for(_exec_deliver_workspace_media(executor, pa), timeout=90.0)
                            parsed_w = json.loads(tc_out)
                            if parsed_w.get("ok"):
                                sent_media_now = True
                                for k_id in ("sent_msg_id", "msg_id"):
                                    if parsed_w.get(k_id):
                                        sent_ids_now.append(int(parsed_w[k_id]))
                                for m_id in (parsed_w.get("sent_msg_ids") or []):
                                    if m_id:
                                        sent_ids_now.append(int(m_id))
                        except Exception as we:
                            tc_out = json.dumps({"ok": False, "error": f"{type(we).__name__}: {str(we)[:180]}"}, ensure_ascii=False)
                    elif fn == "deliver_browser_artifact":
                        try:
                            tc_out = await asyncio.wait_for(_exec_deliver_browser_artifact(executor, pa), timeout=60.0)
                            parsed_b = json.loads(tc_out)
                            if parsed_b.get("sent") or parsed_b.get("sent_msg_id"):
                                sent_media_now = True
                                if parsed_b.get("sent_msg_id"):
                                    sent_ids_now.append(int(parsed_b["sent_msg_id"]))
                                if pa.get("artifact"):
                                    sent_arts_now.append(str(pa["artifact"]))
                        except Exception as be:
                            tc_out = json.dumps({"ok": False, "error": f"{type(be).__name__}: {str(be)[:180]}"}, ensure_ascii=False)
                    else:
                        try:
                            oc = await asyncio.wait_for(
                                executor.execute_outcome(fn, pa, call_id=tc.get("id", "")),
                                timeout=45.0,
                            )
                            frames = getattr(oc, "observations", ())
                            tc_out = oc.display_out
                            if oc.ok and fn in ("send_web_image", "send_sticker", "media_vault", "send_voice"):
                                sent_media_now = True
                        except Exception as te:
                            tc_out = f"Ошибка инструмента {fn}: {type(te).__name__}: {str(te)[:180]}"
                if fin_turn:
                    fin_turn.add_tool(tc.get("id", ""), step_f, frames)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", ""),
                    "name": fn,
                    "content": tc_out,
                })
    except Exception as exc:
        log.warning("slavik_finalize_work_reply fallback (%s chat=%s): %s", work_kind, chat_id, exc)
        return "" if pend_arts else raw
    finally:
        if fin_turn:
            fin_turn.close()
        if executor is not None and getattr(getattr(executor, "ctx", None), "turn_album", None) is not None:
            try:
                await executor.ctx.turn_album.seal()
                # Sealing only closes the batch. Delivery is confirmed by receipts.
            except Exception as ae:
                log.debug("finalize_work album seal failed: %s", ae)
        if delivery_state is not None:
            delivery_state["sent_media"] = bool(sent_media_now or delivery_state.get("sent_media"))
            if sent_ids_now:
                delivery_state.setdefault("sent_msg_ids", []).extend(sent_ids_now)
            if sent_arts_now:
                delivery_state.setdefault("sent_artifacts", []).extend(sent_arts_now)

    any_media_sent = bool(already_sent_media or sent_media_now)
    if not out_text:
        return "" if any_media_sent or pend_arts else raw
    if re.fullmatch(r"\W*SILENT\W*", out_text, re.I):
        return ""
    if hasattr(bot, "_clean_final_text"):
        out_text = bot._clean_final_text(out_text, trigger_text=trigger_text or task)
    out_text = out_text.strip()
    if not out_text:
        return "" if any_media_sent or pend_arts else raw
    return out_text


def _build_worker_system_prompt(
    persona: Optional[dict[str, Any]],
    focus: str = "auto",
    *,
    allow_nsfw: bool = False,
    custom_note: str = "",
) -> str:
    from .persona import QUOTE_STYLE_RULES, UNTRUSTED_DATA_RULES, compose_persona_core

    base = compose_persona_core(persona, allow_nsfw=allow_nsfw, worker_mode=True).strip()
    note_clean = str(custom_note or "").strip()[:600]
    focus_note = {
        "archive": (
            "Фокус: архив шоу Тостера (`toster_archive`). Собери ВСЕ подходящие моменты и факты с кликабельными ссылками `link`. "
            "Сверь охват по ключам партий, для каждой дай свидетельство из неё. Послематчевые комментарии отличай от самой игры. "
            "Если `scan` вернул `state='running'` («ещё читаю»), спокойно повтори `scan` с теми же `query`/`queries`, пока чтение не завершится; "
            "если `scan` вернул `ok=false` / `state='failed'`, не крути сломанный `scan` по кругу — используй рабочие пути (`compare`, `games`, `sql`, `search`, `find`, `web_search`, `chat_search`)."
        ),
        "video": (
            "Фокус: видеомонтаж / мешап (`video_director` или `toster_archive(action='mashup')` / `python_repl`). "
            "Проверь готовый ролик и доставь его в чат."
        ),
        "music": (
            "Фокус: музыкальная студия (`generate_music`). При создании песни сначала прочти скиллы "
            "`read_skill(names=['songwriting_and_genres', 'lyria_music_studio'])`, если ещё не читал в этом прогоне."
        ),
        "sandbox": (
            "Фокус: песочница (`python_repl`). Собери результат/график/файл, проверь его и отправь в чат."
        ),
        "research": (
            "Фокус: ГЛУБОКОЕ ИСЧЕРПЫВАЮЩЕЕ расследование (сбор 100% доступной информации, БЕЗ лени и преждевременной сдачи!). "
            "Открой `read_skill(name='deep_research_and_context')`. "
            "У тебя большой бюджет (**до 40 шагов и 20 минут**) — НЕ останавливайся на 5–6 шаге с кучей «не установлено»! "
            "Если разбираешь список пунктов (айсберг, тир-лист, каталог, серию мемов/фактов): "
            "1) сразу зафиксируй ПОЛНЫЙ список всех пунктов по порядку (не теряй ни одного и не склеивай соседние; если в блоке «УЖЕ СОБРАНО В ОСНОВНОМ ХОДЕ» уже есть чёткая расшифровка картинки/поста — используй её и НЕ трать шаги на повторный OCR той же картинки); "
            "2) прогони ВСЕ неясные и редкие пункты пачками по 6–10 терминов через `chat_search(queries=[...], deep=True)` (именно он ищет по ВСЕЙ истории Telegram с `#1` — помни, что `chat_ant_search` по умолчанию сканирует лишь свежий кусок локальной БД!); "
            "3) для найденных веток обсуждения читай полный тред (`chat_read_context(mode='thread')` или широкие окна `after=50`), не оставляя дыр; "
            "4) если в теме есть фанатская вики (например `toster.fandom.com`), YouTube или статьи — прогоняй `web_search(queries=['site:...', ...])` и открывай через `web_extract` конкретные страницы по КАЖДОМУ спорному персонажу/мему, а не ограничивайся одной главной страницей; "
            "5) если запрос касается шоу Тостера, делай точечные запросы в `toster_archive` (не сливай 16 широких слов одним вызовом `find` — это забьёт контекст мусором); "
            "6) **ЗАПРЕТ НА ЛЕНИВОЕ «НЕ НАЙДЕНО / НЕ УСТАНОВЛЕНО»:** нельзя писать, что пункт не найден, пока сам реально не сделал по нему минимум 2 независимых захода (короткие корни/синонимы в `chat_search(deep=True)` + `web_search`/вики + при нужде архив). "
            "7) Отличай факт от версии/слуха **живым человеческим языком**, пересказывая САМУ найденную версию со ссылкой `#msg_id`/URL, а не сухим нотариальным канцеляритом («надпись не подтверждает…»). "
            "Для угадаек перебирай независимые оси признаков, проверяй все условия на контрпримерах и при тупике зови `style_consult(mode='theory')`."
        ),
    }.get(focus, "")

    rules = (
        "\n\n### РЕЖИМ ФОНОВОГО ИСПОЛНИТЕЛЯ\n"
        "- Ты сейчас выполняешь поручение, которое Славик вынес в фон — чат НЕ заблокирован и спокойно живёт своей жизнью.\n"
        "- Доводи задачу до 100% полного, проверенного результата (без обрезки и отписок).\n"
        "- Если `toster_archive(action='scan')` вернул `state='running'`, повтори `scan` с теми же `query`/`queries` до завершения; если инструмент вернул ошибку/сбой — это закрывает один конкретный путь, а не всю ось: переключись на другой доступный инструмент.\n"
        "- Для загадок, угадаек («что объединяет всех их и только их», «кто лишний») и проверки гипотез веди внутреннюю матрицу: `версия / ось / покрытие всех целевых / проверка ближайших чужих (контрпримеры) / источник`. Проверяй несколько независимых осей (архив/SQL, вики/веб, чат, реальные свойства моделей/персонажей, при нужде `style_consult(mode='theory')`), отсекай сломанные версии с указанием контрпримера и выводи **2–4 самые сильные выжившие версии** с честными границами охвата.\n"
        "- Когда всё готово, напиши итоговый ответ в живом естественном голосе Славика — БЕЗ слов «фоновая задача завершена», "
        "«субагент закончил», «отчёт исполнителя» и без упоминания внутренних инструментов.\n"
        "- НЕ дублируй отправку: если инструмент (`toster_archive(mashup)`, `video_director`, `generate_music`, `python_repl` "
        "`send_video`/`send_photo`/`send_file`, `reply_to_message`) УЖЕ отправил готовый медиафайл/ответ с полной подписью "
        "и дополнительный текст не нужен — верни ровно `SILENT`. Если к файлу уместна одна живая реплика или нужен текстовый разбор — напиши её.\n"
        "- Если задача упёрлась в реальный блокер или лимит — честно и коротко скажи, что получилось, что проверил и на чём встало.\n"
        + (f"- Заметка чата: {note_clean}\n" if note_clean else "")
        + (f"- {focus_note}\n" if focus_note else "")
        + "\n"
        + QUOTE_STYLE_RULES.strip()
        + "\n\n"
        + UNTRUSTED_DATA_RULES.strip()
    )
    return base + rules


def _art_state(art: Any) -> str:
    if getattr(art, "delivered", False):
        return "sent"
    if art.status in ("interrupted", "error", "failed", "cancelled", "done"):
        return "failed"
    return "pending"


@dataclass
class BackgroundTaskJob:
    job_id: str
    chat_id: int
    delivery_topic: int
    delivery_reply: int
    msg_id: int
    sender_id: int
    sender_name: str
    sender_username: str
    task: str
    focus: str = "auto"
    deliverables: list[str] = field(default_factory=list)
    origin_turn_id: str = ""
    status: str = "running"  # running | delivering | waiting_art | done | timeout | error | cancelled
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    steps_used: int = 0
    current_tool: str = ""
    tools_run: list[str] = field(default_factory=list)
    summary: str = ""
    error: str = ""
    delivered: bool = False
    sent_msg_ids: list[int] = field(default_factory=list)
    version: int = 1
    notes: list[dict[str, Any]] = field(default_factory=list)
    child_art_job_ids: list[str] = field(default_factory=list)
    art_delivery: dict[str, str] = field(default_factory=dict)
    origin_reply: dict[str, Any] = field(default_factory=dict)
    origin_reply_injected: bool = False
    runtime_state_required: bool = False
    child_update: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    runtime: Optional[ProjectRuntime] = field(default=None, repr=False)
    _asyncio_task: Optional[asyncio.Task] = field(default=None, repr=False)

    def update_art(self, art: Any) -> None:
        self.art_delivery[art.job_id] = _art_state(art)
        self.child_update.set()
        for mid in getattr(art, "receipt_ids", ()):
            if mid not in self.sent_msg_ids:
                self.sent_msg_ids.append(mid)
        if self.status == "waiting_art":
            self.finish_delivery()

    def finish_delivery(self) -> None:
        if not self.child_art_job_ids:
            self.status = "done"
            return
        states = [self.art_delivery.get(cid, "unknown") for cid in self.child_art_job_ids]
        self.delivered = all(state == "sent" for state in states)
        self.status = "waiting_art" if "pending" in states else ("done" if self.delivered else "error")
        if self.status != "waiting_art":
            self.finished_at = time.time()
        if self.status == "error":
            self.error = "Без подтверждения доставки: " + ", ".join(
                cid for cid in self.child_art_job_ids if self.art_delivery.get(cid) != "sent"
            )

    def to_dict(self) -> dict[str, Any]:
        age = int(max(0.0, (self.finished_at or time.time()) - self.created_at))
        unread = sum(1 for n in self.notes if not n.get("read"))
        return {
            "job_id": self.job_id,
            "status": self.status,
            "version": self.version,
            "focus": self.focus,
            "sender": self.sender_name,
            "task": self.task[:200],
            "deliverables": list(self.deliverables),
            "steps_used": self.steps_used,
            "current_tool": self.current_tool,
            "active_step_id": self.runtime.fence.active_step_id if self.runtime and self.runtime.fence else "",
            "age_sec": age,
            "delivered": self.delivered,
            "unread_notes": unread,
            "notes_count": len(self.notes),
            "child_art_job_ids": list(self.child_art_job_ids),
            "art_delivery": dict(self.art_delivery),
            "sent_msg_ids": list(self.sent_msg_ids),
            "error": self.error[:180],
        }


class BackgroundTaskManager:
    """Manages per-chat autonomous background agent tasks for Slavik."""

    def __init__(self, bot: Any = None) -> None:
        self.bot = bot
        self._jobs: dict[str, BackgroundTaskJob] = {}
        self._chat_jobs: dict[int, list[str]] = {}

        self.controller = OperationController(self)
        self.governor = getattr(getattr(bot, "sandbox", None), "governor", None) or ResourceGovernor()
        self.store = None
        if getattr(bot, "db", None) is not None:
            self.bind(bot.db)

    def bind(self, db):
        self.store = ProjectStore(db)
        db.project_manager = self

    async def record_origin_reply(self, job_id: str, msg_ids: Sequence[int], text: str) -> None:
        ids = [int(m) for m in (msg_ids or ()) if int(m or 0) > 0][:8]
        body = str(text or "").strip()[:1600]
        if not ids and not body:
            return
        job = self._jobs.get(str(job_id))
        if job is not None:
            job.origin_reply = {"msg_ids": ids, "text": body}
        if self.store is not None:
            try:
                await self.store.set_origin_reply(str(job_id), ids, body)
            except Exception as exc:
                log.debug("record_origin_reply store update skipped (%s): %s", job_id, exc)

    async def erase_project(self, pid):
        job = self._jobs.pop(pid, None)
        if getattr(self.bot, "sandbox", None) and not job:
            await self.bot.sandbox.reset_project(pid)
        if job:
            job.status = "cancelled"
            if job.runtime and job.runtime.registry:
                job.runtime.registry.revoked = True
            task = job._asyncio_task
            if task and task is not asyncio.current_task() and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if job.runtime and job.runtime.sandbox:
                await job.runtime.sandbox.reset_project(pid)
            if job.runtime:
                if job.runtime.ops:
                    await job.runtime.ops.erase_operations(list(job.runtime.child_ids))
                art = getattr(job.runtime.context, "art", None)
                if getattr(art, "jobs", None):
                    art.jobs[:] = [a for a in art.jobs if getattr(a, "project_id", "") != pid]
                browser = getattr(job.runtime.context, "browser_agent", None)
                if getattr(browser, "jobs", None):
                    for key, child in list(browser.jobs.items()):
                        if child.project_id == pid:
                            browser.jobs.pop(key)
            self._chat_jobs[job.chat_id] = [x for x in self._chat_jobs[job.chat_id] if x != pid]

    async def shutdown(self):
        tasks = [job._asyncio_task for job in self._jobs.values()
                 if job._asyncio_task and not job._asyncio_task.done()]
        self.cancel_all()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def recover(self):
        for row in await self.store.recover():
            if self.active_jobs_count() >= MAX_BG_TASKS_GLOBAL:
                break
            if self.active_jobs_count(row["chat_id"]) < MAX_BG_TASKS_PER_CHAT:
                await self.restore(row)

    async def recovery_loop(self):
        while True:
            try:
                await self.recover()
            except Exception:
                log.exception("Project recovery failed")
            await asyncio.sleep(15)

    async def restore(self, row):
        from .tools import ToolContext
        from .turn_context import Target
        from .tool_domains import browser, browser_agent, toster_archive
        from .tool_domains.schemas import TOOL_SCHEMAS, REVERSE_IMAGE_SEARCH, MANAGE_OPERATIONAL_SKILL
        from . import music_studio

        bot, pid = self.bot, row["project_id"]
        spec = json.loads(row["spec_json"])
        cid, uid = row["chat_id"], row["requester_id"]
        chat = await bot.db.get_chat(cid)
        if not chat or not spec.get("task"):
            await self.store.pause(pid)
            return
        msg = await bot.db.get_message_by_id(cid, row["trigger_msg_id"]) or {}
        ctx = ToolContext(
            **{name: getattr(bot, name, None) for name in (
                "client", "db", "llm", "memory", "quotas", "sender", "art", "fish", "sandbox",
                "settings", "media_gate", "vec_mem", "memory_engine", "ref_engine", "games", "skills_forge",
                "sticker_pack", "stream_moments", "music", "browser_agent", "ops")},
            chat=chat, chat_id=cid, msg_id=row["trigger_msg_id"], sender_id=uid,
            sender_name=msg.get("sender_name") or str(uid), sender_username=msg.get("sender_username") or "",
            is_dm=spec["is_dm"], thread_id=spec["source_topic"], reply_to_id=spec["reply_to_id"],
            trigger_text=msg.get("text") or "", turn_id=row["root_op_id"],
            target=Target(row["thread_id"], spec["reply"]), browser_enabled=browser.available())
        allowed = bool(chat.get("allow_sandbox", 1)) and (ctx.is_owner or not chat.get("sandbox_owner_only"))
        ctx.bg_turn_tools = [t for t in TOOL_SCHEMAS if allowed or
                             t["function"]["name"] not in ("python_repl", "video_director")]
        if ctx.memory_engine:
            ctx.bg_turn_tools.append(MANAGE_OPERATIONAL_SKILL)
        if ctx.browser_enabled:
            ctx.bg_turn_tools.extend([browser.TOOL_SCHEMA, browser_agent.TOOL_SCHEMA, REVERSE_IMAGE_SEARCH])
        if toster_archive.offered(ctx.settings, cid, extra_chats=await bot.db.get_setting("toster_archive_chats", "")):
            ctx.bg_turn_tools.append(toster_archive.TOOL_SCHEMA)
        if music_studio.offered(ctx.settings, chat):
            ctx.bg_turn_tools.append(music_studio.TOOL_SCHEMA)
        result = self.spawn(
            ctx,
            task=spec["task"],
            focus=spec["focus"],
            deliverables=spec["deliverables"],
            restored_id=pid,
            runtime_state_required=spec.get("runtime_state_required", False),
            origin_reply=(spec.get("origin_reply") if isinstance(spec.get("origin_reply"), dict) else None),
        )
        if result.get("ok"):
            await self._jobs[pid].runtime.ready.wait()

    def _prune_old(self) -> None:
        now = time.time()
        dead = [
            jid
            for jid, j in self._jobs.items()
            if j.status not in ("running", "delivering", "waiting_art") and (now - (j.finished_at or j.created_at)) > 3600.0
        ]
        for jid in dead:
            j = self._jobs.pop(jid, None)
            if j and j.chat_id in self._chat_jobs:
                self._chat_jobs[j.chat_id] = [x for x in self._chat_jobs[j.chat_id] if x != jid]

    def active_jobs_count(self, chat_id: Optional[int] = None) -> int:
        if chat_id is None:
            return sum(1 for j in self._jobs.values() if j.status in ("running", "delivering", "waiting_art"))
        return sum(
            1
            for jid in self._chat_jobs.get(int(chat_id), [])
            if (j := self._jobs.get(jid)) and j.status in ("running", "delivering", "waiting_art")
        )

    def list_jobs(self, chat_id: int, *, include_recent_sec: float = 900.0) -> list[dict[str, Any]]:
        self._prune_old()
        now = time.time()
        out: list[dict[str, Any]] = []
        for jid in reversed(self._chat_jobs.get(int(chat_id), [])):
            j = self._jobs.get(jid)
            if not j:
                continue
            if j.status in ("running", "delivering", "waiting_art") or (now - (j.finished_at or j.created_at)) <= include_recent_sec:
                out.append(j.to_dict())
            if len(out) >= 8:
                break
        return out

    def pending_brief(self, chat_id: int, *, recent_done_sec: float = 180.0) -> str:
        """Compact live summary injected into chat context so Slavik knows running background tasks."""
        self._prune_old()
        now = time.time()
        lines: list[str] = []
        for jid in reversed(self._chat_jobs.get(int(chat_id), [])):
            j = self._jobs.get(jid)
            if not j:
                continue
            is_active = j.status in ("running", "delivering", "waiting_art")
            if not is_active and (now - (j.finished_at or j.created_at)) > recent_done_sec:
                continue
            age = int(max(0.0, (j.finished_at or now) - j.created_at))
            cur = f", сейчас: {j.current_tool}" if (is_active and j.current_tool) else ""
            err = f", ошибка: {j.error[:80]}" if j.error else ""
            n_info = f", v{j.version} (правок: {len(j.notes)})" if j.notes else ""
            if j.child_art_job_ids:
                n_info += ", арты " + ", ".join(f"{cid}={j.art_delivery.get(cid, '?')}" for cid in j.child_art_job_ids)
            lines.append(
                f"- {j.job_id} [{j.status}, {age}с, шагов {j.steps_used}{cur}{n_info}{err}] "
                f"от {j.sender_name}: «{j.task[:140]}»"
            )
            if len(lines) >= 5:
                break
        return "\n".join(lines)

    def add_note(
        self,
        chat_id: int,
        job_id: str,
        note_text: str,
        *,
        actor_id: int = 0,
        actor_name: str = "",
        is_owner: bool = False,
        art: Any = None,
        art_job_id: str = "",
    ) -> dict[str, Any]:
        """Deliver a mid-flight clarification/preference to a running background task (and strictly its own child ArtJobs)."""
        clean_note = re.sub(r"\s+", " ", str(note_text or "")).strip()
        if len(clean_note) > 1200:
            return {"ok": False, "error": "Лимит уточнения 1200 символов."}
        if not clean_note:
            return {"ok": False, "error": "Укажи текст уточнения в поле `note`."}
        jid = (job_id or "").strip()
        active_in_chat = [
            j
            for jid_i in reversed(self._chat_jobs.get(int(chat_id), []))
            if (j := self._jobs.get(jid_i)) and j.status == "running"
        ]
        job: Optional[BackgroundTaskJob] = None
        if jid:
            cand = self._jobs.get(jid)
            if cand and cand.chat_id == int(chat_id):
                job = cand
        elif len(active_in_chat) == 1:
            job = active_in_chat[0]
        elif len(active_in_chat) > 1:
            return {
                "ok": False,
                "error": "В чате сейчас несколько активных фоновых задач — укажи конкретный `job_id` из списка: "
                + ", ".join(x.job_id for x in active_in_chat[:5]),
            }
        if job is None:
            return {"ok": False, "error": f"Активная фоновая задача `{jid or '?'}` в этом чате не найдена."}
        if job.status != "running":
            return {"ok": False, "job_id": job.job_id, "status": job.status, "error": "Воркер больше не принимает уточнения."}
        is_author = bool(actor_id and int(actor_id) == int(job.sender_id))
        if art_job_id and art_job_id not in job.child_art_job_ids:
            return {"ok": False, "error": "Арт не принадлежит этой задаче.", "children": job.child_art_job_ids}
        target = art_job_id or (job.child_art_job_ids[0] if len(job.child_art_job_ids) == 1 else "")
        job.version += 1
        entry = {
            "version": job.version,
            "text": clean_note,
            "art_job_id": target,
            "author_id": int(actor_id or 0),
            "author_name": str(actor_name or "участник")[:64],
            "is_author": is_author,
            "is_owner": bool(is_owner),
            "ts": time.time(),
            "read": False,
        }
        job.notes.append(entry)

        art_forwarded = []
        if target and (is_author or is_owner) and hasattr(art, "attach_clarification_to_active_job"):
            am_kw: dict[str, Any] = {"user_id": int(actor_id or 0), "target_job_id": target}
            if is_owner:
                am_kw["is_owner"] = True
            am = art.attach_clarification_to_active_job(job.chat_id, clean_note, **am_kw)
            if am and not am.get("denied") and am.get("ok", True) is not False:
                art_forwarded.append(am)
                entry["forwarded"] = True

        flight.record(
            "bg_task.note",
            dict(
                version=job.version,
                author=entry["author_name"],
                is_author=is_author,
                is_owner=bool(is_owner),
                note=clean_note[:240],
                child_art_forwarded=[x.get("job_id") for x in art_forwarded],
            ),
            job=job.job_id,
        )
        return {
            "ok": True,
            "job_id": job.job_id,
            "version": job.version,
            "status": job.status,
            "is_author_or_owner": bool(is_author or is_owner),
            "queued_for_worker": True,
            "child_art_job_ids": list(job.child_art_job_ids),
            "forwarded_to_child_art_jobs": art_forwarded,
            "note": (
                f"Уточнение v{job.version} передано в активную задачу `{job.job_id}` — воркер увидит его перед следующим шагом."
                if (is_author or is_owner)
                else f"Пожелание от {entry['author_name']} (не автора заказа {job.sender_name}) передано воркеру задачи `{job.job_id}` как вводная — он сам оценит конфликт предпочтений."
            ),
        }

    def cancel_job(self, chat_id: int, job_id: str, *, actor_id: int = 0, is_owner: bool = False) -> dict[str, Any]:
        jid = (job_id or "").strip()
        j = self._jobs.get(jid)
        if not j or j.chat_id != int(chat_id):
            return {"ok": False, "error": f"Фоновая задача `{jid or '?'}` в этом чате не найдена."}
        if not is_owner and (not actor_id or int(actor_id) != int(j.sender_id)):
            return {"ok": False, "error": "Отменить чужую фоновую задачу может только её автор или владелец."}
        if j.status != "running":
            return {"ok": False, "job_id": jid, "status": j.status, "note": "Задача уже завершена."}
        j.status = "cancelled"
        j.finished_at = time.time()
        if j._asyncio_task and not j._asyncio_task.done():
            j._asyncio_task.cancel()
        return {"ok": True, "job_id": jid, "status": "cancelled", "note": "Фоновая задача отменена."}

    def cancel_all(self) -> int:
        cancelled = 0
        for j in list(self._jobs.values()):
            if j.status in ("running", "delivering", "waiting_art"):
                j.status = "cancelled"
                j.finished_at = time.time()
                if j._asyncio_task and not j._asyncio_task.done():
                    j._asyncio_task.cancel()
                    cancelled += 1
        return cancelled

    def _clone_context(self, src: Any, job: BackgroundTaskJob, fresh_chat: dict[str, Any]) -> Any:
        from .tools import ToolContext

        cloned = ToolContext(
            client=src.client,
            db=src.db,
            llm=src.llm,
            memory=src.memory,
            quotas=src.quotas,
            sender=src.sender,
            art=src.art,
            fish=src.fish,
            sandbox=src.sandbox,
            settings=src.settings,
            chat=dict(fresh_chat or src.chat or {}),
            chat_id=int(src.chat_id),
            msg_id=int(src.msg_id),
            sender_id=int(src.sender_id),
            sender_name=str(src.sender_name or ""),
            sender_username=str(src.sender_username or ""),
            is_dm=bool(src.is_dm),
            origin_is_dm=src.effective_origin_is_dm,
            is_shadow=src.is_shadow,
            media_gate=src.media_gate,
            vec_mem=src.vec_mem,
            memory_engine=src.memory_engine,
            ref_engine=src.ref_engine,
            games=src.games,
            skills_forge=src.skills_forge,
            sticker_pack=src.sticker_pack,
            stream_moments=getattr(src, "stream_moments", None),
            music=getattr(src, "music", None),
            browser_agent=getattr(src, "browser_agent", None),
            owner_alert_fn=getattr(src, "owner_alert_fn", None),
            on_write_forbidden=getattr(src, "on_write_forbidden", None),
            thread_id=int(src.thread_id or 0),
            reply_to_id=src.reply_to_id,
            trigger_text=str(src.trigger_text or ""),
            persona=dict(src.persona) if isinstance(src.persona, dict) else src.persona,
            turn_id=f"bg-{job.job_id}",
            trigger_kind=str(src.trigger_kind or "direct"),
            is_owner_verified=src.is_owner_verified,
            browser_enabled=bool(getattr(src, "browser_enabled", False)),
            target=getattr(src, "target", None),
            jobs_enabled=False,
            bg_tasks_enabled=False,
            bg_tasks=None,
            turn_t0=time.monotonic(),
            max_turn_wall_sec=MAX_BG_WALL_SEC,
            shared_groups=list(getattr(src, "shared_groups", None) or ()),
        )
        if getattr(job, "runtime", None):
            cloned.sandbox = job.runtime.sandbox
            cloned.sandbox_scope = job.runtime.scope
            cloned.project_runtime = job.runtime
            if job.runtime.registry:
                cloned.output_target = job.runtime.registry.target
            cloned.sender = ProjectSender(job.runtime, src.sender, assembly=True) if src.sender else None
            cloned.sent_msg_ids_in_turn.extend(job.sent_msg_ids)
        cloned.verified_msg_ids.update(getattr(src, "verified_msg_ids", set()) or set())
        if int(src.msg_id or 0) > 0:
            cloned.verified_msg_ids.add(int(src.msg_id))
        if src.reply_to_id and int(src.reply_to_id) > 0:
            cloned.verified_msg_ids.add(int(src.reply_to_id))
        cloned.discovered_vault_ids.update(getattr(src, "discovered_vault_ids", set()) or set())
        src_tr = getattr(src, "tool_results", None)
        if isinstance(src_tr, dict) and src_tr:
            cloned.tool_results.update(src_tr)
        src_rh = getattr(getattr(src, "ledger", None), "res_handles", None)
        if isinstance(src_rh, dict) and src_rh:
            cloned.ledger.res_handles.update(src_rh)
        cloned.ledger.turn_id = cloned.turn_id
        return cloned

    def _worker_tools(self, src_ctx: Any) -> list[dict[str, Any]]:
        src_tools = list(getattr(src_ctx, "bg_turn_tools", None) or [])
        if not src_tools:
            from .tool_domains.schemas import TOOL_SCHEMAS
            src_tools = list(TOOL_SCHEMAS)
            if bool(getattr(src_ctx, "is_dm", False)) and (
                getattr(src_ctx, "shared_groups", None) or getattr(src_ctx, "is_owner_verified", False)
            ):
                from .dm_bridge import SHARED_GROUP_MESSAGES_SCHEMA, augment_tools_for_dm
                src_tools = augment_tools_for_dm(src_tools) + [SHARED_GROUP_MESSAGES_SCHEMA]
        return [
            t
            for t in src_tools
            if str((t.get("function") or {}).get("name") or "") not in _FORBIDDEN_WORKER_TOOLS
        ]

    def spawn(
        self,
        ctx: Any,
        *,
        task: str,
        focus: str = "auto",
        deliverables: Optional[list[str]] = None,
        restored_id: str = "",
        runtime_state_required: bool = False,
        origin_reply: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        self._prune_old()
        clean_task = (task or "").strip()
        if not clean_task:
            return {"ok": False, "error": "Укажи подробное описание поручения в `task`."}

        cid = int(ctx.chat_id)
        sid = int(ctx.sender_id)

        # Dedup identical running task from the same user in the same chat
        norm_new = _norm_task_key(clean_task)
        for jid in self._chat_jobs.get(cid, []):
            existing = self._jobs.get(jid)
            if (
                existing
                and existing.status in ("running", "delivering")
                and existing.sender_id == sid
                and (existing.job_id == restored_id if restored_id else _norm_task_key(existing.task) == norm_new)
            ):
                return {
                    "ok": True,
                    "job_id": existing.job_id,
                    "status": existing.status,
                    "deduplicated": True,
                    "steps_used": existing.steps_used,
                    "note": f"Активная задача {existing.job_id} уже выполняется (шагов: {existing.steps_used}); дубликат не создан.",
                }

        if self.active_jobs_count(cid) >= MAX_BG_TASKS_PER_CHAT:
            return {
                "ok": False,
                "error": (
                    f"В этом чате уже запущено {MAX_BG_TASKS_PER_CHAT} фоновых задач — дождись завершения "
                    "или отмени лишнюю через `background_task(action='cancel', job_id=...)`."
                ),
            }
        if self.active_jobs_count(None) >= MAX_BG_TASKS_GLOBAL:
            return {
                "ok": False,
                "error": "Сейчас слишком много фоновых задач по всем чатам — попробуй чуть позже или выполни напрямую.",
            }

        eff_focus = str(focus or "auto").strip().lower()
        if eff_focus not in ("auto", "archive", "video", "music", "sandbox", "research"):
            eff_focus = "auto"

        clean_deliv = [str(d).strip()[:160] for d in (deliverables or []) if str(d or "").strip()][:12]
        jid = restored_id or "bg_" + uuid.uuid4().hex
        job = BackgroundTaskJob(
            job_id=jid,
            runtime_state_required=runtime_state_required,
            chat_id=cid,
            delivery_topic=int(ctx.delivery_topic or 0),
            delivery_reply=int(ctx.delivery_reply or ctx.msg_id or 0),
            msg_id=int(ctx.msg_id or 0),
            sender_id=sid,
            sender_name=str(ctx.sender_name or ""),
            sender_username=str(ctx.sender_username or ""),
            task=clean_task,
            focus=eff_focus,
            deliverables=clean_deliv,
            origin_turn_id=str(getattr(ctx, "turn_id", "") or current_turn_id() or ""),
            origin_reply=dict(origin_reply) if isinstance(origin_reply, dict) else {},
        )
        self._jobs[jid] = job
        if jid not in self._chat_jobs.setdefault(cid, []):
            self._chat_jobs[cid].append(jid)
        if ctx.db is not None and hasattr(ctx.db, "_write_lock"):
            if not self.store:
                self.bind(ctx.db)
            job.runtime = ProjectRuntime(self, ctx, job, self.store)

        worker_tools = self._worker_tools(ctx)
        recent_snap = str(getattr(ctx, "bg_recent_snapshot", "") or "").strip()
        turn_findings = list(getattr(ctx, "bg_turn_findings", None) or [])
        reply_anchors = list(getattr(ctx, "bg_reply_anchors", None) or [])
        handed_advisor_task = getattr(ctx, "pending_advisor_task", None)
        handed_advisor_mode = str(getattr(ctx, "pending_advisor_mode", "none") or "none")
        if handed_advisor_task is not None:
            try:
                ctx.advisor_handed_off = True
                ctx.pending_advisor_task = None
            except Exception:
                pass

        async def _runner() -> None:
            with (
                telemetry_scope(
                    turn_id=f"bg-{jid}",
                    chat_id=job.chat_id,
                    msg_id=job.msg_id,
                    user_id=job.sender_id,
                ),
                flight.bind(ctx.db, job.delivery_topic, job.origin_turn_id),
            ):
                emit_event(
                    "bg_task_started",
                    chat_id=job.chat_id,
                    msg_id=job.msg_id,
                    turn_id=f"bg-{jid}",
                    data={"job_id": jid, "focus": job.focus, "task": job.task[:200]},
                    echo_info=False,
                )
                runtime = job.runtime
                try:
                    if runtime:
                        await runtime.open(bool(restored_id))
                    while True:
                        try:
                            await self._run_worker(ctx, job, worker_tools, recent_snap,
                                turn_findings=turn_findings, reply_anchors=reply_anchors,
                                advisor_task=handed_advisor_task, advisor_mode=handed_advisor_mode)
                        except Replan:
                            job.status = "running"
                            continue
                        except Exception as exc:
                            if job.status == "uncertain":
                                break
                            log.exception("Background task %s crashed", jid)
                            job.status = "error"
                            job.error = f"{type(exc).__name__}: {str(exc)[:180]}"
                            try:
                                await self._deliver_failure_notice(ctx, job)
                            except Replan:
                                job.status = "running"
                                continue
                        if not runtime:
                            break
                        if job.status == "cancelled":
                            await self.store.request_cancel(jid)
                            break
                        if job.status == "waiting_art":
                            if not await self.store.transition(runtime.fence, "waiting_child"):
                                break
                            runtime.touch("waiting_child", "waiting_child")
                            while job.status == "waiting_art" and not any(not n["read"] for n in job.notes):
                                job.child_update.clear()
                                await job.child_update.wait()
                            if not await self.store.transition(runtime.fence, "running"):
                                break
                        state = "completed" if job.status == "done" else "failed"
                        if await self.store.finish(runtime.fence, state):
                            break
                        row = await self.store.get(jid)
                        if not row or row["state"] not in ("running", "delivering") or row["lease_owner"] != runtime.owner:
                            break
                        if row["requested_revision"] <= row["applied_revision"]:
                            break
                        job.status = "running"
                except asyncio.CancelledError:
                    if job.status not in ("paused", "uncertain"):
                        job.status = "cancelled"
                    job.finished_at = time.time()
                    raise
                finally:
                    if runtime:
                        await runtime.close()
                    if handed_advisor_task is not None and not handed_advisor_task.done():
                        handed_advisor_task.cancel()
                        try:
                            await handed_advisor_task
                        except BaseException:
                            pass
                    if not runtime and job.sent_msg_ids and job.origin_turn_id:
                        try:
                            await _save_worker_receipts(ctx.db, job)
                        except Exception:
                            log.exception("Worker delivery receipts %s", jid)
                    if not job.finished_at:
                        job.finished_at = time.time()
                    _ops = getattr(self.bot, "ops", None)
                    if _ops is not None:
                        _ops.update(
                            jid,
                            status={"done": "completed", "waiting_art": "waiting_child",
                                    "error": "failed", "timeout": "failed"}.get(job.status, job.status),
                            delivered_msg_ids=list(job.sent_msg_ids or ()),
                            error=job.error[:180],
                        )
                    emit_event(
                        "bg_task_finished",
                        chat_id=job.chat_id,
                        msg_id=job.msg_id,
                        turn_id=f"bg-{jid}",
                        data={
                            "job_id": jid,
                            "status": job.status,
                            "steps": job.steps_used,
                            "delivered": job.delivered,
                            "error": job.error[:140],
                        },
                        echo_info=False,
                    )

        _ops = getattr(self.bot, "ops", None)
        if _ops is not None:
            _ops.register(
                op_id=jid,
                kind="background_task",
                chat_id=job.chat_id,
                user_id=job.sender_id,
                user_name=job.sender_name,
                trigger_msg_id=int(job.msg_id or 0),
                status="running",
                summary=job.task[:160],
                started_at=job.created_at,
            )
        job._asyncio_task = asyncio.create_task(_runner(), name=f"bg_task_{jid}")
        if job.runtime:
            job._asyncio_task.add_done_callback(lambda _: job.runtime.ready.set())
        if _ops is not None:
            _ops.bind_task(jid, job._asyncio_task)
        return {
            "ok": True,
            "job_id": jid,
            "status": "running",
            "focus": eff_focus,
        }

    async def _resolve_model_and_effort(self, ctx: Any, chat: dict[str, Any]) -> tuple[str, str]:
        settings = ctx.settings
        db = ctx.db
        default_mdl = str(getattr(settings, "default_chat_model", "") or "gpt-6.1-terra")
        mdl = str(chat.get("model_override") or "").strip()
        if not mdl and db is not None and hasattr(db, "get_setting"):
            try:
                mdl = str(await db.get_setting("chat_model", default_mdl) or "").strip()
            except Exception:
                mdl = ""
        mdl = mdl or default_mdl

        effort = "medium"
        if db is not None and hasattr(db, "get_setting"):
            try:
                raw_eff = str(await db.get_setting("reasoning_effort", "medium") or "").strip().lower()
                if raw_eff in ("low", "medium", "high"):
                    effort = raw_eff
            except Exception:
                pass
        return mdl, effort

    async def _check_chat_allowed(self, ctx: Any, job: BackgroundTaskJob) -> Optional[dict[str, Any]]:
        if job.status in ("paused", "cancelled", "uncertain"):
            return None
        bot = self.bot
        if bot is not None and hasattr(bot, "_is_write_blocked") and bot._is_write_blocked(job.chat_id):
            return None
        db = ctx.db
        chat = dict(ctx.chat or {})
        if db is not None and hasattr(db, "get_chat"):
            try:
                fresh = await db.get_chat(job.chat_id)
                if fresh:
                    chat = dict(fresh)
                elif job.runtime:
                    return None
            except Exception:
                if job.runtime:
                    return None
        is_owner = bool(ctx.is_owner)
        if chat and not chat.get("enabled", 1) and not (ctx.is_dm and is_owner):
            return None
        if db is not None and hasattr(db, "is_user_ignored") and not is_owner:
            try:
                if await db.is_user_ignored(job.sender_id, job.sender_username):
                    return None
            except Exception:
                if job.runtime:
                    return None
        return chat

    async def _run_worker(
        self,
        src_ctx: Any,
        job: BackgroundTaskJob,
        worker_tools: list[dict[str, Any]],
        recent_snap: str,
        *,
        turn_findings: Optional[list[dict[str, Any]]] = None,
        reply_anchors: Optional[list[str]] = None,
        advisor_task: Any = None,
        advisor_mode: str = "none",
    ) -> None:
        from .llm import ihkdev_safety_scope
        from .tools import ToolExecutor

        chat = await self._check_chat_allowed(src_ctx, job)
        if chat is None:
            job.status = "cancelled"
            job.finished_at = time.time()
            return

        with ihkdev_safety_scope(allow_nsfw=bool(chat.get("allow_nsfw", 0)), chat_id=int(src_ctx.chat_id)):
            await self._run_worker_scoped(
                src_ctx,
                job,
                chat,
                worker_tools,
                recent_snap,
                turn_findings=turn_findings,
                reply_anchors=reply_anchors,
                advisor_task=advisor_task,
                advisor_mode=advisor_mode,
            )

    async def _run_worker_scoped(
        self,
        src_ctx: Any,
        job: BackgroundTaskJob,
        chat: dict[str, Any],
        worker_tools: list[dict[str, Any]],
        recent_snap: str,
        *,
        turn_findings: Optional[list[dict[str, Any]]] = None,
        reply_anchors: Optional[list[str]] = None,
        advisor_task: Any = None,
        advisor_mode: str = "none",
    ) -> None:
        from .tools import ToolExecutor

        bg_ctx = self._clone_context(src_ctx, job, chat)
        # Always reload fresh persona from DB so worker never runs on a stale snapshot from _clone_context
        if bg_ctx.db is not None and hasattr(bg_ctx.db, "get_persona"):
            try:
                fresh_p = await bg_ctx.db.get_persona(chat.get("persona_id") or "slavik")
                if fresh_p:
                    bg_ctx.persona = dict(fresh_p)
            except Exception:
                pass
        executor = ToolExecutor(bg_ctx)
        ws_before = {} if job.runtime else _snapshot_workspace(executor)
        model, effort = await self._resolve_model_and_effort(bg_ctx, chat)

        sys_prompt = _build_worker_system_prompt(
            bg_ctx.persona,
            focus=job.focus,
            allow_nsfw=bool(chat.get("allow_nsfw", 0)),
            custom_note=str(chat.get("custom_note") or ""),
        )
        eff_anchors = [str(a).strip() for a in (reply_anchors or ()) if str(a or "").strip()]
        if not eff_anchors and bg_ctx.db is not None and hasattr(bg_ctx.db, "get_recent_messages"):
            try:
                from .emotion_engine import format_anchor_snippet, resolve_reply_graph_anchors
                rec_a = await bg_ctx.db.get_recent_messages(
                    int(job.chat_id), limit=24, thread_id=(int(bg_ctx.thread_id or 0) or None)
                )
                resolved_a = await resolve_reply_graph_anchors(bg_ctx.db, int(job.chat_id), rec_a, bg_ctx.reply_to_id)
                eff_anchors = [format_anchor_snippet(a, max_chars=900) for a in resolved_a[:3]]
            except Exception:
                eff_anchors = []

        user_parts = [
            f"Активная модель этого прогона: {model}",
            "Доступные инструменты этого чата: " + ", ".join(t["function"]["name"] for t in worker_tools),
            f"Автор запроса: {job.sender_name}" + (f" (@{job.sender_username})" if job.sender_username else ""),
            f"Сообщение #{job.msg_id}" + (f" (ответ на #{bg_ctx.reply_to_id})" if bg_ctx.reply_to_id else ""),
            f"Исходный текст сообщения автора:\n{(bg_ctx.trigger_text or '').strip()[:1800]}",
            f"Поручение для фонового выполнения:\n{job.task}",
        ]
        if eff_anchors:
            user_parts.append(
                "### СТРУКТУРА РЕПЛАЕВ В ОКНЕ ЧАТА (факт: прямая цепочка реплая или пост с наибольшим числом ответов в окне)\n"
                + "\n".join(eff_anchors)
            )
        if job.deliverables:
            user_parts.append(
                "Заявленные результаты (deliverables):\n" + "\n".join(f"- {d}" for d in job.deliverables)
            )
        if turn_findings:
            tf_blocks: list[str] = []
            tf_budget = 16_000
            for tf in turn_findings[-8:]:
                t_name = str(tf.get("tool") or "")
                t_args = str(tf.get("args") or "")[:240]
                t_hdl = str(tf.get("handle") or "")
                t_body = str(tf.get("content") or "").strip()
                t_flen = int(tf.get("full_len") or len(t_body))
                t_ok_flag = tf.get("ok", True)
                if not t_body:
                    continue
                if len(t_body) > tf_budget:
                    t_body = t_body[: max(400, tf_budget)]
                hdl_note = f" (полный текст в {t_hdl}, {t_flen} симв. -> get_tool_result)" if t_hdl and t_flen > len(t_body) else ""
                err_tag = " [ОШИБКА]" if t_ok_flag is False else ""
                blk = f"── {t_name}({t_args}){err_tag}{hdl_note} ──\n{t_body}"
                tf_blocks.append(blk)
                tf_budget -= len(blk)
                if tf_budget <= 400:
                    break
            if tf_blocks:
                user_parts.append(
                    "### УЖЕ СОБРАНО В ОСНОВНОМ ХОДЕ (используй напрямую, учитывай ошибки, НЕ дублируй успешные вызовы без причины)\n"
                    + "\n\n".join(tf_blocks)
                )
        # Consume handed-off live Auto-Advisor result (waiting briefly before Step 1 if theory mode is almost done)
        advisor_joined_in_worker = False
        if advisor_task is not None:
            _adv_res = None
            try:
                if advisor_task.done():
                    if not advisor_task.cancelled() and advisor_task.exception() is None:
                        _adv_res = advisor_task.result()
                elif str(advisor_mode or "").lower() == "theory":
                    _adv_res = await asyncio.wait_for(asyncio.shield(advisor_task), timeout=6.0)
            except asyncio.TimeoutError:
                _adv_res = None
            except Exception:
                _adv_res = None
            if isinstance(_adv_res, dict) and _adv_res.get("ok") and str(_adv_res.get("idea") or "").strip():
                advisor_joined_in_worker = True
                _am_lbl = str(_adv_res.get("model") or "советник").strip()
                _am_lim = 3200 if str(advisor_mode or "").lower() == "theory" else 1800
                user_parts.append(
                    f"### МНЕНИЕ СОВЕТНИКА ({_am_lbl}, режим: {advisor_mode}; гипотезы и углы для проверки инструментами)\n"
                    + str(_adv_res["idea"]).strip()[:_am_lim]
                )
        # Inject recent chat Search Working Memory (last 60 min, incl. previously inspected web URLs)
        if bg_ctx.db is not None:
            try:
                from .search_notebook import format_search_notebook_block, list_recent_findings
                rec_finds = await list_recent_findings(bg_ctx.db, bg_ctx.chat_id, max_age_sec=3600.0, limit=8)
                nb_blk = format_search_notebook_block(rec_finds, max_chars=1200)
                if nb_blk:
                    user_parts.append(
                        "### РАБОЧАЯ ТЕТРАДЬ ПОИСКОВ ЧАТА (последние 60 мин; полные детали — memory_open(ref='F-...'))\n"
                        + nb_blk
                    )
            except Exception:
                pass
        from .memory_engine.operational_skills import project, render
        worker_defaults = render(await project(bg_ctx, "background_worker"))
        if worker_defaults:
            user_parts.append(worker_defaults)
        runtime = job.runtime
        if runtime and runtime.registry:
            user_parts.append("Сборка проекта. Студии и файловые send_* сохраняют материалы локально. "
                              "Python читает и пишет /artifacts и /workspace. Доставка в Telegram доступна "
                              "на завершающем ходе. В инвентаре могут быть и исходники, и готовые результаты.")
        if runtime and (runtime.facts["completed_steps"] or runtime.facts["resume_mode"] == "replan"):
            user_parts.append("Состояние проекта: " + json.dumps(runtime.facts, ensure_ascii=False))
            for note in job.notes:
                note["read"] = False
        async def _resolve_origin_reply_text() -> tuple[list[int], str]:
            if not isinstance(job.origin_reply, dict) or not job.origin_reply:
                return [], ""
            _ids = [int(m) for m in (job.origin_reply.get("msg_ids") or ()) if int(m or 0) > 0][:6]
            _txt = str(job.origin_reply.get("text") or "").strip()[:1200]
            if _ids and bg_ctx.db is not None and hasattr(bg_ctx.db, "get_message_by_id"):
                _parts: list[str] = []
                for _oid in _ids:
                    try:
                        _orow = await bg_ctx.db.get_message_by_id(int(job.chat_id), int(_oid))
                        if _orow and str(_orow.get("text") or "").strip():
                            _parts.append(str(_orow["text"]).strip())
                    except Exception:
                        pass
                if _parts:
                    _txt = "\n".join(_parts)[:1200]
                elif "text" not in job.origin_reply:
                    _txt = ""
            return _ids, _txt

        _or_ids_0, _or_txt_0 = await _resolve_origin_reply_text()
        if _or_txt_0:
            _or_id_s = (", ".join(f"#{m}" for m in _or_ids_0)) if _or_ids_0 else ""
            user_parts.append(
                f"Стартовый ответ Славика на исходное сообщение #{job.msg_id} (уже отправлен в чат"
                + (f", {_or_id_s}" if _or_id_s else "")
                + f"):\n{_or_txt_0}"
            )
            job.origin_reply_injected = True
        if recent_snap:
            user_parts.append(f"Контекст последних сообщений чата (для понимания ссылок и #msg_id):\n{recent_snap[:6000]}")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": "\n\n".join(user_parts)},
        ]

        worker_turn = MultimodalTurn(ObservationStore())
        try:
            worker_turn.bind_context(bg_ctx, chat, model)
            if runtime:
                # Recovered references are historical. Never alias an old img# to different pixels.
                worker_turn.store.ref_offset = len(runtime.facts.get("visual_refs", ()))
                if runtime.facts.get("research_ref"):
                    bg_ctx.research_id = int(runtime.facts["research_ref"].removeprefix("R-"))
            await self._worker_loop(job, bg_ctx, executor, worker_turn, messages, worker_tools, model, effort,
                                    ws_before, _resolve_origin_reply_text, advisor_task, advisor_mode,
                                    advisor_joined_in_worker)
        finally:
            worker_turn.close()

    async def _worker_loop(self, job, bg_ctx, executor, worker_turn, messages, worker_tools, model, effort,
                           ws_before, _resolve_origin_reply_text, advisor_task, advisor_mode, advisor_joined_in_worker):
        from .tools import ToolExecutor

        runtime, chat = job.runtime, bg_ctx.chat
        t0 = time.monotonic()
        final_text = ""
        timed_out = False
        budget_notice_sent = False
        worker_tool_errors: list[str] = []
        ro_sem = asyncio.Semaphore(10)
        tool_msg_handles: dict[int, str] = {}
        allowed_tool_names = {
            str((t.get("function") or {}).get("name") or "")
            for t in worker_tools
        } - _FORBIDDEN_WORKER_TOOLS

        def _drain_unread_notes() -> Optional[str]:
            unread_items = [n for n in job.notes if not n.get("read")]
            if not unread_items:
                return None
            nlines: list[str] = []
            for n in unread_items:
                n["read"] = True
                role_tag = (
                    "автор заказа"
                    if n.get("is_author")
                    else ("владелец" if n.get("is_owner") else f"другой участник — НЕ автор исходного заказа {job.sender_name}")
                )
                if n.get("art_job_id"):
                    role_tag += f", арт {n['art_job_id']}"
                if n.get("forwarded"):
                    role_tag += ", правка уже передана рендеру"
                nlines.append(f"- [v{n['version']} | {n['author_name']} ({role_tag})]: {n['text']}")
            return (
                "### НОВЫЕ УТОЧНЕНИЯ ПО ХОДУ РАБОТЫ (ОБЯЗАТЕЛЬНО УЧТИ ДО СЛЕДУЮЩЕГО ДЕЙСТВИЯ!)\n"
                + "\n".join(nlines)
                + "\nЕсли уточнение от автора заказа или владельца — примени его. "
                "Если от другого участника — оцени, совместимо ли оно с просьбой автора заказа (чужой заказ без согласия автора не ломай)."
            )

        # One extra, final read of a clarification arriving during the last inference.
        for step in range(MAX_BG_STEPS + 2):
            if job.status == "cancelled":
                return
            if step > MAX_BG_STEPS:
                job.status = "delivering"
            elapsed = time.monotonic() - t0
            if step > 0 and elapsed >= MAX_BG_WALL_SEC:
                timed_out = True
                break

            revision = job.version
            if not job.origin_reply_injected and job.origin_reply:
                _or_ids_l, _or_txt_l = await _resolve_origin_reply_text()
                if _or_txt_l:
                    _or_id_sl = (", ".join(f"#{m}" for m in _or_ids_l)) if _or_ids_l else ""
                    messages.append({
                        "role": "user",
                        "content": (
                            f"Факт: стартовый ответ Славика на исходное сообщение #{job.msg_id} уже отправлен в чат"
                            + (f" ({_or_id_sl})" if _or_id_sl else "")
                            + f": {_or_txt_l}"
                        ),
                    })
                    job.origin_reply_injected = True
            new_note_msg = _drain_unread_notes()
            if runtime:
                await runtime.apply_revision(revision)
                runtime.touch("thinking")
            if new_note_msg:
                messages.append({"role": "user", "content": new_note_msg})

            # Late join of handed-off Auto-Advisor into worker as a clean separate user block (never inside role="tool")
            if (
                not advisor_joined_in_worker
                and advisor_task is not None
                and advisor_task.done()
                and not advisor_task.cancelled()
                and advisor_task.exception() is None
            ):
                _adv_late = advisor_task.result()
                if isinstance(_adv_late, dict) and _adv_late.get("ok") and str(_adv_late.get("idea") or "").strip():
                    advisor_joined_in_worker = True
                    _am_lbl = str(_adv_late.get("model") or "советник").strip()
                    _am_lim = 3200 if str(advisor_mode or "").lower() == "theory" else 1800
                    messages.append({
                        "role": "user",
                        "content": (
                            f"### МНЕНИЕ СОВЕТНИКА ({_am_lbl}, режим: {advisor_mode}; гипотезы для проверки)\n"
                            + str(_adv_late["idea"]).strip()[:_am_lim]
                        ),
                    })

            worker_turn.compact(messages, tool_msg_handles, bg_ctx.tool_results)
            job.steps_used = step + 1
            allow_tools = worker_tools if (step < MAX_BG_STEPS and elapsed < MAX_BG_WALL_SEC - 20.0) else None

            if (
                allow_tools is not None
                and not budget_notice_sent
                and step > 0
                and (step >= MAX_BG_STEPS - 4 or elapsed >= MAX_BG_WALL_SEC - 180.0)
            ):
                budget_notice_sent = True
                cur_ws = ([f["path"] for f in await runtime.inventory()] if runtime else
                          [f["name"] for f in _diff_unsent_workspace_files(executor, ws_before, set(bg_ctx.sent_file_hashes_in_turn))])
                facts = {
                    "elapsed_sec": int(elapsed),
                    "remaining_sec": max(0, int(MAX_BG_WALL_SEC - elapsed)),
                    "steps_remaining": max(0, MAX_BG_STEPS - step),
                    "sent_msg_ids": list(bg_ctx.sent_msg_ids_in_turn),
                    "unsent_workspace_files": cur_ws[:15],
                }
                messages.append({"role": "user", "content": "Факты бюджета прогона: " + json.dumps(facts, ensure_ascii=False)})

            if allow_tools is None and step > 0:
                messages.append({
                    "role": "user",
                    "content": (
                        "Лимит шагов/времени фонового прогона подошёл к концу. "
                        "Подведи честный итог по всему, что успел найти/сделать (или верни SILENT, если уже отправил готовый файл)."
                    ),
                })

            job.current_tool = "thinking"
            try:
                res = await asyncio.wait_for(
                    bg_ctx.llm.chat_complete(
                        messages,
                        model=model,
                        use_responses=True,
                        multimodal_turn=worker_turn,
                        tools=allow_tools,
                        temperature=0.7,
                        reasoning_effort=effort,
                        max_tokens=BG_MAX_OUTPUT_TOKENS,
                        session_key=f"bg_task_{job.chat_id}_{job.job_id}",
                        allow_empty=False,
                    ),
                    timeout=min(240.0, max(20.0, MAX_BG_WALL_SEC - elapsed + 10.0)),
                )
            except asyncio.TimeoutError:
                timed_out = True
                break

            content = str(res.get("content") or "").strip()
            tcalls = res.get("tool_calls") or []
            if any(not n["read"] for n in job.notes):
                # Replan before starting any batch. Only the next pass consumes the notes.
                continue
            if not tcalls:
                final_text = await _continue_if_truncated(
                    bg_ctx.llm,
                    messages,
                    content,
                    res,
                    model=model,
                    multimodal=worker_turn,
                    temperature=0.7,
                    reasoning_effort=effort,
                    max_tokens=BG_MAX_OUTPUT_TOKENS,
                    session_key=f"bg_task_{job.chat_id}_{job.job_id}",
                    timeout=min(180.0, max(30.0, MAX_BG_WALL_SEC - (time.monotonic() - t0))),
                )
                break

            messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": tcalls,
            })

            worker_turn.add_output(res)
            bg_ctx.round_index = step
            bg_ctx.native_vision_active = native_for_model(chat, res.get("model") or model)
            prepared: list[dict[str, Any]] = []
            for tc in tcalls:
                fn = str((tc.get("function") or {}).get("name") or "")
                raw_args = (tc.get("function") or {}).get("arguments", "{}")
                parse_err = ""
                parsed_args: dict[str, Any] = {}
                try:
                    pa = json.loads(raw_args) if isinstance(raw_args, str) and raw_args.strip() else (raw_args or {})
                    parsed_args = pa if isinstance(pa, dict) else {}
                except json.JSONDecodeError as e:
                    parse_err = f"Ошибка: аргументы {fn} — невалидный JSON ({e.msg})."
                if fn in _FORBIDDEN_WORKER_TOOLS or fn not in allowed_tool_names:
                    parse_err = f"Инструмент {fn} недоступен в этой фоновой задаче."
                prepared.append({
                    "tc": tc,
                    "fn": fn,
                    "parsed_args": parsed_args,
                    "parse_err": parse_err,
                    "read_only": (not parse_err) and ToolExecutor.is_read_only_call(fn, parsed_args),
                })

            async def _exec_one(item: dict[str, Any], *, use_sem: bool = False) -> str:
                if item["parse_err"]:
                    return item["parse_err"]
                fn = item["fn"]
                pa = item["parsed_args"]
                act = str(pa.get("action") or "").strip()
                tool_label = f"{fn}({act})" if act else fn
                job.current_tool = tool_label
                job.tools_run.append(tool_label)
                rem = MAX_BG_WALL_SEC - (time.monotonic() - t0)
                to_sec = max(10.0, min(_tool_timeout_sec(fn, pa), rem + 15.0))
                try:
                    if use_sem:
                        async with ro_sem:
                            out = await asyncio.wait_for(
                                executor.execute_outcome(fn, pa, call_id=item["tc"].get("id", "")),
                                timeout=to_sec,
                            )
                    else:
                        out = await asyncio.wait_for(
                            executor.execute_outcome(fn, pa, call_id=item["tc"].get("id", "")),
                            timeout=to_sec,
                        )
                    frames = getattr(out, "observations", ())
                    item["observations"] = frames
                    if runtime:
                        from .search_notebook import RESEARCH_TOOLS, research_step
                        if frames:
                            refs = runtime.facts.setdefault("visual_refs", [])
                            for frame in frames:
                                ref = {"ref": frame.observation_id, "source": flight.fact_text(frame.source_ref)}
                                if ref not in refs:
                                    refs.append(ref)
                        if fn in RESEARCH_TOOLS and not bg_ctx.is_shadow:
                            try:
                                await research_step(
                                    bg_ctx, fn, pa, out.raw_out, out.status,
                                    kind="observation" if frames else "",
                                    visual_refs=[v for f in frames for v in (f.observation_id, f.source_ref)])
                                runtime.facts["research_ref"] = f"R-{bg_ctx.research_id}"
                            except Exception as err:
                                log.debug("Project research unavailable: %s", type(err).__name__)
                    if not out.ok:
                        worker_tool_errors.append(f"шаг {step + 1}: {tool_label} -> error")
                    return out.display_out
                except asyncio.TimeoutError:
                    worker_tool_errors.append(f"шаг {step + 1}: {tool_label} -> timeout({int(to_sec)}s)")
                    return f"Таймаут инструмента {fn} ({int(to_sec)}с)."
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    worker_tool_errors.append(f"шаг {step + 1}: {tool_label} -> {type(exc).__name__}")
                    return f"Ошибка инструмента {fn}: {type(exc).__name__}: {str(exc)[:180]}"

            # Execute consecutive read-only calls in parallel, mutating calls sequentially
            results: list[Optional[str]] = [None] * len(prepared)
            idx = 0
            while idx < len(prepared):
                if job.status == "cancelled":
                    return
                j = idx + 1
                if prepared[idx]["read_only"]:
                    while j < len(prepared) and prepared[j]["read_only"]:
                        j += 1
                batch = prepared[idx:j]
                try:
                    if any(not n["read"] for n in job.notes):
                        raise Replan()
                    if runtime:
                        pending = [item["tc"]["id"] for item in prepared[j:]]
                        await runtime.group(batch, _exec_one, results, idx, pending, bg_ctx)
                    else:
                        results[idx:j] = await asyncio.gather(*(
                            _exec_one(item, use_sem=len(batch) > 1) for item in batch))
                        for aid in bg_ctx.spawned_art_job_ids:
                            if aid not in job.child_art_job_ids:
                                job.child_art_job_ids.append(aid)
                except Replan:
                    for k in range(idx, len(results)):
                        results[k] = '{"status":"not_started","reason":"new_revision"}'
                    break
                idx = j
            if runtime:
                runtime.facts["pending_calls"] = []
                await runtime.apply_revision(revision)

            for idx_out, (item, out_str) in enumerate(zip(prepared, results)):
                worker_turn.add_tool(item["tc"]["id"], step, item.get("observations", ()))
                msg_idx = len(messages)
                if len(out_str) > 2000:
                    rk = f"res#{len(bg_ctx.tool_results) + 1}"
                    bg_ctx.tool_results[rk] = out_str
                    bg_ctx.ledger.res_handles[rk] = item["fn"]
                    tool_msg_handles[msg_idx] = rk
                eff_out_str = out_str
                if idx_out == len(prepared) - 1:
                    _w_elapsed = int(max(0.0, time.monotonic() - t0))
                    eff_out_str = (
                        out_str
                        + f"\n[бюджет воркера: шаг {step + 1}/{MAX_BG_STEPS}, прошло {_w_elapsed}с/{int(MAX_BG_WALL_SEC)}с, ошибок инструментов: {len(worker_tool_errors)}]"
                    )
                    if runtime and runtime.registry:
                        eff_out_str += "\nФайлы проекта " + json.dumps(runtime.registry.overview(), ensure_ascii=False)
                messages.append({
                    "role": "tool",
                    "tool_call_id": item["tc"].get("id", ""),
                    "name": item["fn"],
                    "content": eff_out_str,
                })

        job.current_tool = ""
        if job.status == "cancelled":
            return

        job.status = "delivering"
        if runtime:
            if not await self.store.transition(runtime.fence, "delivering"):
                raise asyncio.CancelledError()
            runtime.touch("finalizing", "delivering")
        # Seal any album queued during background execution
        if bg_ctx.turn_album is not None:
            try:
                await bg_ctx.turn_album.seal()
            except Exception as exc:
                log.debug("bg_task %s album seal failed: %s", job.job_id, exc)

        unsent_ws = (await runtime.inventory() if runtime else
                     _diff_unsent_workspace_files(executor, ws_before, set(bg_ctx.sent_file_hashes_in_turn)))
        if runtime:
            await runtime.apply_revision(runtime.facts["applied_revision"])
        _wt_note_parts: list[str] = []
        if job.tools_run:
            _wt_note_parts.append("Вызовы инструментов: " + ", ".join(job.tools_run[-18:]))
        if worker_tool_errors:
            _wt_note_parts.append("Ошибки инструментов: " + "; ".join(worker_tool_errors[-10:]))
        await self._deliver_result(
            bg_ctx,
            job,
            final_text,
            timed_out=timed_out,
            executor=executor,
            workspace_files=unsent_ws,
            elapsed_sec=time.monotonic() - t0,
            worker_telemetry_note="\n".join(_wt_note_parts),
        )
        if job.status != "cancelled":
            job.finish_delivery()
            if timed_out and job.status == "done":
                job.status = "timeout"
        job.finished_at = time.time()

    async def _deliver_result(
        self,
        bg_ctx: Any,
        job: BackgroundTaskJob,
        final_text: str,
        *,
        timed_out: bool = False,
        executor: Any = None,
        workspace_files: Optional[list[dict[str, Any]]] = None,
        elapsed_sec: Optional[float] = None,
        worker_telemetry_note: str = "",
    ) -> None:
        chat = await self._check_chat_allowed(bg_ctx, job)
        if chat is None:
            job.status = "cancelled"
            return

        if job.runtime:
            bg_ctx.output_target = TelegramTarget(job.chat_id, job.delivery_topic, job.delivery_reply or None)
            bg_ctx.sender = ProjectSender(job.runtime, job.runtime.context.sender) if job.runtime.context.sender else None
        txt = (final_text or "").strip()
        if re.fullmatch(r"\W*SILENT\W*", txt, re.I):
            txt = ""

        ws_files = list(workspace_files or [])
        # Inspect exact 4-state status of any child ArtJobs spawned by this background worker (#6353)
        running_arts: list[dict[str, Any]] = []
        sent_arts: list[dict[str, Any]] = []
        failed_arts: list[dict[str, Any]] = []
        art_mgr = getattr(bg_ctx, "art", None)
        if job.child_art_job_ids:
            art_by_id = {aj.job_id: aj for aj in (getattr(art_mgr, "jobs", None) or ())
                         if getattr(aj, "chat_id", job.chat_id) == job.chat_id}
            for cid in job.child_art_job_ids:
                aj = art_by_id.get(str(cid))
                if aj is None:
                    job.art_delivery[cid] = "unknown"
                    failed_arts.append({"job_id": cid, "error": "статус недоступен"})
                    continue
                job.update_art(aj)
                if job.art_delivery[cid] == "pending":
                    async def completed(art):
                        if getattr(art, "receipt_ids", None) and job.runtime:
                            await self.store.child_receipts(job.runtime.fence, art.receipt_ids)
                        job.update_art(art)
                        if not job.runtime and job.origin_turn_id and getattr(art, "receipt_ids", None):
                            await _save_worker_receipts(bg_ctx.db, job)
                    aj.delivery_callback = completed
                elif job.runtime and getattr(aj, "receipt_ids", None):
                    await self.store.child_receipts(job.runtime.fence, aj.receipt_ids)
                st = str(getattr(aj, "status", "") or "").lower()
                info = {
                    "job_id": str(aj.job_id),
                    "status": st,
                    "raw_request": str(getattr(aj, "raw_request", "") or "")[:180],
                    "error": str(getattr(aj, "error", "") or "")[:180],
                    "delivered": bool(getattr(aj, "delivered", False)),
                }
                if job.art_delivery[cid] == "sent":
                    sent_arts.append(info)
                elif job.art_delivery[cid] == "failed":
                    failed_arts.append(info)
                else:
                    running_arts.append(info)

        # NEVER conflate merely spawned/running art jobs with already-sent chat messages!
        already_sent_something = bool(
            bg_ctx.sent_media_in_turn
            or bg_ctx.replied_in_turn
            or bg_ctx.sent_msg_ids_in_turn
            or sent_arts
        )
        sent_files_combined = list(bg_ctx.sent_files_log_in_turn) + [
            f"арт #{sa['job_id']} (доставлен)" for sa in sent_arts
        ]

        # Skip finishing turn ONLY when worker already delivered everything cleanly (no still-running
        # arts, no unreviewed deliverables, no unsent workspace files, no failed arts, no timeout).
        if (
            not txt
            and already_sent_something
            and not running_arts
            and not job.deliverables
            and not ws_files
            and not failed_arts
            and not timed_out and not job.error
        ):
            job.delivered = True
            job.sent_msg_ids = list(dict.fromkeys(job.sent_msg_ids + list(bg_ctx.sent_msg_ids_in_turn)))
            return

        if not txt and not ws_files and not running_arts and not failed_arts and not job.deliverables:
            if not timed_out and not job.error:
                return

        # Hand the completed work result + exact 4-state delivery inventory to Slavik's own finishing turn
        delivery_state: dict[str, Any] = {}
        if self.bot is not None and hasattr(self.bot, "finalize_completed_work"):
            try:
                voiced = await self.bot.finalize_completed_work(
                    chat_id=job.chat_id,
                    chat=chat,
                    work_kind="background_task",
                    sender_id=job.sender_id,
                    sender_name=job.sender_name,
                    trigger_text=str(bg_ctx.trigger_text or ""),
                    task=job.task,
                    work_result=txt,
                    thread_id=job.delivery_topic,
                    reply_to_id=job.delivery_reply or None,
                    already_sent_media=already_sent_something,
                    already_sent_files=sent_files_combined,
                    pending_art_jobs=running_arts,
                    failed_art_jobs=failed_arts,
                    workspace_files=ws_files,
                    executor=executor,
                    allow_delivery_tools=True,
                    delivery_state=delivery_state,
                    is_owner=bool(bg_ctx.is_owner),
                    deliverables=list(job.deliverables),
                    elapsed_sec=elapsed_sec,
                    steps_used=job.steps_used,
                    timed_out=timed_out,
                    worker_telemetry_note=worker_telemetry_note,
                    origin_reply=(dict(job.origin_reply) if job.origin_reply else None),
                )
                txt = (voiced or "").strip()
                if re.fullmatch(r"\W*SILENT\W*", txt, re.I):
                    txt = ""
            except Exception as exc:
                if running_arts:
                    txt = ""
                log.debug("bg_task %s finalize_completed_work fallback: %s", job.job_id, exc)

        if job.runtime:
            row = await self.store.get(job.job_id)
            if not row or row["state"] in ("cancelled", "paused", "uncertain"):
                raise asyncio.CancelledError()
            if row["requested_revision"] > row["applied_revision"]:
                await self.store.transition(job.runtime.fence, "running")
                raise Replan()
        extra_sent_ids = list(delivery_state.get("sent_msg_ids") or [])
        media_delivered_now = bool(delivery_state.get("sent_media"))
        if not txt:
            if already_sent_something or media_delivered_now:
                job.delivered = True
                job.sent_msg_ids = list(dict.fromkeys(job.sent_msg_ids + list(bg_ctx.sent_msg_ids_in_turn) + extra_sent_ids))
            return

        job.summary = txt[:500]
        if bg_ctx.sender is None or bg_ctx.client is None:
            job.delivered = already_sent_something or media_delivered_now
            return

        try:
            if job.runtime:
                job.runtime.final_text = True
            receipts = await bg_ctx.sender.send_burst(
                bg_ctx.client,
                job.chat_id,
                txt,
                reply_to=job.delivery_reply or None,
                thread_id=job.delivery_topic,
                burst_enabled=False,
                max_burst=1,
                chat_username=str(chat.get("username") or ""),
                auto_collapse=False,
                allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                valid_msg_ids=set(bg_ctx.verified_msg_ids) if bg_ctx.verified_msg_ids else None,
                return_receipts=True,
            )
        except Replan:
            raise
        except Exception as exc:
            if callable(getattr(bg_ctx, "on_write_forbidden", None)):
                try:
                    res_cb = bg_ctx.on_write_forbidden(exc)
                    if asyncio.iscoroutine(res_cb):
                        await res_cb
                except Exception:
                    pass
            raise
        finally:
            if job.runtime:
                job.runtime.final_text = False
        sent_ids: list[int] = []
        for rc in receipts or []:
            mid = int(rc.get("msg_id") or 0) if isinstance(rc, dict) else int(rc or 0)
            if mid > 0:
                sent_ids.append(mid)
                if self.bot is not None and hasattr(self.bot, "_save_bot_message"):
                    clean_t = rc.get("clean_text") or rc.get("text") or txt if isinstance(rc, dict) else txt
                    rep = rc.get("reply_to") if isinstance(rc, dict) else (job.delivery_reply or None)
                    try:
                        await self.bot._save_bot_message(
                            job.chat_id, mid, clean_t, rep, thread_id=job.delivery_topic
                        )
                    except Exception as exc:
                        log.debug("bg_task %s save_bot_message failed: %s", job.job_id, exc)
        job.sent_msg_ids = list(dict.fromkeys(job.sent_msg_ids + list(bg_ctx.sent_msg_ids_in_turn) + extra_sent_ids + sent_ids))
        job.delivered = bool(sent_ids or already_sent_something or media_delivered_now)
        flight.record(
            "bg_task.result",
            dict(status=job.status, steps=job.steps_used, tools=job.tools_run[:20], delivered=job.delivered),
            job=job.job_id,
            ok=job.delivered,
        )

    async def _deliver_failure_notice(self, src_ctx: Any, job: BackgroundTaskJob) -> None:
        if job.status in ("cancelled", "uncertain") or job.delivered:
            return
        chat = await self._check_chat_allowed(src_ctx, job)
        if chat is None or src_ctx.sender is None or src_ctx.client is None:
            return
        ctx = self._clone_context(src_ctx, job, chat)
        try:
            await self._deliver_result(ctx, job, "", timed_out=job.status == "timeout",
                worker_telemetry_note=json.dumps(dict(status=job.status, error_type=job.error.partition(":")[0],
                    steps=job.steps_used, tools=job.tools_run, sent_msg_ids=job.sent_msg_ids), ensure_ascii=False))
        except Replan:
            raise
        except Exception:
            log.exception("Failure finalization for %s", job.job_id)


async def execute_tool(ctx: Any, args: dict[str, Any]) -> str:
    mgr = getattr(ctx, "bg_tasks", None)
    controller = mgr.controller if mgr else OperationController(None)
    result = await controller.execute(ctx, args)
    return json.dumps(result, ensure_ascii=False)


async def _legacy_tool(ctx: Any, args: dict[str, Any]) -> str:
    """Tool entrypoint for `background_task`."""
    mgr: Optional[BackgroundTaskManager] = getattr(ctx, "bg_tasks", None)
    act = str(args.get("action") or "status").strip().lower()

    if act == "status":
        jobs = mgr.list_jobs(ctx.chat_id) if mgr is not None else []
        jid = str(args.get("job_id") or "").strip()
        if jid:
            jobs = [j for j in jobs if j["job_id"] == jid]
            for order in getattr(getattr(ctx, "art", None), "jobs", ()):
                if order.job_id == jid and order.chat_id == ctx.chat_id and (ctx.is_owner or order.user_id == ctx.sender_id):
                    jobs.append(order.to_dict())
        return json.dumps({"ok": True, "jobs": jobs}, ensure_ascii=False)

    if act == "note":
        if mgr is None:
            return json.dumps({"ok": False, "error": "Менеджер фоновых задач недоступен."}, ensure_ascii=False)
        jid = str(args.get("job_id") or "").strip()
        ntxt = str(args.get("note") or args.get("task") or "").strip()
        res = mgr.add_note(
            ctx.chat_id,
            jid,
            ntxt,
            actor_id=ctx.sender_id,
            actor_name=ctx.sender_name,
            is_owner=ctx.is_owner,
            art=getattr(ctx, "art", None),
            art_job_id=str(args.get("art_job_id") or "").strip(),
        )
        return json.dumps(res, ensure_ascii=False)

    if act == "cancel":
        jid = str(args.get("job_id") or "").strip()
        if mgr is not None and jid in mgr._jobs:
            res = mgr.cancel_job(ctx.chat_id, jid, actor_id=ctx.sender_id, is_owner=ctx.is_owner)
        elif hasattr(getattr(ctx, "art", None), "cancel_job"):
            res = await ctx.art.cancel_job(ctx.chat_id, jid, actor_id=ctx.sender_id, is_owner=ctx.is_owner)
        else:
            res = {"ok": False, "error": "Задание не найдено"}
        if res.get("ok") and res.get("status") == "cancelled":
            ctx.managed_own_work = True
        return json.dumps(res, ensure_ascii=False)

    if act == "start":
        if not getattr(ctx, "bg_tasks_enabled", False) or mgr is None:
            return json.dumps(
                {"ok": False, "error": "Фоновое делегирование доступно только в прямом живом ходе в чате."},
                ensure_ascii=False,
            )
        task = str(args.get("task") or "").strip()
        focus = str(args.get("focus") or "auto").strip().lower()
        deliverables = args.get("deliverables") if isinstance(args.get("deliverables"), list) else None
        res = mgr.spawn(ctx, task=task, focus=focus, deliverables=deliverables,
                        runtime_state_required=args.get("runtime_state_required") is True)
        if res.get("ok"):
            ctx.non_control_work_in_turn = True
        return json.dumps(res, ensure_ascii=False)

    return json.dumps({"ok": False, "error": f"Неизвестное действие background_task: {act}"}, ensure_ascii=False)

async def _save_worker_receipts(db, job):
    from .flight import save_receipts
    async with db._write_lock:
        try:
            await save_receipts(
                db.conn, job.chat_id, job.origin_turn_id, job.sent_msg_ids, [],
                requester_id=job.sender_id, operation_id=job.job_id, source_msg_id=job.msg_id,
                delivery_kind="background_task", target_thread=job.delivery_topic,
            )
            await db.conn.commit()
            from .memory_engine.outcome_window import notify_receipts
            await notify_receipts(db, job.chat_id, job.sent_msg_ids)
        except BaseException:
            await db.conn.rollback()
            raise
