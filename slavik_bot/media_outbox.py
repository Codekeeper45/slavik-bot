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

    cid = int(item["chat_id"])
    chat = await bot.db.get_chat(cid)
    if not chat or not chat.get("enabled"):
        return {"ok": False, "error": "chat disabled or unknown"}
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
    res = await asyncio.wait_for(
        ex._sandbox_rpc("send_video", {"path": str(item["path"]), "caption": str(item.get("caption") or "")}),
        timeout=180.0,
    )
    return res if isinstance(res, dict) else {"ok": False, "error": str(res)[:300]}


async def deliver_outbox_once(bot: Any) -> list[dict[str, Any]]:
    root = outbox_dir(bot)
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
        if time.time() - float(item.get("created") or 0) > OUTBOX_MAX_AGE_SEC:
            _finish(sending, root, item, False, "stale: older than 24h")
            continue
        try:
            res = await _send_item(bot, item)
        except Exception as e:  # noqa: BLE001
            res = {"ok": False, "error": f"{type(e).__name__}: {str(e)[:240]}"}
        ok = bool(res.get("ok"))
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
