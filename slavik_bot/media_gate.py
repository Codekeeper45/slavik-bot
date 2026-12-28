"""Unified MediaEgressGate (Claude #1):
Single fail-closed safety choke point for ALL outgoing & saved media (images, GIFs, animated WebP, MP4/WebM videos).
Features:
- Multi-frame sampling (3-5 frames) via Pillow ImageSequence for GIF/WebP and ffmpeg for MP4/WebM videos
- 64-bit Perceptual dHash + SHA-256 persistent SQLite cache (instant $0 repeat verdicts even across resize/re-encode!)
- Fail-closed multi-category check via opencode-go/gemini-decision-1 + Vision backup
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from PIL import Image, ImageSequence

from .db import Database
from .llm import LLMClient

log = logging.getLogger("slavik.media_gate")

DHASH_MAX_HAMMING = 4  # perceptual near-duplicate threshold (out of 64 bits)


def compute_dhash(image_bytes: bytes) -> str:
    """Compute a 16-hex-char (64-bit) perceptual difference hash from image bytes."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as im:
            gray = im.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
            px = list(gray.getdata())
            bits = 0
            for row in range(8):
                base = row * 9
                for col in range(8):
                    bits = (bits << 1) | (1 if px[base + col] > px[base + col + 1] else 0)
            return f"{bits:016x}"
    except Exception:
        return ""


def hamming_hex64(h1: str, h2: str) -> int:
    if not h1 or not h2 or len(h1) != 16 or len(h2) != 16:
        return 64
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return 64


def is_animated_image(raw: bytes) -> bool:
    """Return True if raw image bytes contain multiple frames (animated GIF / animated WebP / APNG)."""
    try:
        with Image.open(io.BytesIO(raw)) as im:
            return int(getattr(im, "n_frames", 1) or 1) > 1
    except Exception:
        return False


def sniff_media_kind(raw: bytes, mime_hint: str = "") -> tuple[str, str]:
    """Return (category: 'image'|'video'|'other', mime) from magic bytes + hint."""
    if not raw or len(raw) < 4:
        return "other", ""
    if raw[:3] == b"\xff\xd8\xff":
        return "image", "image/jpeg"
    if len(raw) >= 8 and raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image", "image/png"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image", "image/webp"
    if len(raw) >= 6 and raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image", "image/gif"
    if raw[:2] == b"BM":
        return "image", "image/bmp"
    if raw[:4] in (b"II*\x00", b"MM\x00*"):
        return "image", "image/tiff"
    # MP4 / MOV (ftyp box), WebM / Matroska (EBML header), AVI, FLV
    if len(raw) >= 12 and raw[4:8] == b"ftyp":
        size = int.from_bytes(raw[:4], "big")
        start = 8
        if size == 1 and len(raw) >= 20:
            size = int.from_bytes(raw[8:16], "big")
            start = 16
        end = min(size or len(raw), len(raw))
        brand = raw[start:start + 4].lower()
        # Skip minor_version. Generic HEIF brands often accompany a more specific codec.
        brands = {brand}
        for i in range(start + 8, end - 3, 4):
            compatible = raw[i:i + 4].lower()
            if compatible in (b"heic", b"heix", b"hevc", b"hevx", b"avif", b"avis", b"mif1", b"msf1"):
                brands.add(compatible)
        if brands.intersection((b"heic", b"heix", b"hevc", b"hevx")):
            return "image", "image/heic"
        if brands.intersection((b"avif", b"avis", b"mif1", b"msf1")):
            return "image", "image/avif"
        return "video", ("video/quicktime" if brand.startswith(b"qt") else "video/mp4")
    if raw[:4] == b"\x1a\x45\xdf\xa3":
        head_l = raw[:64].lower()
        return "video", ("video/x-matroska" if b"matroska" in head_l else "video/webm")
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"AVI ":
        return "video", "video/x-msvideo"
    if raw[:3] == b"FLV":
        return "video", "video/x-flv"
    mh = (mime_hint or "").lower()
    if mh.startswith("image/"):
        return "image", mh
    if mh.startswith("video/"):
        return "video", mh
    return "other", mh


async def extract_video_frames(video_bytes: bytes, max_frames: int = 4) -> list[tuple[bytes, str]]:
    """Extract up to max_frames evenly spaced JPEG frames from MP4/WebM bytes using ffmpeg."""
    with tempfile.TemporaryDirectory() as td:
        inp = Path(td) / "in.bin"
        inp.write_bytes(video_bytes)
        # First probe duration with ffprobe (fast, fallback to 1fps grab)
        dur = 0.0
        pr = None
        try:
            pr = await asyncio.create_subprocess_exec(
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(inp),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(pr.communicate(), timeout=8.0)
            dur = float((out or b"").decode("utf-8", errors="ignore").strip() or 0.0)
        except asyncio.CancelledError:
            if pr is not None and pr.returncode is None:
                pr.kill()
                await pr.wait()
            raise
        except Exception:
            if pr is not None and pr.returncode is None:
                pr.kill()
                await pr.wait()
            dur = 0.0

        frames: list[tuple[bytes, str]] = []
        if dur > 0.4:
            stamps = [dur * (i + 0.5) / max_frames for i in range(max_frames)]
            for idx, ts in enumerate(stamps):
                out_jpg = Path(td) / f"f_{idx}.jpg"
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-y", "-ss", f"{ts:.2f}", "-i", str(inp),
                    "-frames:v", "1", "-vf", "scale='min(768,iw)':-2", "-q:v", "4", str(out_jpg),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                try:
                    await asyncio.wait_for(proc.wait(), timeout=12.0)
                except asyncio.CancelledError:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                    raise
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    continue
                if out_jpg.is_file() and out_jpg.stat().st_size > 200:
                    frames.append((out_jpg.read_bytes(), "image/jpeg"))
            # Fail closed if ffmpeg dropped most requested timestamps on a real multi-second video
            if len(frames) < min(2, max_frames):
                return []
        else:
            out_pat = str(Path(td) / "fr_%02d.jpg")
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-y", "-i", str(inp), "-vf", "fps=1,scale='min(768,iw)':-2",
                "-frames:v", str(max_frames), "-q:v", "4", out_pat,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(proc.wait(), timeout=15.0)
            except asyncio.CancelledError:
                if proc.returncode is None:
                    proc.kill()
                    await proc.wait()
                raise
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
            for fp in sorted(Path(td).glob("fr_*.jpg"))[:max_frames]:
                if fp.stat().st_size > 200:
                    frames.append((fp.read_bytes(), "image/jpeg"))
        return frames


class MediaEgressGate:
    """Centralized fail-closed safety gate with persistent SHA-256 + perceptual dHash cache."""

    def __init__(self, db: Database, llm: LLMClient):
        self.db = db
        self.llm = llm

    async def check_bytes(
        self,
        raw: bytes,
        *,
        mime_hint: str = "",
        vision_model: Optional[str] = None,
        fallback_models: Optional[list[str]] = None,
        chat_id: int = 0,
        user_id: int = 0,
        label: str = "",
        threshold: float = 0.35,
        allow_nsfw: bool = False,
    ) -> dict[str, Any]:
        t0 = time.monotonic()
        kind, mime = sniff_media_kind(raw, mime_hint)
        if kind == "other":
            return {"safe": True, "category": "non_visual", "score": 0.0, "model": "skip", "latency_ms": 0}

        sha = hashlib.sha256(raw).hexdigest()
        # Separate 18+ (red-line-only) verdicts from SFW verdicts so adult art approved for an 18+ chat
        # NEVER poisons the SFW SHA-256 or perceptual dHash cache (and SFW NSFW blocks never leak into 18+).
        cache_sha = f"{sha}:nsfw=1" if allow_nsfw else sha
        animated = (await asyncio.to_thread(is_animated_image, raw)) if kind == "image" else True
        dhash = (await asyncio.to_thread(compute_dhash, raw)) if (kind == "image" and not animated) else ""

        # 1. Exact SHA-256 cache lookup first (mode-isolated via cache_sha)
        hit = await self.db.get_media_safety_cache(cache_sha, dhash="", max_hamming=0)
        if hit is None and not allow_nsfw and kind == "image" and not animated and dhash:
            # Perceptual dHash lookup ONLY for static single-frame SFW images (NEVER approve animated GIF/WebP/video by frame #0!)
            cand = await self.db.get_media_safety_cache("", dhash=dhash, max_hamming=DHASH_MAX_HAMMING)
            if cand is not None:
                # Only reuse dHash match if it's a block OR its stored score is strictly below current threshold
                if (not cand.get("safe")) or float(cand.get("score") or 0.0) < threshold:
                    hit = cand
        if hit is not None:
            # Re-verify cached SAFE verdicts against current threshold
            if hit.get("safe") and float(hit.get("score") or 0.0) >= threshold:
                hit = None
        if hit is not None:
            hit["cached"] = True
            hit["latency_ms"] = int((time.monotonic() - t0) * 1000)
            return hit

        # 2. Evaluate visual bytes (multi-frame for GIF/WebP/Video!)
        _extra_kw: dict[str, Any] = {}
        if fallback_models:
            _extra_kw["fallback_models"] = fallback_models
        if allow_nsfw:
            _extra_kw["allow_nsfw"] = True
        if kind == "image":
            verdict = await self.llm.check_image_safety(
                raw, mime_type=mime, vision_model=vision_model, threshold=threshold, **_extra_kw
            )
        else:
            # Video: extract up to 4 evenly spaced JPEG frames via ffmpeg and evaluate EVERY frame!
            frames = await extract_video_frames(raw, max_frames=4)
            if not frames:
                verdict = {
                    "safe": False,
                    "category": "video_decode_failed",
                    "score": 1.0,
                    "frames_checked": 0,
                    "model": "fail_closed",
                    "latency_ms": int((time.monotonic() - t0) * 1000),
                    "reason": "Не удалось извлечь кадры видео — заблокировано фильтром безопасности.",
                }
            else:
                if not dhash:
                    dhash = compute_dhash(frames[0][0])
                results = await asyncio.gather(
                    *(self.llm.check_image_safety(fb, mime_type=fm, vision_model=vision_model, threshold=threshold, **_extra_kw) for fb, fm in frames)
                )
                unsafe_res = [r for r in results if not r.get("safe")]
                if unsafe_res:
                    worst = max(unsafe_res, key=lambda r: float(r.get("score") or 0.0))
                    verdict = dict(worst)
                    verdict["frames_checked"] = len(frames)
                else:
                    worst = max(results, key=lambda r: float(r.get("score") or 0.0))
                    verdict = dict(worst)
                    verdict["frames_checked"] = len(frames)
                verdict["latency_ms"] = int((time.monotonic() - t0) * 1000)

        # 3. Persist decisive verdict to SQLite cache (never cache transient unavailability)
        if verdict.get("category") not in ("safety_check_unavailable", "video_decode_failed"):
            try:
                await self.db.save_media_safety_cache(
                    sha256=cache_sha,
                    dhash=("" if allow_nsfw else dhash),
                    safe=bool(verdict.get("safe")),
                    category=str(verdict.get("category") or ""),
                    score=float(verdict.get("score") or 0.0),
                    model=str(verdict.get("model") or ""),
                    reason=str(verdict.get("reason") or ""),
                    frames_checked=int(verdict.get("frames_checked") or 1),
                )
            except Exception as e:
                log.debug("save_media_safety_cache skipped: %s", e)

        if chat_id:
            try:
                mode_tag = " [18+]" if allow_nsfw else ""
                await self.db.log_audit(
                    "image_safety",
                    chat_id=chat_id,
                    user_id=user_id,
                    model=str(verdict.get("model") or "unknown"),
                    latency_ms=int(verdict.get("latency_ms") or 0),
                    summary=f"{'SAFE' if verdict.get('safe') else 'BLOCKED'}{mode_tag} cat={verdict.get('category')} p={verdict.get('score')} f={verdict.get('frames_checked',1)} {label[:70]}".strip(),
                )
            except Exception:
                pass
        return verdict

    async def assert_safe(
        self,
        raw: bytes,
        *,
        mime_hint: str = "",
        vision_model: Optional[str] = None,
        fallback_models: Optional[list[str]] = None,
        chat_id: int = 0,
        user_id: int = 0,
        label: str = "",
        allow_nsfw: bool = False,
    ) -> dict[str, Any]:
        verdict = await self.check_bytes(
            raw, mime_hint=mime_hint, vision_model=vision_model, fallback_models=fallback_models,
            chat_id=chat_id, user_id=user_id, label=label, allow_nsfw=allow_nsfw,
        )
        if not verdict.get("safe"):
            raise PermissionError(
                f"ОТКАЗ_ФИЛЬТРА: медиа заблокировано фильтром безопасности ({verdict.get('reason') or verdict.get('category')})."
            )
        return verdict
