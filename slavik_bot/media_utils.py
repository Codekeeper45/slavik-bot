"""Max-quality Telegram visual media download & video frame extraction utilities.

Eliminates Telethon's `thumb=-1` micro-thumbnail (`PhotoStrippedSize`, often 40x30px)
trap across art refs, sticker creation, vision inspection, and gallery indexing.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("slavik.media_utils")

_STRIPPED_THUMB_TYPES = frozenset({"PhotoStrippedSize", "PhotoPathSize"})
_VIDEO_EXTS = frozenset({".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".gif"})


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


def is_animated_bytes(raw: bytes, filename: str = "", mime: str = "") -> bool:
    """True if raw bytes / filename / mime represent a video or GIF animation."""
    m = (mime or "").lower()
    if m.startswith("video/") or m == "image/gif":
        return True
    ext = Path(filename or "").suffix.lower()
    if ext in _VIDEO_EXTS:
        return True
    if not raw or len(raw) < 12:
        return False
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return True
    if raw[4:8] == b"ftyp":
        return True
    if raw[:4] == b"\x1a\x45\xdf\xa3":  # EBML (WebM / MKV)
        return True
    return False


def _load_sheet_font(size: int = 16) -> ImageFont.ImageFont:
    for p in (
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
    ):
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def _build_keyframes_contact_sheet(frames: list[tuple[str, Image.Image]]) -> bytes:
    """Arrange 1..3 labeled keyframes side-by-side into a crisp dark-framed JPEG contact sheet."""
    if not frames:
        return b""
    if len(frames) == 1:
        im = frames[0][1].convert("RGB")
        im.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=90, optimize=True)
        return buf.getvalue()

    pad = 12
    banner_h = 28
    max_panel_w = 540
    max_panel_h = 540
    resized: list[tuple[str, Image.Image]] = []
    for lbl, im in frames[:3]:
        rgb = im.convert("RGB")
        rgb.thumbnail((max_panel_w, max_panel_h), Image.Resampling.LANCZOS)
        resized.append((lbl, rgb))

    cell_w = max(im.width for _, im in resized)
    cell_h = max(im.height for _, im in resized)
    total_w = pad + len(resized) * (cell_w + pad)
    total_h = pad + banner_h + cell_h + pad
    sheet = Image.new("RGB", (total_w, total_h), (15, 23, 42))
    draw = ImageDraw.Draw(sheet)
    font = _load_sheet_font(15)

    for idx, (lbl, im) in enumerate(resized):
        x0 = pad + idx * (cell_w + pad)
        y0 = pad
        draw.rectangle([x0, y0, x0 + cell_w, y0 + banner_h - 2], fill=(30, 41, 59))
        draw.text((x0 + 8, y0 + 5), lbl[:44], fill=(226, 232, 240), font=font)
        ox = x0 + (cell_w - im.width) // 2
        oy = y0 + banner_h + (cell_h - im.height) // 2
        sheet.paste(im, (ox, oy))

    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=90, optimize=True)
    return buf.getvalue()


def format_video_meta_header(meta: dict[str, Any]) -> str:
    """Format compact technical metadata line for an analyzed video/GIF animation."""
    if not meta:
        return ""
    bits: list[str] = []
    w, h = int(meta.get("width") or 0), int(meta.get("height") or 0)
    if w > 0 and h > 0:
        bits.append(f"{w}x{h}")
    dur = float(meta.get("duration_sec") or 0.0)
    if dur > 0:
        bits.append(f"{dur:.1f}с")
    fps = float(meta.get("fps") or 0.0)
    if fps > 0:
        bits.append(f"{fps:.1f}fps")
    codec = str(meta.get("codec") or "").strip()
    if codec:
        bits.append(codec)
    sz = float(meta.get("size_kb") or 0.0)
    if sz > 0:
        bits.append(f"{int(round(sz))} КБ")
    if meta.get("has_audio") is False:
        bits.append("без звука (GIF/silent MP4)" if codec != "gif" else "GIF-анимация")
    elif meta.get("has_audio") is True:
        bits.append("со звуком")
    labels = meta.get("labels") or []
    fc = int(meta.get("frames_extracted") or len(labels))
    if fc > 1:
        bits.append(f"проанализировано {fc} кадра: {' / '.join(str(x) for x in labels)}")
    return "[Видео/GIF: " + ", ".join(bits) + "]" if bits else ""


def _parse_fps(rate_str: str) -> float:
    s = str(rate_str or "").strip()
    if not s or s == "0/0":
        return 0.0
    if "/" in s:
        try:
            num, den = s.split("/", 1)
            d = float(den)
            return float(num) / d if d > 0 else 0.0
        except Exception:
            return 0.0
    try:
        return float(s)
    except Exception:
        return 0.0


async def extract_video_keyframes_sheet(
    raw_bytes: bytes,
    *,
    filename: str = "",
    mime: str = "",
    max_frames: int = 3,
    timeout: float = 20.0,
) -> tuple[bytes, str, dict[str, Any]]:
    """Extract up to 3 keyframes (start / middle / end) + metadata from a GIF or video into one contact sheet."""
    if not raw_bytes or len(raw_bytes) < 64:
        return b"", "", {}

    size_kb = round(len(raw_bytes) / 1024.0, 1)

    # Fast pure-PIL path for animated GIFs (zero subprocess latency)
    if raw_bytes[:6] in (b"GIF87a", b"GIF89a"):
        def _extract_gif() -> tuple[bytes, dict[str, Any]]:
            with Image.open(io.BytesIO(raw_bytes)) as im:
                n_frames = max(1, int(getattr(im, "n_frames", 1) or 1))
                w, h = im.size
                if n_frames == 1:
                    rgb = im.convert("RGB")
                    buf = io.BytesIO()
                    rgb.save(buf, format="PNG")
                    return buf.getvalue(), {
                        "width": w, "height": h, "duration_sec": 0.0, "fps": 0.0,
                        "size_kb": size_kb, "has_audio": False, "codec": "gif",
                        "frames_extracted": 1, "total_frames": 1, "is_animated": False,
                        "labels": ["кадр 1/1"],
                    }
                if n_frames == 2:
                    picks = [0, 1]
                else:
                    picks = sorted({0, n_frames // 2, n_frames - 1})[:max_frames]
                # Estimate total duration without decoding hundreds of frames
                if n_frames <= 60:
                    dur_ms = 0
                    for fi in range(n_frames):
                        try:
                            im.seek(fi)
                            dur_ms += int(im.info.get("duration") or 100)
                        except Exception:
                            break
                else:
                    dur_ms = n_frames * int(im.info.get("duration") or 100)
                dur_s = round(dur_ms / 1000.0, 1)
                fps = round(n_frames / dur_s, 1) if dur_s > 0 else 0.0
                stage_names = ["начало", "середина", "финал"]
                labeled: list[tuple[str, Image.Image]] = []
                short_labels: list[str] = []
                for idx_p, fi in enumerate(picks):
                    im.seek(fi)
                    st = stage_names[idx_p] if len(picks) == 3 else f"#{fi + 1}"
                    short_labels.append(f"{st} (#{fi + 1}/{n_frames})")
                    labeled.append((f"КАДР {idx_p + 1}/{len(picks)} · {st} (#{fi + 1}/{n_frames})", im.convert("RGB").copy()))
                sheet = _build_keyframes_contact_sheet(labeled)
                return sheet, {
                    "width": w, "height": h, "duration_sec": dur_s, "fps": fps,
                    "size_kb": size_kb, "has_audio": False, "codec": "gif",
                    "frames_extracted": len(labeled), "total_frames": n_frames, "is_animated": True,
                    "labels": short_labels,
                }

        try:
            sheet_b, meta_g = await asyncio.to_thread(_extract_gif)
            if sheet_b:
                return sheet_b, ("image/jpeg" if meta_g.get("is_animated") else "image/png"), meta_g
        except Exception as e:
            log.debug("PIL GIF keyframe extraction failed: %s", e)

    # Video / silent MP4 / WebM path via ffprobe + parallel ffmpeg frame extraction
    with tempfile.TemporaryDirectory(prefix="slavik_kf_") as td:
        ext = Path(filename or "").suffix.lower()
        if ext not in _VIDEO_EXTS:
            ext = ".mp4"
        in_p = Path(td) / f"in{ext}"
        in_p.write_bytes(raw_bytes)

        meta: dict[str, Any] = {
            "width": 0, "height": 0, "duration_sec": 0.0, "fps": 0.0,
            "size_kb": size_kb, "has_audio": False, "codec": "",
            "frames_extracted": 0, "is_animated": True, "labels": [],
        }

        # 1. Probe metadata with ffprobe
        p_probe = None
        try:
            p_probe = await asyncio.create_subprocess_exec(
                "ffprobe", "-v", "quiet", "-print_format", "json",
                "-show_format", "-show_streams", str(in_p),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out_p, _ = await asyncio.wait_for(p_probe.communicate(), timeout=min(8.0, timeout))
            if p_probe.returncode == 0 and out_p:
                pdata = json.loads(out_p.decode("utf-8", errors="replace"))
                fmt = pdata.get("format") or {}
                if fmt.get("duration"):
                    try:
                        meta["duration_sec"] = round(float(fmt["duration"]), 1)
                    except Exception:
                        pass
                for st in (pdata.get("streams") or []):
                    ctype = st.get("codec_type")
                    if ctype == "audio":
                        meta["has_audio"] = True
                    elif ctype == "video" and not meta["width"]:
                        meta["width"] = int(st.get("width") or 0)
                        meta["height"] = int(st.get("height") or 0)
                        meta["codec"] = str(st.get("codec_name") or "")
                        meta["fps"] = round(_parse_fps(st.get("avg_frame_rate") or st.get("r_frame_rate") or ""), 1)
                        if not meta["duration_sec"] and st.get("duration"):
                            try:
                                meta["duration_sec"] = round(float(st["duration"]), 1)
                            except Exception:
                                pass
        except asyncio.CancelledError:
            if p_probe is not None and p_probe.returncode is None:
                p_probe.kill()
                await p_probe.wait()
            raise
        except Exception as e:
            if p_probe is not None and p_probe.returncode is None:
                p_probe.kill()
                await p_probe.wait()
            log.debug("ffprobe failed: %s", e)

        dur = float(meta["duration_sec"] or 0.0)
        if dur >= 0.45 and max_frames >= 3:
            timestamps = [
                round(max(0.05, dur * 0.08), 2),
                round(dur * 0.50, 2),
                round(max(0.1, dur * 0.92), 2),
            ]
        elif dur >= 0.15 and max_frames >= 2:
            timestamps = [0.0, round(dur * 0.80, 2)]
        else:
            timestamps = [0.0]

        async def _grab(idx_f: int, ts_s: float) -> Optional[tuple[int, float, bytes]]:
            out_f = Path(td) / f"f_{idx_f}.png"
            for cand_ts in (ts_s, max(0.0, ts_s - 0.3), 0.0):
                out_f.unlink(missing_ok=True)
                cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
                if cand_ts > 0:
                    cmd += ["-ss", f"{cand_ts:.2f}"]
                cmd += ["-i", str(in_p), "-frames:v", "1", "-f", "image2", str(out_f)]
                proc = None
                try:
                    proc = await asyncio.create_subprocess_exec(
                        *cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    await asyncio.wait_for(proc.communicate(), timeout=min(12.0, timeout))
                    if proc.returncode == 0 and out_f.exists() and out_f.stat().st_size > 100:
                        return idx_f, cand_ts, out_f.read_bytes()
                except asyncio.CancelledError:
                    if proc is not None and proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                    raise
                except Exception as e:
                    if proc is not None and proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                    log.debug("ffmpeg keyframe %d failed: %s", idx_f, e)
                if cand_ts == 0.0:
                    break
            return None

        grabbed = await asyncio.gather(*[_grab(i, t) for i, t in enumerate(timestamps)])
        valid = sorted([g for g in grabbed if g is not None], key=lambda x: x[0])
        if not valid:
            return b"", "", meta

        def _assemble() -> tuple[bytes, list[str]]:
            imgs: list[tuple[str, Image.Image]] = []
            short_lbls: list[str] = []
            stage_names = ["начало", "середина", "финал"]
            try:
                for pos, (_, t_real, bts) in enumerate(valid):
                    im = Image.open(io.BytesIO(bts)).convert("RGB")
                    if not meta["width"]:
                        meta["width"], meta["height"] = im.size
                    st = stage_names[pos] if len(valid) == 3 else f"кадр {pos + 1}"
                    short_lbls.append(f"{t_real:.1f}с")
                    imgs.append((f"КАДР {pos + 1}/{len(valid)} · {st} ({t_real:.1f}с)", im))
                return _build_keyframes_contact_sheet(imgs), short_lbls
            finally:
                for _, im in imgs:
                    try:
                        im.close()
                    except Exception:
                        pass

        sheet_bytes, short_lbls = await asyncio.to_thread(_assemble)
        meta["frames_extracted"] = len(valid)
        meta["labels"] = short_lbls
        if sheet_bytes:
            return sheet_bytes, "image/jpeg", meta
    return b"", "", meta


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


async def unwrap_story_media(client: Any, msg: Any) -> Any:
    """A forwarded/shared Telegram story arrives as MessageMediaStory, usually WITHOUT the story itself: fetch the
    story by id and put its real photo/video in place, so every downloader sees ordinary media (06.12, Чатик #14871)."""
    media = getattr(msg, "media", None)
    if media is None or type(media).__name__ != "MessageMediaStory":
        return msg
    story = getattr(media, "story", None)
    if story is None or getattr(story, "media", None) is None:
        try:
            from telethon.tl.functions.stories import GetStoriesByIDRequest

            peer = await client.get_input_entity(media.peer)
            res = await client(GetStoriesByIDRequest(peer=peer, id=[int(media.id)]))
            story = next((st for st in (getattr(res, "stories", None) or []) if getattr(st, "media", None) is not None), None)
        except Exception as e:
            log.debug("story fetch failed: %s", e)
            story = None
    if story is not None and getattr(story, "media", None) is not None:
        try:
            msg.media = story.media
        except Exception:
            pass
    return msg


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
    msg = await unwrap_story_media(client, msg)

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


def album_photo_bytes(raw: bytes, max_side: int = 2560) -> bytes:
    """Re-encode any still image as a Telegram-safe album photo: RGB JPEG, longest side <= 2560, sides ratio <= 20.
    WEBP/PNG with alpha, CMYK, huge or odd-sized files are what made web albums fail with «media object is invalid»."""
    with Image.open(io.BytesIO(raw)) as im:
        im.seek(0)
        if im.mode in ("RGBA", "LA", "P"):
            rgba = im.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[-1])
            out = bg
        else:
            out = im.convert("RGB")
        w, h = out.size
        if max(w, h) > max_side:
            k = max_side / float(max(w, h))
            out = out.resize((max(1, int(w * k)), max(1, int(h * k))), Image.LANCZOS)
            w, h = out.size
        if max(w, h) > 20 * max(1, min(w, h)):
            side = max(w, h) // 20 + 1
            canvas = Image.new("RGB", (max(w, side), max(h, side)), (255, 255, 255))
            canvas.paste(out, ((canvas.width - w) // 2, (canvas.height - h) // 2))
            out = canvas
        buf = io.BytesIO()
        out.save(buf, "JPEG", quality=92, optimize=True)
        return buf.getvalue()
