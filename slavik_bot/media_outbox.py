"""Deferred media delivery (v11.9).

A finished render that missed its turn (the director ran out of time mid-render, or an operator finished
it by hand) is dropped into ``data/outbox/<id>.json``. The bot picks it up within ~30 s and sends it through
the SAME path as ``send_video`` from python_repl: preflight QA, Telegram preparation, MediaEgressGate.

Item fields: chat_id, path (relative to the chat sandbox workspace), owner_ws (bool: the ``_owner`` workspace),
reply_to (msg id), thread_id, caption. Results land in ``outbox/done`` or ``outbox/failed`` with the outcome.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from .telemetry import emit_event

log = logging.getLogger("slavik.outbox")

OUTBOX_TICK_SEC = 30.0
OUTBOX_MAX_AGE_SEC = 24 * 3600
OUTBOX_SENDING_STALE_SEC = 300.0
OUTBOX_MAX_ATTEMPTS = 3


def outbox_dir(bot: Any) -> Path:
    d = Path(bot.sandbox.root_dir).parent / "outbox"
    for sub in ("", "done", "failed"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    return d


def enqueue_media(root: Path, *, chat_id: int, path: str, owner_ws: bool, reply_to: int = 0,
                  thread_id: int = 0, caption: str = "") -> Path:
    """Write one outbox item atomically (tmp + rename) so the ticker never reads half a file."""
    root.mkdir(parents=True, exist_ok=True)
    item = {
        "chat_id": int(chat_id), "path": str(path), "owner_ws": bool(owner_ws), "reply_to": int(reply_to or 0),
        "thread_id": int(thread_id or 0), "caption": str(caption or "")[:1000], "created": time.time(),
    }
    name = f"{int(time.time())}_{uuid.uuid4().hex[:6]}"
    tmp = root / f".{name}.tmp"
    tmp.write_text(json.dumps(item, ensure_ascii=False), encoding="utf-8")
    dst = root / f"{name}.json"
    tmp.rename(dst)
    return dst


def _finish(f: Path, root: Path, item: dict[str, Any], ok: bool, result: Any) -> None:
    item["result"] = result if isinstance(result, (dict, list, str, int, float, bool)) else str(result)
    item["finished"] = time.time()
    (root / ("done" if ok else "failed") / f.name.replace(".sending", ".json")).write_text(
        json.dumps(item, ensure_ascii=False, default=str), encoding="utf-8")
    f.unlink(missing_ok=True)


async def _send_item(bot: Any, item: dict[str, Any]) -> dict[str, Any]:
    from .tools import ToolContext, ToolExecutor

    if hasattr(bot, "authorized") and not getattr(bot, "authorized", True):
        return {"ok": False, "retryable": True, "error": "bot not authorized yet"}
    cid = int(item["chat_id"])
    chat = await bot.db.get_chat(cid)
    if not chat or not chat.get("enabled"):
        return {"ok": False, "error": "chat disabled or unknown"}
    if not chat.get("allow_media", 1):
        return {"ok": False, "error": "media disabled in chat"}
    owner_ws = bool(item.get("owner_ws"))
    tctx = ToolContext(
        client=bot.client, db=bot.db, llm=bot.llm, memory=bot.memory, quotas=bot.quotas, sender=bot.sender,
        art=bot.art, fish=bot.fish, sandbox=bot.sandbox, settings=bot.settings, chat=chat, chat_id=cid,
        msg_id=int(item.get("reply_to") or 0), sender_id=int(bot.settings.owner_id or 0) if owner_ws else 0,
        sender_name="", sender_username="", is_dm=cid > 0, media_gate=bot.media_gate,
        thread_id=int(item.get("thread_id") or 0), turn_id=f"ob_{uuid.uuid4().hex[:8]}",
        trigger_kind="outbox", is_owner_verified=owner_ws,
    )
    ex = ToolExecutor(tctx)
    _rpc = "send_photo" if Path(str(item["path"])).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".bmp"} else "send_video"
    res = await asyncio.wait_for(
        ex._sandbox_rpc(_rpc, {"path": str(item["path"]), "caption": str(item.get("caption") or "")}),
        timeout=180.0,
    )
    return res if isinstance(res, dict) else {"ok": False, "error": str(res)[:300]}


def _recover_stale_sending(root: Path, now: float) -> None:
    """Requeue `.sending` items stranded by a crash/restart so finished renders are never silently lost."""
    for sf in sorted(root.glob("*.sending")):
        try:
            age = now - sf.stat().st_mtime
            if age >= OUTBOX_SENDING_STALE_SEC:
                sf.rename(sf.with_suffix(".json"))
                log.warning("outbox recovered stranded %s (age=%ds)", sf.name, int(age))
        except OSError:
            continue


async def deliver_outbox_once(bot: Any) -> list[dict[str, Any]]:
    root = outbox_dir(bot)
    now = time.time()
    _recover_stale_sending(root, now)
    out: list[dict[str, Any]] = []
    for f in sorted(root.glob("*.json")):
        sending = f.with_suffix(".sending")
        try:
            f.rename(sending)  # claim it: a second tick never sends the same item twice
        except OSError:
            continue
        try:
            item = json.loads(sending.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            _finish(sending, root, {"raw": f.name}, False, f"bad json: {e}")
            continue
        if not isinstance(item, dict):
            _finish(sending, root, {"raw": f.name}, False, f"bad json: expected object, got {type(item).__name__}")
            continue
        if time.time() - float(item.get("created") or 0) > OUTBOX_MAX_AGE_SEC:
            _finish(sending, root, item, False, "stale: older than 24h")
            continue
        transient = False
        try:
            res = await _send_item(bot, item)
            transient = bool(res.get("retryable"))
        except (asyncio.TimeoutError, ConnectionError, OSError) as e:
            transient = True
            res = {"ok": False, "retryable": True, "error": f"{type(e).__name__}: {str(e)[:240]}"}
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:240]}"}
        ok = bool(res.get("ok"))
        attempts = int(item.get("attempts") or 0) + 1
        item["attempts"] = attempts
        if not ok and transient and attempts < OUTBOX_MAX_ATTEMPTS:
            # Requeue atomically for the next tick instead of failing permanently on a transient outage
            item["last_error"] = str(res.get("error") or "")[:240]
            tmp_rq = root / f".rq_{f.stem}.tmp"
            try:
                tmp_rq.write_text(json.dumps(item, ensure_ascii=False, default=str), encoding="utf-8")
                tmp_rq.replace(f)
                sending.unlink(missing_ok=True)
            except OSError:
                _finish(sending, root, item, False, res)
            out.append({"item": item, "result": res, "requeued": True})
            continue
        _finish(sending, root, item, ok, res)
        emit_event("outbox_send", chat_id=int(item.get("chat_id") or 0), ok=ok,
                   data={"path": item.get("path"), "reply_to": item.get("reply_to"), "result": str(res)[:300]})
        log.info("outbox %s -> %s", item.get("path"), "sent" if ok else res.get("error"))
        out.append({"item": item, "result": res})
    return out


async def run_outbox_ticker(bot: Any) -> None:
    while True:
        try:
            await deliver_outbox_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("outbox tick failed")
        await asyncio.sleep(OUTBOX_TICK_SEC)
