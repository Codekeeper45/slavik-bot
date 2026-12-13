"""Short-lived, actor-scoped browser files. Only explicit exports reach a chat workspace."""
from __future__ import annotations

import asyncio
import hashlib
import mimetypes
import re
import time
from pathlib import Path
from struct import unpack
from urllib.parse import unquote, urlsplit

from ..media_gate import sniff_media_kind
from ..netguard import safe_get
from ._shared import MAX_FILE_BYTES, _safe_fname, safe_read_workspace, safe_write_workspace

TTL = 1800
POOL_BYTES = 250_000_000
_FILE = re.compile(r"([a-f0-9]{32})_([a-f0-9]{24})_([\w.\-]{1,80})")
_EXT = {"image/png": ".png", "image/jpeg": ".jpg", "video/mp4": ".mp4", "video/webm": ".webm"}


def _store(root, scope, name, raw):
    if not 0 < len(raw) <= MAX_FILE_BYTES:
        raise ValueError("Файл пуст или больше 25 МБ")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()
    artifact = digest[:24] + "_" + _safe_fname(name, "file.bin")
    target = root / (scope + "_" + artifact)
    total = len(raw)
    now = time.time()
    for path in sorted((p for p in root.iterdir() if _FILE.fullmatch(p.name) and p != target),
                       key=lambda p: p.stat().st_mtime, reverse=True):
        stat = path.stat()
        if now - stat.st_mtime > TTL or total + stat.st_size > POOL_BYTES:
            path.unlink(missing_ok=True)
        else:
            total += stat.st_size
    safe_write_workspace(target, raw, root=root)
    return artifact


def _read(root, scope, artifact):
    name = scope + "_" + str(artifact)
    match = _FILE.fullmatch(name)
    if not match or not (root / name).is_file() or time.time() - (root / name).stat().st_mtime > TTL:
        raise ValueError("Файл недоступен этому автору в этой теме или истёк. Получи заново.")
    data = safe_read_workspace(root / name, root=root, max_bytes=MAX_FILE_BYTES)
    if hashlib.sha256(data).hexdigest()[:24] != match[2]:
        raise ValueError("Файл изменился. Скачай заново.")
    return match[3], data


async def public_file(url):
    response = await safe_get(url, max_bytes=MAX_FILE_BYTES, timeout=40)
    response.raise_for_status()
    if response.truncated or response.status_code != 200:
        raise ValueError("Файл больше 25 МБ или получен частично")
    if response.content_type in ("text/html", "application/xhtml+xml"):
        raise ValueError("Получена HTML-страница. Открой её и выбери media, links или downloads.")
    name = Path(unquote(urlsplit(response.url).path)).name or "download"
    if not Path(name).suffix:
        name += mimetypes.guess_extension(response.content_type) or ".bin"
    return name, response.content


# The file pool belongs to the bot process. Never accept paths supplied by a page.
_lock = asyncio.Lock()


async def deliver(executor, user, args, name=None, raw=None):
    ctx = executor.ctx
    root = ctx.settings.db_path.parent / "browser_files"
    scope = user.removeprefix("sl-")
    async with _lock:
        if raw is None:
            artifact = args.get("artifact")
            name, raw = await asyncio.to_thread(_read, root, scope, artifact)
        else:
            _, mime = sniff_media_kind(raw)
            suffix = _EXT.get(mime) or mimetypes.guess_extension(mime) or Path(name).suffix
            name = _safe_fname(Path(name).stem[:60] + suffix[:14], "file.bin")
            artifact = await asyncio.to_thread(_store, root, scope, name, raw)
    kind, mime = sniff_media_kind(raw)
    result = dict(artifact=artifact, filename=name, bytes=len(raw), mime=mime or mimetypes.guess_type(name)[0],
                  sha256=hashlib.sha256(raw).hexdigest(), sent=False)
    if args.get("workspace") is True:
        ws = executor._ws_root()
        export = "web_" + artifact
        await asyncio.to_thread(safe_write_workspace, ws / export, raw, root=ws)
        await asyncio.to_thread(ctx.sandbox._enforce_workspace_quota, ws)
        if not (ws / export).exists():
            raise ValueError("Квота файлов исчерпана")
        result["path"] = "/workspace/" + export
    if args["action"] == "send" or args.get("send") is True:
        as_file = args.get("as_file") is True
        if mime == "image/png" and len(raw) >= 24:
            w, h = unpack(">II", raw[16:24])
            as_file = as_file or w+h > 10000 or max(w, h) > 20*min(w, h)
        method = "send_file"
        if not as_file and kind == "video":
            method = "send_video"
        elif not as_file and mime in ("image/jpeg", "image/png") and len(raw) <= 10_000_000:
            method = "send_photo"
        sent = await executor._sandbox_rpc(
            method, {"caption": str(args.get("caption") or "")[:900], "as_document": as_file},
            browser_file=(Path(name), raw),
        )
        mid = sent.get("sent_msg_id")
        if not sent.get("ok") or not mid:
            raise ValueError(f"Файл сохранён, artifact={artifact}. " + (sent.get("error") or "Доставка не подтверждена, проверь чат перед повтором."))
        result.update(sent=True, sent_msg_id=mid, target_topic=ctx.delivery_topic, kind=sent.get("kind", method))
    return result
