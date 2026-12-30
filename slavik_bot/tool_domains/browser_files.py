"""Short-lived, actor-scoped browser files. Only explicit exports reach a chat workspace."""
from __future__ import annotations

import asyncio
import hashlib
import json
import mimetypes
import re
import time
from pathlib import Path
from struct import unpack
from urllib.parse import unquote, urlsplit

from ..media_gate import sniff_media_kind
from ..netguard import safe_get
from ..project_artifacts import ProjectTarget, registry_for, stage_bytes
from ._shared import MAX_FILE_BYTES, _safe_fname, safe_read_workspace, safe_write_workspace

TTL = 1800
POOL_BYTES = 250_000_000
_FILE = re.compile(r"([a-f0-9]{32})_([a-f0-9]{24})_([\w.\-]{1,80})")
_EXT = {"image/heic": ".heic", "image/avif": ".avif", "image/bmp": ".bmp",
        "image/png": ".png", "image/jpeg": ".jpg", "video/mp4": ".mp4", "video/webm": ".webm"}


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


class HtmlResponse(ValueError):
    pass


async def public_file(url):
    response = await safe_get(url, max_bytes=MAX_FILE_BYTES, timeout=40)
    response.raise_for_status()
    if response.truncated or response.status_code != 200:
        raise ValueError("Файл больше 25 МБ или получен частично")
    if response.content_type in ("text/html", "application/xhtml+xml"):
        raise HtmlResponse("Получена HTML-страница")
    name = Path(unquote(urlsplit(response.url).path)).name or "download"
    if not Path(name).suffix:
        name += mimetypes.guess_extension(response.content_type) or ".bin"
    return name, response.content


# The file pool belongs to the bot process. Never accept paths supplied by a page.
_lock = asyncio.Lock()


def _root(ctx):
    target = getattr(ctx, "output_target", None)
    if isinstance(target, ProjectTarget):
        return target.artifacts_dir.parent / "browser_files"
    return ctx.settings.db_path.parent / "browser_files"


async def read_artifact(ctx, artifact):
    """Resolve the same sender, topic and chat scope used by browser.run."""
    from . import browser
    if not getattr(ctx, "browser_enabled", False) or not browser.available():
        raise ValueError("Браузер недоступен")
    prefix, _, key = browser.ACCESS.read_text().strip().partition("=")
    if prefix != "CAMOFOX_ACCESS_KEY" or not key:
        raise ValueError("Браузер не настроен")
    scope = browser._scope(ctx, key).removeprefix("sl-")
    async with _lock:
        return await asyncio.to_thread(_read, _root(ctx), scope, artifact)


async def read_manifest(ctx, user, manifest_id):
    if not str(manifest_id).endswith("_manifest.json"):
        raise ValueError("Неверный manifest_id")
    async with _lock:
        _, data = await asyncio.to_thread(_read, _root(ctx),
                                         user.removeprefix("sl-"), manifest_id)
    return {**json.loads(data), "manifest_id": manifest_id}


def _export(ws, artifact, data, enforce_quota):
    path = ws / ("web_" + artifact)
    safe_write_workspace(path, data, root=ws)
    enforce_quota(ws)
    if not path.is_file():
        raise ValueError("Квота файлов исчерпана")
    return "/workspace/" + path.name


async def save_manifest(executor, user, rows, workspace):
    """Reconcile evictions before publishing the ordered snapshot."""
    ctx = executor.ctx
    root = _root(ctx)
    scope = user.removeprefix("sl-")
    project = isinstance(getattr(ctx, "output_target", None), ProjectTarget)
    ws = executor._ws_root() if not project and workspace and any(row.get("path") for row in rows) else None
    async with _lock:
        def save():
            # Writing the manifest can itself evict an older file. Recompute on eviction.
            while True:
                failed = sum("error" in row for row in rows)
                payload = {"status": "partial" if failed else "completed", "saved": len(rows) - failed,
                           "failed": failed, "items": rows}
                data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
                manifest_id = _store(root, scope, "manifest.json", data)
                if ws is not None:
                    try:
                        payload["manifest_path"] = _export(ws, manifest_id, data, ctx.sandbox._enforce_workspace_quota)
                    except (OSError, ValueError) as exc:
                        payload["manifest_error"] = type(exc).__name__
                changed = False
                for row in rows:
                    if row.get("artifact") and not (root / (scope + "_" + row["artifact"])).is_file():
                        row.pop("artifact")
                        changed = True
                        if not row.get("path"):
                            row["error"] = "Файл вытеснен из пула"
                    if not project and row.get("path") and not (ws / Path(row["path"]).name).is_file():
                        row.pop("path")
                        row["error"] = "Квота /workspace"
                        changed = True
                if not changed:
                    return {**payload, "manifest_id": manifest_id}
        if project:
            registry = registry_for(ctx)
            payload = await registry.run(save)
            if workspace:
                manifest = payload["manifest_id"]
                _, data = _read(root, scope, manifest)
                result = await stage_bytes(ctx, data, "browser", ".json", filename=manifest)
                payload.update(manifest_path=result["path"])
            return payload
        return await asyncio.to_thread(save)


async def deliver(executor, user, args, name=None, raw=None):
    ctx = executor.ctx
    root = _root(ctx)
    scope = user.removeprefix("sl-")
    async with _lock:
        if raw is None:
            artifact = args.get("artifact")
            name, raw = await asyncio.to_thread(_read, root, scope, artifact)
        else:
            _, mime = sniff_media_kind(raw)
            suffix = _EXT.get(mime) or mimetypes.guess_extension(mime) or Path(name).suffix
            name = _safe_fname(Path(name).stem[:60] + suffix[:14], "file.bin")
            if isinstance(getattr(ctx, "output_target", None), ProjectTarget):
                artifact = await registry_for(ctx).run(_store, root, scope, name, raw)
            else:
                artifact = await asyncio.to_thread(_store, root, scope, name, raw)
    kind, mime = sniff_media_kind(raw)
    result = dict(artifact=artifact, filename=name, bytes=len(raw), mime=mime or mimetypes.guess_type(name)[0],
                  sha256=hashlib.sha256(raw).hexdigest(), sent=False)
    from ..reverse_image_search import probe_image_size
    dimensions = await asyncio.to_thread(probe_image_size, raw)
    if dimensions is None and mime == "image/png" and len(raw) >= 24 and raw[12:16] == b"IHDR":
        dimensions = unpack(">II", raw[16:24])
    if dimensions or kind == "image":
        result["width"], result["height"] = dimensions or (None, None)
    if isinstance(getattr(ctx, "output_target", None), ProjectTarget):
        result.update(await stage_bytes(ctx, raw, "browser", Path(name).suffix, filename=artifact,
                                        mime=result["mime"], source_refs=[artifact]))
        return result
    if args.get("workspace") is True:
        if not bool(ctx.chat.get("allow_sandbox", 1)) or (bool(ctx.chat.get("sandbox_owner_only", 0)) and not getattr(ctx, "is_owner", False)):
            raise PermissionError("Экспорт в /workspace (песочница) в этом чате запрещён настройками.")
        ws = executor._ws_root()
        result["path"] = await asyncio.to_thread(_export, ws, artifact, raw, ctx.sandbox._enforce_workspace_quota)
    if args.get("action") == "send" or args.get("send") is True:
        as_file = args.get("as_file") is True
        send_name, send_raw, send_mime = name, raw, mime
        if not as_file and send_mime in ("image/webp", "image/avif", "image/heic", "image/bmp"):
            # Convert only the Telegram photo copy. The artifact retains the original bytes.
            try:
                import io as _io
                from PIL import Image as _PilImg, ImageOps as _PilOps

                def _to_photo(raw_w: bytes) -> tuple[bytes, str, str]:
                    if send_mime == "image/heic":
                        # Pillow has native AVIF support but needs a decoder for HEVC.
                        import subprocess
                        raw_w = subprocess.run(
                            ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "pipe",
                             "-f", "mov", "-i", "pipe:0", "-frames:v", "1", "-vf",
                             "scale='min(2560,iw)':'min(2560,ih)':force_original_aspect_ratio=decrease:flags=lanczos",
                             "-f", "image2pipe", "-vcodec", "png", "pipe:1"],
                            input=raw_w, capture_output=True, timeout=15, check=True,
                        ).stdout
                    with _PilImg.open(_io.BytesIO(raw_w)) as im_w:
                        im_w.seek(0)
                        im_c = _PilOps.exif_transpose(im_w)
                        if max(im_c.size) > 2560:
                            im_c.thumbnail((2560, 2560), _PilImg.Resampling.LANCZOS)
                        buf_w = _io.BytesIO()
                        im_c.save(buf_w, format="PNG", optimize=True)
                        if buf_w.tell() <= 9_500_000:
                            return buf_w.getvalue(), "image/png", ".png"
                        buf_j = _io.BytesIO()
                        if im_c.mode in ("RGBA", "LA", "P"):
                            rgba_w = im_c.convert("RGBA")
                            bg_w = _PilImg.new("RGB", rgba_w.size, (255, 255, 255))
                            bg_w.paste(rgba_w, mask=rgba_w.split()[-1])
                            rgb_w = bg_w
                        else:
                            rgb_w = im_c.convert("RGB")
                        rgb_w.save(buf_j, format="JPEG", quality=92, optimize=True)
                        return buf_j.getvalue(), "image/jpeg", ".jpg"

                conv_raw, conv_mime, conv_ext = await asyncio.to_thread(_to_photo, raw)
                send_raw, send_mime = conv_raw, conv_mime
                send_name = f"{Path(name).stem[:60]}{conv_ext}"
            except Exception as exc:
                if send_mime in ("image/heic", "image/avif"):
                    raise ValueError(f"Не удалось преобразовать {mime} для фото, оригинал сохранён: {artifact}") from exc
        if send_mime == "image/png" and len(send_raw) >= 24:
            w, h = unpack(">II", send_raw[16:24])
            as_file = as_file or w+h > 10000 or max(w, h) > 20*min(w, h)
        method = "send_file"
        if not as_file and kind == "video":
            method = "send_video"
        elif not as_file and send_mime in ("image/jpeg", "image/png") and len(send_raw) <= 10_000_000:
            method = "send_photo"
        sent = await executor._sandbox_rpc(
            method, {"caption": str(args.get("caption") or "")[:900], "as_document": as_file},
            browser_file=(Path(send_name), send_raw),
        )
        mid = sent.get("sent_msg_id")
        if not sent.get("ok") or not mid:
            raise ValueError(f"Файл сохранён, artifact={artifact}. " + (sent.get("error") or "Доставка не подтверждена, проверь чат перед повтором."))
        result.update(sent=True, sent_msg_id=mid, target_topic=ctx.delivery_topic, kind=sent.get("kind", method))
    return result
