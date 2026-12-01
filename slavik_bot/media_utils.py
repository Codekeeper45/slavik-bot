"""Max-quality Telegram visual media download & video frame extraction utilities.

Eliminates Telethon's `thumb=-1` micro-thumbnail (`PhotoStrippedSize`, often 40x30px)
trap across art refs, sticker creation, vision inspection, and gallery indexing.
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger("slavik.media_utils")

_STRIPPED_THUMB_TYPES = frozenset({"PhotoStrippedSize", "PhotoPathSize"})


def sniff_image_mime(raw: bytes) -> str:
    """Sniff actual image MIME from magic bytes (returns '' if not a static raster image)."""
    if not raw or len(raw) < 12:
        return ""
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def msg_mime_and_size(msg: Any) -> tuple[str, int]:
    """Safely read lowercase MIME type and byte size from a Telethon Message."""
    fobj = getattr(msg, "file", None)
    mime = (getattr(fobj, "mime_type", None) or "").lower()
    size = int(getattr(fobj, "size", None) or 0)
    if not mime or not size:
        doc = getattr(msg, "document", None)
        if doc is None:
            med = getattr(msg, "media", None)
            doc = getattr(med, "document", None)
        if doc is not None:
            if not mime:
                mime = (getattr(doc, "mime_type", None) or "").lower()
            if not size:
                size = int(getattr(doc, "size", None) or 0)
    return mime, size


def is_animated_video_msg(msg: Any) -> bool:
    """True for Telegram GIFs, videos, round video notes, and animated WebM video stickers."""
    if not msg:
        return False
    if getattr(msg, "gif", None) or getattr(msg, "video", None) or getattr(msg, "video_note", None):
        return True
    mime, _ = msg_mime_and_size(msg)
    return mime.startswith("video/") or mime == "image/gif"


def pick_best_thumb(msg: Any) -> Any:
    """Pick the highest-resolution real thumbnail object on a Telethon document/photo.

    Explicitly avoids `PhotoStrippedSize` / `PhotoPathSize` (40x30px blurred previews)
    whenever ANY real `PhotoSize` / `PhotoCachedSize` / `PhotoSizeProgressive` exists.
    Returns a Telethon thumb object (or `None` if no thumbs exist).
    """
    doc = getattr(msg, "document", None)
    if doc is None:
        med = getattr(msg, "media", None)
        doc = getattr(med, "document", None)
    thumbs = list(getattr(doc, "thumbs", None) or [])
    if not thumbs:
        photo = getattr(msg, "photo", None)
        if photo is None:
            med = getattr(msg, "media", None)
            photo = getattr(med, "photo", None)
        thumbs = list(getattr(photo, "sizes", None) or [])
    if not thumbs:
        return None

    real_thumbs = [t for t in thumbs if type(t).__name__ not in _STRIPPED_THUMB_TYPES]
    pool = real_thumbs if real_thumbs else thumbs

    def _score(t: Any) -> tuple[int, int]:
        w = int(getattr(t, "w", 0) or 0)
        h = int(getattr(t, "h", 0) or 0)
        area = w * h
        sz = getattr(t, "size", 0) or 0
        if not sz:
            sizes = getattr(t, "sizes", None)
            if isinstance(sizes, (list, tuple)) and sizes:
                sz = int(max(sizes))
            else:
                b = getattr(t, "bytes", None)
                sz = len(b) if isinstance(b, (bytes, bytearray)) else 0
        return (area, int(sz))

    return max(pool, key=_score)


async def extract_fullres_video_frame(raw_video: bytes, *, timeout: float = 15.0) -> bytes:
    """Extract a crisp full-resolution PNG frame from video/GIF/WebM bytes via ffmpeg."""
    if not raw_video or len(raw_video) < 64:
        return b""
    with tempfile.TemporaryDirectory(prefix="slavik_frame_") as td:
        in_p = Path(td) / "in.bin"
        out_p = Path(td) / "frame.png"
        in_p.write_bytes(raw_video)
        for ss in ("0.15", "0"):
            out_p.unlink(missing_ok=True)
            cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
            if ss != "0":
                cmd += ["-ss", ss]
            cmd += ["-i", str(in_p), "-frames:v", "1", "-f", "image2", str(out_p)]
            proc = None
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(proc.communicate(), timeout=timeout)
                if proc.returncode == 0 and out_p.exists() and out_p.stat().st_size > 100:
                    return out_p.read_bytes()
            except asyncio.CancelledError:
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                raise
            except Exception as e:
                if proc is not None and proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                log.debug("extract_fullres_video_frame ss=%s failed: %s", ss, e)
    return b""


async def download_best_visual(
    client: Any,
    msg: Any,
    *,
    max_bytes: int = 16_000_000,
    allow_video_frame: bool = True,
    preloaded_video: Optional[bytes] = None,
) -> tuple[bytes, str]:
    """Download a Telegram message's visual content in MAXIMUM available quality.

    Returns `(image_bytes, mime_type)` where `image_bytes` is a raster image (JPEG/PNG/WEBP).
    1. Static photo or static image document -> ALWAYS full original file (no thumb!).
    2. Video / GIF / round circle / WebM video-sticker (<= max_bytes) ->
       full clip downloaded (or `preloaded_video` reused) + crisp full-res PNG frame via ffmpeg!
    3. Large video (> max_bytes) or TGS sticker or ffmpeg failure ->
       largest real non-stripped `PhotoSize` via `pick_best_thumb(msg)`.
    """
    if not msg:
        return b"", ""

    mime, size = msg_mime_and_size(msg)

    # 1. Static photo or static image document (JPEG / PNG / WEBP) -> FULL original quality
    is_static_image = bool(getattr(msg, "photo", None)) or (
        mime.startswith("image/") and mime != "image/gif"
    )
    if is_static_image:
        if not size or size <= max_bytes:
            try:
                raw = await client.download_media(msg, file=bytes)
                if raw:
                    sn = sniff_image_mime(raw) or mime or "image/jpeg"
                    return raw, sn
            except Exception as e:
                log.debug("download_best_visual static full download failed: %s", e)

    # 2. Animated video / GIF / video_note / video-sticker -> full-res ffmpeg PNG frame
    if allow_video_frame and (preloaded_video is not None or is_animated_video_msg(msg)):
        vraw = preloaded_video
        if vraw is None and (not size or size <= max_bytes):
            try:
                vraw = await client.download_media(msg, file=bytes)
            except Exception as e:
                log.debug("download_best_visual video download failed: %s", e)
                vraw = None
        if vraw:
            sn_direct = sniff_image_mime(vraw)
            if sn_direct and sn_direct != "image/gif":
                return vraw, sn_direct
            frame = await extract_fullres_video_frame(vraw)
            if frame:
                return frame, "image/png"

    # 3. Fallback (TGS animated vector sticker, >max_bytes video, or non-video doc):
    #    Choose the highest-resolution REAL thumbnail (never PhotoStrippedSize when avoidable!)
    best_thumb = pick_best_thumb(msg)
    try:
        if best_thumb is not None:
            raw = await client.download_media(msg, file=bytes, thumb=best_thumb)
        else:
            if not size or size <= max_bytes:
                raw = await client.download_media(msg, file=bytes)
                if raw and not sniff_image_mime(raw):
                    raw = await client.download_media(msg, file=bytes, thumb=-1)
            else:
                raw = await client.download_media(msg, file=bytes, thumb=-1)
        if raw:
            sn = sniff_image_mime(raw)
            if sn and sn != "image/gif":
                return raw, sn
            if is_animated_video_msg(msg):
                frame = await extract_fullres_video_frame(raw)
                if frame:
                    return frame, "image/png"
            return raw, (sn or "image/jpeg")
    except Exception as e:
        log.debug("download_best_visual thumb fallback failed: %s", e)

    return b"", ""
