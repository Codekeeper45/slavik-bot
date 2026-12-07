"""Smart Video / Round Video Note ('кружок') -> Subtitled GIF & Telegram WEBM Video Sticker Engine.
Uses Pillow for crisp Cyrillic word-wrapped outlined subtitles (zero ffmpeg drawtext escaping issues)
and host ffmpeg (`libvpx-vp9` / `palettegen`) for Telegram-compliant video stickers (<=512px, <=3s, <=256KB)
and optimized GIF memes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import tempfile
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("slavik.video_meme")

TELEGRAM_VIDEO_STICKER_MAX_BYTES = 256 * 1024  # 262,144 bytes hard Telegram limit
TELEGRAM_VIDEO_STICKER_SAFE_BYTES = 248 * 1024
TELEGRAM_VIDEO_STICKER_MAX_SEC = 2.95  # Telegram hard cap is 3.0s
MAX_GIF_BYTES = 6 * 1024 * 1024

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/montserrat/MontserratAlternates-ExtraBold.ttf",
    "/usr/share/fonts/truetype/paratype/PTC75F.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/local/lib/python3.12/site-packages/matplotlib/mpl-data/fonts/ttf/DejaVuSans-Bold.ttf",
)
_TRANSCRIPT_PREFIX_RE = re.compile(r"^расшифровка\s*(?:\([^)]*\))?\s*:\s*", re.I)


def find_bold_cyrillic_font() -> Optional[str]:
    for fp in _FONT_CANDIDATES:
        if Path(fp).is_file():
            return fp
    return None


def clean_subtitle_text(raw: str, *, max_chars: int = 110) -> str:
    """Clean speech transcript or caption for crisp meme subtitles."""
    s = _TRANSCRIPT_PREFIX_RE.sub("", str(raw or "").strip())
    s = re.sub(r"[\r\n\t]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip(" \"'«»")
    if not s or s.lower() in ("none", "нет", "без текста", "-"):
        return ""
    if len(s) > max_chars:
        cut = s[:max_chars].rsplit(" ", 1)[0].strip()
        s = (cut if len(cut) >= max_chars // 2 else s[:max_chars]).rstrip(" ,.;:-") + "…"
    return s


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    fp = find_bold_cyrillic_font()
    if fp:
        try:
            return ImageFont.truetype(fp, size)
        except Exception:
            pass
    return ImageFont.load_default()


def _wrap_lines(draw: ImageDraw.ImageDraw, text: str, font: Any, max_width: int, stroke_width: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        cand = f"{cur} {w}"
        bb = draw.textbbox((0, 0), cand, font=font, stroke_width=stroke_width)
        if (bb[2] - bb[0]) <= max_width:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    # Hard split any single giant unspaced word
    final_lines: list[str] = []
    for ln in lines:
        bb = draw.textbbox((0, 0), ln, font=font, stroke_width=stroke_width)
        if (bb[2] - bb[0]) <= max_width or len(ln) <= 8:
            final_lines.append(ln)
        else:
            mid = len(ln) // 2
            final_lines.append(ln[:mid])
            final_lines.append(ln[mid:])
    return final_lines


def render_subtitle_overlay_png(
    width: int,
    height: int,
    *,
    bottom_text: str = "",
    top_text: str = "",
    circle_safe: bool = False,
) -> bytes:
    """Render crisp bold Cyrillic meme subtitles on a transparent RGBA PNG of exact (width, height)."""
    w = max(64, int(width))
    h = max(64, int(height))
    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    max_text_w = int(w * (0.86 if circle_safe else 0.92))

    def _draw_block(text: str, is_top: bool) -> None:
        clean = clean_subtitle_text(text, max_chars=120)
        if not clean:
            return
        max_fs = max(18, min(40, int(w / 10.5)))
        min_fs = max(14, int(w / 24))
        chosen_font = _load_font(max_fs)
        chosen_sw = max(3, max_fs // 8)
        chosen_lines = [clean]
        for fs in range(max_fs, min_fs - 1, -2):
            f = _load_font(fs)
            sw = max(2, fs // 8)
            lns = _wrap_lines(draw, clean, f, max_text_w, sw)
            chosen_font, chosen_sw, chosen_lines = f, sw, lns
            if len(lns) <= 3:
                break
        if len(chosen_lines) > 3:
            chosen_lines = chosen_lines[:3]
            chosen_lines[-1] = chosen_lines[-1].rstrip(" .…") + "…"

        line_metrics: list[tuple[str, int, int]] = []
        total_h = 0
        max_lw = 0
        line_gap = max(4, int(chosen_sw * 1.4))
        for ln in chosen_lines:
            bb = draw.textbbox((0, 0), ln, font=chosen_font, stroke_width=chosen_sw)
            lw = bb[2] - bb[0]
            lh = bb[3] - bb[1]
            line_metrics.append((ln, lw, lh))
            total_h += lh + line_gap
            max_lw = max(max_lw, lw)
        total_h = max(1, total_h - line_gap)

        pad_x = max(10, w // 32)
        pad_y = max(6, h // 56)
        margin_edge = int(h * (0.075 if circle_safe else 0.045))
        if is_top:
            box_y0 = margin_edge
        else:
            box_y0 = max(margin_edge, h - total_h - 2 * pad_y - margin_edge)
        box_x0 = max(6, (w - max_lw) // 2 - pad_x)
        box_x1 = min(w - 6, box_x0 + max_lw + 2 * pad_x)
        box_y1 = min(h - 6, box_y0 + total_h + 2 * pad_y)
        draw.rounded_rectangle(
            (box_x0, box_y0, box_x1, box_y1),
            radius=max(10, pad_y * 2),
            fill=(10, 12, 18, 155),
        )
        cy = box_y0 + pad_y
        for ln, lw, lh in line_metrics:
            tx = max(8, (w - lw) // 2)
            draw.text(
                (tx, cy),
                ln,
                font=chosen_font,
                fill=(255, 255, 255, 255),
                stroke_width=chosen_sw,
                stroke_fill=(0, 0, 0, 255),
            )
            cy += lh + line_gap

    if top_text:
        _draw_block(top_text, is_top=True)
    if bottom_text:
        _draw_block(bottom_text, is_top=False)

    import io
    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def render_circle_mask_png(size: int = 512) -> bytes:
    """Render an antialiased circular grayscale alpha mask for Telegram round video stickers."""
    # Draw at 2x resolution then downsample with LANCZOS for smooth edges
    hi = size * 2
    mask_hi = Image.new("L", (hi, hi), 0)
    dr = ImageDraw.Draw(mask_hi)
    margin = 8
    dr.ellipse((margin, margin, hi - margin - 1, hi - margin - 1), fill=255)
    mask = mask_hi.resize((size, size), Image.Resampling.LANCZOS)
    import io
    buf = io.BytesIO()
    mask.save(buf, format="PNG")
    return buf.getvalue()


def _compute_scaled_dims(src_w: int, src_h: int, *, target_max: int = 512, force_square: bool = False) -> tuple[int, int]:
    if force_square:
        return target_max, target_max
    sw = max(2, int(src_w or target_max))
    sh = max(2, int(src_h or target_max))
    if sw >= sh:
        ow = target_max
        oh = max(2, int(round(sh * (target_max / float(sw)))))
    else:
        oh = target_max
        ow = max(2, int(round(sw * (target_max / float(sh)))))
    # Ensure even dimensions for VP9/YUV encoders (keeping dominant side == target_max)
    ow = min(target_max, max(2, (ow // 2) * 2))
    oh = min(target_max, max(2, (oh // 2) * 2))
    return ow, oh


async def probe_video_info(video_path: Path) -> dict[str, Any]:
    """Run ffprobe on a video/GIF/video_note and return {duration, width, height, has_audio}."""
    proc = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(video_path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return {"duration": 3.0, "width": 512, "height": 512, "has_audio": False}
    try:
        meta = json.loads(out_b.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        meta = {}
    streams = meta.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    dur = 0.0
    for cand in (v_stream.get("duration"), (meta.get("format") or {}).get("duration")):
        try:
            if cand is not None and float(cand) > 0:
                dur = float(cand)
                break
        except (TypeError, ValueError):
            pass
    w = int(v_stream.get("width") or 512)
    h = int(v_stream.get("height") or 512)
    # Handle rotation metadata (common in mobile videos)
    rot = 0
    try:
        rot = int((v_stream.get("tags") or {}).get("rotate") or 0)
    except (TypeError, ValueError):
        rot = 0
    if abs(rot) in (90, 270):
        w, h = h, w
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), {})
    return {
        "duration": dur or 3.0,
        "width": w,
        "height": h,
        "has_audio": has_audio,
        "vcodec": str(v_stream.get("codec_name") or ""),
        "acodec": str(a_stream.get("codec_name") or ""),
        "rotation": rot,
    }


async def extract_clip_audio_ogg(video_bytes: bytes, *, start_sec: float = 0.0, duration_sec: float = 0.0) -> bytes:
    """Extract mono 16kHz OGG audio from a video/video_note (optionally trimmed to a clip window)."""
    with tempfile.TemporaryDirectory() as td:
        inp = Path(td) / "src.mp4"
        out = Path(td) / "clip.ogg"
        inp.write_bytes(video_bytes)
        cmd = ["ffmpeg", "-y"]
        if start_sec > 0:
            cmd += ["-ss", f"{float(start_sec):.2f}"]
        if duration_sec > 0:
            cmd += ["-t", f"{min(180.0, float(duration_sec)):.2f}"]
        cmd += ["-i", str(inp), "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libopus", "-b:a", "24k", str(out)]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=20.0)
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            return b""
        return out.read_bytes() if out.is_file() and out.stat().st_size > 120 else b""


async def build_subtitled_gif(
    video_bytes: bytes,
    *,
    subtitle_text: str = "",
    top_text: str = "",
    start_sec: float = 0.0,
    duration_sec: float = 5.0,
    fps: int = 12,
    width: int = 420,
    circle_safe: bool = False,
) -> dict[str, Any]:
    """Convert video/circle bytes into an optimized animated GIF with optional bold Cyrillic subtitles."""
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        src = td_p / "input.mp4"
        src.write_bytes(video_bytes)
        info = await probe_video_info(src)
        ss = max(0.0, float(start_sec or 0.0))
        avail = max(0.5, float(info["duration"]) - ss)
        dur = max(0.5, min(10.0, float(duration_sec or 5.0), avail))
        bot_clean = clean_subtitle_text(subtitle_text)
        top_clean = clean_subtitle_text(top_text)

        last_err = ""
        for attempt_w, attempt_fps in ((max(200, min(520, int(width or 420))), max(8, min(18, int(fps or 12)))), (320, 10)):
            ow, oh = _compute_scaled_dims(info["width"], info["height"], target_max=attempt_w, force_square=circle_safe)
            out_gif = td_p / f"out_{attempt_w}.gif"
            if bot_clean or top_clean:
                ov_png = td_p / f"ov_{attempt_w}.png"
                ov_png.write_bytes(
                    render_subtitle_overlay_png(ow, oh, bottom_text=bot_clean, top_text=top_clean, circle_safe=circle_safe)
                )
                scale_expr = (
                    f"scale={ow}:{oh}:force_original_aspect_ratio=increase,crop={ow}:{oh}"
                    if circle_safe
                    else f"scale={ow}:{oh}:flags=lanczos"
                )
                fc = (
                    f"[0:v]fps={attempt_fps},{scale_expr}[v0];"
                    f"[v0][1:v]overlay=0:0:format=auto,split[s0][s1];"
                    f"[s0]palettegen=max_colors=128:stats_mode=diff[p];"
                    f"[s1][p]paletteuse=dither=bayer:bayer_scale=3"
                )
                cmd = [
                    "ffmpeg", "-y", "-ss", f"{ss:.2f}", "-t", f"{dur:.2f}",
                    "-i", str(src), "-i", str(ov_png),
                    "-filter_complex", fc, "-an", str(out_gif),
                ]
            else:
                scale_expr = (
                    f"scale={ow}:{oh}:force_original_aspect_ratio=increase,crop={ow}:{oh}"
                    if circle_safe
                    else f"scale={ow}:{oh}:flags=lanczos"
                )
                vf = f"fps={attempt_fps},{scale_expr},split[s0][s1];[s0]palettegen=max_colors=128:stats_mode=diff[p];[s1][p]paletteuse=dither=bayer:bayer_scale=3"
                cmd = [
                    "ffmpeg", "-y", "-ss", f"{ss:.2f}", "-t", f"{dur:.2f}",
                    "-i", str(src), "-vf", vf, "-an", str(out_gif),
                ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
            )
            try:
                _, err_b = await asyncio.wait_for(proc.communicate(), timeout=45.0)
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                raise
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError("Превышен таймаут сборки GIF (45с).")
            if proc.returncode != 0 or not out_gif.is_file():
                last_err = err_b.decode("utf-8", errors="ignore")[-260:]
                continue
            raw_out = out_gif.read_bytes()
            if len(raw_out) <= MAX_GIF_BYTES or attempt_w <= 320:
                return {
                    "bytes": raw_out,
                    "ext": "gif",
                    "mime": "image/gif",
                    "width": ow,
                    "height": oh,
                    "duration": round(dur, 2),
                    "subtitle": bot_clean,
                    "size_bytes": len(raw_out),
                }
        raise RuntimeError(f"ffmpeg не смог собрать GIF: {last_err}")


async def build_subtitled_video_sticker(
    video_bytes: bytes,
    *,
    subtitle_text: str = "",
    top_text: str = "",
    start_sec: float = 0.0,
    duration_sec: float = 0.0,
    circle_mask: bool = False,
    fit_speed: bool = True,
) -> dict[str, Any]:
    """Build a Telegram-compliant WEBM VP9 video sticker (one side == 512px, <=2.95s, <=256KB, no audio)
    with optional smooth circular alpha mask (ideal for Telegram кружки!) and bold Cyrillic subtitles."""
    with tempfile.TemporaryDirectory() as td:
        td_p = Path(td)
        src = td_p / "input.mp4"
        src.write_bytes(video_bytes)
        info = await probe_video_info(src)
        ss = max(0.0, float(start_sec or 0.0))
        avail = max(0.4, float(info["duration"]) - ss)
        req_dur = float(duration_sec or 0.0)
        if req_dur <= 0:
            # Automatically fit short 3..5.2s circles via gentle speedup up to 1.8x, else take first 2.9s
            if fit_speed and TELEGRAM_VIDEO_STICKER_MAX_SEC < avail <= 5.2:
                src_dur = avail
                speed = min(1.85, avail / 2.88)
            else:
                src_dur = min(TELEGRAM_VIDEO_STICKER_MAX_SEC, avail)
                speed = 1.0
        else:
            if fit_speed and TELEGRAM_VIDEO_STICKER_MAX_SEC < req_dur <= 5.5:
                src_dur = min(req_dur, avail)
                speed = min(1.9, src_dur / 2.88) if src_dur > TELEGRAM_VIDEO_STICKER_MAX_SEC else 1.0
            else:
                src_dur = max(0.4, min(TELEGRAM_VIDEO_STICKER_MAX_SEC, req_dur, avail))
                speed = 1.0

        out_dur = min(TELEGRAM_VIDEO_STICKER_MAX_SEC, src_dur / speed)
        ow, oh = _compute_scaled_dims(info["width"], info["height"], target_max=512, force_square=circle_mask)
        bot_clean = clean_subtitle_text(subtitle_text, max_chars=95)
        top_clean = clean_subtitle_text(top_text, max_chars=80)

        ov_png: Optional[Path] = None
        if bot_clean or top_clean:
            ov_png = td_p / "sub_ov.png"
            ov_png.write_bytes(
                render_subtitle_overlay_png(ow, oh, bottom_text=bot_clean, top_text=top_clean, circle_safe=circle_mask)
            )
        mask_png: Optional[Path] = None
        if circle_mask:
            mask_png = td_p / "circle_mask.png"
            mask_png.write_bytes(render_circle_mask_png(512))

        pts_part = f"setpts=PTS/{speed:.3f}," if speed > 1.02 else ""
        pix_fmt = "yuva420p" if circle_mask else "yuv420p"

        # Adaptive bitrate/CRF ladder guaranteeing strictly <= 256 KB
        profiles = (
            (24, 34, "0"),
            (20, 41, "0"),
            (16, 48, "0"),
            (12, 54, "160k"),
        )
        best_bytes: Optional[bytes] = None
        last_err = ""
        for idx, (fps_p, crf_p, bv_p) in enumerate(profiles):
            out_webm = td_p / f"sticker_{idx}.webm"
            inputs = ["-ss", f"{ss:.2f}", "-t", f"{src_dur:.2f}", "-i", str(src)]
            in_idx = 1
            mask_idx = -1
            ov_idx = -1
            if mask_png is not None:
                inputs += ["-i", str(mask_png)]
                mask_idx = in_idx
                in_idx += 1
            if ov_png is not None:
                inputs += ["-i", str(ov_png)]
                ov_idx = in_idx
                in_idx += 1

            if circle_mask:
                chain = f"[0:v]{pts_part}fps={fps_p},scale=512:512:force_original_aspect_ratio=increase,crop=512:512,format=rgba[vbase];"
                chain += f"[{mask_idx}:v]format=gray[vmask];[vbase][vmask]alphamerge[vcirc]"
                cur_lbl = "vcirc"
            else:
                chain = f"[0:v]{pts_part}fps={fps_p},scale={ow}:{oh}:flags=lanczos[vbase]"
                cur_lbl = "vbase"
            if ov_idx >= 0:
                chain += f";[{cur_lbl}][{ov_idx}:v]overlay=0:0:format=auto[vout]"
                cur_lbl = "vout"

            cmd = [
                "ffmpeg", "-y", *inputs,
                "-filter_complex", chain,
                "-map", f"[{cur_lbl}]",
                "-t", f"{TELEGRAM_VIDEO_STICKER_MAX_SEC:.2f}",
                "-an", "-c:v", "libvpx-vp9",
                "-pix_fmt", pix_fmt,
                "-crf", str(crf_p),
                "-b:v", bv_p,
                "-deadline", "good", "-cpu-used", "4",
                "-row-mt", "1",
                *(["-auto-alt-ref", "0"] if circle_mask else []),
                str(out_webm),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
            )
            try:
                _, err_b = await asyncio.wait_for(proc.communicate(), timeout=45.0)
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                raise
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                raise RuntimeError("Превышен таймаут кодирования видео-стикера (45с).")
            if proc.returncode != 0 or not out_webm.is_file():
                last_err = err_b.decode("utf-8", errors="ignore")[-260:]
                continue
            raw_w = out_webm.read_bytes()
            if best_bytes is None or len(raw_w) < len(best_bytes):
                best_bytes = raw_w
            if len(raw_w) <= TELEGRAM_VIDEO_STICKER_SAFE_BYTES:
                return {
                    "bytes": raw_w,
                    "ext": "webm",
                    "mime": "video/webm",
                    "width": ow,
                    "height": oh,
                    "duration": round(out_dur, 2),
                    "speed": round(speed, 2),
                    "subtitle": bot_clean,
                    "size_bytes": len(raw_w),
                    "circle_mask": circle_mask,
                }

        if best_bytes and len(best_bytes) <= TELEGRAM_VIDEO_STICKER_MAX_BYTES:
            return {
                "bytes": best_bytes,
                "ext": "webm",
                "mime": "video/webm",
                "width": ow,
                "height": oh,
                "duration": round(out_dur, 2),
                "speed": round(speed, 2),
                "subtitle": bot_clean,
                "size_bytes": len(best_bytes),
                "circle_mask": circle_mask,
            }
        raise RuntimeError(
            f"Не удалось ужать видео-стикер до 256 КБ (min={len(best_bytes) if best_bytes else 0} B; {last_err})"
        )
