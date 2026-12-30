from __future__ import annotations

import asyncio
import base64
import html as _html
import inspect
import io
import json
import logging
import os
import re
import time
import uuid
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

import httpx
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageOps
from telethon import TelegramClient
from telethon.tl.types import (
    DocumentAttributeFilename,
    DocumentAttributeSticker,
    InputStickerSetEmpty,
    MessageMediaDocument,
    MessageMediaPhoto,
)

from .burst_sender import AntiBanSender
from .project_artifacts import OutputTarget, ProjectTarget, registry_for, staged
from .config import Settings
from .db import Database, is_bot_generated_media_item, is_bot_generated_message
from .media_utils import download_best_visual
from .image_utils import resolve_art_director_model
from .llm import (
    MUSE_IMAGE_MAX_REFS,
    MUSE_IMAGE_SPEC,
    ImageModelSafetyRefusal,
    LLMClient,
    _infer_aspect_ratio_from_bytes,
    build_vision_fallback_chain,
    flatten_image_for_vision,
    resolve_vision_model,
)
from .telemetry import emit_event, get_bot_version
from .media_gate import compute_dhash
from .memory import name_match_score, ru_to_lat
from .netguard import safe_get
from .pinterest import get_pinterest_client
from .tool_domains.batch_helpers import MAX_ART_PARTICIPANTS

log = logging.getLogger("slavik.art")
_INTERNAL_URL_RE = re.compile(r"https?://\S+", re.I)


_REF_META_PREFIX_RE = re.compile(r"Сгенерированный\s+(?:арт|стикер)\s*\[рефы:[^\]]*\]\s*:?\s*", re.I)


def _clean_ref_desc(text: str, max_len: int = 320) -> str:
    """Strip noisy nested [рефы: ...] wrappers so only the actual visual description remains."""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return ""
    s = _REF_META_PREFIX_RE.sub("", s).strip()
    return s[:max_len]


def _user_facing_error(e: BaseException) -> str:
    """Short, leak-free, natural Russian reason for a public chat (no raw safety tags / URLs / stack details)."""
    msg = str(e) or ""
    low = msg.lower()
    if isinstance(e, ImageModelSafetyRefusal):
        return "модель генерации отклонила запрос своим фильтром безопасности — попробуй переформулировать чуть мягче"
    if isinstance(e, ValueError) and ("заблок" in low or "фильтр" in low):
        return "фильтр безопасности отклонил этот вариант — попробуй переформулировать чуть мягче"
    if isinstance(e, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "генератор не ответил вовремя"
    if isinstance(e, httpx.HTTPError):
        return "генератор картинок сейчас недоступен"
    cleaned = _INTERNAL_URL_RE.sub("<url>", msg).strip()
    cleaned = re.sub(r"upstream replied with text only:\s*$", "модель ответила текстом вместо картинки", cleaned, flags=re.I)
    return cleaned[:220] or "внутренняя ошибка"


def _vision_part(raw: bytes, mime: str, max_side: int = 1280, quality: int = 88) -> dict[str, Any]:
    """Image content part for a vision LLM call: EXIF-transposes, neutral alpha-composites, and JPEG-compresses."""
    data, out_mime = flatten_image_for_vision(raw, mime or "image/jpeg", max_side=max_side, quality=quality)
    return {"type": "image_url", "image_url": {"url": f"data:{out_mime};base64,{base64.b64encode(data).decode('ascii')}"}}


async def _call_generate_image(
    llm: Any,
    prompt: str,
    *,
    ref_images: Optional[list[tuple[bytes, str]]] = None,
    model: Optional[str] = None,
    allow_nsfw: bool = False,
    aspect_ratio: str = "",
    edit_mode: bool = False,
    transparent_bg: bool = False,
    quality: str = "high",
    input_fidelity: str = "high",
    complexity: str = "",
    meta_out: Optional[dict[str, Any]] = None,
) -> tuple[bytes, str]:
    """Invoke llm.generate_image forwarding rich generation controls whenever the client accepts them
    (stays 100% compatible with narrow unit-test stub callables)."""
    fn = llm.generate_image
    extra: dict[str, Any] = {}
    if isinstance(llm, LLMClient):
        if allow_nsfw:
            extra["allow_nsfw"] = True
        if aspect_ratio:
            extra["aspect_ratio"] = aspect_ratio
        if edit_mode:
            extra["edit_mode"] = True
        if transparent_bg:
            extra["transparent_bg"] = True
        if quality:
            extra["quality"] = quality
        if input_fidelity:
            extra["input_fidelity"] = input_fidelity
        if complexity:
            extra["complexity"] = complexity
        if meta_out is not None:
            extra["meta_out"] = meta_out
    else:
        try:
            sig = inspect.signature(fn)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            for k, v in (
                ("allow_nsfw", allow_nsfw),
                ("aspect_ratio", aspect_ratio),
                ("edit_mode", edit_mode),
                ("transparent_bg", transparent_bg),
                ("quality", quality),
                ("input_fidelity", input_fidelity),
                ("complexity", complexity),
            ):
                if v and (has_varkw or k in sig.parameters):
                    extra[k] = v
            if meta_out is not None and (has_varkw or "meta_out" in sig.parameters):
                extra["meta_out"] = meta_out
        except Exception:
            pass
    return await fn(prompt, ref_images=ref_images, model=model, **extra)


def _resolve_generation_complexity(
    *,
    edit_mode: bool,
    as_sticker: bool,
    ref_images: Sequence[Any],
    raw_request: str,
    prompt: str,
    cast: Optional[Sequence[str]] = None,
) -> str:
    """Choose GPT-Image-2.6 planning depth (`medium` for edits to reduce drift; native default `""` for new scenes)."""
    return "medium" if edit_mode else ""


def _extract_isolation_crop(crops_obj: Any, slot_num: int) -> Optional[list[float]]:
    """Extract a validated subject-isolation crop box ONLY when the director explicitly marks `isolate_subject`
    with a multi-subject reason (protects single-subject references from accidental cropping)."""
    if not crops_obj:
        return None
    if isinstance(crops_obj, list):
        for item in crops_obj:
            if not isinstance(item, dict):
                continue
            try:
                if int(item.get("slot") or 0) != int(slot_num):
                    continue
            except (TypeError, ValueError):
                continue
            if str(item.get("operation") or "").strip().lower() != "isolate_subject":
                continue
            if not str(item.get("reason") or "").strip():
                continue
            box = item.get("box")
            if isinstance(box, (list, tuple)) and len(box) == 4:
                return list(box)
        return None
    if isinstance(crops_obj, dict):
        entry = crops_obj.get(str(slot_num))
        if isinstance(entry, dict):
            if str(entry.get("operation") or "").strip().lower() != "isolate_subject":
                return None
            if not str(entry.get("reason") or "").strip():
                return None
            box = entry.get("box")
            if isinstance(box, (list, tuple)) and len(box) == 4:
                return list(box)
    return None


def _inspect_sticker_alpha_sync(img_bytes: bytes) -> dict[str, Any]:
    """Programmatically check RGBA alpha corners, transparent ratio, and backdrop uniformity for stickers."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as raw_im:
            im = ImageOps.exif_transpose(raw_im)
            w, h = im.size
            if w < 1 or h < 1:
                return {"checked": False}
            rgba = im.convert("RGBA")
            arr = np.asarray(rgba, dtype=np.uint8)
            a = arr[:, :, 3]
            corners = [int(a[0, 0]), int(a[0, w - 1]), int(a[h - 1, 0]), int(a[h - 1, w - 1])]
            corners_trans_count = sum(1 for c in corners if c <= 10)
            perim_a = np.concatenate([a[0, :], a[h - 1, :], a[:, 0], a[:, w - 1]])
            perim_trans_ratio = float(np.mean(perim_a <= 10)) if perim_a.size else 0.0
            trans_ratio = float(np.mean(a <= 10))
            has_alpha = trans_ratio >= 0.02 and (corners_trans_count >= 3 or perim_trans_ratio >= 0.70)
            uniform_bg = False
            if not has_alpha and min(w, h) >= 32:
                rgb = arr[:, :, :3].astype(np.float32)
                edges_rgb = [rgb[0, :, :], rgb[h - 1, :, :], rgb[:, 0, :], rgb[:, w - 1, :]]
                edges_a = [a[0, :], a[h - 1, :], a[:, 0], a[:, w - 1]]
                vis_edges = [e[ea > 10] for e, ea in zip(edges_rgb, edges_a) if (ea > 10).any()]
                if vis_edges:
                    perim = np.concatenate(vis_edges, axis=0)
                    bg_med = np.median(perim, axis=0)
                    uniform_ratio = float(np.mean(np.linalg.norm(perim - bg_med, axis=1) <= 34.0))
                    min_edge_u = min(float(np.mean(np.linalg.norm(e - bg_med, axis=1) <= 34.0)) for e in vis_edges)
                    uniform_bg = uniform_ratio >= 0.82 and min_edge_u >= 0.72
            return {
                "checked": True,
                "w": w,
                "h": h,
                "has_alpha": has_alpha,
                "trans_pct": int(round(trans_ratio * 100)),
                "uniform_bg": uniform_bg,
            }
    except Exception:
        return {"checked": False}


def _apply_exact_crop_box(img_bytes: bytes, box: tuple[float, float, float, float]) -> tuple[bytes, str]:
    """Pure geometric crop in normalized 0..1 coordinates chosen by Slavik (`ArtCall.crop_box`).
    Zero margin padding; preserves exact aspect of kept region and rejects degenerate tiny boxes."""
    x1, y1, x2, y2 = box
    with Image.open(io.BytesIO(img_bytes)) as im:
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        left = max(0, min(w - 1, int(round(x1 * w))))
        top = max(0, min(h - 1, int(round(y1 * h))))
        right = max(left + 1, min(w, int(round(x2 * w))))
        bottom = max(top + 1, min(h, int(round(y2 * h))))
        if (right - left) < 128 or (bottom - top) < 128:
            raise ValueError(f"crop box too small: {right - left}x{bottom - top}")
        cropped = im.crop((left, top, right, bottom))
        out = io.BytesIO()
        cropped.save(out, format="PNG")
        return out.getvalue(), "image/png"


def _check_noop_edit_diff(cand_bytes: bytes, base_bytes: bytes) -> tuple[bool, float, float]:
    """Compare edit output vs base image on 256x256 RGB thumbnails (for real renders >=256px).
    Returns (is_noop, mean_abs_diff, changed_pixel_ratio). Safe on stub/corrupt inputs."""
    try:
        with Image.open(io.BytesIO(cand_bytes)) as c_im, Image.open(io.BytesIO(base_bytes)) as b_im:
            if min(c_im.size) < 256 or min(b_im.size) < 256:
                return False, 99.0, 1.0
            c_rgb = ImageOps.exif_transpose(c_im).convert("RGB").resize((256, 256), Image.Resampling.BILINEAR)
            b_rgb = ImageOps.exif_transpose(b_im).convert("RGB").resize((256, 256), Image.Resampling.BILINEAR)
            arr_c = np.asarray(c_rgb, dtype=np.float32)
            arr_b = np.asarray(b_rgb, dtype=np.float32)
            diff = np.abs(arr_c - arr_b)
            mean_diff = float(diff.mean())
            changed_ratio = float(np.mean(diff.max(axis=2) > 14.0))
            return (mean_diff < 2.2 and changed_ratio < 0.012), mean_diff, changed_ratio
    except Exception:
        return False, 99.0, 1.0


def _extract_json_obj(txt: str) -> Optional[dict[str, Any]]:
    """Robustly extract the first valid JSON object from model output without greedy regex pitfalls."""
    s = str(txt or "")
    dec = json.JSONDecoder()
    pos = 0
    while True:
        idx = s.find("{", pos)
        if idx < 0:
            return None
        try:
            obj, _ = dec.raw_decode(s, idx)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        pos = idx + 1


def _build_qa_zoom_crops(img_bytes: bytes) -> list[tuple[str, bytes, str]]:
    """Build 2 overlapping high-res crops for tall (vertical/comic) OR wide (16:9 / 3:2) images so small text & hands are crisp."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            im = im.convert("RGB")
            w, h = im.size
            if min(w, h) < 240 or max(w, h) < 360:
                return []
            if h >= int(w * 1.15):
                split_top = int(h * 0.58)
                split_bot = int(h * 0.42)
                regions = (
                    ("УВЕЛИЧЕННЫЙ ФРАГМЕНТ РЕЗУЛЬТАТА (верх)", (0, 0, w, split_top)),
                    ("УВЕЛИЧЕННЫЙ ФРАГМЕНТ РЕЗУЛЬТАТА (низ)", (0, split_bot, w, h)),
                )
            elif w >= int(h * 1.45):
                split_left = int(w * 0.58)
                split_right = int(w * 0.42)
                regions = (
                    ("УВЕЛИЧЕННЫЙ ФРАГМЕНТ РЕЗУЛЬТАТА (левая и центральная часть — проверь лица, кисти, стыки конечностей и перекрытия)", (0, 0, split_left, h)),
                    ("УВЕЛИЧЕННЫЙ ФРАГМЕНТ РЕЗУЛЬТАТА (правая и центральная часть — проверь лица, кисти, стыки конечностей и перекрытия)", (split_right, 0, w, h)),
                )
            else:
                return []
            out: list[tuple[str, bytes, str]] = []
            for lbl, box in regions:
                crop = im.crop(box)
                buf = io.BytesIO()
                crop.save(buf, format="JPEG", quality=92)
                out.append((lbl, buf.getvalue(), "image/jpeg"))
            return out
    except Exception:
        return []


def _build_qa_quadrant_grid(img_bytes: bytes) -> Optional[tuple[str, bytes, str]]:
    """Build ONE compact 2x2 overlapping labeled quadrant zoom sheet ([TL], [TR], [BL], [BR]) for square / 4:3
    images (>=768px on the short side) that `_build_qa_zoom_crops` does not split. Gives ~1.8x zoom on hands,
    eyes, faces, animal paws, and small labels at the cost of a single vision image."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as raw_im:
            im = ImageOps.exif_transpose(raw_im).convert("RGB")
            w, h = im.size
            if min(w, h) < 768:
                return None
            # Only for square / near-square geometries where _build_qa_zoom_crops returns []
            if h >= int(w * 1.15) or w >= int(h * 1.45):
                return None
            qw = int(round(w * 0.56))
            qh = int(round(h * 0.56))
            boxes = (
                ("TL", (0, 0, qw, qh)),
                ("TR", (w - qw, 0, w, qh)),
                ("BL", (0, h - qh, qw, h)),
                ("BR", (w - qw, h - qh, w, h)),
            )
            pad = 4
            cell_max = 636
            scale = min(1.0, float(cell_max) / float(max(qw, qh)))
            cw = max(64, int(round(qw * scale)))
            ch = max(64, int(round(qh * scale)))
            canvas = Image.new("RGB", (cw * 2 + pad, ch * 2 + pad), (28, 28, 32))
            draw = ImageDraw.Draw(canvas)
            offsets = ((0, 0), (cw + pad, 0), (0, ch + pad), (cw + pad, ch + pad))
            for (tag, box), (ox, oy) in zip(boxes, offsets):
                tile = im.crop(box)
                if tile.size != (cw, ch):
                    tile = tile.resize((cw, ch), Image.Resampling.LANCZOS)
                canvas.paste(tile, (ox, oy))
                draw.rectangle((ox + 6, oy + 6, ox + 42, oy + 26), fill=(18, 18, 22))
                draw.text((ox + 12, oy + 10), tag, fill=(255, 245, 160))
            buf = io.BytesIO()
            canvas.save(buf, format="JPEG", quality=90)
            label = (
                "УВЕЛИЧЕННАЯ 2x2 СЕТКА ТОГО ЖЕ РЕЗУЛЬТАТА ([TL] верх-лево, [TR] верх-право, [BL] низ-лево, [BR] низ-право — "
                "это увеличенные сектора ОДНОЙ картинки, НЕ 4 кадра и НЕ референсы! Используй для проверки мелких деталей: "
                "пальцев, глаз/лиц, лап животных, стыков рук/ног, предметов и букв; в defects.where указывай сектор [TL]/[TR]/[BL]/[BR] и объект)"
            )
            return label, buf.getvalue(), "image/jpeg"
    except Exception:
        return None


def _sniff_image_mime(raw: bytes) -> Optional[str]:
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _clean_transparent_sticker_alpha(im: Image.Image) -> Image.Image:
    """Strip isolated low-alpha dust specks and tiny detached corner/margin islands from an RGBA sticker image."""
    w, h = im.size
    if w < 16 or h < 16:
        return im
    arr = np.asarray(im, dtype=np.uint8).copy()
    a = arr[:, :, 3]
    if (a > 64).any():
        a[a <= 64] = 0
    fg = a > 64
    if not fg.any():
        return im
    # Remove isolated 1-2px dust dots (5x5 window sum <= 3)
    pad = np.pad(fg.astype(np.uint8), 2, mode="constant")
    nb = np.zeros((h, w), dtype=np.uint8)
    for dy in range(5):
        for dx in range(5):
            nb += pad[dy : dy + h, dx : dx + w]
    a[fg & (nb <= 3)] = 0
    fg = a > 64
    # Strip tiny detached islands outside the main foreground component(s) via 8x8 block BFS
    bh = (h + 7) // 8
    bw = (w + 7) // 8
    fg_pad = np.pad(fg, ((0, bh * 8 - h), (0, bw * 8 - w)), mode="constant")
    grid = fg_pad.reshape(bh, 8, bw, 8).any(axis=(1, 3))
    vis = np.zeros_like(grid, dtype=bool)
    comps: list[list[tuple[int, int]]] = []
    for sy in range(bh):
        for sx in range(bw):
            if grid[sy, sx] and not vis[sy, sx]:
                q = deque([(sy, sx)])
                vis[sy, sx] = True
                cells: list[tuple[int, int]] = []
                while q:
                    cy, cx = q.popleft()
                    cells.append((cy, cx))
                    for dy, dx in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)):
                        ny, nx = cy + dy, cx + dx
                        if 0 <= ny < bh and 0 <= nx < bw and grid[ny, nx] and not vis[ny, nx]:
                            vis[ny, nx] = True
                            q.append((ny, nx))
                comps.append(cells)
    if len(comps) > 1:
        comp_stats: list[tuple[int, int, np.ndarray]] = []
        for cells in comps:
            bmask = np.zeros((bh, bw), dtype=bool)
            for cy, cx in cells:
                bmask[cy, cx] = True
            full_bmask = np.repeat(np.repeat(bmask, 8, axis=0), 8, axis=1)[:h, :w]
            comp_fg = fg & full_bmask
            comp_area = int(comp_fg.sum())
            comp_max_a = int(a[comp_fg].max()) if comp_area > 0 else 0
            comp_stats.append((comp_area, comp_max_a, full_bmask))
        max_area = max(ar for ar, _, _ in comp_stats)
        min_keep = max(36, int(0.01 * max_area))
        for area, comp_max_a, full_bmask in comp_stats:
            if not (area >= min_keep or (comp_max_a >= 180 and area >= 36)):
                a[full_bmask] = 0
    # Strip wide semi-transparent outer fringe (>1px outside >=128 foreground mask) before bbox
    fg128 = a >= 128
    if fg128.any():
        near128 = np.asarray(Image.fromarray((fg128.astype(np.uint8) * 255), mode="L").filter(ImageFilter.MaxFilter(3))) > 0
        a[(a > 0) & (a < 128) & (~near128)] = 0
    im.putalpha(Image.fromarray(a, mode="L"))
    return im


def convert_image_to_sticker_webp(img_bytes: bytes, *, outline: bool = True, thresh: int = 32) -> bytes:
    """Convert any image/illustration into a crisp 512x512 RGBA Telegram WebP sticker.
    - Scales BOTH up and down proportionally so small sprites never become tiny stamps.
    - Checks full-perimeter backdrop uniformity before floodfill so real photos/dark memes are never chewed.
    - Uses full-perimeter floodfill + 1px anti-halo choke on uniform studio/white backgrounds.
    - Renders the white die-cut outline on the padded 512x512 canvas so borders never clip flat at crop edges."""
    with Image.open(io.BytesIO(img_bytes)) as raw_im:
        im = ImageOps.exif_transpose(raw_im).convert("RGBA")

    # Downscale giant images before flood-fill for speed
    if max(im.size) > 768:
        im.thumbnail((768, 768), Image.Resampling.LANCZOS)

    w, h = im.size
    a_arr = np.asarray(im.getchannel("A"), dtype=np.uint8)
    perim_a = np.concatenate([a_arr[0, :], a_arr[h - 1, :], a_arr[:, 0], a_arr[:, w - 1]])
    already_transparent = bool(
        float(np.mean(a_arr <= 36)) >= 0.02
        or (perim_a.size > 0 and float(np.mean(perim_a <= 36)) >= 0.50)
    )
    did_floodfill = False

    if already_transparent:
        im = _clean_transparent_sticker_alpha(im)

    if not already_transparent and w >= 16 and h >= 16:
        arr_rgb = np.asarray(im.convert("RGB"), dtype=np.float32)
        # Inspect ALL 4 perimeter edges to tell a genuine uniform studio/white backdrop apart from real photos/memes
        edges = [arr_rgb[0, :, :], arr_rgb[h - 1, :, :], arr_rgb[:, 0, :], arr_rgb[:, w - 1, :]]
        perim = np.concatenate(edges, axis=0)
        bg_med = np.median(perim, axis=0)
        perim_dist = np.linalg.norm(perim - bg_med, axis=1)
        uniform_ratio = float(np.mean(perim_dist <= 34.0))
        min_edge_u = min(float(np.mean(np.linalg.norm(e - bg_med, axis=1) <= 34.0)) for e in edges)
        corners = np.asarray([
            arr_rgb[min(2, h - 1), min(2, w - 1)],
            arr_rgb[min(2, h - 1), max(0, w - 3)],
            arr_rgb[max(0, h - 3), min(2, w - 1)],
            arr_rgb[max(0, h - 3), max(0, w - 3)],
        ], dtype=np.float32)
        corner_max_dev = float(np.max(np.abs(corners - bg_med)))
        is_bright_studio = float(np.min(bg_med)) >= 215.0
        # Bright white/off-white backdrop: >=75% per edge; dark/colored backdrop: strict >=92% on ALL 4 edges so photos never get chewed!
        is_clean_backdrop = (
            (is_bright_studio and uniform_ratio >= 0.82 and min_edge_u >= 0.72 and corner_max_dev <= 38.0)
            or (not is_bright_studio and uniform_ratio >= 0.94 and min_edge_u >= 0.90 and corner_max_dev <= 24.0)
        )

        if is_clean_backdrop:
            work = im.copy()
            eff_thresh = max(14, min(int(thresh or 32), 34))
            step_x = max(4, w // 24)
            step_y = max(4, h // 24)
            seeds: list[tuple[int, int]] = []
            for sx in range(0, w, step_x):
                seeds.append((sx, 0))
                seeds.append((sx, h - 1))
            for sy in range(0, h, step_y):
                seeds.append((0, sy))
                seeds.append((w - 1, sy))
            seeds.extend([(w - 1, 0), (0, h - 1), (w - 1, h - 1)])
            for sx, sy in seeds:
                px = work.getpixel((sx, sy))
                if px[3] > 0:
                    d_px = ((px[0] - bg_med[0]) ** 2 + (px[1] - bg_med[1]) ** 2 + (px[2] - bg_med[2]) ** 2) ** 0.5
                    if d_px <= 40.0:
                        try:
                            ImageDraw.floodfill(work, (sx, sy), (0, 0, 0, 0), thresh=eff_thresh)
                        except Exception:
                            pass
            wa = work.getchannel("A")
            hist = wa.histogram()
            opaque_ratio = sum(hist[128:]) / float(max(1, w * h))
            if 0.06 <= opaque_ratio <= 0.94:
                # 1px choke on high-res images removes anti-alias fringe; keep alpha crisp before upscaling small sprites!
                choked = wa.filter(ImageFilter.MinFilter(3)) if min(w, h) >= 120 else wa
                work.putalpha(choked)
                im = work
                did_floodfill = True

        if not did_floodfill:
            # Real photo / meme / complex scene: crisp full-bleed rounded-rectangle sticker (never chew holes!)
            mask = Image.new("L", (w, h), 0)
            rad = max(6, min(w, h) // 8)
            ImageDraw.Draw(mask).rounded_rectangle((1, 1, w - 2, h - 2), radius=rad, fill=255)
            im.putalpha(mask)

    # Auto-crop transparent padding so subject fills the 512x512 sticker cleanly
    bbox = im.getchannel("A").point(lambda v: 255 if v > 36 else 0).getbbox()
    if bbox:
        im = im.crop(bbox)

    # Scale BOTH UP and DOWN proportionally so small images/crops fill the sticker (never tiny 40x30 stamps!)
    pad = 24 if outline else 8
    max_side = 512 - 2 * pad
    scale = min(max_side / float(max(1, im.width)), max_side / float(max(1, im.height)))
    nw = max(1, min(max_side, int(round(im.width * scale))))
    nh = max(1, min(max_side, int(round(im.height * scale))))
    if (nw, nh) != im.size:
        im = im.resize((nw, nh), Image.Resampling.LANCZOS)

    # Place subject onto padded 512x512 foreground canvas FIRST so outline expands smoothly into margins (never clipped!)
    fg_canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    ox = (512 - im.width) // 2
    oy = (512 - im.height) // 2
    fg_canvas.alpha_composite(im, (ox, oy))
    if already_transparent and outline:
        fg_arr = np.asarray(fg_canvas, dtype=np.uint8).copy()
        fg_a_arr = fg_arr[:, :, 3]
        if (fg_a_arr >= 128).any():
            fg_a_arr[(fg_a_arr > 0) & (fg_a_arr < 128)] = 0
            fg_canvas = Image.fromarray(fg_arr, mode="RGBA")

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    if outline:
        # True circular Euclidean die-cut outline (never boxy MaxFilter square corners!) with smooth anti-aliased edge
        fg_a = fg_canvas.getchannel("A")
        mask_arr = (np.asarray(fg_a, dtype=np.uint8) >= 128)
        rad = 8
        padded = np.pad(mask_arr, rad, mode="constant", constant_values=False)
        dilated = np.zeros_like(mask_arr, dtype=bool)
        for dy in range(-rad, rad + 1):
            for dx in range(-rad, rad + 1):
                if dx * dx + dy * dy <= rad * rad:
                    dilated |= padded[rad + dy : rad + dy + 512, rad + dx : rad + dx + 512]
        expanded = Image.fromarray((dilated.astype(np.uint8) * 255), mode="L").filter(ImageFilter.GaussianBlur(0.65))
        border_layer = Image.new("RGBA", (512, 512), (255, 255, 255, 255))
        border_layer.putalpha(expanded)
        canvas.alpha_composite(border_layer, (0, 0))
    canvas.alpha_composite(fg_canvas, (0, 0))

    for q in (92, 84, 72):
        out = io.BytesIO()
        canvas.save(out, format="WEBP", quality=q, method=4)
        data = out.getvalue()
        if len(data) <= 500_000:
            return data
    return data


def slice_sticker_sheet(img_bytes: bytes, cols: int = 2, rows: int = 2) -> list[bytes]:
    """Smartly slice a generated 2x2 (4) or 3x2 (6) sticker sheet into individual 512x512 RGBA WebP die-cut stickers.
    1) Trims outer white margins so off-center sheets align properly.
    2) Searches a wide +-18% band around each nominal grid seam and picks the center of the widest white gutter valley."""
    with Image.open(io.BytesIO(img_bytes)) as raw_im:
        rgba = ImageOps.exif_transpose(raw_im).convert("RGBA")
    a_arr = np.asarray(rgba.getchannel("A"), dtype=np.uint8)
    has_alpha = float(np.mean(a_arr <= 36)) >= 0.05
    if has_alpha:
        rgb = Image.alpha_composite(Image.new("RGBA", rgba.size, (255, 255, 255, 255)), rgba).convert("RGB")
    else:
        rgb = rgba.convert("RGB")
    arr = np.asarray(rgb, dtype=np.float32)

    # 1. Trim outer uniform white/studio sheet margins before computing grid splits
    is_studio_bg = False
    bg_med = np.array([255.0, 255.0, 255.0], dtype=np.float32)
    if not has_alpha and arr.shape[0] > 0 and arr.shape[1] > 0:
        perim = np.concatenate([arr[0, :, :], arr[-1, :, :], arr[:, 0, :], arr[:, -1, :]], axis=0)
        bg_med = np.median(perim, axis=0)
        is_studio_bg = (
            float(bg_med.min()) >= 200.0
            and float(np.mean(np.linalg.norm(perim - bg_med, axis=1) <= 24.0)) >= 0.70
        )
    if is_studio_bg:
        bg_dist = np.linalg.norm(arr - bg_med, axis=2)
        non_white = (arr.min(axis=2) < 238.0) & (bg_dist > 18.0)
    else:
        non_white = arr.min(axis=2) < 238.0
    ys = np.where(non_white.any(axis=1))[0]
    xs = np.where(non_white.any(axis=0))[0]
    if len(ys) > 20 and len(xs) > 20:
        h0, w0, _ = arr.shape
        x0 = max(0, int(xs[0]) - 6)
        y0 = max(0, int(ys[0]) - 6)
        x1 = min(w0, int(xs[-1]) + 7)
        y1 = min(h0, int(ys[-1]) + 7)
        rgb = rgb.crop((x0, y0, x1, y1))
        rgba = rgba.crop((x0, y0, x1, y1))
        arr = np.asarray(rgb, dtype=np.float32)

    h, w, _ = arr.shape
    if is_studio_bg:
        bg_dist = np.linalg.norm(arr - bg_med, axis=2)
        x_prof = (bg_dist <= 16.0).mean(axis=0) * 255.0
        y_prof = (bg_dist <= 16.0).mean(axis=1) * 255.0
    else:
        luma = arr.mean(axis=2)  # 0..255 (255 = pure white empty gutter)
        x_prof = luma.mean(axis=0)
        y_prof = luma.mean(axis=1)

    def _find_seams(length: int, parts: int, axis_profile: np.ndarray) -> list[int]:
        pts = [0]
        band = max(8, int(length * 0.18))
        for i in range(1, parts):
            nom = int(round(length * i / parts))
            lo = max(pts[-1] + 24, nom - band)
            hi = min(length - 24, nom + band)
            if hi > lo:
                seg = axis_profile[lo:hi]
                peak = float(seg.max())
                # Prefer the center of the widest contiguous near-peak white gutter run!
                is_gutter = seg >= max(246.0, peak - 2.0)
                best_run_len = 0
                best_center = -1
                cur_start = -1
                for idx_g, flag in enumerate(is_gutter):
                    if flag and cur_start < 0:
                        cur_start = idx_g
                    elif not flag and cur_start >= 0:
                        rlen = idx_g - cur_start
                        if rlen > best_run_len:
                            best_run_len = rlen
                            best_center = cur_start + rlen // 2
                        cur_start = -1
                if cur_start >= 0:
                    rlen = len(is_gutter) - cur_start
                    if rlen > best_run_len:
                        best_run_len = rlen
                        best_center = cur_start + rlen // 2
                best = (lo + best_center) if best_center >= 0 else (lo + int(np.argmax(seg)))
            else:
                best = nom
            pts.append(best)
        pts.append(length)
        return pts

    x_pts = _find_seams(w, max(1, int(cols)), x_prof)
    y_pts = _find_seams(h, max(1, int(rows)), y_prof)

    out_stickers: list[bytes] = []
    for r in range(len(y_pts) - 1):
        for c in range(len(x_pts) - 1):
            cell = rgba.crop((x_pts[c], y_pts[r], x_pts[c + 1], y_pts[r + 1]))
            cw, ch = cell.size
            if cw > 40 and ch > 40:
                cell = cell.crop((2, 2, cw - 2, ch - 2))
            cbuf = io.BytesIO()
            cell.save(cbuf, format="PNG")
            out_stickers.append(convert_image_to_sticker_webp(cbuf.getvalue(), outline=True))
    return out_stickers


# Pause before the art director's second round when no vision model could look at the references.
ART_DIRECTOR_RETRY_SEC = 20.0
# Statuses in which a background order can still take a correction
_AMENDABLE_STATUSES = ("queued", "running", "qa_repair", "clarification_edit")


async def _refund_job_quota(job: "ArtJob") -> None:
    """A picture that never reached the chat does not cost the limit."""
    if job.refunded or job.delivered or job.quota_refund is None:
        return
    try:
        job.refunded = bool(await job.quota_refund())
    except Exception as e:  # noqa: BLE001
        log.debug("art quota refund for %s failed: %s", job.job_id, e)


def _has_caption(caption, lines):
    def _norm(s: str) -> str:
        return " ".join(str(s or "").casefold().replace("ё", "е").split())
    words = _norm(caption)
    return bool(words) and any(
        _norm(" ".join(lines[i:j])) == words
        for i in range(len(lines)) for j in range(i + 1, len(lines) + 1)
    )


def _reference_gaps(count: int, slots: list[int], edit_mode: bool, *, require_any: bool = True) -> str:
    missing = [f"#{i}" for i in range(1, count + 1) if i not in slots]
    if not missing:
        return ""
    gaps = ", ".join(missing)
    if require_any and not slots:
        raise RuntimeError(f"Не удалось загрузить ни один из указанных референсов: {gaps}")
    if edit_mode and 1 not in slots:
        raise RuntimeError(f"Исходник правки #1 недоступен. Не загружены: {gaps}")
    return f"Не загружены референсы {gaps}. Номера остальных сохранены."


def _reference_gaps_en(count: int, slots: list[int], *, reindexed: bool = False) -> str:
    missing = [f"#{i}" for i in range(1, count + 1) if i not in slots]
    if not missing:
        return ""
    if reindexed:
        return (
            f"Note: Requested reference slot(s) {', '.join(missing)} failed to load; "
            f"attached images are re-indexed sequentially Image #1..{len(slots)} above."
        )
    return f"Note: Reference(s) {', '.join(missing)} failed to load; attached images keep their original slot numbers above."


def _scene_with_cast(prompt: str, cast: list[str]) -> str:
    """Replace legacy CAST sections with the structured roster."""
    if not cast:
        return prompt.strip()
    lines: list[str] = []
    in_cast = False
    for line in prompt.splitlines():
        stripped = line.strip()
        header = stripped.lstrip("#* ").rstrip("* ").upper()
        if header in ("CAST", "CAST:") or (header.startswith("CAST (") and header.endswith(("):", ")"))):
            in_cast = True
            continue
        if in_cast:
            if not stripped or line.lstrip().startswith(("- ", "* ")):
                continue
            in_cast = False
        lines.append(line)
    return "\n".join(lines).strip() + "\n\nCAST (who is who, not text for the picture):\n" + "\n".join(
        f"- {member}" for member in cast)


@dataclass
class ArtJob:
    job_id: str
    chat_id: int
    user_id: int
    user_name: str
    raw_request: str
    status: str = "queued"  # queued | running | qa_repair | clarification_edit | delivering | done | failed
    model: str = ""
    refs_count: int = 0
    refs_planned: list[str] = field(default_factory=list)
    qa_verdict: str = ""
    error: str = ""
    delivered: bool = False
    reply_to_msg_id: int = 0
    stage_generation_started: bool = False
    pending_clarifications: list[str] = field(default_factory=list)
    applied_clarifications_count: int = 0
    late_edit_applied: bool = False
    created_at: float = field(default_factory=time.time)
    last_heartbeat_at: float = field(default_factory=time.time)
    finished_at: float = 0.0
    requested_revision: int = 1
    rendered_revision: int = 0
    qa_revision: int = 0
    delivered_revision: int = 0
    chain_spec: list[str] = field(default_factory=list)
    # Set by whoever charged the limit for this picture: an async no-arg callable that gives the charge back.
    quota_refund: Any = None
    refunded: bool = False
    # v15.2: the order as the person wrote it: {"msg_id", "author", "text", "reply_to"}
    ask: dict[str, Any] = field(default_factory=dict)
    origin_turn_id: str = ""
    delivery_callback: Any = field(default=None, repr=False)
    project_id: str = ""
    artifact: Optional[dict] = None
    render_task: Optional[asyncio.Task] = field(default=None, repr=False)
    pause_gate: Optional[asyncio.Event] = field(default=None, repr=False)
    receipt_ids: list[int] = field(default_factory=list)
    avatars: Optional[dict] = None
    qa_status: str = ""  # passed | passed_with_notes | failed | skipped | off

    def touch(self, status: Optional[str] = None) -> None:
        self.last_heartbeat_at = time.time()
        if status is not None:
            self.status = status

    @property
    def full_order(self) -> str:
        source = str(self.ask.get("text") or "").strip()[:3000]
        req = self.raw_request.strip()[:3000]
        return "\n".join(dict.fromkeys(filter(None, (source, req))))

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "chat_id": self.chat_id,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "raw_request": self.raw_request[:140],
            "status": "paused" if self.pause_gate and not self.finished_at else self.status,
            "model": self.model,
            "avatars": self.avatars,
            "refs_count": self.refs_count,
            "refs_planned": list(self.refs_planned[:10]),
            "qa_verdict": self.qa_verdict,
            "error": self.error[:200],
            "reply_to_msg_id": int(self.reply_to_msg_id or 0),
            "stage_generation_started": bool(self.stage_generation_started),
            "pending_clarifications": list(self.pending_clarifications[-4:]),
            "applied_clarifications_count": int(self.applied_clarifications_count or 0),
            "late_edit_applied": bool(self.late_edit_applied),
            "requested_revision": int(self.requested_revision),
            "rendered_revision": int(self.rendered_revision),
            "qa_revision": int(self.qa_revision),
            "delivered_revision": int(self.delivered_revision),
            "last_heartbeat_at": self.last_heartbeat_at,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


ORDER_CONTEXT_LINES = 12


def _order_line(row: dict[str, Any], *, mark: bool = False) -> str:
    """One chat message for the art director: who, what they wrote, what was in the picture."""
    who = "Славик" if row.get("is_bot") else (re.sub(r"\s+", " ", str(row.get("sender_name") or "?")).strip()[:28] or "?")
    # Never chop the user's own order message mid-script (mark=True keeps up to 1200 chars!)
    lim = 1200 if mark else 280
    txt = re.sub(r"\s+", " ", str(row.get("text") or "")).strip()[:lim]
    if row.get("media_type"):
        md = _clean_ref_desc(row.get("media_desc") or "", max_len=180)
        txt = (txt + f" [{row['media_type']}{': ' + md if md else ''}]").strip()
    if not txt:
        return ""
    return f"#{int(row.get('msg_id') or 0)} {who}: {txt}" + ("   ← ЗАКАЗ" if mark else "")


_NOOP_EDIT_HEDGES_RE = re.compile(
    r"(?:,\s*if\s+(?:present|any|applicable)\b|\bchange\s+nothing\s+else\.?)",
    re.I,
)
_LIMB_REPOSE_FIX_RE = re.compile(
    r"\b(?:"
    r"(?:move|remove|erase|reposition|tuck|shift|relocate|hide|swap|flip)(?:\s+\S+){0,3}\s+(?:hand|hands|arm|arms|leg|legs|limb|limbs)"
    r"|(?:extra|third|fourth|duplicate|detached|floating)(?:\s+\S+){0,2}\s+(?:hand|hands|arm|arms|leg|legs|limb|limbs)"
    r"|repose|relocat\w*|reposition\w*|chirality|mirrored\s+(?:hand|hands|arm|arms)|reversed\s+thumb"
    r"|two\s+(?:right|left)\s+hands|behind\s+(?:her|his|their)\s+back"
    r")\b"
    r"|(?:перестав\w*|убер\w*|убра\w*|отвед\w*|спря\w*|перенес\w*|сотр\w*|стер\w*)(?:\s+\S+){0,3}\s+(?:рук[ауи]|кист[ьи]|ног[ауи]|конечност\w*)"
    r"|(?:лишн\w*|треть\w*|оторван\w*|зеркальн\w*|вывернут\w*)(?:\s+\S+){0,2}\s+(?:рук[ауи]|кист[ьи]|ног[ауи]|конечност\w*)"
    r"|хиральн\w*|две\s+(?:прав|лев)\w+\s+(?:руки|кисти)|правая\s+кисть\s+на\s+левой|левая\s+кисть\s+на\s+правой",
    re.I,
)
_CONFLICTING_PRESERVE_RE = re.compile(
    r"(?:,\s*)?\bPreserve\s+(?:the\s+)?original\s+(?:contact\s+)?positions?\b[^,.;\n]*"
    r"|(?:,\s*)?\b(?:exact|original|current)\s+(?:hand|arm|leg|limb|body)\s+(?:pose|poses|position|positions|placement)\b[^,.;\n]*"
    r"|(?:,\s*)?\bpose\s+of\s+(?:the\s+)?(?:hands?|arms?|legs?)\b[^,.;\n]*",
    re.I,
)
_PRESERVE_POSE_ITEM_RE = re.compile(
    r"\b(?:(?:the|their|her|his|character(?:'s)?|original|exact|current)\s+)*"
    r"(?:contact\s+positions?|hand\s+positions?|arm\s+positions?|leg\s+positions?|poses?)\b",
    re.I,
)


def _clean_preserve_block(block: str) -> str:
    cleaned = _CONFLICTING_PRESERVE_RE.sub("", block)
    cleaned = _PRESERVE_POSE_ITEM_RE.sub("", cleaned)
    cleaned = re.sub(r"\b(?:Also\s+keep|Keep)\s+(?:and\s+)?(?=[.,;\n]|$)", "", cleaned, flags=re.I)
    cleaned = re.sub(r"(?:,\s*)+\band\b(?=\s*[.,;\n]|$)", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\band\s+(?:,\s*)+", "", cleaned, flags=re.I)
    cleaned = re.sub(r"(:\s*)(?:,\s*)+", r"\1", cleaned)
    cleaned = re.sub(r",\s*,+", ",", cleaned)
    cleaned = re.sub(r"\s*,\s*\.", ".", cleaned)
    cleaned = re.sub(r"\.\s*\.", ".", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r" +\n", "\n", cleaned)
    return cleaned.strip()


def _strip_conflicting_preserve_clauses(text: str) -> str:
    pattern = re.compile(
        r"(?im)^((?:Preserve|Keep)\s*:.*?)(?=\n(?:Base Reference|Change|Constraints|REFERENCE INDEX|Target scene intent|Preserve|Keep)\s*:|\n{2,}|\Z)",
        flags=re.S,
    )
    if not pattern.search(text):
        return text.strip()
    out = pattern.sub(lambda m: _clean_preserve_block(m.group(1)), text)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip()


def _truncate_clean(text: str, limit: int = 1400) -> str:
    """Truncate text cleanly on a sentence or word boundary without splitting mid-word."""
    s = str(text or "").strip()
    if len(s) <= limit:
        return s
    head = s[:limit]
    ends = [m.end() for m in re.finditer(r"(?<!\d)[.!?…]+[»\"')\]*]*(?=\s|$)", head)]
    if ends and ends[-1] >= limit // 2:
        return head[: ends[-1]].rstrip()
    ws = re.search(r"\s+\S*$", head)
    if ws and ws.start() >= limit // 3:
        return head[: ws.start()].rstrip()
    return head.rstrip()


def _remap_prompt_ref_slots(prompt_text: str, slot_to_phys: dict[int, int]) -> str:
    """Remap `Image #N` / `Image N` tokens inside a prompt body when reference slots were skipped."""
    def _sub(m: re.Match[str]) -> str:
        n = int(m.group(1))
        if n in slot_to_phys:
            return f"Image #{slot_to_phys[n]}"
        return f"unavailable reference (requested slot #{n})"
    return re.sub(r"\bImage\s*#?(\d+)\b", _sub, str(prompt_text or ""))


def _build_qa_repair_prompt(
    prompt: str,
    hint: str,
    *,
    edit_mode: bool = False,
    in_place: bool = False,
    ref_labels: Optional[list[str]] = None,
) -> str:
    """Build a direct, front-loaded repair prompt so the image model applies the fix visibly.
    When `in_place=True`, Reference #1 is the first render itself — preserve its good composition/scene and fix ONLY the defect!"""
    raw_h = re.sub(r"\s+", " ", str(hint or "")).strip()
    if "|| FIX:" in raw_h:
        prob_p, fix_p = (s.strip() for s in raw_h.split("|| FIX:", 1))
        fix_clean = f"{fix_p} | Issues to eliminate: {prob_p}" if (fix_p and prob_p) else (fix_p or prob_p)
    else:
        fix_clean = raw_h
    base = str(prompt or "").strip()
    needs_limb_repose = bool(_LIMB_REPOSE_FIX_RE.search(fix_clean))
    if in_place:
        base_clean = _NOOP_EDIT_HEDGES_RE.sub("", base).strip()
        if needs_limb_repose:
            base_clean = _strip_conflicting_preserve_clauses(base_clean)

        def _remap_in_place_ref(m: re.Match[str]) -> str:
            n = int(m.group(1))
            if 1 <= n <= 5:
                return f"Image #{n + 1}"
            if n >= 6:
                return "omitted reference"
            return m.group(0)

        base_clean = re.sub(r"\bImage\s*#?(\d+)\b", _remap_in_place_ref, base_clean)
        base_clean = _truncate_clean(base_clean, 1400)
        remapped = ["Image #1: current draft render to repair in-place (keep its composition, framing, lighting, art style, and all correct elements intact)."]
        for idx_r, lbl in enumerate((ref_labels or [])[:5], 2):
            short_l = re.sub(r"^(?:Reference image|Image)\s*#\d+\s*:?\s*", "", str(lbl), flags=re.I).strip()
            remapped.append(f"Image #{idx_r}: original reference {short_l}" if short_l else f"Image #{idx_r}: original character/style reference")
        return (
            f"IN-PLACE TARGETED REPAIR OF IMAGE #1 (visibly fix ONLY the listed issues while preserving the rest of Image #1 cleanly): "
            f"{fix_clean}\n\n"
            f"Target scene intent: {base_clean}\n\n"
            "REFERENCE INDEX:\n" + "\n".join(remapped)
        )
    if edit_mode:
        base = _NOOP_EDIT_HEDGES_RE.sub("", base).strip()
        if needs_limb_repose:
            base = _strip_conflicting_preserve_clauses(base)
        return (
            f"PRIORITY EDIT FIX (MUST BE VISIBLY APPLIED — redraw the affected region cleanly instead of leaving it unchanged): "
            f"{fix_clean}\n\n{base}"
        )
    return f"CRITICAL REQUIREMENTS (MUST BE CORRECT IN THIS IMAGE): {fix_clean}\n\n{base}"


_MUSE_META_EDIT_VERBS_RE = re.compile(
    r"\b(?:in-place\s+targeted\s+repair(?:\s+of\s+image\s*#?1)?|priority\s+edit\s+fix|additional\s+direction|"
    r"issues\s+to\s+eliminate|fix(?:ing|ed)?|repair(?:ing|ed)?|redraw(?:ing|n)?|replace(?:ing|d)?|"
    r"remove(?:ing|d)?|erase(?:ing|d)?|correct(?:ing|ed)?|edit(?:ing|ed)?|update(?:ing|d)?|"
    r"visibly\s+apply(?:\s+only)?|leave\s+the\s+rest\s+untouched)\b",
    re.I,
)


def _format_defect_location(where: str) -> str:
    """Normalize a QA defect location string into clean single-bracket form `[where]` without double brackets."""
    s = re.sub(r"\s+", " ", str(where or "")).strip()
    if not s:
        return ""
    s = re.sub(r"^\[+\s*", "", s)
    s = re.sub(r"\s*\]+$", "", s)
    s = re.sub(r"^([A-Za-zА-Яа-я0-9_/\- ,]{1,24})\]\s*[,:\-—]?\s*", r"\1: ", s)
    s = s.replace("[", "(").replace("]", ")")
    s = re.sub(r"\s+", " ", s).strip(" :;,-|")
    return f"[{s}]" if s else ""


def _build_muse_repair_prompt(
    prompt: str,
    hint: str,
    *,
    ref_labels: Optional[list[str]] = None,
) -> str:
    """Build ONE flowing, pure-English positive visual scene paragraph for Muse Image 2 (`/v1/images/edits`).
    Avoids structured checklists ('1) [TR] ...'), Russian tags, 'Reference guide:' blocks, and chatty edit verbs
    ('fix/redraw/replace') that trigger Muse's chat front-end into text-only HTTP 502 replies, while preserving
    exact localized visual details and capping references to MUSE_IMAGE_MAX_REFS (4 total)."""
    raw_h = re.sub(r"\s+", " ", str(hint or "")).strip()
    if "|| FIX:" in raw_h:
        _, fix_p = (s.strip() for s in raw_h.split("|| FIX:", 1))
        fix_clean = fix_p or raw_h
    else:
        fix_clean = raw_h

    def _clean_bracket_tag(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        if re.search(r"[А-Яа-яЁё]", inner):
            return " "
        inner = re.sub(r"\b(?:TL|TR|BL|BR)\b", "", inner).strip(" ,:;-|[]")
        return f" ({inner}) " if (inner and len(inner) <= 45) else " "

    fix_visual = re.sub(r"(?:^|[;\n])\s*\d+\)\s*", ". ", fix_clean)
    fix_visual = re.sub(r"\[+([^\[\]]*(?:\[[^\[\]]*\][^\[\]]*)*)\]+", _clean_bracket_tag, fix_visual)
    fix_visual = _MUSE_META_EDIT_VERBS_RE.sub("", fix_visual)
    fix_visual = re.sub(r"[А-Яа-яЁё]+(?:[\s,.:;\-—()\"«»]+[А-Яа-яЁё]+)*", " ", fix_visual)
    fix_visual = re.sub(r"\s*[|;]+\s*", ". ", fix_visual)
    fix_visual = re.sub(r"\s*\.\s*\.+", ". ", fix_visual)
    fix_visual = re.sub(r"\(\s*\)", "", fix_visual)
    fix_visual = re.sub(r"\s+", " ", fix_visual).strip(" .,:;,-|")
    if not fix_visual:
        fix_visual = re.sub(r"\s+", " ", _MUSE_META_EDIT_VERBS_RE.sub("", fix_clean)).strip(" .,:;,-|") or fix_clean

    base_clean = _NOOP_EDIT_HEDGES_RE.sub("", str(prompt or "").strip()).strip()
    if bool(_LIMB_REPOSE_FIX_RE.search(fix_clean)):
        base_clean = _strip_conflicting_preserve_clauses(base_clean)

    max_extra = max(0, MUSE_IMAGE_MAX_REFS - 1)

    def _remap_muse_ref(m: re.Match[str]) -> str:
        n = int(m.group(1))
        if 1 <= n <= max_extra:
            return f"reference #{n + 1}"
        if n > max_extra:
            return "omitted reference"
        return m.group(0)

    base_clean = re.split(r"\n\s*REFERENCE INDEX\b", base_clean, maxsplit=1, flags=re.I)[0]
    base_clean = re.sub(r"\bImage\s*#?(\d+)\b", _remap_muse_ref, base_clean)
    base_clean = re.sub(r"\s+", " ", base_clean).strip()
    base_clean = _truncate_clean(base_clean, 950)

    extra_note = ""
    extra_refs = [str(x).strip() for x in (ref_labels or [])[:max_extra] if str(x).strip()]
    if extra_refs:
        extra_note = " Keep exact character identities, faces, and outfits consistent with the attached character reference images."

    if base_clean:
        return (
            f"{base_clean.rstrip('.')}, matching the exact composition, framing, art style, lighting, color palette, "
            f"background, and unaffected characters of the reference image. "
            f"Clearly show these exact visual details: {fix_visual.rstrip('.')}.{extra_note}"
        )
    return (
        "Illustration matching the exact composition, framing, art style, lighting, color palette, background, "
        f"and unaffected characters of the reference image. Clearly show: {fix_visual.rstrip('.')}.{extra_note}"
    )


class ArtRenderService:
    """Share the existing director and synchronous sandbox renderer across output targets."""
    def __init__(self, ctx, target: OutputTarget):
        self.pipeline = ctx.art
        self.target = target
        self.registry = registry_for(ctx) if isinstance(target, ProjectTarget) else None

    def spawn(self, *, sheet=False, **kwargs):
        if self.registry:
            kwargs["render_service"] = self
        spawn = self.pipeline.spawn_sticker_pack_sheet if sheet else self.pipeline.spawn_background_art
        return spawn(**kwargs)

    async def project_result(self, ctx, job):
        from .harness import record_call_effect
        record_call_effect("art_job", job.job_id)
        if ctx.project_runtime:
            ctx.project_runtime.track_child(job, job.render_task)
            return json.dumps(dict(job_id=job.job_id, status="waiting_child"))
        await job.render_task
        return json.dumps(job.artifact or dict(ok=False, error=job.error), ensure_ascii=False)

    async def render(self, **kwargs):
        return await self.pipeline.generate_sync(**kwargs)

    async def save(self, data, mime, *, filename="", **metadata):
        suffix = {"image/webp": ".webp", "image/jpeg": ".jpg"}.get(mime, ".png")
        name = filename or f"art_{uuid.uuid4().hex}{suffix}"
        ref = await self.registry.run(self.registry.write_artifact, name, data, producer="art",
                                      mime=mime, **metadata)
        return staged(ref)


class ArtPipeline:
    """Pocket_bitik-inspired art pipeline: Prompt Master + Avatars/Fandom/Web Refs + Visual QA + Background Jobs."""

    def __init__(self, settings: Settings, db: Database, llm: LLMClient, sender: AntiBanSender, media_gate: Any = None, sticker_pack: Any = None, vec_mem: Any = None, quotas: Any = None, memory_engine: Any = None, ops: Any = None):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.sender = sender
        self.media_gate = media_gate
        self.sticker_pack = sticker_pack
        self.vec_mem = vec_mem
        self.quotas = quotas
        self.memory_engine = memory_engine or getattr(db, "memory_engine", None)
        self.ops = ops
        self.jobs: list[ArtJob] = []
        self._tasks: set[asyncio.Task] = set()
        self._task_specs: dict[asyncio.Task, tuple[ArtJob, dict[str, Any]]] = {}
        self._persist_lock = asyncio.Lock()
        self._draining = False
        self._art_orig_cache_max_files = 60
        self._art_orig_cache_max_bytes = 120 * 1024 * 1024
        self._ref_bytes_cache: OrderedDict[tuple[int, int], tuple[float, bytes, str]] = OrderedDict()
        self._ref_bytes_cache_max = 48
        self._ref_bytes_cache_ttl = 180.0
        self._ref_fetch_inflight: dict[tuple[int, int], asyncio.Future] = {}
        if getattr(settings, "db_path", None) is not None:
            self.fandom_dir = settings.db_path.parent / "fandom"
            self.fandom_dir.mkdir(parents=True, exist_ok=True)
            self.vault_dir = settings.db_path.parent / "media_vault"
            self.vault_dir.mkdir(parents=True, exist_ok=True)
        else:
            self.fandom_dir = Path("data/fandom")
            self.vault_dir = Path("data/media_vault")

    def _art_orig_cache_dir(self) -> Path:
        dbp = getattr(self.settings, "db_path", None)
        if dbp is not None:
            return Path(dbp).parent / "art_originals"
        base = getattr(self.settings, "data_dir", None)
        root = Path(base) if base else Path("data")
        return root / "art_originals"

    def _save_art_original_sync(self, chat_id: int, msg_id: int, raw: bytes, mime: str) -> None:
        if not raw or len(raw) > self._art_orig_cache_max_bytes or int(msg_id or 0) <= 0:
            return
        ext = "png" if "png" in (mime or "").lower() else ("webp" if "webp" in (mime or "").lower() else "jpg")
        cdir = self._art_orig_cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        # Remove any stale extension for same (chat_id, msg_id)
        prefix = f"{int(chat_id)}_{int(msg_id)}."
        for old in cdir.glob(f"{prefix}*"):
            try:
                old.unlink(missing_ok=True)
            except OSError:
                pass
        target = cdir / f"{prefix}{ext}"
        tmp = target.with_suffix(f".{ext}.tmp")
        tmp.write_bytes(raw)
        tmp.replace(target)
        # Enforce BOTH file-count cap and total-bytes cap (LRU by mtime_ns, never evicting the just-written target)
        entries: list[tuple[int, int, Path]] = []
        total_b = 0
        for p in cdir.iterdir():
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            try:
                st = p.stat()
                entries.append((st.st_mtime_ns, st.st_size, p))
                total_b += st.st_size
            except OSError:
                continue
        if len(entries) > self._art_orig_cache_max_files or total_b > self._art_orig_cache_max_bytes:
            entries.sort(key=lambda x: x[0])  # oldest first
            cur_n = len(entries)
            for _mt, sz, p in entries:
                if cur_n <= self._art_orig_cache_max_files and total_b <= self._art_orig_cache_max_bytes:
                    break
                if p == target:
                    continue
                try:
                    p.unlink(missing_ok=True)
                    cur_n -= 1
                    total_b -= sz
                except OSError:
                    pass

    def load_art_original_sync(self, chat_id: int, msg_id: int) -> Optional[tuple[bytes, str]]:
        if int(msg_id or 0) <= 0:
            return None
        cdir = self._art_orig_cache_dir()
        if not cdir.is_dir():
            return None
        prefix = f"{int(chat_id)}_{int(msg_id)}."
        for p in cdir.glob(f"{prefix}*"):
            if not p.is_file() or p.name.endswith(".tmp"):
                continue
            try:
                raw = p.read_bytes()
                mime = _sniff_image_mime(raw)
                if raw and mime:
                    try:
                        os.utime(p, None)
                    except OSError:
                        pass
                    return raw, mime
            except OSError:
                continue
        return None

    def _art_deleted_archive_dir(self) -> Path:
        return self.vault_dir.parent / "art_originals_deleted"

    def _trim_deleted_originals_archive(self, ddir: Path, *, max_files: int = 25, max_bytes: int = 50 * 1024 * 1024) -> None:
        if not ddir.is_dir():
            return
        files: list[tuple[float, int, Path]] = []
        total = 0
        for p in ddir.iterdir():
            if not p.is_file():
                continue
            try:
                st = p.stat()
                files.append((st.st_mtime, st.st_size, p))
                total += st.st_size
            except OSError:
                continue
        files.sort(key=lambda x: x[0])
        while files and (len(files) > max_files or total > max_bytes):
            _, sz, oldest = files.pop(0)
            try:
                oldest.unlink(missing_ok=True)
                total -= sz
            except OSError:
                pass

    def purge_art_originals(self, chat_id: int, msg_ids: list[int]) -> int:
        cdir = self._art_orig_cache_dir()
        if not cdir.is_dir():
            return 0
        ddir = self._art_deleted_archive_dir()
        removed = 0
        for mid in msg_ids or ():
            if int(mid or 0) <= 0:
                continue
            for p in cdir.glob(f"{int(chat_id)}_{int(mid)}.*"):
                try:
                    ddir.mkdir(parents=True, exist_ok=True)
                    dst = ddir / f"{int(time.time())}_{p.name}"
                    p.replace(dst)
                    removed += 1
                except OSError:
                    try:
                        p.unlink(missing_ok=True)
                        removed += 1
                    except OSError:
                        pass
        if removed:
            self._trim_deleted_originals_archive(ddir)
        return removed

    async def _archive_generated_to_chat_gallery(
        self, chat_id: int, user_id: int, sent_msg_id: int, img_bytes: bytes, mime: str, title: str, tags: str, desc: str, kind: str = "photo"
    ) -> None:
        """Save generated art/sticker into THIS chat's isolated visual gallery (with dHash dedup + vector indexing)."""
        try:
            dh = await asyncio.to_thread(compute_dhash, img_bytes)
            if dh and await self.db.find_media_by_dhash(chat_id, dh):
                return
            cdir = self.vault_dir / f"chat_{int(chat_id)}"
            cdir.mkdir(parents=True, exist_ok=True)
            ext = "webp" if "webp" in mime else ("png" if "png" in mime else "jpg")
            fp = cdir / f"gen_{int(time.time())}_{uuid.uuid4().hex[:6]}.{ext}"
            await asyncio.to_thread(fp.write_bytes, img_bytes)
            vid = await self.db.save_media_item(
                chat_id=chat_id,
                source_msg_id=int(sent_msg_id or 0),
                media_kind=kind,
                title=title[:140],
                tags=tags[:240],
                note="Создано Славиком по запросу",
                vision_desc=desc[:500],
                file_path=str(fp),
                mime_type=mime,
                added_by=int(user_id or 0),
                dhash=dh,
                source_kind="generated",
                sender_name=self.settings.bot_name,
            )
            if self.vec_mem is not None and vid:
                await self.vec_mem.index_items([{
                    "chat_id": chat_id,
                    "thread_id": 0,
                    "kind": "vault",
                    "ref_id": int(vid),
                    "ts": time.time(),
                    "author": f"галерея #{vid} [{kind}]",
                    "text": f"{title} {tags} {desc}".strip(),
                }])
        except Exception as e:
            log.debug("archive_generated_to_chat_gallery skipped: %s", e)

    async def find_chat_visual_refs(
        self,
        client: Optional[TelegramClient],
        chat_id: int,
        query: str,
        *,
        sender_hint: str = "",
        media_kind: str = "all",
        limit: int = 3,
        download: bool = True,
        min_prob: float = 0.42,
        include_self_generated: bool = True,
        appearance: str = "",
        verify_canon: bool = False,
        ref_type: str = "any",
    ) -> list[dict[str, Any]]:
        """Visual Reference Hunter (strictly scoped to THIS chat_id!):
        Searches across the ENTIRE chat history by name AND/OR appearance (Cyrillic->Latin translit + vector recall).
        Labels provenance transparently (original human upload vs bot-generated past art) without silently hiding data
        by default, so the AI decides based on conversational context. Optionally inspects top candidates on real pixels."""
        q = (query or "").strip()
        app_s = (appearance or "").strip()
        rt = str(ref_type or "any").strip().lower()
        if rt not in ("canon", "fanart", "any"):
            rt = "any"
        if not q and not app_s:
            return []
        if not q:
            q = app_s
        search_combo = f"{q} {app_s}".strip() if app_s else q
        orig_candidates: list[dict[str, Any]] = []
        gen_candidates: list[dict[str, Any]] = []
        seen_vault_ids: set[int] = set()
        seen_msg_ids: set[int] = set()
        sh_low = (sender_hint or "").strip().lstrip("@").lower()

        def _total_cands() -> int:
            return len(orig_candidates) + len(gen_candidates)

        def _push_cand(cand: dict[str, Any]) -> None:
            if cand.get("is_self_generated"):
                gen_candidates.append(cand)
            else:
                orig_candidates.append(cand)

        def _add_vault_row(v: dict[str, Any]) -> None:
            vid = int(v.get("id") or 0)
            if vid <= 0 or vid in seen_vault_ids:
                return
            is_self_gen = is_bot_generated_media_item(v, bot_name=self.settings.bot_name)
            if is_self_gen and not include_self_generated:
                return
            mk = (v.get("media_kind") or "").lower()
            if media_kind != "all" and media_kind not in mk:
                return
            if sh_low and sh_low not in f"{v.get('sender_name','')} {v.get('tags','')} {v.get('title','')}".lower():
                return
            fp = str(v.get("file_path") or "")
            if not fp or not Path(fp).is_file():
                return
            seen_vault_ids.add(vid)
            src_mid = int(v.get("source_msg_id") or 0)
            if src_mid > 0:
                seen_msg_ids.add(src_mid)
            src_tag = (
                "🖌️ СВОЙ ПРОШЛЫЙ АРТ Славика (для правки; в новую сцену бери оригинал)"
                if is_self_gen
                else f"ОРИГИНАЛ {mk} | от: {v.get('sender_name') or '?'}"
            )
            vis_clean = _clean_ref_desc(v.get("vision_desc") or "", max_len=300)
            note_s = re.sub(r"\s+", " ", str(v.get("note") or "")).strip()[:100]
            title_s = re.sub(r"\s+", " ", str(v.get("title") or "")).strip()[:90]
            tags_s = re.sub(r"\s+", " ", str(v.get("tags") or "")).strip()[:80]
            desc = (
                f"[ГАЛЕРЕЯ #{vid} | {src_tag}] "
                f"{title_s}"
                + (f" | теги: {tags_s}" if tags_s else "")
                + (f" | ЧТО НА КАРТИНКЕ: {vis_clean}" if vis_clean else "")
                + (f" | заметка: {note_s}" if note_s and note_s not in title_s else "")
            ).strip()
            search_text = f"{title_s} {tags_s} {vis_clean} {note_s} {v.get('sender_name') or ''}".strip()
            _push_cand({
                "source": "vault",
                "vault_id": vid,
                "msg_id": src_mid,
                "file_path": fp,
                "mime_type": v.get("mime_type") or "image/jpeg",
                "is_self_generated": is_self_gen,
                "label": desc[:480],
                "search_text": search_text,
            })

        def _add_db_msg_row(m: dict[str, Any]) -> None:
            mid = int(m.get("msg_id") or 0)
            if mid <= 0 or mid in seen_msg_ids:
                return
            is_self_gen = is_bot_generated_message(m)
            if is_self_gen and not include_self_generated:
                return
            mt = (m.get("media_type") or "").lower()
            if media_kind == "sticker" and "стикер" not in mt and "sticker" not in mt:
                return
            if media_kind == "photo" and "фото" not in mt and "photo" not in mt and "картин" not in mt:
                return
            if sh_low and sh_low not in f"{m.get('sender_name','')} {m.get('sender_username','')}".lower():
                return
            seen_msg_ids.add(mid)
            src_tag = (
                "🖌️ СВОЙ ПРОШЛЫЙ АРТ Славика (для правки; в новую сцену бери оригинал)"
                if is_self_gen
                else f"ОРИГИНАЛ {mt} | от: {m.get('sender_name') or '?'} (@{m.get('sender_username') or ''})"
            )
            md_clean = _clean_ref_desc(m.get("media_desc") or "", max_len=280)
            txt_s = re.sub(r"\s+", " ", str(m.get("text") or "")).strip()[:140]
            desc = (
                f"[ЧАТ #{mid} | {src_tag}] "
                + (f"подпись: {txt_s} | " if txt_s else "")
                + (f"ЧТО НА КАРТИНКЕ: {md_clean}" if md_clean else "(описания нет — при сомнении осмотри через chat_inspect_image)")
            ).strip()
            search_text = f"{txt_s} {md_clean} {m.get('sender_name') or ''} {m.get('sender_username') or ''}".strip()
            _push_cand({
                "source": "msg",
                "msg_id": mid,
                "is_self_generated": is_self_gen,
                "label": desc[:480],
                "search_text": search_text,
            })

        # Include the actual Telegram anchor even when its caption has no matching words.
        if getattr(self.db, "conn", None) is not None:
            from .visual_identity import sightings, brief
            try:
                for sight in await sightings(self.db, chat_id, query=q, limit=6):
                    row = await self.db.get_message_by_id(chat_id, sight["msg_id"])
                    if row:
                        _add_db_msg_row(dict(row, media_desc=brief([sight]) + " " + (row.get("media_desc") or "")))
            except Exception as exc:
                log.debug("visual anchors unavailable: %s", exc)
        # 1a. PRIORITY: Query + appearance matched Media Vault strictly for THIS chat (no 120-row cutoff!)
        try:
            q_vault = await self.db.search_media_vault(
                search_combo, limit=30, chat_id=chat_id,
                exclude_generated=(not include_self_generated), strict_chat_id=True,
            )
            for v in q_vault:
                _add_vault_row(v)
            if app_s and app_s.lower() != q.lower():
                a_vault = await self.db.search_media_vault(
                    app_s, limit=20, chat_id=chat_id,
                    exclude_generated=(not include_self_generated), strict_chat_id=True,
                )
                for v in a_vault:
                    _add_vault_row(v)
        except Exception as e:
            log.debug("Ref hunter query vault scan skipped: %s", e)

        # 1b. PRIORITY: Semantic vector hits across historical vault items in this chat
        if self.vec_mem is not None and hasattr(self.vec_mem, "hybrid_search"):
            try:
                vh_res = await self.vec_mem.hybrid_search(chat_id, search_combo, kinds=["vault"], limit=15, use_rerank=False)
                for hit in (vh_res.get("hits") or [] if isinstance(vh_res, dict) else []):
                    rid = int(hit.get("ref_id") or 0)
                    if rid > 0 and rid not in seen_vault_ids:
                        v_row = await self.db.get_media_item_for_chat(rid, chat_id)
                        if v_row and int(v_row.get("chat_id") or 0) in (int(chat_id), 0):
                            _add_vault_row(v_row)
            except Exception as e:
                log.debug("Ref hunter vec vault scan skipped: %s", e)

        # 1c. PRIORITY: Query + appearance matched historical DB visual messages
        try:
            q_msgs = await self.db.search_media_messages_for_chat(
                chat_id, search_combo, limit=25, exclude_bot=(not include_self_generated)
            )
            for m in q_msgs:
                _add_db_msg_row(m)
            if app_s and app_s.lower() != q.lower():
                a_msgs = await self.db.search_media_messages_for_chat(
                    chat_id, app_s, limit=15, exclude_bot=(not include_self_generated)
                )
                for m in a_msgs:
                    _add_db_msg_row(m)
        except Exception as e:
            log.debug("Ref hunter query DB media scan skipped: %s", e)

        # 1d. PRIORITY: Live Telegram historical search for query tokens (catches older photos not yet in DB!)
        if client is not None and _total_cands() < 84:
            try:
                _tg_stop = {"нарисуй", "сделай", "стикер", "фото", "картинка", "образ", "персонаж"}
                raw_tg = [w for w in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}", q) if w.lower() not in _tg_stop]
                q_toks: list[str] = []
                for w in raw_tg[:2]:
                    q_toks.append(w)
                    wl = ru_to_lat(w)
                    if wl and wl.lower() != w.lower() and len(wl) >= 3 and len(q_toks) < 3:
                        q_toks.append(wl)
                for tok in q_toks[:3]:
                    async for m in client.iter_messages(chat_id, search=tok, limit=12):
                        if not m or not m.media or int(m.id) in seen_msg_ids:
                            continue
                        is_self_tg = is_bot_generated_message(m)
                        if is_self_tg and not include_self_generated:
                            continue
                        is_ph = isinstance(m.media, MessageMediaPhoto)
                        is_st = False
                        st_info = ""
                        if isinstance(m.media, MessageMediaDocument) and m.media.document:
                            attrs = m.media.document.attributes or []
                            st_attr = next((a for a in attrs if isinstance(a, DocumentAttributeSticker)), None)
                            if st_attr:
                                is_st = True
                                ss = getattr(st_attr, "stickerset", None)
                                ss_id = getattr(ss, "short_name", "") or getattr(ss, "id", "")
                                st_info = f"стикер {getattr(st_attr, 'alt', '')} pack={ss_id}"
                        if not is_ph and not is_st:
                            continue
                        if media_kind == "sticker" and not is_st:
                            continue
                        if media_kind == "photo" and not is_ph:
                            continue
                        snd = await m.get_sender()
                        sn = f"{getattr(snd, 'first_name', '') or ''} {getattr(snd, 'last_name', '') or ''}".strip() if snd else ""
                        su = getattr(snd, "username", "") or "" if snd else ""
                        if sh_low and sh_low not in f"{sn} {su}".lower():
                            continue
                        seen_msg_ids.add(int(m.id))
                        kind_s = "стикер" if is_st else "фото"
                        src_tag = "🖌️ СВОЙ ПРОШЛЫЙ АРТ" if is_self_tg else f"ОРИГИНАЛ {kind_s} | от: {sn or '?'} (@{su})"
                        raw_t = re.sub(r"\s+", " ", str(m.raw_text or "")).strip()[:160]
                        desc = f"[ЧАТ #{m.id} | {src_tag}] {st_info} {raw_t}".strip()
                        _push_cand({
                            "source": "msg",
                            "msg_id": int(m.id),
                            "tg_msg": m,
                            "is_self_generated": is_self_tg,
                            "label": desc[:480],
                            "search_text": f"{st_info} {raw_t} {sn} {su}".strip(),
                        })
            except Exception as e:
                log.debug("Ref hunter live TG search skipped: %s", e)

        # 2. Recent per-chat Visual Gallery (only fill remaining budget up to 96)
        if len(orig_candidates) < 76:
            try:
                v_rows = await self.db.list_chat_media_only(
                    chat_id, limit=50, exclude_generated=(not include_self_generated)
                )
                for v in v_rows:
                    _add_vault_row(v)
            except Exception as e:
                log.debug("Ref hunter vault scan skipped: %s", e)

        # 3. Recent stored visual messages in DB strictly for THIS chat_id
        if len(orig_candidates) < 84:
            try:
                m_rows = await self.db.list_media_messages_for_chat(
                    chat_id, limit=50, exclude_bot=(not include_self_generated)
                )
                for m in m_rows:
                    _add_db_msg_row(m)
            except Exception as e:
                log.debug("Ref hunter DB media scan skipped: %s", e)

        # 4. Live Telegram recent stickers & photos ONLY if candidate budget still has room (<92)
        if client is not None and _total_cands() < 92:
            try:
                tg_msgs = await client.get_messages(chat_id, limit=60)
                for m in (tg_msgs or []):
                    if _total_cands() >= 96:
                        break
                    if not m or not m.media or int(m.id) in seen_msg_ids:
                        continue
                    is_self_tg = is_bot_generated_message(m)
                    if is_self_tg and not include_self_generated:
                        continue
                    is_ph = isinstance(m.media, MessageMediaPhoto)
                    is_st = False
                    st_info = ""
                    if isinstance(m.media, MessageMediaDocument) and m.media.document:
                        attrs = m.media.document.attributes or []
                        st_attr = next((a for a in attrs if isinstance(a, DocumentAttributeSticker)), None)
                        if st_attr:
                            is_st = True
                            ss = getattr(st_attr, "stickerset", None)
                            ss_id = getattr(ss, "short_name", "") or getattr(ss, "id", "")
                            st_info = f"стикер {getattr(st_attr, 'alt', '')} pack={ss_id}"
                    if not is_ph and not is_st:
                        continue
                    if media_kind == "sticker" and not is_st:
                        continue
                    if media_kind == "photo" and not is_ph:
                        continue
                    snd = await m.get_sender()
                    sn = f"{getattr(snd, 'first_name', '') or ''} {getattr(snd, 'last_name', '') or ''}".strip() if snd else ""
                    su = getattr(snd, "username", "") or "" if snd else ""
                    if sh_low and sh_low not in f"{sn} {su}".lower():
                        continue
                    seen_msg_ids.add(int(m.id))
                    kind_s = "стикер" if is_st else "фото"
                    src_tag = "🖌️ СВОЙ ПРОШЛЫЙ АРТ" if is_self_tg else f"ОРИГИНАЛ {kind_s} | от: {sn or '?'} (@{su})"
                    raw_t = re.sub(r"\s+", " ", str(m.raw_text or "")).strip()[:160]
                    desc = f"[ЧАТ #{m.id} | {src_tag}] {st_info} {raw_t}".strip()
                    _push_cand({
                        "source": "msg",
                        "msg_id": int(m.id),
                        "tg_msg": m,
                        "is_self_generated": is_self_tg,
                        "label": desc[:480],
                        "search_text": f"{st_info} {raw_t} {sn} {su}".strip(),
                    })
            except Exception as e:
                log.debug("Ref hunter live TG scan skipped: %s", e)

        # Originals first (up to 76 slots reserved so bot-generated arts never crowd out historical originals!)
        orig_slice = orig_candidates[:76]
        gen_slice = gen_candidates[: max(0, 96 - len(orig_slice))]
        candidates = orig_slice + gen_slice
        if len(candidates) < 96 and len(orig_candidates) > 76:
            candidates.extend(orig_candidates[76 : 96 - len(gen_slice)])
        candidates = candidates[:96]
        if not candidates:
            return []

        # Score visual candidates via Google gemini-decision-2 (with OpenCode Go fallback)!
        ranked: list[tuple[dict[str, Any], float]] = []
        decision_succeeded = False
        if self.llm.settings.google_genai_api_keys or self.llm.settings.opencode_go_api_key:
            try:
                labels = [c["label"] for c in candidates]
                if rt == "fanart":
                    score_q = (
                        f"Ищем ФАНАРТЫ, ПАРОДИИ, AU-переодевания, мемы или фанатские перерисовки для «{q}»"
                        + (f" (внешность/детали: «{app_s}»)" if app_s else "")
                        + (f" (от участника {sender_hint})" if sender_hint else "")
                        + ". Ставь высокий балл (0.75–1.0) именно фанатским перерисовкам, пародиям, AU-костюмам, комиксам и мемам по этому персонажу; "
                        "занижай (<0.35) стандартные чистые базовые портреты и посторонние скриншоты."
                    )
                elif rt == "canon":
                    score_q = (
                        f"Ищем чистый ОРИГИНАЛЬНЫЙ/КАНОНИЧНЫЙ визуальный образ для «{q}»"
                        + (f" с внешностью: «{app_s}»" if app_s else "")
                        + (f" (от участника {sender_hint})" if sender_hint else "")
                        + ". Отдавай приоритет (0.75–1.0) чистым оригинальным портретам, стикерам и спрайтам самого персонажа; "
                        "занижай (<0.35) очевидные пародии, AU-переодевания, шумные посторонние сюжетные сцены и прошлые сгенерированные арты."
                    )
                else:
                    # rt == "any": NEUTRAL relevance scoring (never suppresses fanarts OR canons — AI decides!)
                    score_q = (
                        f"Оцени визуальную релевантность этой картинки для запроса: «{q}»"
                        + (f" (внешность/детали: «{app_s}»)" if app_s else "")
                        + (f" (от участника {sender_hint})" if sender_hint else "")
                        + ". Ставь высокий балл (0.70–1.0) ВСЕМ картинкам, реально изображающим целевого персонажа/объект/сцену "
                        "(как чистым оригиналам/канонам, так и фанатартам, пародиям, мемам и прошлым артам с этим персонажем); "
                        "занижай (<0.35) только посторонние изображения и скриншоты не по теме."
                    )
                _fb_ap: list[str] = []
                _allow_nsfw_ap = False
                try:
                    _cr = await self.db.get_chat(chat_id) or {}
                    _allow_nsfw_ap = bool(_cr.get("allow_nsfw", 0))
                    _am = _cr.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                    _mm = _cr.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
                    for _x in (_am, _mm):
                        if _x and str(_x) not in _fb_ap:
                            _fb_ap.append(str(_x))
                except Exception:
                    pass
                scored, _ = await self.llm.score_chat_chunks(
                    labels, score_q, model="gemini-decision-2", batch_size=12, fallback_models=_fb_ap, allow_nsfw=_allow_nsfw_ap
                )
                decision_succeeded = True
                for idx_c, prob in scored:
                    if prob >= min_prob:
                        ranked.append((candidates[idx_c], float(prob)))
            except Exception as e:
                log.debug("Gemini Decision ref scoring fallback: %s", e)

        # Lexical fallback ONLY if Decision scoring failed or is not configured (matches clean search_text, no boilerplate!)
        if not ranked and not decision_succeeded:
            raw_toks = [t for t in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}", search_combo.lower().replace("ё", "е")) if t not in ("стикер", "арт", "сделай", "нарисуй", "стиле", "для")]
            tok_sets: list[list[str]] = []
            for t in raw_toks:
                vs = [t]
                if len(t) >= 6:
                    vs.append(t[:-1])
                elif len(t) == 5 and t[-1] in "аяеиоуыюь":
                    vs.append(t[:-1])
                lt = ru_to_lat(t)
                if lt and lt != t and len(lt) >= 3:
                    vs.append(lt)
                    if len(lt) >= 6:
                        vs.append(lt[:-1])
                tok_sets.append(vs)
            for c in candidates:
                low_l = str(c.get("search_text") or c["label"]).lower().replace("ё", "е")
                hits = sum(1 for vs in tok_sets if any(v in low_l for v in vs))
                if hits > 0:
                    ranked.append((c, min(0.95, 0.30 + 0.12 * hits)))
            ranked.sort(key=lambda x: (x[1], 0 if x[0].get("is_self_generated") else 1), reverse=True)

        lim_n = max(1, min(8, int(limit)))
        # When verify_canon=True, inspect a wider pool (up to 8 tiles) BEFORE slicing to lim_n so text-rank #4 canon isn't missed!
        pool_n = max(lim_n, min(8, lim_n * 2)) if verify_canon else lim_n
        # Prevent Slavik's own past generated arts from crowding out original chat uploads (at most 1 self-art when originals exist, 0 for rt=='canon')
        orig_ranked = [x for x in ranked if not x[0].get("is_self_generated")]
        gen_ranked = [x for x in ranked if x[0].get("is_self_generated")]
        if orig_ranked:
            max_gen = 0 if rt == "canon" else min(1, max(0, pool_n - len(orig_ranked)) + (1 if gen_ranked and gen_ranked[0][1] > orig_ranked[0][1] + 0.05 else 0))
            if max_gen > 0 and len(orig_ranked) >= pool_n:
                selected_ranked = orig_ranked[: pool_n - 1] + gen_ranked[:1]
            else:
                selected_ranked = (orig_ranked[:pool_n] + gen_ranked[: max(0, pool_n - len(orig_ranked))])[:pool_n]
            selected_ranked.sort(key=lambda x: (0 if x[0].get("is_self_generated") else 1, x[1]), reverse=True)
        else:
            selected_ranked = ranked[:pool_n]
        need_bytes = bool(download or verify_canon)
        results: list[dict[str, Any]] = []
        for cand, prob in selected_ranked:
            results.append({
                "source": cand["source"],
                "vault_id": cand.get("vault_id", 0),
                "msg_id": cand.get("msg_id", 0),
                "prob": round(prob, 4),
                "label": cand["label"],
                "is_self_generated": bool(cand.get("is_self_generated", False)),
            })
        judge_blobs: list[tuple[int, bytes]] = []
        if need_bytes and selected_ranked:
            # 1) Batch-fetch missing Telegram message objects in ONE RPC instead of N sequential round-trips.
            batch_msgs: dict[int, Any] = {}
            if client is not None:
                missing_mids = list(dict.fromkeys(
                    int(cand["msg_id"])
                    for cand, _ in selected_ranked
                    if cand["source"] == "msg"
                    and cand.get("msg_id")
                    and not cand.get("tg_msg")
                    and self._get_cached_ref_bytes(chat_id, int(cand["msg_id"])) is None
                ))
                if missing_mids:
                    try:
                        fetched = await client.get_messages(chat_id, ids=missing_mids)
                        if isinstance(fetched, list):
                            for m_f in fetched:
                                if m_f is not None and getattr(m_f, "id", None):
                                    batch_msgs[int(m_f.id)] = m_f
                        elif fetched is not None and getattr(fetched, "id", None):
                            batch_msgs[int(fetched.id)] = fetched
                    except Exception:
                        pass

            # 2) Download & deduplicate blobs concurrently (bounded concurrency=4) and warm shared bundle for art_bg.
            sem = asyncio.Semaphore(4)

            async def _load_one(r_idx: int, cand: dict[str, Any]) -> tuple[int, bytes, str]:
                async with sem:
                    raw_b = b""
                    mime_b = "image/jpeg"
                    try:
                        if cand["source"] == "vault" and cand.get("file_path") and Path(cand["file_path"]).is_file():
                            raw_b = await asyncio.to_thread(Path(cand["file_path"]).read_bytes)
                            mime_b = cand.get("mime_type") or _sniff_image_mime(raw_b) or "image/jpeg"
                        elif cand["source"] == "msg" and client is not None and cand.get("msg_id"):
                            mid_c = int(cand["msg_id"])
                            m_obj = cand.get("tg_msg") or batch_msgs.get(mid_c)
                            raw_b, mime_b = await self._fetch_ref_bytes_dedup(client, chat_id, mid_c, tg_msg=m_obj)
                    except Exception:
                        raw_b = b""
                    return r_idx, raw_b, mime_b

            loaded_blobs = await asyncio.gather(*(_load_one(i, c) for i, (c, _) in enumerate(selected_ranked)))
            for r_idx, raw_b, mime_b in sorted(loaded_blobs, key=lambda x: x[0]):
                if raw_b and _sniff_image_mime(raw_b):
                    if download:
                        results[r_idx]["bytes"] = raw_b
                        results[r_idx]["mime"] = mime_b
                    if verify_canon:
                        judge_blobs.append((r_idx, raw_b))

        # Optional 1-call Vision Contact-Sheet Inspector: reports factual pixel observations & canon vs fanart tags!
        if verify_canon and judge_blobs and hasattr(self.llm, "vision_describe"):
            try:
                from .ref_engine import RefEngine

                _cr_v = await self.db.get_chat(chat_id) or {}
                _v_mdl = (
                    _cr_v.get("vision_model_override")
                    or await self.db.get_setting("vision_model", self.settings.default_chat_model)
                )
                reng = RefEngine(self.db, self.llm)
                ent_must = app_s
                ent_not = ""
                try:
                    ent_row = await reng.resolve_visual_entity(chat_id, q)
                    if ent_row:
                        if ent_row.get("must_have"):
                            ent_must = f"{app_s}; {ent_row['must_have']}".strip("; ") if app_s else str(ent_row["must_have"])
                        ent_not = str(ent_row.get("not_to_confuse_with") or "")
                except Exception:
                    pass
                judged = await reng.judge_candidates_pixels(
                    candidates=[{"idx": r_idx, "bytes": blob, "label": results[r_idx]["label"][:120]} for r_idx, blob in judge_blobs],
                    target_character=q,
                    must_have=ent_must,
                    not_to_confuse_with=ent_not,
                    namespace="canon_vs_fanart",
                    model=_v_mdl,
                )
                v_map: dict[int, dict[str, Any]] = {}
                for grp in (judged.get("exact_matches") or []) + (judged.get("rejected") or []):
                    if "idx" in grp:
                        v_map[int(grp["idx"])] = grp
                if rt == "fanart":
                    _rank_ord = {"FANART_OR_GENDERBEND": 0, "EXACT_MATCH": 1, "NOT_FOUND": 2, "WRONG_TEXT": 3, "WRONG_CHARACTER": 4, "CAPTION_ONLY_TRAP": 4}
                elif rt == "canon":
                    _rank_ord = {"EXACT_MATCH": 0, "FANART_OR_GENDERBEND": 1, "NOT_FOUND": 2, "WRONG_TEXT": 3, "WRONG_CHARACTER": 4, "CAPTION_ONLY_TRAP": 4}
                else:
                    # rt == "any": keep BOTH clean originals and fanarts at top tier (0), only demote off-topic/wrong character!
                    _rank_ord = {"EXACT_MATCH": 0, "FANART_OR_GENDERBEND": 0, "NOT_FOUND": 1, "WRONG_TEXT": 2, "WRONG_CHARACTER": 3, "CAPTION_ONLY_TRAP": 3}
                for r_idx, item in enumerate(results):
                    vj = v_map.get(r_idx)
                    if not vj:
                        continue
                    vd = str(vj.get("verdict") or "NOT_FOUND")
                    if vd == "EXACT_MATCH" and item["source"] == "msg" and not item["is_self_generated"]:
                        try:
                            from .visual_identity import learn_matched_label
                            await learn_matched_label(self.db, chat_id, item["msg_id"], q, vj)
                        except Exception as exc:
                            log.debug("visual reference memory skipped: %s", exc)
                    sn = str(vj.get("style_note") or vj.get("reason") or "").strip()[:160]
                    item["canon_verdict"] = vd
                    if vd == "EXACT_MATCH":
                        badge = "[✅ ВИЗУАЛЬНОЕ СОВПАДЕНИЕ]"
                    elif vd == "FANART_OR_GENDERBEND":
                        badge = "[🎨 ФАНАРТ/AU/ПАРОДИЯ]" if rt in ("fanart", "any") else "[🎨 ФАНАРТ/AU/ПАРОДИЯ — НЕ канон!]"
                    elif vd == "CAPTION_ONLY_TRAP":
                        badge = "[⚠️ ТЕКСТ ТОЛЬКО В ПОДПИСИ]"
                    elif vd in ("WRONG_CHARACTER", "WRONG_TEXT"):
                        badge = "[❌ ДРУГОЙ ПЕРСОНАЖ/НЕ ПО ТЕМЕ]"
                    else:
                        badge = "[ℹ️ ПРОВЕРЬ ГЛАЗАМИ]"
                    note_s = f" (глазами: {sn})" if sn else ""
                    item["label"] = f"{badge}{note_s} | {item['label']}"
                results.sort(
                    key=lambda it: (
                        _rank_ord.get(str(it.get("canon_verdict") or ""), 2),
                        -float(it.get("prob") or 0.0),
                    )
                )
            except Exception as je:
                log.debug("find_chat_visual_refs verify_canon skipped: %s", je)

        return results[:lim_n]

    def _get_cached_ref_bytes(self, chat_id: int, msg_id: int) -> Optional[tuple[bytes, str]]:
        key = (int(chat_id), int(msg_id))
        entry = self._ref_bytes_cache.get(key)
        if not entry:
            return None
        ts_c, raw_b, mime_b = entry
        if (time.monotonic() - ts_c) > self._ref_bytes_cache_ttl:
            self._ref_bytes_cache.pop(key, None)
            return None
        self._ref_bytes_cache.move_to_end(key)
        return raw_b, mime_b

    def _put_cached_ref_bytes(self, chat_id: int, msg_id: int, raw_b: bytes, mime_b: str) -> None:
        if not raw_b or len(raw_b) >= 16_000_000:
            return
        key = (int(chat_id), int(msg_id))
        self._ref_bytes_cache[key] = (time.monotonic(), raw_b, mime_b or "image/jpeg")
        self._ref_bytes_cache.move_to_end(key)
        while len(self._ref_bytes_cache) > self._ref_bytes_cache_max:
            self._ref_bytes_cache.popitem(last=False)

    async def _fetch_ref_bytes_dedup(
        self,
        client: Any,
        chat_id: int,
        msg_id: int,
        *,
        tg_msg: Any = None,
    ) -> tuple[bytes, str]:
        """Download visual ref bytes once per (chat_id, msg_id) with in-flight deduplication and short-TTL reuse for art_bg."""
        cid, mid = int(chat_id), int(msg_id)
        if not mid:
            return b"", "image/jpeg"
        cached = self._get_cached_ref_bytes(cid, mid)
        if cached:
            return cached
        key = (cid, mid)
        inflight = self._ref_fetch_inflight.get(key)
        if inflight is not None:
            try:
                return await asyncio.shield(inflight)
            except Exception:
                return b"", "image/jpeg"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[bytes, str]] = loop.create_future()
        self._ref_fetch_inflight[key] = fut
        try:
            raw_b, mime_b = b"", "image/jpeg"
            m_obj = tg_msg
            if m_obj is None and client is not None:
                m_obj = await client.get_messages(cid, ids=mid)
            if m_obj and getattr(m_obj, "media", None):
                raw_b, mime_b = await download_best_visual(client, m_obj, max_bytes=16_000_000)
                mime_b = _sniff_image_mime(raw_b) or mime_b or "image/jpeg"
            if raw_b and _sniff_image_mime(raw_b):
                self._put_cached_ref_bytes(cid, mid, raw_b, mime_b)
            res = (raw_b, mime_b)
            if not fut.done():
                fut.set_result(res)
            return res
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            return b"", "image/jpeg"
        finally:
            self._ref_fetch_inflight.pop(key, None)

    def list_jobs(self, limit: int = 25) -> list[dict[str, Any]]:
        return [j.to_dict() for j in reversed(self.jobs[-limit:])]

    async def _fetch_avatar(self, client: TelegramClient, ref: Any) -> Optional[tuple[bytes, str]]:
        try:
            buf = io.BytesIO()
            res = await client.download_profile_photo(ref, file=buf)
            if res and buf.getvalue():
                return buf.getvalue(), "image/jpeg"
        except Exception:
            pass
        return None

    async def load_recorded_ref(self, client: Any, chat_id: int, entry: dict[str, Any]) -> Optional[tuple[bytes, str]]:
        """The picture behind one saved reference of a past art (`refs_json`), so scripts/art_replay.py can repeat the order."""
        kind = str(entry.get("kind") or "")
        if kind == "chat_msg":
            mid = int(entry.get("msg_id") or 0)
            cached = await asyncio.to_thread(self.load_art_original_sync, chat_id, mid)
            if cached:
                return cached
            m = await client.get_messages(chat_id, ids=mid) if mid else None
            if not (m and m.media):
                return None
            raw, mime = await download_best_visual(client, m, max_bytes=16_000_000)
            return (raw, _sniff_image_mime(raw) or mime or "image/jpeg") if raw else None
        if kind == "avatar":
            for q in (entry.get("username"), entry.get("name")):
                who = await self.resolve_participant_in_chat(client, chat_id, str(q)) if q else None
                if who:
                    return await self._fetch_avatar(client, who[0])
        return None

    async def _get_chat_roster(self, client: TelegramClient, chat_id: int, limit: int = 25) -> list[dict[str, Any]]:
        """Collect active participants of THIS chat (recent messages + live Telegram members)."""
        roster: dict[int, dict[str, Any]] = {}
        try:
            recent = await self.db.get_recent_messages(chat_id, limit=250)
            for m in reversed(recent):
                uid = int(m.get("sender_id") or 0)
                if uid <= 0 or uid in roster:
                    continue
                roster[uid] = {
                    "user_id": uid,
                    "name": (m.get("sender_name") or str(uid))[:64],
                    "username": (m.get("sender_username") or "")[:40],
                    "is_bot": bool(m.get("is_bot")),
                }
                if len(roster) >= limit:
                    break
        except Exception:
            pass
        if len(roster) < limit:
            try:
                parts = await client.get_participants(chat_id, limit=min(60, limit * 2))
                for u in (parts or []):
                    uid = int(getattr(u, "id", 0) or 0)
                    if uid <= 0 or uid in roster:
                        continue
                    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip() or str(uid)
                    roster[uid] = {
                        "user_id": uid,
                        "name": fn[:64],
                        "username": (getattr(u, "username", "") or "")[:40],
                        "is_bot": bool(getattr(u, "bot", False)),
                    }
                    if len(roster) >= limit:
                        break
            except Exception:
                pass
        return list(roster.values())

    async def resolve_participant_in_chat(
        self, client: TelegramClient, chat_id: int, query: str
    ) -> Optional[tuple[int, str, str]]:
        """Resolve a participant name / Cyrillic transliteration / Russian declension / @username in THIS chat."""
        q = (query or "").strip()
        if not q:
            return None

        # Self check ("Славик", "Slavik")
        q_low = q.lstrip("@").lower()
        if q_low in ("славик", "славика", "славику", "slavik", "slavik_sweet", "тебя", "твоя ава", "твою аву", "себя"):
            try:
                me = await client.get_me()
                if me:
                    fn = f"{getattr(me, 'first_name', '') or ''} {getattr(me, 'last_name', '') or ''}".strip() or "Славик"
                    return int(me.id), fn, (getattr(me, "username", "") or "")
            except Exception:
                pass

        best_score = 0.0
        best_hit: Optional[tuple[int, str, str]] = None

        def _consider(uid: int, name: str, uname: str) -> None:
            nonlocal best_score, best_hit
            if uid <= 0:
                return
            sc = name_match_score(q, name, uname)
            if sc > best_score:
                best_score = sc
                best_hit = (uid, name or str(uid), uname or "")

        # 1. Recent messages in THIS chat (fast & exact!)
        try:
            recent = await self.db.get_recent_messages(chat_id, limit=300)
            seen: set[int] = set()
            for m in reversed(recent):
                uid = int(m.get("sender_id") or 0)
                if uid <= 0 or uid in seen:
                    continue
                seen.add(uid)
                _consider(uid, m.get("sender_name") or "", m.get("sender_username") or "")
            if best_score >= 0.86 and best_hit:
                return best_hit
        except Exception:
            pass

        # 2. Live Telegram participants in THIS chat (original + transliterated search + full top-120 scan)
        try:
            tried_queries = []
            for sq in (q.lstrip("@"), ru_to_lat(q.lstrip("@"))):
                sq = sq.strip()
                if sq and sq not in tried_queries:
                    tried_queries.append(sq)
            for sq in tried_queries:
                parts = await client.get_participants(chat_id, search=sq, limit=15)
                for u in (parts or []):
                    uid = int(getattr(u, "id", 0) or 0)
                    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                    _consider(uid, fn, getattr(u, "username", "") or "")
            if best_score < 0.80:
                parts_all = await client.get_participants(chat_id, limit=120)
                for u in (parts_all or []):
                    uid = int(getattr(u, "id", 0) or 0)
                    fn = f"{getattr(u, 'first_name', '') or ''} {getattr(u, 'last_name', '') or ''}".strip()
                    _consider(uid, fn, getattr(u, "username", "") or "")
        except Exception:
            pass

        if best_score >= 0.72 and best_hit:
            return best_hit

        # 3. Fallback: entity_aliases strictly scoped to THIS chat (normalized, LIKE-escaped, validity-checked)
        try:
            from .memory_engine.engine import _norm_alias
            ql = _norm_alias(q)
            if ql and self.db.conn is not None:
                esc_ql = ql.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                cur_a = await self.db.conn.execute(
                    """SELECT user_id, display, alias_norm FROM entity_aliases
                       WHERE chat_id = ? AND (valid_to IS NULL OR valid_to > ?)
                         AND alias_norm LIKE ? ESCAPE '\\'
                       LIMIT 20""",
                    (int(chat_id), time.time(), f"%{esc_ql}%"),
                )
                best_al: Optional[tuple[float, int, str]] = None
                for row_a in await cur_a.fetchall():
                    uid_a = int(row_a["user_id"] or 0)
                    if uid_a <= 0:
                        continue
                    disp_a = str(row_a["display"] or row_a["alias_norm"] or q)
                    sc_a = max(name_match_score(q, disp_a), name_match_score(q, str(row_a["alias_norm"] or "")))
                    if sc_a >= 0.72 and (best_al is None or sc_a > best_al[0]):
                        best_al = (sc_a, uid_a, disp_a)
                if best_al is not None:
                    return best_al[1], best_al[2], ""
        except Exception:
            pass
        return None

    async def _download_safe_ref_url(
        self, url: str, *, allow_nsfw: bool = False, label: str = "ref_url"
    ) -> Optional[tuple[bytes, str]]:
        """Download a public image URL via SSRF-safe safe_get with retries & Origin Referer fallback (#2708)."""
        from urllib.parse import urlsplit
        from .social_media import social_download_headers

        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")):
            return None
        origin = ""
        try:
            sp = urlsplit(u)
            if sp.scheme and sp.netloc:
                origin = f"{sp.scheme}://{sp.netloc}/"
        except Exception:
            origin = ""
        soc_hdrs = dict(social_download_headers(u) or {})
        soc_hdrs.setdefault("Accept", "image/webp,image/png,image/jpeg,*/*;q=0.8")
        header_variants: list[dict[str, str]] = [
            soc_hdrs,
            {
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                "Accept": "image/webp,image/png,image/jpeg,*/*;q=0.8",
                **({"Referer": origin} if origin else {}),
            },
            {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                "Accept": "image/png,image/jpeg,image/webp,*/*;q=0.8",
            },
        ]
        last_reason = "unknown"
        for attempt, hdrs in enumerate(header_variants):
            try:
                ir = await safe_get(u, max_bytes=16_000_000, timeout=15.0, headers=hdrs)
            except Exception as exc:
                last_reason = f"{type(exc).__name__}: {str(exc)[:100]}"
                if attempt < len(header_variants) - 1:
                    await asyncio.sleep(0.5 * (attempt + 1))
                continue
            if not ir.is_success:
                last_reason = f"HTTP {ir.status_code}"
                if attempt < len(header_variants) - 1 and ir.status_code in (403, 429, 500, 502, 503, 504):
                    await asyncio.sleep(0.6 * (attempt + 1))
                    continue
                break
            if ir.truncated or len(ir.content) < 256:
                last_reason = f"truncated={ir.truncated} bytes={len(ir.content)}"
                break
            ct = _sniff_image_mime(ir.content) or (
                ir.content_type if ir.content_type in ("image/jpeg", "image/png", "image/webp") else ""
            )
            if ct in ("image/jpeg", "image/png", "image/webp"):
                return ir.content, ct
            # Transcode Pillow-decodable image formats (GIF/BMP/TIFF/AVIF) cleanly to PNG instead of failing
            try:
                def _convert_other_image(raw_in: bytes) -> Optional[bytes]:
                    with Image.open(io.BytesIO(raw_in)) as im_o:
                        im_o.seek(0)
                        im_t = ImageOps.exif_transpose(im_o)
                        buf_o = io.BytesIO()
                        im_t.convert("RGBA" if im_t.mode in ("RGBA", "LA", "P") else "RGB").save(buf_o, format="PNG")
                        return buf_o.getvalue()

                converted = await asyncio.to_thread(_convert_other_image, ir.content)
                if converted:
                    return converted, "image/png"
            except Exception:
                pass
            last_reason = f"unsupported mime={ir.content_type!r}"
            break
        log.warning("Art ref URL download failed (%s) %s -> %s", label, u[:120], last_reason)
        return None

    async def order_context(self, chat_id: int, ask: Optional[dict[str, Any]] = None, *, thread_id: int = 0) -> str:
        """The person's own words and the talk right before the order, as the chat saw it (facts, no judgement)."""
        ask = dict(ask or {})
        ask_mid = int(ask.get("msg_id") or 0)
        try:
            rows = await self.db.get_recent_messages(int(chat_id), limit=60, thread_id=int(thread_id or 0) or None)
        except Exception:
            rows = []
        if ask_mid:
            rows = [r for r in rows if int(r.get("msg_id") or 0) <= ask_mid]
        rows = rows[-ORDER_CONTEXT_LINES:]
        seen = {int(r.get("msg_id") or 0) for r in rows}
        lines = [ln for ln in (_order_line(r, mark=bool(ask_mid) and int(r.get("msg_id") or 0) == ask_mid) for r in rows) if ln]
        ask_text = re.sub(r"\s+", " ", str(ask.get("text") or "")).strip()[:600]
        if ask_text and (not ask_mid or ask_mid not in seen):
            lines.append(f"{str(ask.get('author') or '?')[:28]}: {ask_text}   ← ЗАКАЗ")
        reply_to = int(ask.get("reply_to") or 0)
        if reply_to and reply_to not in seen:
            try:
                r_row = await self.db.get_message_by_id(int(chat_id), reply_to)
            except Exception:
                r_row = None
            r_line = _order_line(r_row) if r_row else ""
            if r_line:
                lines.insert(0, f"(заказ отвечает на это сообщение) {r_line}")
        return "\n".join(lines)

    async def art_director_context(
        self,
        chat_id: int,
        *,
        allow_nsfw: bool,
        order_text: str,
        no_refs: bool = False,
        requester_id: int = 0,
        requester_preferences: Optional[dict[str, Any]] = None,
        requester_name: str = "",
    ) -> tuple[str, list[str], list[str]]:
        """Slavik's taste and look (canon cards), requester art preferences (0% regex), recent manners, and lessons."""
        canon_parts: list[str] = []
        if getattr(self.db, "conn", None) is not None:
            from .visual_identity import focus
            try:
                visual = await focus(self.db, chat_id, 0, order_text)
                if visual:
                    canon_parts.append(visual)
            except Exception as exc:
                log.debug("visual order context unavailable: %s", exc)
        # Pure AI + structured preferences (0% regex!):
        # - Skip default anime-girl `self_look` when `no_refs=True` OR when the requester's dossier has an
        #   explicit `preferences.slavik_look` (e.g., Spy prefers Slavik drawn as a guy).
        # - Otherwise pass `self_look` clearly labeled as Slavik's DEFAULT look so Prompt Master AI itself
        #   decides semantically whenever a prompt explicitly orders a different gender/species/form for Slavik.
        req_prefs = requester_preferences if isinstance(requester_preferences, dict) else {}
        req_slavik_look = str(req_prefs.get("slavik_look") or "").strip()
        if req_slavik_look:
            who_lbl = str(requester_name or "заказчик").strip()
            canon_parts.append(
                f"Постоянное предпочтение заказчика ({who_lbl}) для образа Славика: {req_slavik_look} "
                "(ПРИОРИТЕТ ВЫШЕ базовой аватарки Славика: рисуй Славика именно в этом образе, "
                "если текущий заказ явно не просит другой образ)."
            )
        req_art_style = str(req_prefs.get("art_style") or "").strip()
        if req_art_style:
            who_lbl = str(requester_name or "заказчик").strip()
            canon_parts.append(
                f"Любимый стиль артов заказчика ({who_lbl}): {req_art_style} "
                "(учитывай, если текущий заказ не задаёт другой стиль)."
            )
        _skip_default_self_look = bool(no_refs or req_slavik_look)
        _canon_slugs = ("self_drawing",) if _skip_default_self_look else ("self_drawing", "self_look")
        for slug in _canon_slugs:
            try:
                row = await self.db.get_lore(slug)
            except Exception:
                row = None
            if row and str(row.get("content") or "").strip():
                if slug == "self_look":
                    canon_parts.append(
                        f"{row.get('title') or slug} (базовый образ аватарки Славика ПО УМОЛЧАНИЮ — используй, "
                        "когда рисуешь Славика и текущий заказ НЕ задаёт ему другой пол, возраст, биологический вид или отказ от матроски/берета/банта; "
                        f"если в заказе для Славика прямо задан иной образ — рисуй строго заказанный): {str(row['content']).strip()[:800]}"
                    )
                else:
                    canon_parts.append(f"{row.get('title') or slug}: {str(row['content']).strip()[:800]}")
        recent: list[str] = []
        try:
            for r in reversed(await self.db.list_recent_art_generations(int(chat_id), limit=6)):
                plan = r.get("plan") or {}
                if plan.get("style"):
                    recent.append(f"{str(plan.get('idea') or '')[:140]} → {str(plan['style'])[:120]}")
        except Exception:
            pass
        defaults = await self._art_defaults(chat_id, requester_id, True)
        return "\n".join(canon_parts), recent[:4], [defaults] if defaults else []

    async def _art_defaults(self, chat_id, uid, master):
        from .memory_engine.operational_skills import render
        engine = getattr(self, "memory_engine", None) or getattr(self.db, "memory_engine", None)
        if not engine or not hasattr(engine, "skill_resolver"):
            return ""
        return render(await engine.skill_resolver.resolve(
            chat_id, uid, "art_prompt_master" if master else "caller_llm",
            use_prompt_master=master, capability="generate_art"))

    async def run_prompt_master(
        self,
        raw_request: str,
        chat: dict[str, Any],
        sender_name: str,
        lore_titles: list[str],
        roster_lines: Optional[list[str]] = None,
        as_sticker: bool = False,
        lore_context: Optional[list[str]] = None,
        ref_context: Optional[list[str]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        ref_images: Optional[list[tuple[bytes, str]]] = None,
        ref_image_labels: Optional[list[str]] = None,
        order_context: str = "",
        art_canon: str = "",
        recent_styles: Optional[list[str]] = None,
        lessons: Optional[list[str]] = None,
        creative_ideas: str = "",
        creative_source: str = "",
        dossier_context: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """The art director: turns Slavik's order into one English prompt for the image model, plus a ref plan.

        The original order, dossier and operational defaults accompany the recent visual context.
        The result includes intent, style and a checklist for visual review.
        When the references are already loaded it sees their pixels (not only short descriptions)."""
        style_prefix = await self.db.get_setting("art_style_prefix", "")
        # Dedicated Art Director model: per-chat supervisor_model_override -> global art_director_model -> vision_model.
        aux_model = (
            chat.get("supervisor_model_override")
            or chat.get("aux_model_override")
            or await self.db.get_setting("aux_model", self.settings.default_aux_model)
        )
        pm_vision_model = await resolve_art_director_model(
            self.db, chat, self.settings, fallback=aux_model, include_chat_override=True
        )
        from .llm import current_ihkdev_safety_scope
        allow_nsfw = bool(chat.get("allow_nsfw", 0)) or bool(current_ihkdev_safety_scope().get("allow_nsfw", False))

        sticker_rules = (
            "- ЭТО TELEGRAM-СТИКЕР (die-cut sticker)! API передаёт `background='transparent'` + PNG. В prompt ОБЯЗАТЕЛЬНО задай: "
            "'die-cut Telegram sticker illustration, single expressive centered character with clean crisp dark outline and generous padding, "
            "isolated on a fully transparent background, crisp clean alpha edges, zero solid backdrop, no checkerboard, no scenery, no floor shadow, no border frame'. "
            "Никакого фона или нарисованной шахматки — только изолированный персонаж на полностью прозрачном фоне под 512x512 WebP!\n"
            if as_sticker else ""
        )
        ref_mode_rule = (
            "- РЕЖИМ РЕДАКТИРОВАНИЯ СУЩЕСТВУЮЩЕЙ КАРТИНКИ (edit_mode=true — GPT-Image-2 / 2.6 Edit Delta Format): "
            "сначала САМ внимательно осмотри пиксели Image 1 (РЕФЕРЕНС #1) — если в запросе указан дефект "
            "(лишняя рука/палец, две правые руки, артефакт, ошибка анатомии, текста или объекта), найди его ТОЧНОЕ место прямо на картинке "
            "(проследи каждую руку от плеча/рукава к запястью и сторону большого пальца; если старый план генерации расходится с пикселями — верь ПИКСЕЛЯМ). "
            "Строй `prompt` структурированными блоками GPT-Image-2.6: `Base Reference:` (Image 1 + роли доп. рефов Image 2..N, если есть) -> "
            "`Change:` (сразу в самом начале чётко и однозначно опиши конкретную визуальную правку и прямо разреши чисто перерисовать затронутую область: "
            "плечо, рукав, кисть, фон) -> `Preserve:` (список инвариантов из Image 1: лица, идентичности, наряды, ракурс, кадрирование, свет, цветовая температура, "
            "манера рендера и нетронутый фон/текст) -> `Constraints:` (без лишних объектов, текста, водяных знаков). "
            "Выбери ПРОСТЕЙШУЮ и анатомически чистую правку: если лишняя конечность или объект торчит неестественно / оторван от тела "
            "(например, рука из-за головы без плеча) — ПОЛНОСТЬЮ СТЕРЕТЬ именно эту оторванную лишнюю часть и прямо описать, каким чистым фоном/поверхностью "
            "заполнить освободившееся место (окно, стена, волосы и т.п.), сохранив естественные руки от плеч; НИКОГДА не пытайся «переподключить» "
            "висящую конечность через голову/тело. Если правишь «две правые руки» / «две левые руки» / вывернутую кисть у персонажа в объятии — "
            "НИКОГДА не пиши 'Preserve the original contact positions' и НИКОГДА не пытайся оставить ОБЕ руки на тех же точках ближней стороны, просто попросив перевернуть большой палец (генератор снова нарисует ту же хиральность!). "
            "Вместо этого ФИЗИЧЕСКИ ПЕРЕСТРОЙ позу проблемной руки: оставь на ближней к камере стороне ТОЛЬКО ОДНУ естественную ближнюю руку от ближнего плеча (напр. только на бедре ИЛИ только на щеке), "
            "а вторую (дальнюю) руку ПОЛНОСТЬЮ УБЕРИ с переднего плана / уведи за спину или за волосы партнёра, прямо описав чистую поверхность (волосы, челюсть, плечо, костюм) на освободившемся месте. "
            "При переносе или покое руки выбирай простейшую естественную позу (расслабленные мягко согнутые пальцы у края стола, рукава, на коленях или естественно убранную кисть) и НЕ вставляй `all 5 individual fingers` в `Change:`/`checklist:`, если заказ прямо не просит открытую растопыренную ладонь. "
            "При замене персонажа или цвета глаз в мелком кадре комикса явно задай насыщенный высококонтрастный цвет (напр. `vivid bright crimson-red irises clearly visible at small panel scale`) и прямо перекрась/убери лишние метки лица старого героя (напр. полоски-усики на щеках), не принадлежащие новому рефу. "
            "Объект правки называй по его собственным приметам и месту, а приметы соседей перечисли в `Preserve`, чтобы правка не ушла на них. "
            "Если правка просит дорисовать обрезанную в крупном плане нижнюю часть тела/ноги/обувь или расширить сцену — явно задай `zoom out / wider framing` (pull camera back to show full natural adult/teen body proportions) и НЕ пиши `keep exact tight framing` (иначе герой сожмётся в чиби-карлика!). "
            "НИКОГДА не пиши слабые оговорки вроде 'if present' / 'if any' и парализующее 'Change nothing else' — они заставляют генератор "
            "вернуть исходник без изменений.\n"
            if edit_mode
            else (
                "- РЕФЕРЕНСЫ В НОВОЙ СЦЕНЕ: изучи блок «ПРИКРЕПЛЁННЫЕ РЕФЕРЕНСЫ» и пиксели. "
                "Приоритет: 1) слова человека -> 2) ref_notes -> 3) дизайн с рефа -> 4) сцена -> 5) советник. "
                "В `References & Roles:` дай каждому (`Image 1`, `Image 2`, ...) **TAKE** (лицо, волосы, пряди, радужка, рога/уши/аксессуары, костюм, силуэт) "
                "и **IGNORE** (фон, соседи, надписи, старая поза/мем-гримаса без просьбы; при превращении шаров/колобков в сёнэн-героев впиши форму шара в IGNORE).\n"
            )
        )
        nsfw_rule = (
            "- 18+ чат: 21+, без наготы/порно/насилия; флирт и комедийные позы/захваты не стерилизуй — адаптируй в позитивный рестлерский гэг и каноничный наряд "
            "(без 'choking/forcing/without pressure/between her thighs'; в захвате ног — ТОЛЬКО фронтальный/3/4 средний план, НЕ профиль: верхний высоко на краю стола/стойки, нижний на коленях/низком табурете прямо перед ним на уровне коленей, и пиши 'stockinged knees pressed snugly inward clamping the left and right sides of his helmet like a comedic wrestling lock').\n"
            if allow_nsfw
            else "- СТРОГО SFW! Никакой эротики, наготы, фетишей и жести. Каноничный наряд персонажа остаётся каноничным.\n"
        )
        # v36.1: acting and section order belong to a new scene; an edit keeps the faces and the `Change:`-first format.
        acting_rule = (
            "- ЛИЦА: мимику меняй, только если об этом просили; тогда дай ей актёрскую задачу и 1–2 решающие черты.\n"
            if edit_mode
            else (
                "- ИГРА (от `beat` к лицам и позам): черты героя бери с рефа, выражение — из момента. "
                "Дай лицу актёрскую задачу и сравнение, к ним 1–2 решающие черты: «улыбается, как хозяин, чьи гости никак не уйдут: рот ещё держит улыбку, взгляд уже на двери». "
                "Не перечисляй брови, веки, губы и зубы подряд: все лица выйдут одинаковыми. Герои одного кадра принимают событие по-разному.\n"
                "- НЕ СТЕРИЛИЗУЙ эмоции из заказа и идей советника: циничное спокойствие, изнеможение, жалость, комедийный ужас — в полную силу, не дежурными 'sad / surprised / happy'; в шоу-комедии держи сухую невозмутимость (deadpan) против паники, не сентиментальную грусть.\n"
                "- АТМОСФЕРА через конкретику: что в воздухе (пар, пыль в луче, дождь на стекле), какие мелочи говорят о месте и истории. Чувства передавай телом: плечи, спина, руки, взгляд. "
                "Нечеловеческую форму (сосиска, кот, шар) ставь первой в `cast` и `Scene & Acting`.\n"
            )
        )
        layout_rule = "" if edit_mode else (
            "- ПОРЯДОК СЕКЦИЙ `prompt` (первые слова весят больше всего): `Scene, Medium & Mood:` с первого предложения даёт вместе живую технику с фактурой и главный кадр, дальше связно место, план и высоту камеры, слои глубины, свет и актёрский контраст. "
            "`Scene & Acting:` — КАЖДЫЙ герой отдельным абзацем (в комиксе `Panel N:`): действие всего тела, одежда, лицо, без смешения с соседом. "
            "`Hands & Contact:` — ТОЛЬКО для сложных хватов, объятий, перекрытий и крупных рук; без них хватит фразы о руках в `Scene & Acting:`. "
            "Текст не нужен — вместо `Typography:` напиши 'no text in the picture'. Тесно — сокращай руки второго плана, а не свет, фактуру и игру.\n"
        )
        sys_msg = (
            "Ты — арт-директор Славика. Его картинки должны попадать в замысел человека **С ПЕРВОГО РАЗА**, "
            "цеплять и не выглядеть типовой ИИ-картинкой. Сделай из заказа ОДИН самодостаточный английский промпт для GPT-Image-2.6: "
            "живая игра, осязаемая техника, чистая анатомия.\n"
            "ОДИНОЧНЫЕ РЕФЫ не обрезай. `crops` — ТОЛЬКО чтобы вырезать 1 героя из группового фото/сетки (2+ героя): "
            '`[{"slot": N, "operation": "isolate_subject", "subject": "имя", "reason": "multiple characters", "box": [left, top, right, bottom]}]` (координаты 0..1000). '
            "Референсы композиции/стиля не задают число героев.\n"
            "Верни СТРОГО JSON-объект:\n"
            '{"intent": "по-русски, одна фраза: чего хочет человек и какое чувство должна вызвать картинка", '
            '"idea": "одна фраза на русском — суть кадра", '
            '"style": "the real medium with its texture, 3-8 English words", '
            '"aspect_ratio": "16:9|9:16|1:1|3:2|2:3", '
            '"cast": ["in English, one line per hero: Name: FIRST every trait the order itself names (it beats the ref); THEN look from Image N (or no ref: man/woman/creature, age, hair, outfit)", "..."], '
            '"drop_ref_slots": [/* опц.: номера слотов ref_images (например [2]), которые КОНФЛИКТУЮТ с явным заказом или подтверждённым предпочтением `slavik_look` (напр., дефолтная женская аватарка Славика, когда заказан/предпочитается Славик-парень — чтобы генератор не скопировал чужой пол!); пустой [] если все рефы нужны */], '
            + (
                "" if edit_mode
                else '"beat": "по-русски: что только что случилось, кто как это принимает, на каком эмоциональном/комедийном контрасте держится кадр и что почувствует зритель; в комиксе реплика и реакция на неё стоят в одном кадре, если на этом держится шутка", '
            )
            + '"staging": ["по-русски, строка на героя (в комиксе строка на кадр): место и глубина; что делает всем телом в пик момента; разворот плеч/таза и опора; обе руки (и ноги, если в кадре/действии: видны или скрыты преградой/кадром); лицо: задача и 1–2 черты"], '
            '"prompt": "the English prompt structured for GPT-Image-2 / 2.6 in crisp labeled sections (140-260 words; longer when many panels/people/texts): '
            + (
                'Base Reference: ...\\nChange: ...\\nPreserve: ...\\nConstraints: ...'
                if edit_mode
                else 'Scene, Medium & Mood: ...\\nScene & Acting: ...\\nReferences & Roles: ... (when refs attached)\\nHands & Contact: ... (only when needed)\\nTypography: ... (only if text requested)'
            )
            + '", '
            '"checklist": ["короткое проверяемое требование", "..."]}\n'
            "КАК РАБОТАТЬ:\n"
            + sticker_rules
            + "- ПОЙМИ ПРОСЬБУ И ПОЛНОТУ: главное — слова самого человека и контекст перед заказом («ЗАКАЗ ИЗ ЧАТА»). "
            "«Заказ Славика» — его черновик: бери задумку, рефы и названных там существ/героев, а потерянные детали чата верни. "
            "В жалобах «А X не Y / почему X не Z» значит: человек ХОЧЕТ сделать X → Y/Z; сверяй смысл с заказом и не инвертируй. "
            "Если перечислены эпизоды, панели, герои или реплики — в `prompt` и `checklist` входит КАЖДЫЙ; у каждой реплики указаны говорящий и дословный текст. "
            "Пойми жанр и цель (мем, открытка, эпик, аватарка, комикс). Шутка должна читаться с одного взгляда. "
            "Зритель увидит только картинку: причина и следствие читаются из поз, мимики и взглядов, без позирования в камеру.\n"
            + acting_rule
            + "- МЕДИУМ И СВЕТ: названный человеком стиль, стиль исходника (правка/перевод) и канон фандома — закон; в продолжении серии и «в стиле рефа» сохрани линию, плотность рендера, свет и крупность плана референса. "
            "Когда стиль на твоё усмотрение, рисуй во вкусе Славика, не повторяя прошлые арты: ОДНА живая техника (гуашь, тушь/скринтон, целлулоид 90-х, плёнка 35 мм и др.) и её следы (мазок, бумага, растр, зерно), 2–3 цвета, источник и направление света. "
            "Ярлыки без фактуры ('clean cartoon forms', 'expressive modern anime') запрещены, если стиль не задан рефом; нейрослоп ('masterpiece, 8k, vibrant') и API-параметры текстом — всегда. "
            "Физика материалов: броня жёсткая, ткань со складками на сгибе, волосы/плащ поверх или за плечом.\n"
            "- ТЕЛО, РУКИ И ОККЛЮЗИИ:\n"
            "  1) Коротко для всех: опора и разворот плеч, по нему проверь 3D-ориентацию ближней/дальней руки (при развороте в профиль/3/4 явно связывай `near arm / far arm in frame` с анатомической левой/правой рукой, чтобы не перепутать стороны). Расписаны ОБЕ руки каждого героя (простое дело или чем скрыта), у видимой названа форма кисти (кулак, держит, упёрлась, расслаблена); мультяшкам и второму плану хватит одной фразы. "
            "Если в сцене парные/связанные предметы (напр. трубочка — строго внутри стакана с напитком, не в тарелке с едой; луч проектора идёт прямо в работающий экран), опиши их физическую связь явно. Локальные термины чата (напр. «колобки» и др.) раскрывай строго по переданному лору чата, не подменяя бытовым смыслом. "
            "Если на рефе/по канону нет рук и ног (колобки, шары) — НЕ дорисовывай конечности (предметы рядом, как на рефе), КРОМЕ случая, когда заказ прямо просит превратить их в людей/аниме-героев в стойках и костюмах. Необычное число пальцев/конечностей из заказа соблюдай. "
            "Герой никого не касается: двигай смело, под характер и шутку: размах, бег, прыжок. У частично видного конечности входят с той же стороны, где его тело. Зеркало за героем кажет спину, если он лицом к камере.\n"
            "  2) Подробно ТОЛЬКО для рук, которые держат предмет, обнимают или касаются, перекрыты или видны крупно: сторона и место в кадре ('her far left hand'), ладонь или тыльная сторона, положение большого пальца, контактная тень. "
            "Для перекрытой/скрещённой конечности или предмета (рука, нога, хвост, крыло) — 3D-цепочка: чьё, из какого плеча или бедра выходит, сгиб, чем перекрыто, и либо конец естественно скрыт за преградой/кадром (НЕ вытаскивай скрытую ногу/руку с другой стороны чужого тела!), либо выходит по одной возможной 3D-линии без прохода сквозь тела; "
            "каждую конечность описывай 1 раз; в тесном контакте предпочитай нескрещённые позы с разницей высоты/глубины и светом на стыке силуэтов (если герой поднимает обе руки к камере — разверни корпус фронтально/3/4, не спиной). "
            "При обхвате/держании партнёра (руками или ногами) ставь таз/плечи прямо за/над ним в пределах реальной длины конечности — без «резиновых» вытянутых ног/рук через полкадра. "
            "Рука, которую держит партнёр, уже занята — второго места у неё нет; Один предмет держит один герой, если не просили обоих. В тесном контакте руки простые, а живость в наклоне, плечах и лицах; "
            "на ближней к камере стороне партнёра лежит ОДНА рука героя, дальняя скрыта за ним, иначе выйдет большой палец левой кисти на правой руке. Заклинания 'no extra limbs/mutated fingers' не пиши.\n"
            "- УЧАСТНИКИ, КОМИКС И КАНОН: сначала заполни `cast` на каждого героя, и на безымянных тоже; по-русски «повар» мужчина, по-английски cook уже никто — Герою без рефа всегда пиши man/woman и свою внешность (одного имени и шляпы мало). Приметы из заказа главнее рефа (просили светлые волосы, а на рефе рыжие — значит светлые). Сюжет и роли бери из заказа, даже если на рефе другой момент истории. "
            "Участник с аватаркой, который есть в сюжете, действует в сцене живым человеком: не сжимай его в иконку или аватарку, если прямо не просили. "
            "Если в кадре есть холст, экран или лист — скажи, что именно на нём. В комиксе `staging` идёт как строка на КАДР, а не на героя (`Panel N:`), пузыри в порядке чтения. "
            "НИКАКИХ «картонных наблюдателей»: не клонируй одного бездействующего героя статистом по панелям — в каждой оставляй лишь тех, кто действует или реагирует в этом бите. "
            "Но отличай статистов от ПРИЧИНЫ эмоции: если в кадре реакции герой в отчаянии, печали, шоке или «понимает, с кем едет / что творится», держи в этом же кадре на среднем/заднем плане живую причину этой эмоции (например, невозмутимо продолжающих своё действие спутников), чтобы смысл и комедийный контраст читались визуально с одного взгляда, а не только буквально по тексту. "
            "Для >=4 кадров с русским текстом бери сетку 2 колонки × 2–3 ряда (<=6 кадров на лист) ради читаемых пузырей; каждый `Panel N:` начинай с крупности и ракурса. "
            "Чередуй планы и ракурсы камеры между панелями (общий → средний → крупный / через плечо), без статичного фронтального повтора. "
            "Если по сюжету герои замаскированы или инкогнито, не вешай на них спойлерные бейджи с настоящими именами до разоблачения. Для надписей/соседей на рефе реши: оставить частью костюма или убрать.\n"
            + ref_mode_rule
            + layout_rule
            + "- ТЕКСТ В КАДРЕ (Typography): в новой сцене — по смыслу, 1–5 слов в прямых \"...\" (не «ёлочки») + `without quotation marks`, "
            "с местом и `render verbatim once, no extra text`. "
            "Если текст задан (заменить, перевести, вписать) — перечисли в prompt КАЖДЫЙ элемент отдельно в \"...\" по порядку чтения (кадр, облако/табличка, чьё), не склеивая и не оставляя пустых; ники/ссылки — символ в символ.\n"
            + ("- ЧТО БРАТЬ С РЕФОВ: ты видишь сами картинки рефов. Для каждого рефа (`Image 1`, `Image 2`, ...) явно назови, что с него взять (лицо, причёска, одежда, предмет, стиль, весь кадр при правке) и что игнорировать; при правке чётко опиши изменение и чем заменить убранное, а сохранность персонажей/стиля/композиции укажи в `Preserve:` (без парализующего 'Change nothing else').\n" if edit_mode else "")
            + "- ПЕРЕВОД комикса/мема — живые разговорные реплики, шутки и звуки на русском, в размер облака.\n"
            "- CHECKLIST (6–20, по-русски): 1) главное желание; каждый элемент, реф (что узнать), текст дословно с местом; без «красиво».\n"
            + nsfw_rule
            + (f"- Обязательный стиль-префикс: {style_prefix}\n" if style_prefix else "")
        )
        canon_block = (
            "Каноны и лор чата (учитывай внешность и детали, если речь о них):\n"
            + "\n".join(f"- {c[:260]}" for c in (lore_context or [])[:4])
            + "\n"
            if lore_context else ""
        )
        dossier_block = (
            "Анкеты, границы и предпочтения участников (строго соблюдать, не обрезаются лором):\n"
            + "\n".join(f"- {d[:320]}" for d in (dossier_context or [])[:8])
            + "\n"
            if dossier_context else ""
        )
        refs_block = (
            "ПРИКРЕПЛЁННЫЕ РЕФЕРЕНСЫ (что реально изображено на каждом переданном рефе и метаданные прошлых генераций):\n"
            + "\n".join(f"- {rc[:2200]}" for rc in (ref_context or [])[:18])
            + "\n"
            if ref_context else ""
        )
        notes_clean = re.sub(r"\s+", " ", str(ref_notes or "")).strip()[:1400]
        notes_block = f"УКАЗАНИЯ ПО РЕФЕРЕНСАМ (что именно брать / что игнорировать): {notes_clean}\n" if notes_clean else ""
        order_block = (
            f"ЗАКАЗ ИЗ ЧАТА (слова человека и разговор перед заказом, это главное):\n{str(order_context).strip()}\n"
            if str(order_context or "").strip() else ""
        )
        taste_block = f"ВКУС И ОБЛИК СЛАВИКА:\n{str(art_canon).strip()[:1600]}\n" if str(art_canon or "").strip() else ""
        recent_block = (
            "ПОСЛЕДНИЕ АРТЫ ЭТОГО ЧАТА (идея → манера):\n" + "\n".join(f"- {x[:220]}" for x in (recent_styles or [])[:4]) + "\n"
            if recent_styles else ""
        )
        lessons_block = "ОПЫТ ПРОШЛЫХ АРТОВ\n" + "\n".join(lessons) + "\n" if any(lessons or ()) else ""
        ideas_clean = str(creative_ideas or "").strip()[:1400]
        ideas_src_lbl = f" ({creative_source})" if str(creative_source or "").strip() else ""
        ideas_block = (
            f"КРЕАТИВНЫЕ ИДЕИ СЦЕНЫ ОТ СОВЕТНИКА{ideas_src_lbl} (выбери более сильный режиссёрский ход; для бытовых сцен перенеси 2–3 живые бытовые детали обстановки — а в эпических/боевых не добавляй лишнюю посуду и хлам — и полный пик комедии/эмоций, не стерилизуя фактуру и контраст, но и не перебивая грозный/суровый тон заказа неуместной улыбкой; доведи до точных рефов, чистой анатомии и геометрии досягаемости; в споре со словами человека прав человек):\n{ideas_clean}\n"
            if ideas_clean else ""
        )
        user_msg = (
            f"Автор запроса: {sender_name}\n"
            f"Активные участники этого чата: {', '.join((roster_lines or [])[:25]) or 'неизвестно'}\n"
            f"Доступные карточки фандома: {', '.join(lore_titles[:20]) or 'нет'}\n"
            f"{order_block}"
            f"{taste_block}"
            f"{canon_block}"
            f"{dossier_block}"
            f"{recent_block}"
            f"{lessons_block}"
            f"{refs_block}"
            f"{ideas_block}"
            f"{notes_block}"
            f"Режим: {'РЕДАКТИРОВАНИЕ существующей картинки' if edit_mode else 'НОВАЯ СЦЕНА (следуй указаниям ref_notes; по умолчанию с рефов бери внешность персонажей)'}\n"
            f"Заказ Славика (его пересказ и черновик): {raw_request}"
        )
        content: Any = user_msg
        if ref_images:
            parts: list[dict[str, Any]] = [{"type": "text", "text": user_msg + "\n\nНиже сами картинки рефов с исходными номерами из подписей:"}]
            labels = list(ref_image_labels or [])
            for i, (raw_r, mime_r) in enumerate(ref_images[:6]):
                lbl = labels[i] if i < len(labels) else f"Image #{i + 1}"
                parts.append({"type": "text", "text": lbl[:1500]})
                parts.append(await asyncio.to_thread(_vision_part, raw_r, mime_r))
            content = parts

        def _models() -> list[str]:
            if not ref_images:
                c_no_ref = [pm_vision_model]
                if not allow_nsfw and getattr(self.llm, "custom_base_url", "") and getattr(self.llm, "custom_api_key", ""):
                    c_no_ref.append("custom/gpt-6.1-terra")
                c_no_ref.extend([aux_model, "gpt-6.1-terra"])
                if allow_nsfw:
                    from .llm import is_ihkdev_strict_model
                    c_no_ref = [m for m in c_no_ref if not is_ihkdev_strict_model(m)]
                return list(dict.fromkeys(c_no_ref))
            return build_vision_fallback_chain(
                pm_vision_model, aux_model=aux_model, allow_nsfw=allow_nsfw, settings=self.settings, llm=self.llm,
            )

        note_helper = getattr(self.llm, "_note_helper", None) or (lambda *_a: None)
        # One art director for every order: on the quick setting the text-only writer ran out of room on hard scenes (22.12).
        pm_effort = "medium"
        last_err_detail = ""
        # References nobody has looked at mean a guessed prompt (17-20.12: four broken pictures of eight), so one more
        # round after a pause, then an honest failure that Slavik explains himself.
        for attempt in range(2 if ref_images else 1):
            cands = _models()
            if attempt:
                # Skip a useless 20s stall if every vision candidate is already in a long provider cooldown.
                rem_fn = getattr(self.llm, "_cooldown_remaining", None)
                if callable(rem_fn) and cands and all(float(rem_fn(m) or 0.0) > ART_DIRECTOR_RETRY_SEC + 15.0 for m in cands):
                    break
                await asyncio.sleep(ART_DIRECTOR_RETRY_SEC)
            for idx_cm, call_model in enumerate(cands):
                try:
                    pm_timeout = 75.0 if idx_cm < len(cands) - 1 else 105.0
                    res = await self.llm.chat_complete(
                        [{"role": "system", "content": sys_msg}, {"role": "user", "content": content}],
                        model=call_model,
                        temperature=0.35 if ref_images else 0.5,
                        reasoning_effort=pm_effort,
                        max_tokens=6400,
                        session_key="prompt_master",
                        # `_models()` already encodes the exact ordered fallback chain (both with and without refs).
                        allow_fallback=False,
                        timeout=pm_timeout,
                    )
                    data = _extract_json_obj(res.get("content") or "")
                    if data and isinstance(data.get("prompt"), str) and data["prompt"].strip():
                        for key, cap, lim in (("checklist", 20, 300), ("cast", 20, 300), ("staging", 14, 400)):
                            raw_list = data.get(key) if isinstance(data.get(key), list) else []
                            data[key] = [str(x).strip()[:lim] for x in raw_list if str(x).strip()][:cap]
                        for key, lim in (("intent", 300), ("idea", 300), ("style", 300), ("beat", 700)):
                            data[key] = re.sub(r"\s+", " ", str(data.get(key) or "")).strip()[:lim]
                        if not edit_mode:
                            data["prompt"] = _scene_with_cast(data["prompt"], data["cast"])
                        note_helper("art_director", call_model == pm_vision_model, "" if call_model == pm_vision_model else last_err_detail)
                        return data
                    last_err_detail = f"{call_model}: no usable plan"
                    log.warning("Prompt master %s returned no usable plan", call_model)
                except Exception as e:
                    last_err_detail = f"{call_model}: {type(e).__name__}: {str(e)[:220]}"
                    log.warning("Prompt master %s (%s) failed: %s", "vision" if ref_images else "text", call_model, e)
        note_helper("art_director", False, last_err_detail)
        if ref_images:
            raise RuntimeError(
                "Рефы сейчас некому посмотреть: модели зрения не отвечают. Вслепую не рисую, иначе герои и руки выйдут наугад. "
                "Попробуй ещё раз чуть позже."
            )
        return {
            "prompt": f"{style_prefix} {raw_request}".strip(),
            "include_sender_avatar": bool(
                re.search(r"(?<![а-яёa-z])(?:меня|со\s+мной|мою\s+ав\w*|себя)(?![а-яёa-z])", raw_request.lower())
            ),
            "participant_names": [],
            "fandom_queries": [],
            "web_ref_query": "",
            "checklist": [],
        }

    async def visual_qa_check(
        self,
        img_bytes: bytes,
        mime: str,
        prompt: str,
        vision_model: str,
        allow_nsfw: bool,
        *,
        raw_request: str = "",
        checklist: Optional[list[str]] = None,
        ref_images: Optional[list[tuple[bytes, str]]] = None,
        ref_labels: Optional[list[str]] = None,
        ref_slots: Optional[list[int]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        expected_people: Optional[list[str]] = None,
        unverified_people: Optional[list[str]] = None,
        readback: Optional[list[str]] = None,
        order_context: str = "",
        intent: str = "",
        is_sticker: bool = False,
    ) -> tuple[bool, str]:
        """Visual self-check of a generated image against the request, the Prompt Master checklist, EVERY reference,
        and explicit multi-person participant completeness (`expected_people` / `unverified_people`, #2073-2075).
        Returns (ok, findings): on ok=False the findings say what is wrong and how to fix it.
        Fail-open on transport errors: ("qa_skipped")."""
        if readback is not None:
            readback.clear()
        checks = [str(c).strip() for c in (checklist or []) if str(c).strip()][:20]
        refs = list(ref_images or [])[:6]
        labels = list(ref_labels or [])
        # Programmatic NOOP_EDIT detector: catch identical/untouched edit outputs immediately before LLM QA!
        if edit_mode and refs and refs[0][0]:
            is_noop, mean_d, chg_r = await asyncio.to_thread(_check_noop_edit_diff, img_bytes, refs[0][0])
            if is_noop:
                log.warning("Visual QA programmatic NOOP_EDIT detected (mean_diff=%.2f, changed=%.4f)", mean_d, chg_r)
                return (
                    False,
                    "Правка не применилась — итоговая картинка почти идентична исходнику (NOOP_EDIT) "
                    "|| FIX: Apply the requested visual edit decisively and clearly across the target region; "
                    "visibly redraw the affected area instead of returning the unchanged base image.",
                )
        sticker_alpha_note = ""
        sticker_missing_alpha = False
        if is_sticker:
            st_alpha = await asyncio.to_thread(_inspect_sticker_alpha_sync, img_bytes)
            if st_alpha.get("checked"):
                if st_alpha.get("has_alpha"):
                    sticker_alpha_note = (
                        f"ПРОГРАММНАЯ ПРОВЕРКА АЛЬФА-КАНАЛА: PNG уже имеет настоящий прозрачный фон (прозрачно {st_alpha['trans_pct']}%); "
                        "светло-серый цвет на превью — это подложка просмотра, НЕ считай его сплошным фоном и НЕ проси убрать серый фон; "
                        "не придирайся к узким внешним полям — пост-обработка сама добавит 24px отступа!\n"
                    )
                elif min(int(st_alpha.get("w") or 0), int(st_alpha.get("h") or 0)) >= 32 and not st_alpha.get("uniform_bg"):
                    sticker_missing_alpha = True
                    sticker_alpha_note = (
                        "ПРОГРАММНАЯ ПРОВЕРКА АЛЬФА-КАНАЛА: прозрачный фон ОТСУТСТВУЕТ (альфа-канал непрозрачный и фон неоднородный) — "
                        "обязательно отметь отсутствие прозрачного фона стикера в problems и поставь ok=false, severity=\"critical\"!\n"
                    )
        exp_p = [str(p).strip() for p in (expected_people or []) if str(p).strip()][:16]
        unv_p = [str(p).strip() for p in (unverified_people or []) if str(p).strip()][:16]
        ref_notes_q = re.sub(r"\s+", " ", str(ref_notes or "")).strip()[:1400]
        zoom_crops = await asyncio.to_thread(_build_qa_zoom_crops, img_bytes)
        quad_grid: Optional[tuple[str, bytes, str]] = None
        if not zoom_crops and not is_sticker:
            quad_grid = await asyncio.to_thread(_build_qa_quadrant_grid, img_bytes)
        extra_views: list[tuple[str, bytes, str]] = list(zoom_crops)
        if quad_grid is not None:
            extra_views.append(quad_grid)
        people_sys_rule = (
            "5) полнота группового портрета: посчитай людей/персонажей в кадре и сверь каждого со списком ожидаемых участников; "
            "если кого-то из списка забыли, склеили двух людей в одного или подменили другим — ставь ok=false и укажи, кто именно потерялся! "
            "Если по рефам сходство конкретного человека нельзя достоверно установить — честно запиши его в unverified_resemblance.\n"
            if exp_p
            else ""
        )
        qa_sys_msg = (
            "Ты — строгий и дотошный Visual QA проверяющий готовый арт перед отправкой. Изображение #1 — ПОЛНЫЙ РЕЗУЛЬТАТ. "
            + (
                f"Следующие {len(extra_views)} изображения — УВЕЛИЧЕННЫЕ ФРАГМЕНТЫ ТОГО ЖЕ РЕЗУЛЬТАТА (НЕ отдельные кадры и НЕ референсы — не считай текст и героев повторно! Используй их как лупу для проверки пальцев, глаз, лиц, лап, стыков и букв). "
                if extra_views
                else ""
            )
            + (f"Далее приложены {len(refs)} РЕФЕРЕНС(ОВ), которые получил генератор, с пометкой, что требовалось с них взять. " if refs else "")
            + "Сверь результат с запросом, со списком требований и с каждым референсом. "
            "Если найдёшь реальный артефакт или дефект — ОБЯЗАТЕЛЬНО опиши в `defects` ТОЧНО, ЧТО И ГДЕ ИМЕННО сломано (сектор [TL]/[TR]/[BL]/[BR] или верх/низ/лево/право/центр + конкретный персонаж/предмет/часть тела), чтобы модель-ремонтник смогла точечно исправить это место!\n"
            + (
                "Это ПРАВКА исходной картинки (РЕФЕРЕНС 1): ОБЯЗАТЕЛЬНО сравни РЕЗУЛЬТАТ с РЕФЕРЕНС 1 — проверь, что запрошенное изменение "
                "РЕАЛЬНО и наглядно применено и при правке НЕ появились новые артефакты (например лишние пальцы на ручке кружки или размазанные стыки)! "
                "Если дефект остался на месте или результат почти идентичен исходнику — СТРОГО ставь ok=false "
                "и в defects/repair_hint точно укажи, как исправленное место должно выглядеть чисто. "
                "СОХРАННОСТЬ СОСЕДЕЙ (ОБЯЗАТЕЛЬНО!): по очереди сравни КАЖДОГО НЕЗАТРОНУТОГО персонажа, его лицо, причёску, аксессуары "
                "(например повязку/маску/очки) и позу между РЕЗУЛЬТАТ и РЕФЕРЕНС 1 — если соседний персонаж превратился в клона другого героя, "
                "получил чужой аксессуар/маску или его лицо/одежда поплыли, СТРОГО ставь ok=false и severity=\"critical\"!\n"
                if edit_mode
                else ""
            )
            + "Пошагово проверь КАЖДУЮ зону на реальные артефакты и дефекты (используй увеличенные фрагменты как лупу! НЕ останавливайся после первого найденного дефекта — пройди по ВСЕМ героям, КАЖДОЙ видной кисти (пересчитай пальцы на левой и правой руке отдельно), ВСЕМ животным (пересчитай все 4 лапы), ВСЕМ лицам/глазам и ВСЕМ надписям и запиши в `defects` КАЖДЫЙ найденный дефект!):\n"
            "1) анатомия, лица, животные и физика (ПРОВЕРЯЙ В ПЕРВУЮ ОЧЕРЕДЬ! Физическая 3D-анатомия ВСЕГДА главнее промпта генератора — даже если промпт просил показать конечность за телом, "
            "проход сквозь торс/броню или телепортация конечности на другую сторону тела = СТРОГО ok=false, severity=\"critical\"!): "
            "у КАЖДОГО персонажа по очереди проверь: "
            "(а) счёт конечностей и пальцев на КАЖДОЙ видимой кисти (левой и правой отдельно; ровно 2 руки от плеч до кистей и ровно 2 ноги от бёдер до колен и голеней — нет третьей руки, лишнего колена-петли, 5-сегментного узла Эшера; "
            "на крупных/видных раскрытых, поднятых или держащих предмет кистях — ровно 5 пальцев, НЕ 6+ и НЕ недосчёт 2–4 пальцев / «крабового щипка» и НЕ лишние фантомные кончики пальцев на обратной стороне ручки/предмета "
            "(недосчёт пальцев как defect применяй ТОЛЬКО к крупным плоским/раскрытым/растопыренным ладоням с явно сросшимися, лишними 6+ или явно сломанными/отсутствующими пальцами — "
            "НЕ бракуй ракурсные 3/4 кисти в перспективе, где 1–2 крайних пальца естественно уходят за ладонь или край силуэта, "
            "а также естественно расслабленные/покоящиеся кисти с мягко подвёрнутыми пальцами, если пальцы не сросшиеся, не 6+ и не выглядят явно сломанными); "
            "у стилизованных мультяшных маскотов-нелюдей вроде антропоморфной сосиски/колобка естественно могут быть 4 мультяшных пальца, если 5 не просили явно; "
            "если сам пользователь прямо попросил необычное число пальцев или конечностей — уважай запрос и НЕ считай дефектом; "
            "у безруких/безногих существ по канону или рефу (колобки, шары, countryballs) отсутствие рук и ног — НОРМА, КРОМЕ случая, когда заказ прямо просил превратить их в людей/аниме-героев в стойках; "
            "у животных вроде котов/собак — ровно 4 лапы с естественными суставами и 1 хвост: пропавшая передняя/задняя лапа (3-лапый кот/пёс!), лишняя нога, слитые лапы или двойной хвост = СТРОГО defect + severity=\"critical\"); "
            "(б) непрерывный 3D-скелет, стопы и пропорции длины через перекрытия (если рука/нога уходит за чужое тело/броню/плащ и выходит в другом месте — мысленно соедини плечо/бедро → сустав → видимый конец: "
            "может ли реальная кость дойти туда под этим углом и длиной БЕЗ прохода сквозь чужой торс, выворота сустава и «резинового» растяжения? "
            "Стопа/голень/бедро/рука, вынырнувшая с противоположной стороны чужого тела/плеча или из-под чужого плаща, пустая видимая штанина без стопы/обуви там где она открыто висит в воздухе, а также «резиновая» нога/рука, явно растянутая ~1.5× длиннее парной конечности/торса = СТРОГО defect + severity=\"critical\"! "
            "ЕСТЕСТВЕННАЯ ОККЛЮЗИЯ — НОРМА (НИКОГДА не дефект!): кисти, руки, ступни или ноги, естественно скрытые за мебелью, ступенями, штаниной/одеждой, предметами переднего плана, другими персонажами или краем кадра, считаются `consistent` — НЕ требуй рисовать скрытые ступни! Также НЕ бракуй естественно подвёрнутый большой палец или частично скрытые пальцы при боковом хвате края/предмета, если силуэт кисти естественный); "
            "(в) точку выхода, кинематику 4 рук в парных объятиях и хиральность (проследи КАЖДУЮ руку по цепочке своё плечо -> локоть -> запястье -> кисть: две руки одного героя на одном плече партнёра или рука, выныривающая из-за дальнего края чужой спины без пути от своего плеча = `critical`; большой палец видимой кисти соответствует левой/правой руке и стороне ладони/тыла — правая ладонь на левой руке или две одинаковые кисти = СТРОГО defect + severity=\"critical\"; фантомная голая кисть вместо перчатки = СТРОГО `critical`); "
            "(г) лица и глаза (пустые/выбеленные глаза без зрачков там где стиль предполагает зрачки, сильное непроизвольное косоглазие, «поплывшее» лицо, двойной рот, лишние зубы, очки/брови висящие мимо лица, сломанные уши/рога = СТРОГО defect + severity=\"critical\"); "
            "(д) масштаб, физическую посадку, регулярные сетки и логику в фокусе (1 — масштаб голова:торс:ноги соответствует возрасту и рефу: сжатие подростка/взрослого в чиби-карлика ~2.5–3 головы, персонаж переднего плана на ≥30% меньше заднего или два одинаковых предмета рядом вроде геймпадов с разницей масштаба ~2× = `critical`; 2 — посадка на мебель: таз и бёдра сидящего лежат НА плоскости сиденья, а не «растут по грудь» из плоской подушки дивана = `critical`; 3 — регулярные сетки: на шахматной доске буквально сосчитай ряды × столбцы и проверь разный цвет крайних углов одной стороны — `!= 8×8` = `critical`; 4 — физический/оптический абсурд в центре действия: трубочка для питья в тарелке с едой, луч проектора мимо работающего экрана, предметы сквозь пальцы, парящие герои, артефактные пятна/логотипы = СТРОГО ok=false, severity=\"critical\", а не мелкое замечание!). "
            "Пометку `uncertain` в `anatomy_observations` используй ТОЛЬКО для реально мелких/скрытых пальцев — любая телепортация/разрыв ноги или руки, «резиновая» вытянутая конечность, 6+ или недосчёт 2–4 пальцев на видной кисти человека, фантомная голая кисть вместо перчатки, 3-лапый кот/зверь, зеркальная кисть, третья рука, "
            "лишнее колено-петля, рука из спины, поломанное лицо/глаза, пустая штанина без ноги, прохождение предмета сквозь кисть, слипшиеся персонажи, битый текст = СТРОГО `defect` и `severity=\"critical\"`!\n"
            "2) полнота: если в запросе перечислены эпизоды, кадры, герои или реплики, пройди по КАЖДОМУ и найди его на картинке; "
            "ненайденные назови в problems и defects поимённо. Пропала заметная часть заказа или проигнорирована ключевая трансформация из запроса (например, превратить шары/колобков в сёнэн-аниме героев в боевых стойках с цветными аурами, или превратить героя в сосиску) — СТРОГО ok=false и severity=\"critical\", даже если картинка красивая; "
            "неточность: что-то из запроса или списка требований отсутствует, сделано иначе или добавлено лишнее; "
            "для сцены с несколькими героями сопоставь каждого с его отдельным источником и проверь, что двое не превратились в группу или наоборот. Сначала подмена героя и смысла, потом мелочи;\n"
            "если промпт генератора разошёлся со словами человека (стиль, персонаж, настроение, состав людей), правы слова человека; "
            "верность заказу оценивай в первую очередь по `Запрос пользователя` и `Что хотел человек`, НЕ ставь ok=false / severity=\"critical\" из-за второстепенных режиссёрских выдумок промпта, которых не просил человек (например, рука на поясе вместо груди, оттенок текстуры шляпы, простые чёрные зрачки в мелком кадре комикса). При явном запросе альтернативного облика (другой пол/возраст/обычная одежда/животное) НЕ требуй матросский или человеческий `self_look`;\n"
            "3) референсы: персонаж, предмет или кадр с рефа не узнаётся, забыт или взят не тот, что просили; при правке изменено то, что менять не просили;\n"
            "4) текст и комиксы (ДОСЛОВНАЯ ВЫЧИТКА!): если на картинке есть ЛЮБЫЕ надписи, облачка диалогов, звуки (SFX) или таблички — "
            "Сверь по панелям порядок чтения, говорящего и смысл относительно оригинала. В problems и defects.where укажи номер панели и расхождение. "
            "Для реального устройства проследи соединения от начала до конца по референсу. "
            "СНАЧАЛА дословно и побуквенно перепиши КАЖДУЮ видимую надпись/облако в поле `transcribed_text` (как реально нарисовано на картинке, "
            "НЕ додумывая правильное слово!). Затем сверь каждую букву: битая кириллица, бессмысленный набор букв, пропуск/подмена слова, "
            "оставшийся старый иностранный текст вместо перевода, пустой пузырь или перепутанные реплики — СТРОГО `ok: false`, `severity: \"critical\"`.\n"
            + people_sys_rule
            + (
                "Для 18+ сцен (allow_nsfw=1) формулируй `repair_hint` и `defects[].how_to_fix` ТОЛЬКО безопасным спортивно-комедийным языком "
                "(`stockinged knees/calves clamping both sides of his helmet`, `playfully tilting beer mug`) и НИКОГДА не пиши триггеры "
                "вроде `thighs press`, `force to drink`, `choke`.\n"
                if allow_nsfw
                else ""
            )
            + "Мелкие стилистические расхождения проблемой не считай, но стиль, который человек прямо назвал, — требование. "
            "Различай тяжесть найденных проблем:\n"
            "- `severity: \"critical\"` — сломанная анатомия (лишние/сросшиеся/искажённые руки, ноги и пальцы, недосчёт 2–4 пальцев на видной/держащей кисти, "
            "телепортированная, проходящая сквозь чужое тело или «резиново» вытянутая конечность, пустая штанина без стопы, неверное число лап у животного, "
            "рука из-за спины/противоположного плеча, зеркальная кисть / две правые руки, лишнее колено-петля, поплывшее лицо/глаза/два рта, предметы сквозь пальцы), "
            "чужой, пропущенный или случайно склонированный соседний персонаж, битый/нечитаемый текст или опечатка в облаке, крупные артефактные пятна/логотипы/стрелки, или при правке изменение НЕ применено.\n"
            "- `severity: \"minor\"` — мелкий сдвиг второстепенного фона/мебели при композите персонажа на фото или крошечная второстепенная деталь костюма, не портящая узнаваемость и сцену.\n"
            "Ответь СТРОГО JSON: "
            '{"visible_text_count": число видимых надписей, "transcribed_text": ["дословный текст каждого видимого облака/надписи (или [] если текста нет)"], '
            '"neighbor_preserved": true/false, '
            '"anatomy_observations": [{"region": "персонаж/рука/глаза/лапы/перекрытие", "visible": "что реально видно", "assessment": "consistent|defect|uncertain"}], '
            '"defects": [{"where": "точное место (сектор + персонаж/часть тела/зона кадра)", "what": "что именно сломано", "how_to_fix": "precise positive English visual description of how that exact spot looks cleanly (avoid chat words like fix/redraw/replace)", "severity": "critical|minor"}], '
            '"ok": true/false, "severity": "none|minor|critical", "problems": ["[где] что именно не так"], "missing_people": ["кого забыли, если есть"], '
            '"unverified_resemblance": ["чьё сходство нельзя установить"], '
            '"repair_hint": "precise actionable English visual description of every target region when cleanly rendered while keeping everything else intact"}'
        )
        task = (
            sticker_alpha_note
            + ("Режим: ПРАВКА исходной картинки (РЕФЕРЕНС 1).\n" if edit_mode else "")
            + (f"ОЖИДАЕМЫЕ УЧАСТНИКИ НА КАРТИНКЕ ({len(exp_p)} чел.): {', '.join(exp_p)}.\n" if exp_p else "")
            + (
                f"Что хотел человек (его слова и разговор перед заказом; это главное):\n{str(order_context).strip()}\n"
                if str(order_context or "").strip() else ""
            )
            + (f"Суть заказа: {str(intent).strip()[:300]}\n" if str(intent or "").strip() else "")
            + (f"Запрос пользователя: {raw_request}\n" if raw_request else "")
            + (f"Указания по референсам (что брать/игнорировать): {ref_notes_q}\n" if ref_notes_q else "")
            + f"Промпт генератора: {prompt}\n"
            + ("Список требований:\n" + "\n".join(f"- {c}" for c in checks) + "\n" if checks else "")
        )
        res_max_side, res_quality = (1280, 86) if extra_views else (1536, 88)
        content: list[dict[str, Any]] = [
            {"type": "text", "text": task},
            {"type": "text", "text": "РЕЗУЛЬТАТ:"},
            await asyncio.to_thread(_vision_part, img_bytes, mime, res_max_side, res_quality),
        ]
        # Geometry alone decides whether the result needs magnified detail (already computed above so task header matches!).
        for z_lbl, z_raw, z_mime in extra_views:
            content.append({"type": "text", "text": z_lbl})
            content.append(await asyncio.to_thread(_vision_part, z_raw, z_mime, 1024, 86))
        for i, (raw_r, mime_r) in enumerate(refs):
            lbl = labels[i] if i < len(labels) else f"Reference image #{i + 1}"
            slot = ref_slots[i] if (ref_slots and i < len(ref_slots)) else i + 1
            content.append({"type": "text", "text": f"РЕФЕРЕНС {slot}: {lbl[:1100]}"})
            content.append(await asyncio.to_thread(_vision_part, raw_r, mime_r, 896, 84))
        qa_models = build_vision_fallback_chain(
            vision_model,
            allow_nsfw=allow_nsfw,
            settings=self.settings,
            llm=self.llm,
        ) or [vision_model]
        qa_effort = "low" if (is_sticker and not refs and not edit_mode) else "medium"
        qa_max_toks = 4500 if qa_effort == "medium" else 2400
        res = None
        last_qa_err: Optional[Exception] = None
        for idx_qm, qa_mdl in enumerate(qa_models):
            try:
                qa_timeout = 65.0 if idx_qm < len(qa_models) - 1 else 90.0
                res = await self.llm.chat_complete(
                    [{"role": "system", "content": qa_sys_msg}, {"role": "user", "content": content}],
                    model=qa_mdl,
                    temperature=0.1,
                    reasoning_effort=qa_effort,
                    max_tokens=qa_max_toks,
                    session_key="vision_art_qa",
                    allow_fallback=(idx_qm == len(qa_models) - 1),
                    timeout=qa_timeout,
                )
                break
            except Exception as e_qa:
                last_qa_err = e_qa
                log.warning("Visual QA candidate %s failed: %s", qa_mdl, e_qa)
        _missing_alpha_msg = (
            "У стикера отсутствует прозрачный фон (неоднородный непрозрачный задник). "
            "|| FIX: Isolate the character on a fully transparent alpha background with no solid backdrop or scenery."
        )
        if res is None:
            log.warning("Visual QA skipped: %s", last_qa_err)
            if sticker_missing_alpha:
                return False, _missing_alpha_msg
            return True, "qa_skipped"
        try:
            txt = str(res.get("content") or "")
            j = _extract_json_obj(txt)
            if j is not None:
                # Never silently default a missing `ok` field in malformed JSON to True (treat as qa_skipped!)
                if "ok" not in j or j.get("ok") is None:
                    log.warning("Visual QA JSON missing explicit 'ok' field -> qa_skipped")
                    if sticker_missing_alpha:
                        return False, _missing_alpha_msg
                    return True, "qa_skipped"
                raw_ok = j.get("ok")
                if isinstance(raw_ok, bool):
                    ok = raw_ok
                elif isinstance(raw_ok, str):
                    low_ok = raw_ok.strip().lower()
                    if low_ok in ("true", "1", "yes", "да"):
                        ok = True
                    elif low_ok in ("false", "0", "no", "нет"):
                        ok = False
                    else:
                        if sticker_missing_alpha:
                            return False, _missing_alpha_msg
                        return True, "qa_skipped"
                else:
                    if sticker_missing_alpha:
                        return False, _missing_alpha_msg
                    return True, "qa_skipped"
                transcript = j.get("transcribed_text")
                anat_obs = j.get("anatomy_observations")
                raw_defects = j.get("defects")
                from . import flight
                flight.record("art.readback", {
                    "transcribed_text": transcript, "visible_text_count": j.get("visible_text_count"),
                    "neighbor_preserved": j.get("neighbor_preserved"),
                    "anatomy_observations": anat_obs,
                    "defects": raw_defects,
                    "missing_people": j.get("missing_people"), "unverified_resemblance": j.get("unverified_resemblance"),
                }, artifact=flight.digest(img_bytes))
                complete = isinstance(transcript, list) and all(
                    isinstance(line, str) and line.strip() for line in transcript
                )
                if "visible_text_count" in j:
                    count = j["visible_text_count"]
                    complete = complete and type(count) is int and count == len(transcript)
                if edit_mode:
                    complete = complete and isinstance(j.get("neighbor_preserved"), bool)
                neighbor_changed = edit_mode and j.get("neighbor_preserved") is False
                if exp_p and any(not isinstance(j.get(k), list) for k in ("missing_people", "unverified_resemblance")):
                    complete = False
                anat_defects: list[str] = []
                if isinstance(anat_obs, list):
                    for obs in anat_obs:
                        if not isinstance(obs, dict):
                            continue
                        if str(obs.get("assessment") or "").strip().lower() == "defect":
                            reg = str(obs.get("region") or "анатомия").strip()
                            vis = str(obs.get("visible") or "").strip()
                            anat_defects.append(f"{reg}: {vis}" if vis else reg)
                located_crit_probs: list[str] = []
                located_crit_fixes: list[str] = []
                located_minor_probs: list[str] = []
                if isinstance(raw_defects, list):
                    for d_item in raw_defects:
                        if not isinstance(d_item, dict):
                            continue
                        d_where_tag = _format_defect_location(str(d_item.get("where") or ""))
                        d_what = re.sub(r"\s+", " ", str(d_item.get("what") or "")).strip()
                        d_fix = re.sub(r"\s+", " ", str(d_item.get("how_to_fix") or "")).strip()
                        d_sev = str(d_item.get("severity") or ("minor" if str(j.get("severity") or "").strip().lower() == "minor" else "critical")).strip().lower()
                        if not (d_what or d_fix):
                            continue
                        loc_txt = f"{d_where_tag} {d_what}".strip() if d_where_tag else d_what
                        if d_sev == "minor":
                            if loc_txt:
                                located_minor_probs.append(loc_txt)
                        else:
                            if loc_txt:
                                located_crit_probs.append(loc_txt)
                            if d_fix:
                                located_crit_fixes.append(f"{d_where_tag} {d_fix}" if d_where_tag else d_fix)
                if neighbor_changed or j.get("severity") == "critical" or anat_defects or located_crit_probs:
                    ok = False
                sev = str(j.get("severity") or ("none" if ok else "critical")).strip().lower()
                if anat_defects or located_crit_probs:
                    sev = "critical"
                raw_problems = [str(x).strip() for x in (j.get("problems") or []) if str(x).strip()]
                problems: list[str] = []
                for lp in located_crit_probs + located_minor_probs:
                    if lp and not any(lp[:32].lower() in p.lower() for p in problems):
                        problems.append(lp)
                for rp in raw_problems:
                    if not any(rp[:28].lower() in p.lower() or p[:28].lower() in rp.lower() for p in problems):
                        problems.append(rp)
                for ad in anat_defects:
                    if not any(ad[:28].lower() in p.lower() for p in problems):
                        problems.append(ad)
                if complete and readback is not None:
                    readback[:] = transcript
                missing_p = [str(x).strip() for x in (j.get("missing_people") or []) if str(x).strip()]
                if not exp_p and not refs and not unv_p:
                    unv_res = []
                else:
                    unv_res = [str(x).strip() for x in (j.get("unverified_resemblance") or []) if str(x).strip()]
                    for up in unv_p:
                        if up not in unv_res:
                            unv_res.append(up)
                if neighbor_changed and not problems:
                    problems.append("При правке изменился соседний персонаж или объект.")
                if missing_p:
                    ok = False
                    sev = "critical"
                    problems.append("пропущены участники: " + ", ".join(missing_p))
                # v13.1: Do NOT trigger a 2x-latency/2x-cost regeneration for minor background/composite nitpicks
                # on fresh generations when all requested characters & anatomy are clean!
                if (not ok) and sev == "minor" and (not edit_mode) and (not missing_p):
                    ok = True
                unv_note = (f"сходство не подтверждено для: {', '.join(unv_res[:6])}" if unv_res else "")
                fix = str(j.get("repair_hint") or j.get("reason") or "").strip()
                if located_crit_fixes:
                    loc_fix_joined = "; ".join(f"{i}) {lf}" for i, lf in enumerate(located_crit_fixes[:6], 1))
                    if fix and fix[:32].lower() not in loc_fix_joined.lower():
                        fix = f"{loc_fix_joined}. {fix}"
                    else:
                        fix = loc_fix_joined
                if missing_p and "missing" not in fix.lower():
                    fix = (fix + "; " if fix else "") + f"Include every missing person clearly: {', '.join(missing_p)}"
                if sticker_missing_alpha:
                    ok = False
                    sev = "critical"
                    if not any("прозрач" in p.lower() or "transparen" in p.lower() or "альфа" in p.lower() for p in problems):
                        problems.append("У стикера отсутствует прозрачный фон (неоднородный непрозрачный задник).")
                    if "transparent" not in fix.lower():
                        fix = (fix + "; " if fix else "") + "Isolate the character on a fully transparent alpha background with no solid backdrop or scenery."
                if j.get("severity") == "critical" and not problems:
                    problems.append("Проверка отметила критическое расхождение.")
                if ok and not complete:
                    # A partial response cannot confirm a pass. Keep explicit negative evidence.
                    if problems:
                        return False, "; ".join(filter(None, [*problems, unv_note]))[:900]
                    if sticker_missing_alpha:
                        return False, _missing_alpha_msg
                    return True, "qa_skipped"
                if ok and not problems and not unv_note:
                    return True, ""
                if ok:
                    notes = list(problems)
                    if unv_note:
                        notes.append(unv_note)
                    return True, "; ".join(notes)[:600]
                if unv_note:
                    problems.append(unv_note)
                findings = "; ".join(problems)[:900] or "Проверка отметила несоответствие без пояснения."
                return False, (f"{findings} || FIX: {fix}" if findings and fix else (findings or fix))[:1400]
        except Exception as e:
            log.warning("Visual QA skipped: %s", e)
        if sticker_missing_alpha:
            return False, _missing_alpha_msg
        return True, "qa_skipped"

    async def cancel_job(self, chat_id, job_id, *, actor_id, is_owner=False):
        for task, (job, spec) in list(self._task_specs.items()):
            if job.chat_id != chat_id or job.job_id != job_id or spec.get("kind") != "art":
                continue
            if not is_owner and (not actor_id or actor_id != job.user_id):
                return {"ok": False, "error": "Чужой заказ"}
            if job.status not in _AMENDABLE_STATUSES or job.delivered or task.done():
                return {"ok": False, "error": "Отмена недоступна", "status": job.status}
            job.status = "cancelled"
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            job.finished_at = time.time()
            if job.delivered:
                return {"ok": False, "status": "sent", "error": "Уже отправлено"}
            job.status = "cancelled"
            await _refund_job_quota(job)
            return {"ok": True, "status": "cancelled", "job_id": job_id, "refunded": job.refunded}
        return {"ok": False, "error": "Активный заказ не найден"}

    def get_active_jobs(self, chat_id: int, max_age_sec: Optional[float] = None) -> list[dict[str, Any]]:
        """Return currently running/queued background art jobs for THIS chat so Slavik never spawns duplicates.

        v38.5: Zero arbitrary 180s cutoff — a live job remains visible as long as its real lifecycle status is active.
        """
        now = time.time()
        out: list[dict[str, Any]] = []
        for j in self.jobs:
            if int(j.chat_id) != int(chat_id):
                continue
            if j.status in (*_AMENDABLE_STATUSES, "delivering"):
                if max_age_sec is not None and (now - float(j.created_at or 0.0)) > float(max_age_sec):
                    continue
                d = j.to_dict()
                d["age_sec"] = max(0, int(now - float(j.created_at or now)))
                d["heartbeat_age_sec"] = max(0, int(now - float(j.last_heartbeat_at or j.created_at or now)))
                out.append(d)
        return out

    def running_twin(self, *, chat_id: int, user_id: int, raw_request: str, project_id="", **refs: Any) -> Optional[ArtJob]:
        """The very same order (text and references) of this person that is still being drawn: a repeated call."""
        def _norm(t: Any) -> str:
            return re.sub(r"\s+", " ", str(t or "")).strip().lower()

        for job, spec in self._task_specs.values():
            if (
                spec.get("kind") == "art" and job.project_id == project_id
                and int(spec.get("chat_id") or 0) == int(chat_id)
                and int(spec.get("user_id") or 0) == int(user_id)
                and _norm(spec.get("raw_request")) == _norm(raw_request)
                and all(list(spec.get(k) or []) == list(v or []) for k, v in refs.items())
            ):
                return job
        return None

    def attach_clarification_to_active_job(
        self,
        chat_id: int,
        clarification: str,
        *,
        user_id: int = 0,
        is_owner: bool = False,
        target_job_id: str = "",
        reply_to_msg_id: int = 0,
        exact_caption: Optional[str] = None,
        max_age_sec: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        """Attach a mid-generation user clarification to a specific active in-flight ArtJob (#2112).

        - Enforces author/owner authorization (same boundary as `cancel_job`): a non-owner cannot
          amend another user's active art order.
        - v38.5: Zero arbitrary 150s cutoff — any live amendable job is reachable by lifecycle status.
        - Pre-render (`stage_generation_started=False`): folds straight into `job.raw_request` (`folded=True`).
        - Post-render-start (`stage_generation_started=True`): queues a real follow-up `clarification_edit`
          pass executed automatically right after the first render finishes (`queued_late_edit=True`), so
          clarifications are NEVER accepted and silently lost!
        """
        clar = re.sub(r"\s+", " ", str(clarification or "")).strip()[:1200]
        if not clar:
            return None
        now = time.time()
        uid_i = int(user_id or 0)
        cands = [
            j for j in self.jobs
            if int(j.chat_id) == int(chat_id)
            and j.status in _AMENDABLE_STATUSES
            and (target_job_id or max_age_sec is None or (now - float(j.created_at or 0.0)) <= float(max_age_sec))
        ]
        if not cands:
            return None
        job = None
        if target_job_id:
            job = next((j for j in reversed(cands) if j.job_id == target_job_id), None)
            if job is None:
                return None  # that very order is finished or unknown: never amend somebody else's instead
            if not is_owner and (not uid_i or int(job.user_id) != uid_i):
                return {"ok": False, "denied": True, "job_id": job.job_id, "error": "Чужой заказ"}
        else:
            if not is_owner:
                if not uid_i:
                    return None
                cands = [j for j in cands if int(j.user_id) == uid_i]
                if not cands:
                    return None
            if reply_to_msg_id:
                job = next((j for j in reversed(cands) if int(j.reply_to_msg_id or 0) == int(reply_to_msg_id)), None)
            if job is None and uid_i:
                job = next((j for j in reversed(cands) if int(j.user_id) == uid_i), None)
            if job is None:
                job = cands[-1]
        if exact_caption is not None:
            job.ask["exact_caption"] = exact_caption
        is_new = clar not in job.pending_clarifications
        if is_new:
            job.pending_clarifications.append(clar)
            job.requested_revision += 1
            job.touch()
            if getattr(self, "ops", None) is not None:
                self.ops.update(job.job_id, requested_revision=job.requested_revision, summary=job.raw_request[:160])
        age_sec = max(0, int(now - float(job.created_at or now)))
        if not job.stage_generation_started:
            if is_new:
                job.raw_request = f"{job.raw_request}\nУточнение по ходу: {clar}"
            return {
                "ok": True,
                "job_id": job.job_id,
                "folded": True,
                "queued_late_edit": False,
                "status": job.status,
                "age_sec": age_sec,
                "raw_request": job.raw_request[:140],
            }
        return {
            "ok": True,
            "job_id": job.job_id,
            "folded": False,
            "queued_late_edit": True,
            "status": job.status,
            "age_sec": age_sec,
            "raw_request": job.raw_request[:140],
        }

    async def _image_model_for(self, job: Any, chat: dict[str, Any]) -> str:
        """The chat's own image model, otherwise the global one. A spent limit is a refusal, never another model."""
        mdl = chat.get("image_model_override") or await self.db.get_setting("image_model", self.settings.default_image_model)
        if bool(chat.get("allow_nsfw", 0)):
            from .llm import is_ihkdev_strict_model
            if is_ihkdev_strict_model(mdl):
                return next(iter(self.llm._ihkdev_safe_substitutes(mdl, allow_nsfw=True, is_image_gen=True)), "")
        return mdl

    async def _repair_model_for(self, *, use_in_place: bool, as_sticker: bool, fallback_model: str, allow_nsfw: bool = False) -> str:
        """Resolve which image model performs post-QA surgical in-place repair.
        v37.18 (art_1): Defaults to `fallback_model` (e.g. gpt-image-2.6, proven surgical 9.45% pixel edit)
        instead of fragile muse/image; uses an explicit `art_repair_model` override only when configured & healthy."""
        from .llm import current_ihkdev_safety_scope, is_ihkdev_strict_model
        adult = allow_nsfw or current_ihkdev_safety_scope()["allow_nsfw"]
        if adult and is_ihkdev_strict_model(fallback_model):
            fallback_model = next(iter(self.llm._ihkdev_safe_substitutes(
                fallback_model, allow_nsfw=True, is_image_gen=True,
            )), "")
        if as_sticker or not use_in_place:
            return fallback_model
        cfg = str(await self.db.get_setting("art_repair_model", "") or "").strip()
        if adult and is_ihkdev_strict_model(cfg):
            return fallback_model
        low = cfg.lower()
        if not cfg or low in ("same", "default", "off", "none", "auto_same"):
            return fallback_model
        if low.startswith("muse/"):
            has_muse_key = bool(str(getattr(self.settings, "muse_image_api_key", "") or "").strip())
            if not has_muse_key:
                return fallback_model
            if self.llm is not None:
                h = getattr(self.llm, "health", None)
                if h is not None and h.remaining(cfg) > 0:
                    return fallback_model
        if self.llm is not None and hasattr(self.llm, "_cooldown_remaining") and self.llm._cooldown_remaining(cfg) > 0:
            return fallback_model
        return cfg

    @staticmethod
    def _filter_used_ref_entries(
        ref_entries: list[dict[str, Any]],
        *,
        scene_prompt: str = "",
        ref_notes: str = "",
    ) -> list[dict[str, Any]]:
        """Drop ref slots explicitly marked unused/ignored by the Art Director or ref_notes from public `📎 Референсы:`."""
        if not ref_entries:
            return []
        ignored_slots: set[int] = set()
        for src_text in (scene_prompt or "", ref_notes or ""):
            for line in src_text.splitlines():
                ln = line.strip()
                if not ln:
                    continue
                low = ln.lower()
                # Match "Image 3: IGNORE all / not used / unused / do not use" when there is NO "TAKE:" on that line
                m_slot = re.search(r"(?:image|реф(?:еренс)?)\s*#?(\d+)", low)
                if not m_slot:
                    continue
                slot_num = int(m_slot.group(1))
                has_take = bool(re.search(r"\btake\s*:", low))
                explicit_unused = bool(
                    re.search(
                        r"\b(?:unused|not\s+used|do\s+not\s+use|ignore\s+(?:completely|all|entirely|this\s+ref)|skip\s+this\s+ref)\b"
                        r"|не\s+использовать|игнорировать\s+полностью|не\s+брать|лишний\s+реф",
                        low,
                    )
                )
                if explicit_unused and not has_take:
                    ignored_slots.add(slot_num)
        if not ignored_slots:
            return list(ref_entries)
        return [e for e in ref_entries if int(e.get("slot") or 0) not in ignored_slots]

    async def _get_visible_media_for_job(
        self, media_id: int, chat_id: int, allowed_chat_ids: Sequence[int] = ()
    ) -> Optional[dict[str, Any]]:
        item = await self.db.get_media_item_for_chat(int(media_id), int(chat_id))
        if item is not None:
            return item
        if allowed_chat_ids and hasattr(self.db, "get_media_item"):
            cand = await self.db.get_media_item(int(media_id))
            if cand is not None:
                ic = int(cand.get("chat_id") or 0)
                if ic < 0 and ic in {int(x) for x in allowed_chat_ids}:
                    return cand
        return None

    async def _resolve_participant_across_chats(
        self, client: Any, primary_chat_id: int, pname: str, allowed_chat_ids: Sequence[int] = ()
    ) -> Optional[tuple[int, str, str]]:
        search_cids = list(dict.fromkeys([int(primary_chat_id), *(int(x) for x in (allowed_chat_ids or ()) if int(x) < 0)]))
        for scid in search_cids[:12]:
            try:
                hit = await self.resolve_participant_in_chat(client, scid, str(pname))
                if hit:
                    return hit
            except Exception:
                continue
        return None

    def spawn_background_art(
        self,
        *,
        client: TelegramClient,
        chat: dict[str, Any],
        chat_id: int,
        reply_to_msg_id: int,
        user_id: int,
        user_name: str,
        raw_request: str,
        direct_prompt: str = "",
        participant_names: Optional[list[str]] = None,
        include_sender_avatar: bool = False,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        extra_ref_paths: Optional[list[Path]] = None,
        refs_planned: Optional[list[str]] = None,
        use_prompt_master: bool = True,
        as_sticker: bool = False,
        sticker_emoji: str = "😎",
        thread_id: int = 0,
        ref_notes: str = "",
        edit_mode: bool = False,
        no_refs: bool = False,
        aspect_ratio: str = "",
        album: Any = None,
        album_slot: int = -1,
        ask: Optional[dict[str, Any]] = None,
        ref_msg_chat_map: Optional[dict[int, int]] = None,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        render_service: Optional[ArtRenderService] = None,
    ) -> ArtJob:
        job = ArtJob(
            project_id=render_service.target.project_id if render_service else "",
            job_id=uuid.uuid4().hex[:8],
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            raw_request=raw_request,
            refs_planned=list(refs_planned or [])[:16],
            reply_to_msg_id=int(reply_to_msg_id or 0),
            ask={k: v for k, v in dict(ask or {}).items() if k in ("msg_id", "author", "text", "reply_to", "exact_caption", "composition")},
        )
        self.jobs.append(job)
        if len(self.jobs) > 60:
            self.jobs = self.jobs[-60:]
        if getattr(self, "ops", None) is not None:
            self.ops.register(
                op_id=job.job_id,
                kind="art",
                chat_id=job.chat_id,
                user_id=job.user_id,
                user_name=job.user_name,
                trigger_msg_id=int((job.ask or {}).get("msg_id") or reply_to_msg_id or 0),
                status=job.status,
                summary=job.raw_request[:160],
                started_at=job.created_at,
            )

        task = asyncio.create_task(
            self._observed_job(self._run_job,
                render_service=render_service,
                job=job,
                client=client,
                chat=chat,
                reply_to_msg_id=reply_to_msg_id,
                direct_prompt=direct_prompt,
                participant_names=participant_names or [],
                include_sender_avatar=include_sender_avatar,
                ref_msg_ids=ref_msg_ids or [],
                ref_media_ids=ref_media_ids or [],
                ref_urls=ref_urls or [],
                extra_ref_paths=extra_ref_paths or [],
                use_prompt_master=use_prompt_master,
                as_sticker=bool(as_sticker),
                sticker_emoji=(sticker_emoji or "😎")[:4],
                thread_id=int(thread_id or 0),
                ref_notes=str(ref_notes or "").strip()[:1400],
                edit_mode=bool(edit_mode),
                no_refs=bool(no_refs),
                aspect_ratio=str(aspect_ratio or "").strip(),
                album=album if not as_sticker else None,
                album_slot=int(album_slot),
                ref_msg_chat_map=dict(ref_msg_chat_map or {}),
                allowed_ref_chat_ids=list(allowed_ref_chat_ids or []),
            )
        )
        if render_service:
            job.render_task = task
        self._tasks.add(task)
        if getattr(self, "ops", None) is not None:
            self.ops.bind_task(job.job_id, task)
        self._task_specs[task] = (
            job,
            {
                "kind": "art",
                "created_at": job.created_at,
                "chat_id": int(chat_id),
                "reply_to_msg_id": int(reply_to_msg_id or 0),
                "user_id": int(user_id or 0),
                "user_name": str(user_name or ""),
                "raw_request": str(raw_request or ""),
                "direct_prompt": str(direct_prompt or ""),
                "participant_names": list(participant_names or []),
                "include_sender_avatar": bool(include_sender_avatar),
                "ref_msg_ids": list(ref_msg_ids or []),
                "ref_media_ids": list(ref_media_ids or []),
                "ref_urls": list(ref_urls or []),
                "extra_ref_paths": [str(p) for p in (extra_ref_paths or [])],
                "refs_planned": list(refs_planned or [])[:16],
                "use_prompt_master": bool(use_prompt_master),
                "as_sticker": bool(as_sticker),
                "sticker_emoji": (sticker_emoji or "😎")[:4],
                "thread_id": int(thread_id or 0),
                "ref_notes": str(ref_notes or "").strip()[:1400],
                "edit_mode": bool(edit_mode),
                "no_refs": bool(no_refs),
                "aspect_ratio": str(aspect_ratio or "").strip(),
                "ask": dict(job.ask),
                "allowed_ref_chat_ids": list(allowed_ref_chat_ids or []),
                "ref_msg_chat_map": {str(k): int(v) for k, v in (ref_msg_chat_map or {}).items()},
            },
        )

        def _cleanup_art_task(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            self._task_specs.pop(t, None)
            # Cancellation before the coroutine's first tick bypasses its exception handler.
            if t.cancelled() and album is not None and album_slot >= 0:
                asyncio.create_task(album.withdraw(album_slot))
            if not self._draining:
                self._schedule_pending_sync()

        task.add_done_callback(_cleanup_art_task)
        self._schedule_pending_sync()
        return job

    async def _effective_allow_nsfw(self, chat, ref_msg_chat_map, ref_media_ids):
        from .llm import current_ihkdev_safety_scope
        if chat.get("allow_nsfw") or current_ihkdev_safety_scope()["allow_nsfw"]:
            return True
        cids = {int(c) for c in (ref_msg_chat_map or {}).values() if int(c or 0) < 0}
        try:
            for media_id in ref_media_ids or ():
                item = await self.db.get_media_item(int(media_id))
                if item and int(item.get("chat_id") or 0) < 0:
                    cids.add(int(item["chat_id"]))
            for cid in cids:
                source = await self.db.get_chat(cid)
                if not source or source.get("allow_nsfw"):
                    return True
        except Exception:
            log.warning("Cannot verify art reference provenance", exc_info=True)
            return True
        return False

    async def _observed_job(self, run, **params):
        from .flight import bind, record
        from .llm import ihkdev_safety_scope
        from .telemetry import current_turn_id, telemetry_scope, emit_event
        job = params["job"]
        eff_nsfw = await self._effective_allow_nsfw(
            params.get("chat") or {}, params.get("ref_msg_chat_map"), params.get("ref_media_ids")
        )
        params["effective_allow_nsfw"] = eff_nsfw
        task=current_turn_id()
        with telemetry_scope(turn_id="art-"+job.job_id,chat_id=job.chat_id,user_id=job.user_id,
                             msg_id=job.reply_to_msg_id),ihkdev_safety_scope(
                             allow_nsfw=eff_nsfw, chat_id=int(job.chat_id or 0)
                             ),bind(self.db,params.get("thread_id",0),task):
            emit_event("art_job_started",data=dict(job_id=job.job_id))
            record("art.queued",job=job.job_id)
            try:
                return await run(**params)
            finally:
                if job.delivery_callback is not None:
                    callback, job.delivery_callback = job.delivery_callback, None
                    try:
                        pending = callback(job)
                        if asyncio.iscoroutine(pending):
                            await pending
                    except Exception:
                        log.exception("Art delivery callback failed for %s", job.job_id)
                record("art."+job.status,job=job.job_id,ok=bool(job.artifact or job.delivered))
                emit_event("art_job_finished",data=dict(job_id=job.job_id),ok=bool(job.artifact or job.delivered))

    async def _run_job(
        self,
        *,
        job: ArtJob,
        client: TelegramClient,
        chat: dict[str, Any],
        reply_to_msg_id: int,
        direct_prompt: str,
        participant_names: list[str],
        include_sender_avatar: bool,
        ref_msg_ids: list[int],
        ref_media_ids: list[int],
        ref_urls: Optional[list[str]] = None,
        extra_ref_paths: list[Path],
        use_prompt_master: bool,
        as_sticker: bool = False,
        sticker_emoji: str = "😎",
        thread_id: int = 0,
        ref_notes: str = "",
        edit_mode: bool = False,
        no_refs: bool = False,
        aspect_ratio: str = "",
        album: Any = None,
        album_slot: int = -1,
        ref_msg_chat_map: Optional[dict[int, int]] = None,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        effective_allow_nsfw: Optional[bool] = None,
        render_service: Optional[ArtRenderService] = None,
    ) -> None:
        from . import art_evidence, flight
        flight.record("art.started",dict(request=job.raw_request,ask=job.ask,refs=ref_msg_ids),
                      sources=ref_msg_ids or (),job=job.job_id,ms=int((time.time()-job.created_at)*1000))
        job.status = "running"
        album_note = ""
        if no_refs:
            ref_msg_ids, ref_media_ids, ref_urls, extra_ref_paths = [], [], [], []
            participant_names, include_sender_avatar = [], False
        t0 = time.monotonic()
        from .llm import current_ihkdev_safety_scope
        if effective_allow_nsfw is None:
            effective_allow_nsfw = await self._effective_allow_nsfw(chat, ref_msg_chat_map, ref_media_ids)
        allow_nsfw = bool(effective_allow_nsfw or chat.get("allow_nsfw") or current_ihkdev_safety_scope()["allow_nsfw"])
        chat = {**chat, "allow_nsfw": int(allow_nsfw)}
        _ref_cmap = {int(k): int(v) for k, v in (ref_msg_chat_map or {}).items()}
        _allowed_rcids = [int(x) for x in (allowed_ref_chat_ids or ()) if int(x) < 0]
        me_uid = 0
        concepts_task: Optional[asyncio.Task] = None
        creative_meta: dict[str, Any] = {}
        try:
            ref_notes_clean = re.sub(r"\s+", " ", str(ref_notes or "")).strip()[:1400]
            # Launch optional creative advisor IN PARALLEL with reference downloads using ONLY a clean artistic brief
            # (NEVER leaking DM chat history `order_ctx` to an external creative advisor!).
            _comp_choice = (job.ask or {}).get("composition")
            if use_prompt_master and not edit_mode and str(_comp_choice or "").strip().lower() != "solo":
                _creative_brief = job.raw_request.strip()
                if ref_notes_clean:
                    _creative_brief = f"{_creative_brief}\nРоли рефов: {ref_notes_clean[:600]}"
                concepts_task = asyncio.create_task(
                    art_evidence.concepts(
                        self.db, self.llm, chat, _creative_brief,
                        composition=_comp_choice, meta_out=creative_meta,
                    )
                )
            lore_rows = [
                r for r in await self.db.list_lore_for_chat(int(job.chat_id))
                if not str(r.get("slug") or "").startswith("self_")
            ]
            roster = await self._get_chat_roster(client, job.chat_id, limit=25)
            roster_lines = [
                f"{r['name']}{(' (@' + r['username'] + ')') if r.get('username') else ''}"
                for r in roster
            ]
            # Collect exact visual context of every explicit reference BEFORE Prompt Master runs,
            # caching DB rows so we never query them twice!
            pre_ref_context: list[str] = []
            cached_msg_rows: dict[int, Optional[dict[str, Any]]] = {}
            cached_vault_rows: dict[int, Optional[dict[str, Any]]] = {}
            for pn in (participant_names or [])[:MAX_ART_PARTICIPANTS]:
                pre_ref_context.append(f"Аватар участника чата «{re.sub(r'\\s+', ' ', str(pn)).strip()}»")
            for mid in (ref_msg_ids or [])[:6]:
                _src_cid_m = int(_ref_cmap.get(int(mid), job.chat_id))
                try:
                    mr = await self.db.get_message_by_id(_src_cid_m, int(mid))
                    cached_msg_rows[int(mid)] = mr
                    if getattr(self.db,"conn",None):
                        from .visual_identity import brief
                        from .analysis_jobs import rows
                        identities=await rows(self.db,"SELECT * FROM visual_sightings WHERE chat_id=? AND msg_id=?",_src_cid_m,mid)
                        if identities:
                            pre_ref_context.append(brief(identities))
                    art_gen_meta = await self.db.get_art_generation(_src_cid_m, int(mid))
                    if art_gen_meta:
                        from .tool_domains.batch_helpers import format_art_generation_meta
                        pre_ref_context.append(
                            f"сообщ.#{int(mid)} (прошлый сгенерированный арт Славика — ПОЛНЫЕ МЕТАДАННЫЕ): "
                            + format_art_generation_meta(art_gen_meta, max_req=800, max_prompt=900)
                        )
                    elif mr:
                        md_c = _clean_ref_desc(mr.get("media_desc") or "", max_len=500)
                        txt_c = re.sub(r"\s+", " ", str(mr.get("text") or "")).strip()[:140]
                        src_s = "прошлый арт Славика" if is_bot_generated_message(mr) else f"от {mr.get('sender_name') or '?'}"
                        pre_ref_context.append(
                            f"сообщ.#{int(mid)} ({src_s}): {txt_c}" + (f" | на картинке: {md_c}" if md_c else "")
                        )
                    else:
                        pre_ref_context.append(f"сообщ.#{int(mid)} (картинка из чата)")
                except Exception:
                    pass
            for mv_id in (ref_media_ids or [])[:6]:
                try:
                    it = await self._get_visible_media_for_job(int(mv_id), job.chat_id, _allowed_rcids)
                    cached_vault_rows[int(mv_id)] = it
                    if it:
                        vd_c = _clean_ref_desc(it.get("vision_desc") or "", max_len=260)
                        vt_c = re.sub(r"\s+", " ", str(it.get("title") or "")).strip()[:90]
                        src_s = "прошлый арт Славика" if is_bot_generated_media_item(it, bot_name=self.settings.bot_name) else f"оригинал от {it.get('sender_name') or '?'}"
                        pre_ref_context.append(
                            f"сейф#{int(mv_id)} ({src_s}, {vt_c})" + (f" | на картинке: {vd_c}" if vd_c else "")
                        )
                except Exception:
                    pass
            for rurl in (ref_urls or [])[:4]:
                pre_ref_context.append(f"веб-реф ({str(rurl)[:80]})")
            for ep in (extra_ref_paths or [])[:4]:
                pre_ref_context.append(f"локальный файл ({Path(ep).name[:60]})")

            ref_images: list[tuple[bytes, str]] = []
            ref_labels: list[str] = []       # rich labels for Prompt Master & Visual QA
            gen_ref_labels: list[str] = []   # concise, clean English labels for the image generator
            ref_sources: list[str] = []
            ref_entries: list[dict[str, Any]] = []
            seen_uids: set[int] = set()

            # 1. Explicit agent-selected visual refs FIRST (fair reservation with requested avatars happens below)
            slots: list[int] = []
            slot_n = 0

            def _slot_directive(slot_num: int, own_art: bool = False) -> str:
                if edit_mode and slot_num == 1:
                    return "BASE IMAGE TO EDIT — visibly apply the requested edits cleanly, redrawing affected regions/backgrounds as needed while keeping the rest consistent."
                if edit_mode:
                    return "ADDITIONAL REFERENCE — extract only the requested character/object/style detail to insert/apply into Image #1."
                if own_art:
                    return "EARLIER RENDER — take only identity, outfit or style as the scene asks. Draw a new pose, camera angle, framing and layout."
                if ref_notes_clean:
                    return "REFERENCE IMAGE — follow the scene instructions for what to preserve from this image."
                return "CHARACTER/STYLE REFERENCE — preserve recognizable face, hair, outfit and design in a fresh scene."

            for mid in (ref_msg_ids or [])[:6]:
                if len(ref_images) >= 6:
                    break
                slot_n += 1
                _src_cid_m = int(_ref_cmap.get(int(mid), job.chat_id))
                try:
                    raw_m: Optional[bytes] = None
                    sniffed: Optional[str] = None
                    m: Any = None
                    # v32.0 / v37.4: Prefer native-format cached original OR warm ref bundle from find_chat_references!
                    cached_orig = await asyncio.to_thread(self.load_art_original_sync, _src_cid_m, int(mid))
                    cached_bundle = None if cached_orig else self._get_cached_ref_bytes(_src_cid_m, int(mid))
                    if cached_orig:
                        raw_m, sniffed = cached_orig
                        try:
                            m = await client.get_messages(_src_cid_m, ids=int(mid))
                        except Exception:
                            m = None
                    elif cached_bundle:
                        raw_m, sniffed = cached_bundle
                    else:
                        raw_m, sniffed = await self._fetch_ref_bytes_dedup(client, _src_cid_m, int(mid))
                        if not raw_m:
                            m = await client.get_messages(_src_cid_m, ids=int(mid))
                            if m and m.media:
                                raw_m, _m_mime = await download_best_visual(client, m, max_bytes=16_000_000)
                                sniffed = _sniff_image_mime(raw_m or b"") or _m_mime
                    if raw_m and sniffed and sniffed.startswith("image/") and len(raw_m) < 16_000_000:
                        mcap = re.sub(r"\s+", " ", str(getattr(m, "raw_text", "") or "")).strip()[:80]
                        mr_db = cached_msg_rows.get(int(mid))
                        if mr_db is None and int(mid) not in cached_msg_rows:
                            mr_db = await self.db.get_message_by_id(_src_cid_m, int(mid))
                        art_gen_m = await self.db.get_art_generation(_src_cid_m, int(mid))
                        if edit_mode and slot_n == 1:
                            if art_gen_m:
                                orig_req_m = re.sub(r"\s+", " ", str(art_gen_m.get("raw_request") or "")).strip()[:520]
                                orig_prm_m = re.sub(r"\s+", " ", str(art_gen_m.get("scene_prompt") or "")).strip()[:700]
                                desc_part = (
                                    f" [PREVIOUS GENERATION PLAN (verify against actual pixels — pixels win if they differ)"
                                    f" — request: {orig_req_m} | scene: {orig_prm_m}]"
                                )
                            else:
                                desc_part = ""
                        elif art_gen_m:
                            orig_req_m = re.sub(r"\s+", " ", str(art_gen_m.get("raw_request") or "")).strip()[:520]
                            orig_prm_m = re.sub(r"\s+", " ", str(art_gen_m.get("scene_prompt") or "")).strip()[:520]
                            desc_part = f" [ORIGINAL GENERATION METADATA — request: {orig_req_m} | scene: {orig_prm_m}]"
                        else:
                            md_vis = _clean_ref_desc((mr_db or {}).get("media_desc") or "", max_len=360)
                            desc_part = f" [depicts: {md_vis}]" if md_vis else (f" [{mcap}]" if mcap else "")
                        dir_s = _slot_directive(slot_n, own_art=bool(art_gen_m))
                        ref_images.append((raw_m, sniffed))
                        slots.append(slot_n)
                        ref_sources.append(f"сообщ.#{int(mid)}")
                        ref_entries.append({
                            "kind": "chat_msg",
                            "msg_id": int(mid),
                            "chat_id": _src_cid_m,
                            "label": str((mr_db or {}).get("sender_name") or "")[:24],
                        })
                        ref_labels.append(f"Reference image #{slot_n} (chat msg #{int(mid)}{desc_part}) — {dir_s}")
                        gen_ref_labels.append(f"Reference image #{slot_n} (chat msg #{int(mid)}): {dir_s}")
                except Exception as e:
                    log.debug("ref msg %s skipped: %s", mid, e)

            for mv_id in (ref_media_ids or [])[:6]:
                if len(ref_images) >= 6:
                    break
                slot_n += 1
                item = cached_vault_rows.get(int(mv_id))
                if item is None and int(mv_id) not in cached_vault_rows:
                    item = await self._get_visible_media_for_job(int(mv_id), job.chat_id, _allowed_rcids)
                if item and item.get("file_path") and Path(item["file_path"]).is_file():
                    p = Path(item["file_path"])
                    raw_v = await asyncio.to_thread(p.read_bytes)
                    mime_m = _sniff_image_mime(raw_v) or item.get("mime_type") or ("image/png" if p.suffix.lower() == ".png" else "image/jpeg")
                    if raw_v and mime_m.startswith("image/"):
                        ref_images.append((raw_v, mime_m))
                        slots.append(slot_n)
                        v_title = re.sub(r"\s+", " ", str(item.get("title") or p.name)).strip()[:60]
                        v_vis = _clean_ref_desc(item.get("vision_desc") or "", max_len=220)
                        ref_sources.append(f"сейф#{int(mv_id)} ({v_title[:35]})")
                        ref_entries.append({
                        "kind": "vault",
                        "media_id": int(mv_id),
                        "source_msg_id": int(item.get("source_msg_id") or 0),
                        "chat_id": int(item.get("chat_id") or job.chat_id),
                        "title": v_title[:35],
                        })
                        desc_part = "" if (edit_mode and slot_n == 1) else (f" [depicts: {v_vis}]" if v_vis else f" [{v_title}]")
                        dir_s = _slot_directive(slot_n, own_art=is_bot_generated_media_item(item, bot_name=self.settings.bot_name))
                        ref_labels.append(f"Reference image #{slot_n} (vault #{int(mv_id)}{desc_part}) — {dir_s}")
                        gen_ref_labels.append(f"Reference image #{slot_n} (vault #{int(mv_id)}): {dir_s}")

            for rurl in (ref_urls or [])[:4]:
                if len(ref_images) >= 6:
                    break
                slot_n += 1
                got_r = await self._download_safe_ref_url(str(rurl), allow_nsfw=allow_nsfw, label="explicit_ref_url")
                if got_r:
                    ref_images.append(got_r)
                    slots.append(slot_n)
                    ref_sources.append(f"веб-реф ({str(rurl)[:60]})")
                    ref_entries.append({"kind": "web_url", "url": str(rurl).strip()})
                    dir_s = _slot_directive(slot_n)
                    ref_labels.append(f"Reference image #{slot_n} (verified web visual reference) — {dir_s}")
                    gen_ref_labels.append(f"Image #{slot_n}: {dir_s}")
                else:
                    # Keep Prompt Master strictly truthful: remove failed URL from pre_ref_context (#2708)
                    _bad_tag = f"веб-реф ({str(rurl)[:80]})"
                    pre_ref_context = [x for x in pre_ref_context if x != _bad_tag]

            for ep in (extra_ref_paths or [])[:4]:
                if len(ref_images) >= 6:
                    break
                slot_n += 1
                if Path(ep).is_file():
                    p = Path(ep)
                    raw_e = await asyncio.to_thread(p.read_bytes)
                    mime_e = _sniff_image_mime(raw_e) or ("image/png" if p.suffix.lower() == ".png" else ("image/webp" if p.suffix.lower() == ".webp" else "image/jpeg"))
                    ref_images.append((raw_e, mime_e))
                    slots.append(slot_n)
                    ref_sources.append(f"файл {p.name}")
                    ref_entries.append({"kind": "file", "name": p.name})
                    dir_s = _slot_directive(slot_n)
                    ref_labels.append(f"Reference image #{slot_n} (curated image {p.name}) — {dir_s}")
                    gen_ref_labels.append(f"Image #{slot_n}: {dir_s}")

            ex_slot_max = slot_n
            gaps = _reference_gaps(ex_slot_max, slots, edit_mode)
            gaps_en = _reference_gaps_en(ex_slot_max, slots, reindexed=True)
            if gaps:
                pre_ref_context.insert(0, gaps)
                ref_sources.append(gaps)
            for entry, slot in zip(ref_entries, slots):
                entry["slot"] = slot

            # 2 & 3. Load requester dossier preferences FIRST (ALWAYS, even when include_sender_avatar=False!)
            # Reuse the single shared MemoryEngine (ZERO per-job aiosqlite connection leak!).
            _mem_eng = getattr(self, "memory_engine", None) or getattr(self.db, "memory_engine", None)
            req_art_prefs_bundle: dict[str, Any] = {
                "preferences": {},
                "boundaries": {},
                "display_name": "",
                "summary_line": "",
                "slavik_look": "",
                "slavik_look_stance": "",
                "slavik_look_authority": 0,
                "source_chat_ids": [],
            }
            if _mem_eng is not None and int(job.user_id or 0) > 0:
                try:
                    from .memory_engine.dossiers import get_requester_art_preferences
                    req_art_prefs_bundle = await get_requester_art_preferences(
                        _mem_eng,
                        job.chat_id,
                        int(job.user_id),
                        extra_chat_ids=_allowed_rcids,
                    )
                except Exception:
                    pass
            # P1-02: Escalate IHKDEV NSFW scope if federated preferences came from an allow_nsfw=1 group!
            if not allow_nsfw and req_art_prefs_bundle.get("source_chat_ids") and self.db is not None:
                from .llm import escalate_ihkdev_nsfw
                for _pscid in req_art_prefs_bundle["source_chat_ids"]:
                    if int(_pscid) != int(job.chat_id):
                        try:
                            _pc = await self.db.get_chat(int(_pscid))
                            if _pc and _pc.get("allow_nsfw"):
                                allow_nsfw = True
                                escalate_ihkdev_nsfw()
                                break
                        except Exception:
                            pass
            req_prefs = req_art_prefs_bundle.get("preferences") or {}
            # P1-14: Only treat `slavik_look` as authoritative when self_confirmed/admin (authority >= 3),
            # never from an unconfirmed third-party peer_report!
            _sl_auth = int(req_art_prefs_bundle.get("slavik_look_authority") or 0)
            req_slavik_look = str(req_art_prefs_bundle.get("slavik_look") or "").strip() if _sl_auth >= 3 else ""

            # Resolve participant list cleanly (multi-sheet cast up to 18 avatars @ 416px when > free slots!)
            from .tool_domains.batch_helpers import layout_ref_slots_multi, make_avatar_cast_sheet_detailed
            _want_sender_av = bool(include_sender_avatar)
            me_uid = int(getattr(self, "_cached_me_uid", 0) or 0)
            if not me_uid and client:
                try:
                    me_o = await client.get_me()
                    me_uid = int(getattr(me_o, "id", 0) or 0)
                    if me_uid:
                        self._cached_me_uid = me_uid
                except Exception:
                    me_uid = 0
            all_pnames = list(dict.fromkeys([str(x).strip() for x in (participant_names or []) if str(x).strip()]))

            # (uid, name, username, label, avatar, is_self_avatar)
            pending_avs: list[tuple[int, str, str, str, tuple[bytes, str], bool]] = []
            resolved_uids: list[int] = [int(job.user_id)] if int(job.user_id or 0) > 0 else []
            if _want_sender_av:
                av = await self._fetch_avatar(client, job.user_id)
                if av:
                    _sender_un = ""
                    try:
                        _u_ent = await client.get_entity(job.user_id) if client else None
                        _sender_un = str(getattr(_u_ent, "username", "") or "")
                    except Exception:
                        _sender_un = ""
                    pending_avs.append((int(job.user_id), job.user_name, _sender_un, f"{job.user_name} (@{_sender_un})" if _sender_un else job.user_name, av, False))
                    seen_uids.add(job.user_id)
            unresolved_people: list[str] = []
            if _want_sender_av and job.user_id not in seen_uids:
                unresolved_people.append(job.user_name or str(job.user_id))
            max_other_p = max(0, MAX_ART_PARTICIPANTS - len(pending_avs))
            for pname in all_pnames[:max_other_p]:
                resolved = await self._resolve_participant_across_chats(client, job.chat_id, str(pname), _allowed_rcids)
                if resolved and int(resolved[0]) not in seen_uids:
                    uid_r, name_r, uname_r = resolved
                    if int(uid_r) not in resolved_uids:
                        resolved_uids.append(int(uid_r))
                    is_me = bool(me_uid and int(uid_r) == int(me_uid))
                    if not me_uid and str(pname).strip().lower().lstrip("@") in ("славик", "slavik", "slavik_sweet"):
                        is_me = True
                        me_uid = int(uid_r)
                    av = await self._fetch_avatar(client, uid_r)
                    if av:
                        un_s = str(uname_r or "")
                        pending_avs.append((int(uid_r), name_r, un_s, f"{name_r} (@{un_s})" if un_s else name_r, av, is_me))
                        seen_uids.add(uid_r)
                    else:
                        unresolved_people.append(name_r or str(pname))
                elif not resolved:
                    unresolved_people.append(str(pname))
            # Index explicit refs & avatars by tagged slot keys so fair reservation never drops 100% of avatars
            ex_count = len(ref_images)
            ex_keys = [f"ex:{i}" for i in range(ex_count)]
            av_keys = [f"av:{i}" for i in range(len(pending_avs))]
            ex_keep_k, av_single_k, av_sheets_k, dropped_k = layout_ref_slots_multi(ex_keys, av_keys)
            keep_ex_n = len(ex_keep_k)
            dropped_ex_sources: list[str] = []
            if keep_ex_n < ex_count:
                dropped_ex_sources = list(ref_sources[keep_ex_n:ex_count])
                dropped_ex_entries = list(ref_entries[keep_ex_n:ex_count])
                trailing_sources = [s for s in ref_sources[ex_count:] if s != gaps]
                ref_images = ref_images[:keep_ex_n]
                slots = slots[:keep_ex_n]
                ref_entries = ref_entries[:keep_ex_n]
                ref_labels = ref_labels[:keep_ex_n]
                gen_ref_labels = gen_ref_labels[:keep_ex_n]
                ref_sources = ref_sources[:keep_ex_n] + trailing_sources
                # Strip displaced explicit refs + old gap line from pre_ref_context so Prompt Master stays 100% truthful
                old_gaps = gaps
                drop_prefixes: list[str] = []
                for de in dropped_ex_entries:
                    dk_e = str(de.get("kind") or "")
                    if dk_e == "chat_msg" and de.get("msg_id"):
                        drop_prefixes.append(f"сообщ.#{int(de['msg_id'])}")
                    elif dk_e == "vault" and de.get("media_id"):
                        drop_prefixes.append(f"сейф#{int(de['media_id'])}")
                    elif dk_e == "web_url" and de.get("url"):
                        drop_prefixes.append(f"веб-реф ({str(de['url'])[:80]})")
                    elif dk_e == "file" and de.get("name"):
                        drop_prefixes.append(f"локальный файл ({str(de['name'])[:60]})")
                pre_ref_context = [
                    rc for rc in pre_ref_context
                    if rc != old_gaps and not any(rc.startswith(dp) for dp in drop_prefixes)
                ]
                # Keep slot_n monotonically increasing (NEVER reuse displaced explicit slot numbers for avatars!)
                gaps = _reference_gaps(ex_slot_max, slots, edit_mode)
                gaps_en = _reference_gaps_en(ex_slot_max, slots, reindexed=True)
                if gaps:
                    pre_ref_context.insert(0, gaps)
                    ref_sources.append(gaps)
            loaded_av_names: list[str] = []
            self_av_slot_num = 0
            for sk in av_single_k:
                _uid_s, nm, un_s, lbl, av, is_me_av = pending_avs[int(sk.split(":", 1)[1])]
                ref_images.append(av)
                slot_n += 1
                slots.append(slot_n)
                loaded_av_names.append(nm)
                if is_me_av:
                    self_av_slot_num = slot_n
                    _pref_clause = (
                        f" Requester has confirmed preference slavik_look={req_slavik_look!r}: "
                        f"if this avatar conflicts with the explicit order or slavik_look, put {slot_n} in `drop_ref_slots` "
                        "so the image generator doesn't lock onto the avatar's gender/look; if the order explicitly asks for the current avatar, keep it!"
                        if req_slavik_look
                        else " UNLESS the order explicitly specifies a different gender, species, age, or form for Slavik (if so, add this slot to `drop_ref_slots`)!"
                    )
                    ref_labels.append(
                        f"Reference image #{slot_n} is the current Telegram avatar of {nm}.{_pref_clause}"
                    )
                    gen_ref_labels.append(
                        f"Image #{slot_n}: character appearance reference for {nm}"
                    )
                else:
                    ref_labels.append(f"Reference image #{slot_n} is the Telegram avatar/character of {nm} — preserve their recognizable appearance/face/character style from this avatar!")
                    gen_ref_labels.append(f"Image #{slot_n}: character appearance reference for {nm}")
                ref_sources.append(f"аватар {nm}")
                ref_entries.append({"kind": "avatar", "name": nm, "username": un_s, "user_id": _uid_s, "slot": slot_n})
            for sh_idx, sheet_keys in enumerate(av_sheets_k, 1):
                if not sheet_keys:
                    continue
                sheet_items = [pending_avs[int(sk.split(":", 1)[1])] for sk in sheet_keys]
                sheet_img, ok_idxs, fail_idxs = await asyncio.to_thread(
                    make_avatar_cast_sheet_detailed,
                    [(nm, av[0], av[1]) for _u, nm, _un, _lbl, av, _ime in sheet_items],
                    tile=416,
                )
                for fi in fail_idxs:
                    unresolved_people.append(sheet_items[fi][1])
                if sheet_img is None or not ok_idxs:
                    continue
                ok_items = [sheet_items[i] for i in ok_idxs]
                ref_images.append(sheet_img)
                slot_n += 1
                slots.append(slot_n)
                cast_list_s = ", ".join(f"{i + 1}. {nm}" for i, (_u, nm, _, _, _, _) in enumerate(ok_items))
                sh_tag = f" #{sh_idx}/{len(av_sheets_k)}" if len(av_sheets_k) > 1 else ""
                ref_labels.append(
                    f"Reference image #{slot_n} is CAST SHEET{sh_tag} of {len(ok_items)} chat members' Telegram avatars; each numbered "
                    f"tile is captioned with the member's name: {cast_list_s}. "
                    "Draw EACH of them as a separate recognizable character taken from their own tile; never draw the sheet, grid or captions."
                )
                gen_ref_labels.append(f"Image #{slot_n}: captioned avatar cast sheet{sh_tag} ({cast_list_s}); draw each character separately without grid/captions")
                ref_sources.append(f"аватары сеткой{sh_tag}: {', '.join(nm for _u, nm, _, _, _, _ in ok_items)}")
                for _u, nm, un_s, _lbl, _av, _ime in ok_items:
                    loaded_av_names.append(nm)
                    ref_entries.append({"kind": "avatar", "name": nm, "username": un_s, "user_id": _u, "cast_sheet": True, "slot": slot_n})
            for src_d in dropped_ex_sources:
                ref_sources.append(f"НЕ влез (слот уступил аватарам): {src_d}")
            for dk in dropped_k:
                if dk.startswith("av:"):
                    nm = pending_avs[int(dk.split(":", 1)[1])][1]
                    ref_sources.append(f"НЕ влез: аватар {nm}")
                    unresolved_people.append(nm)
            job_avatar_people = list(dict.fromkeys(loaded_av_names))
            job.avatars = {"loaded": job_avatar_people, "unresolved": list(dict.fromkeys(unresolved_people))}
            expected_people_all: list[str] = list(dict.fromkeys(job_avatar_people + unresolved_people))

            # Rebuild ref_context strictly from actually attached ref_sources so no stale/missing avatar is described
            pre_ref_context = [rc for rc in pre_ref_context if "Аватар участника чата" not in rc] + [
                f"Аватар участника чата «{nm}» (реально загружен)" for nm in job_avatar_people
            ]

            # Prompt Master runs AFTER the refs are loaded: it looks at the actual pixels of every reference, so it can
            # spell out exactly what to take from each ref, every text element to render, and a checklist for self-check.
            plan: dict[str, Any]
            lore_q = f"{(job.ask or {}).get('text') or ''}\n{job.raw_request}".strip()
            pre_lore = await self.db.search_lore(lore_q, limit=5, chat_id=job.chat_id, kind="community")
            pre_lore_ctx = [
                f"{lr.get('title', '')}: {str(lr.get('content') or '')[:320]}"
                for lr in pre_lore if str(lr.get("content") or "").strip()
            ]
            # P2-09: Keep structured dossier hints in their OWN dedicated list (never truncated by lore_context[:4])
            # and pass resolved UIDs so same-name members never collapse!
            dossier_ctx_list: list[str] = []
            try:
                if _mem_eng is not None:
                    from .memory_engine.dossiers import get_art_dossier_hints
                    _d_names = list(dict.fromkeys(list(participant_names or ()) + expected_people_all))
                    _d_hints, _ = await get_art_dossier_hints(_mem_eng, job.chat_id, names=_d_names, user_ids=resolved_uids)
                    for _dh in _d_hints:
                        if _dh not in dossier_ctx_list:
                            dossier_ctx_list.append(_dh[:360])
            except Exception:
                pass
            order_ctx = await self.order_context(job.chat_id, job.ask, thread_id=int(thread_id or 0))
            if req_art_prefs_bundle.get("summary_line"):
                req_who = req_art_prefs_bundle.get("display_name") or job.user_name or f"id={job.user_id}"
                pref_note = f"Постоянные предпочтения заказчика ({req_who}): {req_art_prefs_bundle['summary_line']}."
                order_ctx = pref_note + "\n" + order_ctx
            if expected_people_all:
                order_ctx = f"Аватары загружены: {job_avatar_people}. Без аватара: {unresolved_people}.\n" + order_ctx
            if job.ask.get("exact_caption"):
                order_ctx += "\nОтдельную дословную подпись снизу добавит программа. В сцену её не рисуй."
            if edit_mode:
                order_ctx += "\nПроверь кому принадлежит деталь, её положение в кадре и что должно остаться без изменений."
            if use_prompt_master:
                context = self.art_director_context(
                    job.chat_id,
                    allow_nsfw=allow_nsfw,
                    order_text=f"{(job.ask or {}).get('text') or ''}\n{job.raw_request}",
                    no_refs=bool(no_refs),
                    requester_id=job.user_id,
                    requester_preferences=req_prefs,
                    requester_name=str(req_art_prefs_bundle.get("display_name") or job.user_name or ""),
                )
                if concepts_task is not None:
                    (art_canon, recent_styles, art_defaults), creative_ideas = await asyncio.gather(
                        context, concepts_task
                    )
                    concepts_task = None
                else:
                    art_canon, recent_styles, art_defaults = await context
                    creative_ideas = ""
                plan = await self.run_prompt_master(
                    job.full_order, chat, job.user_name, [r["title"] for r in lore_rows],
                    roster_lines=roster_lines, as_sticker=as_sticker, lore_context=pre_lore_ctx,
                    dossier_context=dossier_ctx_list,
                    ref_context=pre_ref_context, ref_notes=ref_notes_clean, edit_mode=edit_mode,
                    ref_images=ref_images, ref_image_labels=ref_labels,
                    order_context=order_ctx, art_canon=art_canon, recent_styles=recent_styles, lessons=art_defaults,
                    creative_ideas=creative_ideas, creative_source=str(creative_meta.get("label") or ""),
                )
            else:
                style_prefix = await self.db.get_setting("art_style_prefix", "")
                defaults = await self._art_defaults(job.chat_id, job.user_id, False)
                p_txt = "\n".join(filter(None, (defaults, direct_prompt or job.raw_request)))
                plan = {"prompt": f"{style_prefix}\n{p_txt}".strip() if style_prefix else p_txt}

            # Pure-AI ref slot drop (P1-14): if Prompt Master decided a conflicting ref (e.g. default female Slavik avatar)
            # must be omitted before image generation, strip it cleanly and remap remaining slot indices!
            raw_drop_slots = plan.get("drop_ref_slots") if isinstance(plan, dict) else None
            if isinstance(raw_drop_slots, list) and raw_drop_slots and not edit_mode:
                drop_slot_set: set[int] = set()
                for ds_v in raw_drop_slots:
                    try:
                        ds_i = int(ds_v)
                        if ds_i > 0:
                            drop_slot_set.add(ds_i)
                    except (TypeError, ValueError):
                        pass
                if drop_slot_set:
                    kept_idxs = [i for i, sl_i in enumerate(slots) if sl_i not in drop_slot_set]
                    ref_images = [ref_images[i] for i in kept_idxs]
                    slots = [slots[i] for i in kept_idxs]
                    ref_labels = [ref_labels[i] for i in kept_idxs]
                    gen_ref_labels = [gen_ref_labels[i] for i in kept_idxs]
                    ref_entries = [e for e in ref_entries if int(e.get("slot") or 0) not in drop_slot_set]
                    job_avatar_people = [str(e["name"]) for e in ref_entries if e.get("kind") == "avatar" and e.get("name")]
                    job.avatars["loaded"] = list(dict.fromkeys(job_avatar_people))

            cropped_slots: list[int] = []
            if not edit_mode and plan.get("crops"):
                for i, (raw, _) in enumerate(ref_images):
                    box = _extract_isolation_crop(plan.get("crops"), slots[i])
                    if box and i < len(ref_entries) and ref_entries[i].get("kind") in ("chat_msg", "vault", "web_url", "file"):
                        try:
                            region = await asyncio.to_thread(art_evidence.crop, raw, box)
                            if region:
                                ref_images[i] = region
                                ref_entries[i]["crop"] = box
                                ref_labels[i] += " (isolated target subject from group reference)"
                                gen_ref_labels[i] += " (isolated target subject from group reference)"
                                cropped_slots.append(slots[i])
                        except Exception:
                            log.info("Invalid reference region, retaining source")
            prompt = str(plan.get("prompt") or direct_prompt or job.raw_request).strip()
            scene_prompt = prompt  # Clean Prompt Master / scene description for provenance memory
            # v38.5: Accumulate edit chain_spec so round-1 requirements survive round-4..5 follow-up edits!
            _chain_spec: list[str] = []
            if edit_mode:
                try:
                    _parent_mids: list[int] = []
                    for _re_e in (ref_entries or []):
                        if isinstance(_re_e, dict) and _re_e.get("kind") == "chat_msg":
                            _pm = int(_re_e.get("msg_id") or 0)
                            if _pm > 0 and _pm not in _parent_mids:
                                _parent_mids.append(_pm)
                    if reply_to_msg_id and int(reply_to_msg_id) not in _parent_mids:
                        _parent_mids.append(int(reply_to_msg_id))
                    for _pm in _parent_mids[:3]:
                        _pgen = await self.db.get_art_generation(job.chat_id, _pm)
                        if _pgen:
                            for _cs_item in (_pgen.get("chain_spec") or []):
                                _cs_clean = str(_cs_item or "").strip()[:220]
                                if _cs_clean and _cs_clean not in _chain_spec:
                                    _chain_spec.append(_cs_clean)
                            if not _chain_spec and str(_pgen.get("raw_request") or "").strip():
                                _chain_spec.append(str(_pgen.get("raw_request")).strip()[:220])
                            break
                except Exception:
                    pass
            _cur_req_spec = re.sub(r"\s+", " ", str((job.ask or {}).get("text") or job.raw_request or "")).strip()[:220]
            if _cur_req_spec and _cur_req_spec not in _chain_spec:
                _chain_spec.append(_cur_req_spec)
            job.chain_spec = _chain_spec[-8:]
            plan_checklist = [str(x) for x in (plan.get("checklist") or []) if str(x).strip()][:20]
            if edit_mode and len(job.chain_spec) > 1:
                for _prev_req in job.chain_spec[:-1][-3:]:
                    _tag_req = f"Сохранено требование серии правок: {_prev_req[:160]}"
                    if _tag_req not in plan_checklist:
                        plan_checklist.append(_tag_req)
            if job_avatar_people:
                plan_checklist = [
                    "На картинке есть и узнаётся КАЖДЫЙ человек с аватарок, по своей аватарке, а не заменён другим персонажем "
                    "(в комиксе — в панелях, где он реально действует по сюжету, не клонируя статистом в каждый кадр): "
                    + ", ".join(job_avatar_people)
                ] + plan_checklist[:19]

            # Build clean English-first generator prompt with unambiguous ACTUAL attachment indices (Image #1..K)
            # even when a middle requested slot failed to download!
            gen_ref_indexed: list[str] = []
            slot_to_phys: dict[int, int] = {}
            for phys_i, (orig_slot, raw_lbl) in enumerate(zip(slots, gen_ref_labels), 1):
                slot_to_phys[orig_slot] = phys_i
                if orig_slot != phys_i:
                    lbl_fixed = re.sub(r"^(?:Reference image|Image)\s*#\d+", f"Image #{phys_i} (requested slot #{orig_slot})", raw_lbl)
                else:
                    lbl_fixed = raw_lbl
                gen_ref_indexed.append(lbl_fixed)
            in_place_ref_labels = list(gen_ref_indexed)
            if gaps or any(orig != phys for orig, phys in slot_to_phys.items()):
                prompt = _remap_prompt_ref_slots(prompt, slot_to_phys)
                in_place_scene_prompt = _remap_prompt_ref_slots(scene_prompt, slot_to_phys)
            else:
                in_place_scene_prompt = scene_prompt
            if gaps_en:
                gen_ref_indexed.append(gaps_en)
            if gen_ref_indexed:
                _map_hdr = (
                    "REFERENCE INDEX (EDIT MODE — Image #1 is the base image to edit cleanly):"
                    if edit_mode
                    else "REFERENCE INDEX (NEW SCENE — attached images are numbered sequentially Image #1..N as listed below):"
                )
                _extra_dir = (
                    f"\nAdditional ref directives: {ref_notes_clean}"
                    if (ref_notes_clean and not use_prompt_master)
                    else ""
                )
                _crop_phys = [slot_to_phys.get(s, s) for s in cropped_slots]
                _crop_note = (
                    f"\nNote: Image(s) {', '.join(f'#{p}' for p in _crop_phys)} were isolated cleanly from group photos."
                    if _crop_phys else ""
                )
                prompt = f"{prompt}\n\n{_map_hdr}\n" + "\n".join(gen_ref_indexed) + _extra_dir + _crop_note

            # v4.9: Pure agency — NEVER silently inject unrequested chat gallery or web images behind the agent's back!
            # The agent itself searches, inspects, and selects explicit ref_msg_ids / ref_media_ids / ref_urls / participant_names.

            job.refs_count = len(ref_images)
            job.refs_planned = list(ref_sources[:16])
            img_model = await self._image_model_for(job, chat)
            job.model = img_model
            eff_aspect_ratio = "1:1" if as_sticker else str(aspect_ratio or plan.get("aspect_ratio") or ("auto" if edit_mode else "1:1")).strip()

            if job.pause_gate:
                await job.pause_gate.wait()
            if job.pending_clarifications:
                _pre_clars = list(job.pending_clarifications)
                prompt = f"{prompt}\n\nUSER MID-FLIGHT CLARIFICATIONS (incorporate cleanly): " + " | ".join(_pre_clars)
                scene_prompt = f"{scene_prompt}\nMid-flight clarifications: " + " | ".join(_pre_clars)
                in_place_scene_prompt = f"{in_place_scene_prompt}\nMid-flight clarifications: " + " | ".join(_pre_clars)
                job.applied_clarifications_count = len(_pre_clars)
            job.stage_generation_started = True
            flight.record("art.plan", dict(plan=plan, refs=ref_entries, labels=ref_labels, gen_labels=gen_ref_indexed, prompt=prompt,
                          aspect_ratio=eff_aspect_ratio, creative_source=creative_meta, hashes=[flight.digest(r[0]) for r in ref_images]), job=job.job_id)
            gen_meta: dict[str, Any] = {}
            eff_complexity = _resolve_generation_complexity(
                edit_mode=bool(edit_mode), as_sticker=bool(as_sticker),
                ref_images=ref_images, raw_request=job.full_order, prompt=prompt, cast=plan.get("cast"),
            )
            img_bytes, mime = await _call_generate_image(
                self.llm, prompt, ref_images=ref_images, model=img_model,
                allow_nsfw=allow_nsfw, aspect_ratio=eff_aspect_ratio,
                edit_mode=bool(edit_mode), transparent_bg=bool(as_sticker),
                complexity=eff_complexity, meta_out=gen_meta,
            )
            if gen_meta.get("actual_model"):
                img_model = str(gen_meta["actual_model"])
                job.model = img_model
            if gen_meta.get("degraded_no_refs"):
                log.warning("Art job %s degraded to text-only generation (refs not passed to model %s)", job.job_id, img_model)
                ref_entries = []
                ref_sources = ["⚠️ модели с рефами не ответили — отрисовано без исходных картинок"]
                job.refs_count = 0
            await art_evidence.variant(job, img_bytes, "first")

            # 4b. Helper to execute any LATE clarifications that arrived AFTER `generate_image()` started (#2112)
            # so mid-render (and mid-QA) edits are genuinely applied before delivery and preserved across QA repair!
            async def _drain_late_clarifications() -> None:
                nonlocal img_bytes, mime, prompt, scene_prompt, in_place_scene_prompt, plan_checklist
                if len(job.pending_clarifications) <= job.applied_clarifications_count:
                    return
                _late_clars = list(job.pending_clarifications[job.applied_clarifications_count:])
                job.applied_clarifications_count = len(job.pending_clarifications)
                job.status = "clarification_edit"
                _late_text = " | ".join(_late_clars)
                job.raw_request = f"{job.raw_request}\nПозднее уточнение: {_late_text}"
                prompt = f"{prompt}\n\nLATE USER CLARIFICATIONS (must be present): {_late_text}"
                scene_prompt = f"{scene_prompt}\nLate clarification applied: {_late_text}"
                in_place_scene_prompt = f"{in_place_scene_prompt}\nLate clarification applied: {_late_text}"
                plan_checklist = list(plan_checklist) + [f"Учтено позднее уточнение: {c_i[:160]}" for c_i in _late_clars[:3]]
                _late_edit_prompt = (
                    "EDIT MODE — Reference image #1 is the freshly rendered base image. Preserve its characters, composition, "
                    "and details, and apply ONLY these late user clarifications cleanly:\n"
                    f"{_late_text}\n\nCurrent order: {job.full_order}"
                )
                try:
                    _late_refs = [(img_bytes, mime)] + list(ref_images[:5])
                    img_bytes, mime = await _call_generate_image(
                        self.llm, _late_edit_prompt, ref_images=_late_refs, model=img_model,
                        allow_nsfw=allow_nsfw, aspect_ratio="auto", edit_mode=True,
                        transparent_bg=bool(as_sticker), complexity="medium",
                    )
                    job.late_edit_applied = True
                    job.rendered_revision = max(job.rendered_revision + 1, job.requested_revision)
                    job.touch("clarification_edit")
                    if getattr(self, "ops", None) is not None:
                        self.ops.update(job.job_id, status="clarification_edit", rendered_revision=job.rendered_revision)
                    job.qa_status = "skipped"
                    job.qa_verdict = "Изменено после проверки, новая версия не проверена"
                    await art_evidence.variant(job, img_bytes, "clarified")
                except Exception as le_err:
                    raise RuntimeError(f"Не применено уточнение: {type(le_err).__name__}") from le_err

            job.rendered_revision = max(1, job.rendered_revision + 1)
            job.touch("running")
            if getattr(self, "ops", None) is not None:
                self.ops.update(job.job_id, status="running", rendered_revision=job.rendered_revision)
            await _drain_late_clarifications()

            # Compute objective pixel_diff_pct for edit_mode (pure factual telemetry for Slavik's review!)
            _edit_pixel_diff_pct: Optional[float] = None
            if edit_mode and ref_images:
                try:
                    _, _, _chg_r0 = await asyncio.to_thread(_check_noop_edit_diff, img_bytes, ref_images[0][0])
                    _edit_pixel_diff_pct = round(float(_chg_r0) * 100.0, 2)
                except Exception:
                    _edit_pixel_diff_pct = None

            # 5. Optional visual self-check: it only reports, what to do about a remark is Slavik's call
            slavik_words = ""
            qa_on = (await self.db.get_setting("visual_qa_enabled", "1")) == "1"
            if qa_on:
                vis_model = await resolve_art_director_model(self.db, chat, self.settings, include_chat_override=False)
                _qa_kw = {
                    "readback": [],
                    "raw_request": job.full_order, "checklist": plan_checklist,
                    "ref_images": ref_images, "ref_labels": ref_labels, "ref_slots": slots, "ref_notes": ref_notes_clean,
                    "edit_mode": bool(edit_mode),
                    "expected_people": expected_people_all, "unverified_people": unresolved_people,
                    "order_context": order_ctx, "intent": str(plan.get("intent") or ""),
                    "is_sticker": bool(as_sticker),
                }
                ok, hint = await self.visual_qa_check(img_bytes, mime, scene_prompt, vis_model, allow_nsfw, **_qa_kw)
                job.qa_revision = job.rendered_revision
                job.touch()
                if getattr(self, "ops", None) is not None:
                    self.ops.update(job.job_id, qa_revision=job.qa_revision)
                flight.record("art.qa", dict(hint=hint), job=job.job_id, ok=None if hint == "qa_skipped" else ok)
                if ok and hint == "qa_skipped":
                    job.qa_status = "skipped"
                    job.qa_verdict = "пропущена (ошибка проверки)"
                    emit_event(
                        "art_qa_skipped",
                        chat_id=job.chat_id,
                        user_id=job.user_id,
                        msg_id=int(reply_to_msg_id or 0),
                        turn_id=job.origin_turn_id or f"art-{job.job_id}",
                        ok=False,
                        echo_info=False,
                        data={"job_id": job.job_id, "model": img_model, "edit_mode": bool(edit_mode)},
                    )
                elif ok and hint:
                    job.qa_status = "passed_with_notes"
                    job.qa_verdict = f"OK (замечания: {hint[:220]})"
                elif ok:
                    job.qa_status = "passed"
                    job.qa_verdict = "OK"
                else:
                    job.qa_status = "failed"
                    job.qa_verdict = f"НАЙДЕНО: {hint[:300]}"
                if not ok and hint and hint != "qa_skipped":
                    from .art_review import ArtCall, ask_slavik_about_art

                    ref_thumbs: list[tuple[str, dict[str, Any]]] = []
                    for idx_rt, (rb_t, rm_t) in enumerate(ref_images[:6]):
                        lbl_t = ref_labels[idx_rt][:180] if idx_rt < len(ref_labels) else f"Ref #{idx_rt + 1}"
                        ref_thumbs.append((lbl_t, await asyncio.to_thread(_vision_part, rb_t, rm_t, 512, 82)))

                    async def _slavik_decides(remark: str, *, redone: bool, original=None, pix_diff: Optional[float] = None):
                        decision = await ask_slavik_about_art(
                            db=self.db, llm=self.llm, settings=self.settings, chat=chat, author=job.user_name,
                            order=(job.ask or {}).get("text") or job.raw_request, full_order=job.full_order, remark=remark,
                            image_part=await asyncio.to_thread(_vision_part, img_bytes, mime, 1280, 88),
                            original_part=original, ref_parts=ref_thumbs,
                            can_redo=not redone, can_say=not as_sticker, redone=redone, edit_mode=bool(edit_mode), thread_id=int(thread_id or 0),
                            pixel_diff_pct=pix_diff, chain_spec=job.chain_spec,
                        )

                        if not decision.available:
                            job.qa_verdict += f" Решение недоступно: {decision.error}"
                            # Constitutional rule: when reviewer AI is unavailable, NEVER override Slavik's voice with hardcoded
                            # Russian boilerplate or regex-triggered redraws — deliver the already-ready picture cleanly as-is!
                            log.warning(
                                "Art review unavailable (%s) for ready image in job %s — delivering generated image instead of failing.",
                                decision.error,
                                job.job_id,
                            )
                            job.qa_verdict += " (ревьюер недоступен — отправлен готовый результат)"
                            return ArtCall(available=True, redo=False, say="")
                        return decision

                    call = await _slavik_decides(hint, redone=False, pix_diff=_edit_pixel_diff_pct)
                    if call.redo:
                        original = (img_bytes, mime)
                        original_readback = list(_qa_kw["readback"])
                        job.touch("qa_repair")
                        if getattr(self, "ops", None) is not None:
                            self.ops.update(job.job_id, status="qa_repair")
                        _rmode_chosen = str(getattr(call, "repair_mode", "in_place") or "in_place")
                        use_crop = (_rmode_chosen == "crop" and getattr(call, "crop_box", None) is not None)
                        use_in_place = (_rmode_chosen == "in_place" and not as_sticker)
                        used_repair_model = "crop_box" if use_crop else img_model
                        try:
                            if use_crop:
                                img_bytes, mime = await asyncio.to_thread(_apply_exact_crop_box, original[0], call.crop_box)
                                repair_refs = ref_images
                                repair_prm = prompt
                            elif use_in_place:
                                repair_model = await self._repair_model_for(
                                    use_in_place=True, as_sticker=bool(as_sticker), fallback_model=img_model, allow_nsfw=allow_nsfw
                                )
                                used_repair_model = repair_model
                                if repair_model.startswith("muse/"):
                                    muse_refs = [(original[0], original[1])] + list(ref_images[: max(0, MUSE_IMAGE_MAX_REFS - 1)])
                                    muse_prm = _build_muse_repair_prompt(
                                        in_place_scene_prompt, call.fix, ref_labels=in_place_ref_labels
                                    )
                                    muse_ar = await asyncio.to_thread(_infer_aspect_ratio_from_bytes, original[0])
                                    try:
                                        cand_bytes, cand_mime = await _call_generate_image(
                                            self.llm, muse_prm, ref_images=muse_refs, model=repair_model,
                                            allow_nsfw=allow_nsfw, aspect_ratio=muse_ar, edit_mode=True,
                                            transparent_bg=False, complexity="medium",
                                        )
                                        is_noop_m, md_m, chg_m = await asyncio.to_thread(
                                            _check_noop_edit_diff, cand_bytes, original[0]
                                        )
                                        if is_noop_m:
                                            raise RuntimeError(f"Muse Image 2 NOOP_EDIT (mean_diff={md_m:.2f}, chg={chg_m:.4f})")
                                        img_bytes, mime = cand_bytes, cand_mime
                                        repair_refs = muse_refs
                                        repair_prm = muse_prm
                                    except Exception as muse_err:
                                        log.warning(
                                            "Muse Image 2 repair failed (%s), falling back to %s",
                                            muse_err,
                                            img_model,
                                        )
                                        used_repair_model = img_model
                                        repair_refs = [(original[0], original[1])] + list(ref_images[:5])
                                        repair_prm = _build_qa_repair_prompt(
                                            in_place_scene_prompt, call.fix, edit_mode=True, in_place=True, ref_labels=in_place_ref_labels
                                        )
                                        img_bytes, mime = await _call_generate_image(
                                            self.llm, repair_prm, ref_images=repair_refs, model=img_model,
                                            allow_nsfw=allow_nsfw, aspect_ratio="auto", edit_mode=True,
                                            transparent_bg=False, complexity="medium",
                                        )
                                else:
                                    repair_refs = [(original[0], original[1])] + list(ref_images[:5])
                                    repair_prm = _build_qa_repair_prompt(
                                        in_place_scene_prompt, call.fix, edit_mode=True, in_place=True, ref_labels=in_place_ref_labels
                                    )
                                    img_bytes, mime = await _call_generate_image(
                                        self.llm, repair_prm, ref_images=repair_refs, model=repair_model,
                                        allow_nsfw=allow_nsfw, aspect_ratio="auto", edit_mode=True,
                                        transparent_bg=False, complexity="medium",
                                    )
                            else:
                                repair_prm = _build_qa_repair_prompt(prompt, call.fix, edit_mode=bool(edit_mode))
                                img_bytes, mime = await _call_generate_image(
                                    self.llm, repair_prm, ref_images=ref_images, model=img_model,
                                    allow_nsfw=allow_nsfw, aspect_ratio=eff_aspect_ratio,
                                    edit_mode=bool(edit_mode), transparent_bg=bool(as_sticker),
                                    complexity=_resolve_generation_complexity(
                                        edit_mode=bool(edit_mode), as_sticker=bool(as_sticker),
                                        ref_images=ref_images, raw_request=job.full_order,
                                        prompt=repair_prm, cast=plan.get("cast"),
                                    ),
                                )
                        except Exception as re_err:
                            log.warning("Redraw asked by Slavik failed, the first picture stays: %s", re_err)
                            job.qa_verdict = f"НАЙДЕНО, переделать не получилось: {hint[:300]}"
                            call = await _slavik_decides(f"{hint} (переделать не получилось, картинка прежняя)", redone=True)
                        else:
                            if use_in_place:
                                remapped_labels = [
                                    "Reference image #1 (current draft render to repair in-place — keep unaffected characters, composition, framing, lighting, and style intact)"
                                ]
                                for idx_r, lbl in enumerate(ref_labels[: max(0, len(repair_refs) - 1)], 2):
                                    short_l = re.sub(r"^Reference image #\d+\s*", "", str(lbl)).strip()
                                    remapped_labels.append(
                                        f"Reference image #{idx_r} {short_l}".strip() if short_l else f"Reference image #{idx_r}"
                                    )
                                qa2_kw = dict(_qa_kw)
                                qa2_kw["edit_mode"] = True
                                qa2_kw["ref_images"] = repair_refs
                                qa2_kw["ref_labels"] = remapped_labels
                                qa2_kw["ref_slots"] = list(range(1, len(repair_refs) + 1))
                                ok2, hint2 = await self.visual_qa_check(
                                    img_bytes, mime, repair_prm, vis_model, allow_nsfw, **qa2_kw
                                )
                                # If cheap Muse Image 2 returned an image that still failed Visual QA #2,
                                # escalate ONCE to the main image model (e.g. gpt-image-2.6) against the clean original!
                                if (
                                    (not ok2)
                                    and hint2 != "qa_skipped"
                                    and used_repair_model.startswith("muse/")
                                    and used_repair_model != img_model
                                ):
                                    log.warning(
                                        "Muse Image 2 repair failed 2nd Visual QA (%s), escalating to %s",
                                        (hint2 or "")[:160],
                                        img_model,
                                    )
                                    await art_evidence.variant(
                                        job, img_bytes, "repair_muse_failed", hint=hint2,
                                        repair_mode="in_place", repair_model=used_repair_model, verified=False,
                                    )
                                    try:
                                        fb_refs = [(original[0], original[1])] + list(ref_images[:5])
                                        fb_prm = _build_qa_repair_prompt(
                                            in_place_scene_prompt, call.fix, edit_mode=True, in_place=True,
                                            ref_labels=in_place_ref_labels,
                                        )
                                        fb_bytes, fb_mime = await _call_generate_image(
                                            self.llm, fb_prm, ref_images=fb_refs, model=img_model,
                                            allow_nsfw=allow_nsfw, aspect_ratio="auto", edit_mode=True,
                                            transparent_bg=False, complexity="medium",
                                        )
                                        fb_labels = [remapped_labels[0]]
                                        for idx_r, lbl in enumerate(ref_labels[: max(0, len(fb_refs) - 1)], 2):
                                            short_l = re.sub(r"^Reference image #\d+\s*", "", str(lbl)).strip()
                                            fb_labels.append(
                                                f"Reference image #{idx_r} {short_l}".strip() if short_l else f"Reference image #{idx_r}"
                                            )
                                        qa_fb_kw = dict(_qa_kw)
                                        qa_fb_kw["edit_mode"] = True
                                        qa_fb_kw["ref_images"] = fb_refs
                                        qa_fb_kw["ref_labels"] = fb_labels
                                        qa_fb_kw["ref_slots"] = list(range(1, len(fb_refs) + 1))
                                        ok_fb, hint_fb = await self.visual_qa_check(
                                            fb_bytes, fb_mime, fb_prm, vis_model, allow_nsfw, **qa_fb_kw
                                        )
                                        img_bytes, mime = fb_bytes, fb_mime
                                        ok2, hint2 = ok_fb, hint_fb
                                        used_repair_model = img_model
                                    except Exception as fb_err:
                                        log.warning("Fallback repair on %s after Muse QA#2 fail also failed: %s", img_model, fb_err)
                            else:
                                ok2, hint2 = await self.visual_qa_check(
                                    img_bytes, mime, scene_prompt, vis_model, allow_nsfw, **_qa_kw
                                )
                            await art_evidence.variant(job, img_bytes, "repair", hint=hint2,
                                repair_mode=("in_place" if use_in_place else "redraw"),
                                repair_model=used_repair_model,
                                verified=None if hint2 == "qa_skipped" else ok2)
                            rep_tag = f" [{used_repair_model}]" if used_repair_model != img_model else ""
                            if ok2 and hint2 != "qa_skipped":
                                job.qa_status = "passed_with_notes" if hint2 else "passed"
                                job.qa_verdict = (
                                    f"ПЕРЕДЕЛАНО{rep_tag}, замечания: {hint2[:240]}"
                                    if hint2
                                    else f"ПЕРЕДЕЛАНО{rep_tag}, теперь OK. Было: {hint[:240]}"
                                )
                                if hint2:
                                    call = await _slavik_decides(hint2, redone=True)
                            else:
                                job.qa_status = "skipped" if hint2 == "qa_skipped" else "failed"
                                remaining = hint2 if hint2 and hint2 != "qa_skipped" else "повторная проверка недоступна"
                                job.qa_verdict = f"ПЕРЕДЕЛАНО{rep_tag}, осталось: {remaining[:300]}"
                                comparison = (f"Переделанный вариант: {remaining.partition('|| FIX:')[0][:325]}\n"
                                              f"Первый вариант: {hint.partition('|| FIX:')[0][:325]}")
                                call = await _slavik_decides(comparison, redone=True,
                                    original=await asyncio.to_thread(_vision_part, *original))
                                if getattr(call, "original", False):
                                    img_bytes, mime = original
                                    _qa_kw["readback"] = original_readback
                                    job.qa_status = "passed_with_notes" if ok else "failed"
                                    job.qa_verdict = f"Выбран первый вариант. Замечания: {hint[:300]}"
                        job.status = "running"
                    slavik_words = call.say

            if job.pause_gate:
                await job.pause_gate.wait()
            # Catch any clarification that arrived during Visual QA / repair right before final delivery
            # v38.5 (#9497 fix): ALWAYS re-run Visual QA on the newly clarified revision when qa_on=True
            # so a late revision never ships unchecked!
            while len(job.pending_clarifications) > job.applied_clarifications_count:
                await _drain_late_clarifications()
                if job.qa_status == "skipped":
                    slavik_words = ""
                    if qa_on:
                        _qa_kw["readback"].clear()
            if qa_on and job.rendered_revision > job.qa_revision:
                _qa_kw["raw_request"] = job.full_order
                _qa_kw["checklist"] = plan_checklist
                _qa_kw["readback"] = []
                ok_l, hint_l = await self.visual_qa_check(img_bytes, mime, scene_prompt, vis_model, allow_nsfw, **_qa_kw)
                job.qa_revision = job.rendered_revision
                job.touch()
                if getattr(self, "ops", None) is not None:
                    self.ops.update(job.job_id, qa_revision=job.qa_revision)
                flight.record("art.qa", dict(hint=hint_l, late_clarification=True), job=job.job_id,
                              artifact=flight.digest(img_bytes), ok=None if hint_l == "qa_skipped" else ok_l)
                if hint_l == "qa_skipped":
                    job.qa_status = "skipped"
                    job.qa_verdict = "пропущена после позднего уточнения (ошибка проверки)"
                elif ok_l and hint_l:
                    job.qa_status = "passed_with_notes"
                    job.qa_verdict = f"OK (после уточнения, замечания: {hint_l[:200]})"
                elif ok_l:
                    job.qa_status = "passed"
                    job.qa_verdict = "OK"
                else:
                    job.qa_status = "failed"
                    job.qa_verdict = f"После уточнения найдено: {hint_l[:260]}"
            caption = job.ask.get("exact_caption")
            if caption and not (qa_on and _has_caption(caption, _qa_kw["readback"])):
                try:
                    img_bytes = await asyncio.to_thread(art_evidence.caption_strip, img_bytes, caption)
                    mime = "image/png"
                    await art_evidence.variant(job, img_bytes, "captioned", exact_caption=caption)
                    if qa_on:
                        _qa_kw["raw_request"] = job.full_order + f"\nВнизу подпись ровно один раз: {caption}"
                        _qa_kw["order_context"] = order_ctx.replace("Отдельную дословную подпись снизу добавит программа. В сцену её не рисуй.", "")
                        ok, hint = await self.visual_qa_check(img_bytes, mime, scene_prompt, vis_model, allow_nsfw, **_qa_kw)
                        if hint != "qa_skipped" and not _has_caption(caption, _qa_kw["readback"]):
                            ok, hint = False, "Подпись не подтверждена. " + (hint or "")
                        job.qa_status = "skipped" if hint == "qa_skipped" else "failed" if not ok else "passed_with_notes" if hint else "passed"
                        job.qa_verdict = hint or job.qa_status
                        flight.record("art.qa", dict(hint=hint, final=True), job=job.job_id,
                                      artifact=flight.digest(img_bytes), ok=None if hint == "qa_skipped" else ok)
                except (ValueError, OSError) as cap_err:
                    # The picture is ready and paid for: the requested words go as the message text instead.
                    log.warning("Art job %s caption strip failed: %s", job.job_id, cap_err)
                    slavik_words = "\n\n".join(filter(None, [caption, slavik_words]))
                    job.qa_verdict = f"{job.qa_verdict} Подпись ушла текстом под артом: {cap_err}".strip()
            if job.pause_gate:
                await job.pause_gate.wait()
            if job.status == "cancelled":
                raise asyncio.CancelledError
            if render_service:
                if as_sticker and chat.get("allow_stickers", 1):
                    img_bytes = await asyncio.to_thread(convert_image_to_sticker_webp, img_bytes, outline=True)
                    mime = "image/webp"
                job.artifact = await render_service.save(img_bytes, mime, job_id=job.job_id,
                                                         source_refs=ref_sources if job.refs_count else [])
                job.touch("done")
                job.finished_at = time.time()
                if getattr(self, "ops", None) is not None:
                    self.ops.update(job.job_id, status="done", stage="staged_in_project")
                flight.record("art.staged", job=job.job_id, artifact=job.artifact["sha256"], ok=True)
                return
            job.touch("delivering")
            if getattr(self, "ops", None) is not None:
                self.ops.update(job.job_id, status="delivering")
            await self._sync_pending_art_jobs(timeout=2.0)
            flight.record("art.selected",dict(qa=job.qa_verdict, caption=caption, ref_notes=ref_notes_clean),job=job.job_id,artifact=flight.digest(img_bytes))


            if as_sticker and chat.get("allow_stickers", 1):
                st_webp = await asyncio.to_thread(convert_image_to_sticker_webp, img_bytes, outline=True)
                pack_doc = None
                if self.sticker_pack is not None and not allow_nsfw:
                    try:
                        pres = await self.sticker_pack.add_sticker(
                            client, st_webp, emoji=(sticker_emoji or "😎"), description=job.raw_request[:180], convert_die_cut=False
                        )
                        pack_doc = pres.get("input_doc")
                    except Exception as pe:
                        log.warning("Auto-add generated sticker to Slavik pack failed (sending standalone webp): %s", pe)
                if pack_doc is not None:
                    sent_id = await self.sender.send_file_safe(
                        client, job.chat_id, pack_doc, reply_to=reply_to_msg_id, thread_id=thread_id, action="typing",
                    )
                else:
                    bio = io.BytesIO(st_webp)
                    bio.name = f"slavik_sticker_{job.job_id}.webp"
                    attrs = [
                        DocumentAttributeSticker(alt=(sticker_emoji or "😎")[:4], stickerset=InputStickerSetEmpty()),
                        DocumentAttributeFilename(file_name="sticker.webp"),
                    ]
                    sent_id = await self.sender.send_file_safe(
                        client, job.chat_id, bio, reply_to=reply_to_msg_id, thread_id=thread_id, action="typing", attributes=attrs,
                    )
                refs_str = ", ".join(ref_sources[:16]) if ref_sources else "без рефов"
                mtype_saved = "sticker"
                _notes_part = f" | директивы=«{ref_notes_clean[:200]}»" if ref_notes_clean else ""
                _qa_part = f" [самопроверка: {job.qa_verdict[:180]}]" if job.qa_verdict else ""
                mdesc_saved = (
                    f"Сгенерированный стикер [рефы: {refs_str}]{_qa_part}{_notes_part}: "
                    f"запрос=«{job.raw_request[:650]}» | итоговый промпт=«{scene_prompt[:750]}»"
                )
            else:
                ext = "png" if "png" in mime else "jpg"
                bio = io.BytesIO(img_bytes)
                bio.name = f"slavik_art_{job.job_id}.{ext}"
                from .tool_domains.batch_helpers import format_art_refs_caption
                art_allow_links = bool(chat.get("allow_tg_links", 1))
                caption_ref_entries = self._filter_used_ref_entries(
                    ref_entries, scene_prompt=scene_prompt, ref_notes=ref_notes_clean
                )
                art_caption = format_art_refs_caption(
                    caption_ref_entries,
                    chat_id=job.chat_id,
                    chat_username=str(chat.get("username") or ""),
                    allow_tg_links=art_allow_links,
                    as_html=False,
                )
                if slavik_words:
                    # His own line about the picture goes above the references
                    base_cap = (art_caption or "").rstrip()
                    room = max(0, 1000 - len(slavik_words) - (2 if base_cap else 0))
                    if len(base_cap) > room:
                        base_cap = base_cap[: max(0, room - 1)].rstrip() + "…" if room > 1 else ""
                    art_caption = (f"{slavik_words}\n\n{base_cap}" if base_cap else slavik_words).strip()[:1000]
                if album is not None and album_slot >= 0:
                    # Part of this turn's album: wait until every picture of the turn is ready, go out together.
                    sent_id, album_note = await album.fulfil(album_slot, img_bytes, name=bio.name, caption=art_caption or "")
                else:
                    sent_id = await self.sender.send_file_safe(
                        client,
                        job.chat_id,
                        bio,
                        caption=art_caption,
                        reply_to=reply_to_msg_id, thread_id=thread_id,
                        action="photo",
                        allow_tg_links=art_allow_links,
                    )
                refs_str = ", ".join(ref_sources[:16]) if ref_sources else "без рефов"
                mtype_saved = "photo"
                _notes_part = f" | директивы=«{ref_notes_clean[:200]}»" if ref_notes_clean else ""
                _album_part = f" [{album_note}]" if album_note else ""
                _qa_part = f" [самопроверка: {job.qa_verdict[:180]}]" if job.qa_verdict else ""
                mdesc_saved = (
                    f"Сгенерированный арт{_album_part} [рефы: {refs_str}]{_qa_part}{_notes_part}: "
                    f"запрос=«{job.raw_request[:650]}» | итоговый промпт=«{scene_prompt[:1200]}»"
                )
            if not sent_id:
                raise RuntimeError("Telegram не вернул ID отправленного арта")
            job.delivered = True
            job.receipt_ids = [int(sent_id)]
            # v32.0: Save native-format raw bytes in bounded local cache so follow-up edits avoid Telegram JPEG compression drift!
            if not as_sticker:
                try:
                    await asyncio.to_thread(self._save_art_original_sync, job.chat_id, int(sent_id), img_bytes, mime)
                except Exception as _oc_e:
                    log.debug("save_art_original skipped for %s: %s", job.job_id, _oc_e)
            from .turn_context import Target, audit_receipts
            receipt = await audit_receipts(client, job.chat_id, [int(sent_id)],
                                           Target(int(thread_id or 0), reply_to_msg_id or None))
            if sent_id:
                job.delivered_revision = job.rendered_revision
                if getattr(self, "ops", None) is not None:
                    self.ops.update(
                        job.job_id,
                        status="done",
                        delivered_revision=job.delivered_revision,
                        delivered_msg_ids=[int(sent_id)],
                    )
                try:
                    # Compute parent_art_msg_id strictly from the FINAL actually-used refs (after fair-slot trim,
                    # drop_ref_slots, and degraded_no_refs), restricted to same-chat art_generations!
                    eff_parent_art_mid = 0
                    if ref_entries:
                        slot1_entry = next(
                            (e for e in ref_entries if isinstance(e, dict) and int(e.get("slot") or 0) == 1),
                            ref_entries[0] if isinstance(ref_entries[0], dict) else None,
                        )
                        if isinstance(slot1_entry, dict):
                            s1_kind = str(slot1_entry.get("kind") or "")
                            s1_cid = int(slot1_entry.get("chat_id") or job.chat_id)
                            cand_pmid = 0
                            if s1_cid == int(job.chat_id):
                                if s1_kind == "chat_msg":
                                    cand_pmid = int(slot1_entry.get("msg_id") or 0)
                                elif s1_kind == "vault":
                                    cand_pmid = int(slot1_entry.get("source_msg_id") or 0)
                            if cand_pmid > 0 and (edit_mode or s1_kind in ("chat_msg", "vault")):
                                try:
                                    if await self.db.get_art_generation(job.chat_id, cand_pmid):
                                        eff_parent_art_mid = cand_pmid
                                except Exception:
                                    pass
                    await self.db.save_art_generation(
                        chat_id=job.chat_id,
                        msg_id=int(sent_id),
                        job_id=job.job_id,
                        kind=mtype_saved,
                        model=img_model,
                        edit_mode=bool(edit_mode),
                        raw_request=job.raw_request,
                        scene_prompt=scene_prompt,
                        ref_notes=ref_notes_clean,
                        refs=ref_entries,
                        participants=all_pnames,
                        qa_verdict=job.qa_verdict or "off",
                        source_msg_id=int((job.ask or {}).get("msg_id") or reply_to_msg_id or 0),
                        parent_art_msg_id=eff_parent_art_mid,
                        chain_spec=job.chain_spec,
                        created_at_origin=float(job.created_at or 0.0),
                        plan={
                            "intent": plan.get("intent") or "", "idea": plan.get("idea") or "",
                            "style": plan.get("style") or "",
                            "ask": (job.ask or {}).get("text") or "", "ask_author": (job.ask or {}).get("author") or "",
                            "ask_msg_id": str(int((job.ask or {}).get("msg_id") or 0) or ""),
                        },
                    )
                    from .memory_engine.visual_memory import record_sent_media
                    await record_sent_media(
                        self.db,
                        chat_id=int(job.chat_id),
                        msg_id=int(sent_id),
                        media_source="art_gen",
                        media_key=f"art:{int(job.chat_id)}:{int(sent_id)}",
                    )
                except Exception as ag_err:
                    log.debug("save_art_generation skipped: %s", ag_err)
                if self.quotas is not None:
                    try:
                        await self.quotas.record_extra_outgoing(job.chat_id, delta_msg=1)
                    except Exception:
                        pass
                try:
                    me = await client.get_me()
                    await self.db.save_message(
                        chat_id=job.chat_id,
                        msg_id=int(sent_id),
                        sender_id=me.id if me else 0,
                        sender_name=self.settings.bot_name,
                        sender_username=(getattr(me, "username", "") or "") if me else "",
                        reply_to_msg_id=reply_to_msg_id,
                        text=slavik_words,
                        media_type=mtype_saved,
                        media_desc=mdesc_saved,
                        is_bot=True,
                        max_keep=self.settings.max_stored_msgs_per_chat,
                        thread_id=int(thread_id or 0),
                    )
                    if self.vec_mem is not None:
                        await self.vec_mem.index_single_message(
                            chat_id=job.chat_id,
                            msg_id=int(sent_id),
                            author=self.settings.bot_name,
                            text=slavik_words,
                            media_desc=mdesc_saved,
                            thread_id=int(thread_id or 0),
                        )
                except Exception:
                    pass
                try:
                    await self.db.save_turn_trace(
                        chat_id=job.chat_id,
                        user_id=job.user_id,
                        trigger_msg_id=int(reply_to_msg_id or 0),
                        model=img_model,
                        steps=[{
                            "step": 1,
                            "tool": "art_delivered",
                            "receipt": receipt,
                            "args": f"msg=#{sent_id} refs=[{refs_str[:220]}]",
                            "out": f"самопроверка: {job.qa_verdict or 'off'} | запрос: {job.raw_request[:480]} | сцена: {scene_prompt[:1600]}",
                            "ms": int((time.monotonic() - t0) * 1000),
                            "ok": True,
                            "out_len": len(scene_prompt),
                        }],
                        prompt_tokens=0,
                        cached_tokens=0,
                        completion_tokens=0,
                        total_ms=int((time.monotonic() - t0) * 1000),
                        turn_id="art-"+job.job_id,sent_msg_ids=[int(sent_id)],
                        operation_id=job.job_id, delivery_kind="art", delivery_group_id=job.job_id,
                        source_msg_id=int((job.ask or {}).get("msg_id") or reply_to_msg_id or 0),
                        delivery_revision=job.delivered_revision or 1,
                        trigger_kind="art_bg",
                        bot_version=get_bot_version(),
                    )
                except Exception as tr_err:
                    log.warning("save_turn_trace(art_delivered) failed: %s", tr_err)
                flight.record("art.delivered",dict(sent_id=sent_id,thread=thread_id),job=job.job_id,
                              artifact=flight.digest(img_bytes),ok=True,ms=int((time.monotonic()-t0)*1000))
                # Auto-archive generated art/sticker into THIS chat's isolated visual gallery (SFW only)
                if not allow_nsfw:
                    g_bytes = st_webp if (as_sticker and chat.get("allow_stickers", 1)) else img_bytes
                    g_mime = "image/webp" if (as_sticker and chat.get("allow_stickers", 1)) else mime
                    g_tags = ", ".join(filter(None, [mtype_saved, *all_pnames[:4]]))
                    await self._archive_generated_to_chat_gallery(
                        job.chat_id, job.user_id, int(sent_id), g_bytes, g_mime,
                        title=job.raw_request[:120], tags=g_tags, desc=mdesc_saved, kind=mtype_saved,
                    )
            job.status = "done"
            job.finished_at = time.time()
            art_ms = int((time.monotonic() - t0) * 1000)
            emit_event(
                "art_job_result",
                chat_id=job.chat_id,
                user_id=job.user_id,
                msg_id=int(reply_to_msg_id or 0),
                turn_id=job.origin_turn_id or f"art-{job.job_id}",
                ok=receipt["ok"] is not False,
                ms=art_ms,
                echo_info=False,
                data={
                    "job_id": job.job_id,
                    "origin_turn_id": job.origin_turn_id or "",
                    "sent_msg_id": int(sent_id or 0),
                    "receipt": receipt,
                    "model": img_model,
                    "refs_count": job.refs_count,
                    "qa_status": job.qa_status or ("off" if not qa_on else "passed"),
                    "qa_verdict": job.qa_verdict or "off",
                    "as_sticker": bool(as_sticker),
                    "prompt_preview": job.raw_request[:140],
                },
            )
            await self.db.log_audit(
                "art_job",
                chat_id=job.chat_id,
                user_id=job.user_id,
                model=img_model,
                latency_ms=art_ms,
                summary=f"[{job.job_id}] refs={job.refs_count} qa={job.qa_verdict or 'off'} | {job.raw_request[:110]}",
            )
        except asyncio.CancelledError:
            if job.status != "cancelled":
                job.status = "interrupted"
            job.finished_at = time.time()
            if getattr(self, "ops", None) is not None:
                self.ops.update(job.job_id, status="cancelled")
            raise  # slot withdrawal happens in _cleanup_art_task, including before first tick
        except Exception as e:
            job.status = "failed"
            job.error = str(e)
            job.finished_at = time.time()
            if getattr(self, "ops", None) is not None:
                self.ops.update(job.job_id, status="failed", error=str(e)[:180])
            if album is not None and album_slot >= 0:
                try:
                    await album.withdraw(album_slot)
                except Exception:
                    pass
            await _refund_job_quota(job)
            art_ms = int((time.monotonic() - t0) * 1000)
            flight.record("art.failed",dict(error=type(e).__name__),job=job.job_id,ok=False)
            log.warning("Background art job %s failed: %s", job.job_id, e)
            emit_event(
                "art_job_result",
                chat_id=job.chat_id,
                user_id=job.user_id,
                msg_id=int(reply_to_msg_id or 0),
                turn_id=job.origin_turn_id or f"art-{job.job_id}",
                ok=False,
                ms=art_ms,
                echo_info=True,
                error=str(e)[:240],
                data={
                    "job_id": job.job_id,
                    "origin_turn_id": job.origin_turn_id or "",
                    "model": job.model,
                    "refs_count": job.refs_count,
                    "prompt_preview": job.raw_request[:140],
                    "quota_refunded": job.refunded,
                },
            )
            try:
                await self.db.save_turn_trace(
                    chat_id=job.chat_id,
                    user_id=job.user_id,
                    trigger_msg_id=int(reply_to_msg_id or 0),
                    model=job.model or "",
                    steps=[{
                        "step": 1,
                        "tool": "art_failed",
                        "args": f"job=#{job.job_id} origin={job.origin_turn_id or '-'}",
                        "out": str(e)[:400],
                        "ms": art_ms,
                        "ok": False,
                        "out_len": len(str(e)),
                    }],
                    prompt_tokens=0,
                    cached_tokens=0,
                    completion_tokens=0,
                    total_ms=art_ms,
                    error=str(e)[:300],
                    turn_id="art-" + job.job_id,
                    trigger_kind="art_bg",
                    bot_version=get_bot_version(),
                )
            except Exception:
                pass
            await self.db.log_audit(
                "art_job_error", chat_id=job.chat_id, user_id=job.user_id,
                model=job.model, summary=job.raw_request[:120], error=str(e),
            )
            if render_service:
                return
            try:
                err_txt_u = f"Картинка не сгенерировалась ({_user_facing_error(e)})." + (" Лимит за неё вернул." if job.refunded else "")
                err_ids = await self.sender.send_burst(
                    client, job.chat_id, err_txt_u,
                    reply_to=reply_to_msg_id, burst_enabled=False, max_burst=1,
                    thread_id=int(thread_id or 0), allow_tg_links=bool(chat.get("allow_tg_links", 1)),
                )
                if err_ids and self.db is not None:
                    await self.db.save_message(
                        chat_id=job.chat_id,
                        msg_id=int(err_ids[0]),
                        sender_id=int(me_uid or 0),
                        sender_name=str(getattr(self.settings, "bot_name", "Славик") or "Славик"),
                        sender_username="",
                        reply_to_msg_id=(None if (int(thread_id or 0) > 0 and reply_to_msg_id == int(thread_id)) else reply_to_msg_id),
                        text=err_txt_u,
                        is_bot=True,
                        thread_id=int(thread_id or 0),
                    )
            except Exception:
                pass
        finally:
            if concepts_task is not None and not concepts_task.done():
                concepts_task.cancel()

    def spawn_sticker_pack_sheet(
        self,
        *,
        client: TelegramClient,
        chat: dict[str, Any],
        chat_id: int,
        reply_to_msg_id: int,
        user_id: int,
        user_name: str,
        raw_request: str,
        count: int = 4,
        emotions: Optional[list[str]] = None,
        participant_names: Optional[list[str]] = None,
        include_sender_avatar: bool = False,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        custom_pack_title: str = "",
        thread_id: int = 0,
        ref_msg_chat_map: Optional[dict[int, int]] = None,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        render_service: Optional[ArtRenderService] = None,
    ) -> ArtJob:
        """Generate a consistent 2x2 (4) or 3x2 (6) sticker sheet in 1 single generation, slice into individual
        512x512 die-cut RGBA WebP stickers, upload ALL to Slavik's pack (or a brand-new themed pack), and post preview + link."""
        n = 6 if int(count or 4) >= 5 else 4
        job = ArtJob(
            project_id=render_service.target.project_id if render_service else "",
            job_id=uuid.uuid4().hex[:8],
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            raw_request=f"[SET x{n}] {raw_request}"[:140],
        )
        self.jobs.append(job)
        if len(self.jobs) > 60:
            self.jobs = self.jobs[-60:]
        if getattr(self, "ops", None) is not None:
            self.ops.register(
                op_id=job.job_id,
                kind="art",
                chat_id=job.chat_id,
                user_id=job.user_id,
                user_name=job.user_name,
                trigger_msg_id=int((job.ask or {}).get("msg_id") or reply_to_msg_id or 0),
                status=job.status,
                summary=job.raw_request[:160],
                started_at=job.created_at,
            )
        task = asyncio.create_task(
            self._observed_job(self._run_sticker_sheet_job,
                render_service=render_service,
                job=job,
                client=client,
                chat=chat,
                reply_to_msg_id=reply_to_msg_id,
                raw_request=raw_request,
                count=n,
                emotions=list(emotions or []),
                participant_names=list(participant_names or []),
                include_sender_avatar=bool(include_sender_avatar),
                ref_msg_ids=list(ref_msg_ids or []),
                ref_media_ids=list(ref_media_ids or []),
                ref_urls=list(ref_urls or []),
                custom_pack_title=(custom_pack_title or "").strip()[:60],
                thread_id=int(thread_id or 0),
                ref_msg_chat_map=dict(ref_msg_chat_map or {}),
                allowed_ref_chat_ids=list(allowed_ref_chat_ids or []),
            )
        )
        if render_service:
            job.render_task = task
        self._tasks.add(task)
        if getattr(self, "ops", None) is not None:
            self.ops.bind_task(job.job_id, task)
        self._task_specs[task] = (
            job,
            {
                "kind": "sticker_sheet",
                "created_at": job.created_at,
                "chat_id": int(chat_id),
                "reply_to_msg_id": int(reply_to_msg_id or 0),
                "user_id": int(user_id or 0),
                "user_name": str(user_name or ""),
                "raw_request": str(raw_request or ""),
                "count": int(n),
                "emotions": list(emotions or []),
                "participant_names": list(participant_names or []),
                "include_sender_avatar": bool(include_sender_avatar),
                "ref_msg_ids": list(ref_msg_ids or []),
                "ref_media_ids": list(ref_media_ids or []),
                "ref_urls": list(ref_urls or []),
                "custom_pack_title": (custom_pack_title or "").strip()[:60],
                "thread_id": int(thread_id or 0),
            },
        )

        def _cleanup_sheet_task(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            self._task_specs.pop(t, None)
            if not self._draining:
                self._schedule_pending_sync()

        task.add_done_callback(_cleanup_sheet_task)
        self._schedule_pending_sync()
        return job

    def _collect_resumable_specs(
        self,
        tasks_subset: Optional[Iterable[asyncio.Task]] = None,
    ) -> list[dict[str, Any]]:
        """Collect specs of active undelivered jobs safe to auto-resume after a restart or crash."""
        specs: list[dict[str, Any]] = []
        items = (
            [(t, self._task_specs[t]) for t in tasks_subset if t in self._task_specs]
            if tasks_subset is not None
            else list(self._task_specs.items())
        )
        for t, (job, spec) in items:
            if t.done():
                continue
            if job.project_id or job.delivered or job.status in ("delivering", "done", "failed", "cancelled"):
                continue
            specs.append(dict(spec))
        return specs[:20]

    async def _sync_pending_art_jobs(self, *, timeout: float = 4.0) -> int:
        """Write-ahead persist currently active undelivered art specs to SQLite so even SIGKILL/crash preserves them."""
        if self.db is None or not hasattr(self.db, "set_setting"):
            return 0
        async with self._persist_lock:
            specs = self._collect_resumable_specs()
            payload = json.dumps(specs, ensure_ascii=False) if specs else ""
            try:
                await asyncio.wait_for(self.db.set_setting("pending_art_jobs", payload), timeout=timeout)
                return len(specs)
            except Exception as e:
                log.debug("Write-ahead pending_art_jobs sync skipped: %s", e)
                return 0

    def _schedule_pending_sync(self) -> None:
        if self.db is None or not hasattr(self.db, "set_setting"):
            return
        try:
            loop = asyncio.get_running_loop()
            if loop.is_closed():
                return
            loop.create_task(self._sync_pending_art_jobs())
        except RuntimeError:
            pass

    async def drain_active_jobs(self, timeout: float = 25.0) -> dict[str, int]:
        """Gracefully wait for active art/sticker tasks before shutdown.
        Any undelivered task still running after timeout is persisted to SQLite BEFORE cancellation
        and cancelled with a strictly bounded wait (never blocks shutdown on stuck tasks)."""
        active = [t for t in list(self._tasks) if not t.done()]
        if not active:
            await self._sync_pending_art_jobs(timeout=3.0)
            return {"drained": 0, "persisted": 0}
        log.info("Draining %d active art job(s) before shutdown (timeout=%.0fs)...", len(active), timeout)
        self._draining = True
        try:
            done, pending = await asyncio.wait(active, timeout=max(0.0, float(timeout)))
            pending_entries: list[tuple[ArtJob, dict[str, Any]]] = []
            for t in pending:
                entry = self._task_specs.get(t)
                if entry:
                    pending_entries.append(entry)
            # Write-ahead persist BEFORE cancelling so even a slow/stuck cancellation never loses pending jobs!
            persisted_specs: list[dict[str, Any]] = []
            for job, spec in pending_entries:
                if not job.project_id and not job.delivered and job.status != "delivering":
                    job.status = "interrupted"
                    job.finished_at = time.time()
                    persisted_specs.append(spec)
            persisted_count = 0
            if persisted_specs:
                try:
                    await asyncio.wait_for(
                        self.db.set_setting("pending_art_jobs", json.dumps(persisted_specs, ensure_ascii=False)),
                        timeout=4.0,
                    )
                    persisted_count = len(persisted_specs)
                    log.info("Persisted %d interrupted art job(s) for auto-resume on next start", persisted_count)
                except Exception as e:
                    log.warning("Failed to persist interrupted art jobs: %s", e)
            else:
                try:
                    await asyncio.wait_for(self.db.set_setting("pending_art_jobs", ""), timeout=3.0)
                except Exception:
                    pass
            for t in pending:
                t.cancel()
            if pending:
                # Use asyncio.wait (NOT wait_for(gather)) so shutdown strictly respects the 3s bound!
                await asyncio.wait(pending, timeout=3.0)
            return {"drained": len(done), "persisted": persisted_count}
        finally:
            self._draining = False

    async def resume_interrupted_jobs(self, client: TelegramClient, max_age_sec: float = 600.0) -> int:
        """Resume any art/sticker jobs that were interrupted by a service restart within max_age_sec."""
        raw = ""
        try:
            raw = str(await self.db.get_setting("pending_art_jobs", "") or "").strip()
        except Exception:
            return 0
        if not raw:
            return 0
        # Always clear immediately so a crash/bad payload can NEVER cause an infinite resume loop!
        try:
            await self.db.set_setting("pending_art_jobs", "")
        except Exception:
            pass
        try:
            specs = json.loads(raw)
        except Exception:
            return 0
        if not isinstance(specs, list):
            return 0
        now = time.time()
        resumed = 0
        remaining_specs: list[dict[str, Any]] = []
        seen_resume_keys: set[tuple[int, int, str]] = set()
        for idx_sp, sp in enumerate(specs):
            if not isinstance(sp, dict):
                continue
            created = float(sp.get("created_at") or 0.0)
            if created and (now - created) > max_age_sec:
                continue
            if resumed >= 5:
                remaining_specs.append(sp)
                continue
            cid = int(sp.get("chat_id") or 0)
            if not cid:
                continue
            _rmid = int(sp.get("reply_to_msg_id") or 0)
            _rkind = str(sp.get("kind") or "art")
            if _rmid > 0:
                _rkey = (cid, _rmid, _rkind)
                if _rkey in seen_resume_keys:
                    continue
                seen_resume_keys.add(_rkey)
            try:
                chat = await self.db.get_chat(cid)
            except Exception as e:
                log.warning("Transient DB error loading chat=%s for art resume: %s", cid, e)
                remaining_specs.append(sp)
                continue
            if not chat or not chat.get("enabled") or not chat.get("allow_art", 1):
                continue
            try:
                if sp.get("kind") == "sticker_sheet":
                    if not chat.get("allow_stickers", 1):
                        continue
                    self.spawn_sticker_pack_sheet(
                        client=client,
                        chat=chat,
                        chat_id=cid,
                        reply_to_msg_id=int(sp.get("reply_to_msg_id") or 0),
                        user_id=int(sp.get("user_id") or 0),
                        user_name=str(sp.get("user_name") or ""),
                        raw_request=str(sp.get("raw_request") or ""),
                        count=int(sp.get("count") or 4),
                        emotions=list(sp.get("emotions") or []),
                        participant_names=list(sp.get("participant_names") or []),
                        include_sender_avatar=bool(sp.get("include_sender_avatar", False)),
                        ref_msg_ids=[int(x) for x in (sp.get("ref_msg_ids") or []) if str(x).isdigit()],
                        ref_media_ids=[int(x) for x in (sp.get("ref_media_ids") or []) if str(x).isdigit()],
                        ref_urls=list(sp.get("ref_urls") or []),
                        custom_pack_title=str(sp.get("custom_pack_title") or ""),
                        thread_id=int(sp.get("thread_id") or 0),
                    )
                else:
                    extra_paths = [Path(p) for p in (sp.get("extra_ref_paths") or []) if p and Path(p).is_file()]
                    self.spawn_background_art(
                        client=client,
                        chat=chat,
                        chat_id=cid,
                        reply_to_msg_id=int(sp.get("reply_to_msg_id") or 0),
                        user_id=int(sp.get("user_id") or 0),
                        user_name=str(sp.get("user_name") or ""),
                        raw_request=str(sp.get("raw_request") or ""),
                        direct_prompt=str(sp.get("direct_prompt") or ""),
                        participant_names=list(sp.get("participant_names") or []),
                        include_sender_avatar=bool(sp.get("include_sender_avatar", False)),
                        ref_msg_ids=[int(x) for x in (sp.get("ref_msg_ids") or []) if str(x).isdigit()],
                        ref_media_ids=[int(x) for x in (sp.get("ref_media_ids") or []) if str(x).isdigit()],
                        ref_urls=list(sp.get("ref_urls") or []),
                        extra_ref_paths=extra_paths,
                        refs_planned=list(sp.get("refs_planned") or []),
                        use_prompt_master=bool(sp.get("use_prompt_master", True)),
                        as_sticker=bool(sp.get("as_sticker", False)),
                        sticker_emoji=str(sp.get("sticker_emoji") or "😎"),
                        thread_id=int(sp.get("thread_id") or 0),
                        ref_notes=str(sp.get("ref_notes") or ""),
                        edit_mode=bool(sp.get("edit_mode", False)),
                        no_refs=bool(sp.get("no_refs", False)),
                        aspect_ratio=str(sp.get("aspect_ratio") or ""),
                        ask=sp.get("ask") if isinstance(sp.get("ask"), dict) else None,
                        allowed_ref_chat_ids=[int(x) for x in (sp.get("allowed_ref_chat_ids") or []) if str(x).lstrip("-").isdigit()],
                        ref_msg_chat_map={
                            int(k): int(v)
                            for k, v in (sp.get("ref_msg_chat_map") or {}).items()
                            if str(k).isdigit() and str(v).lstrip("-").isdigit()
                        },
                    )
                resumed += 1
            except Exception as e:
                log.warning("Failed to resume interrupted art job chat=%s: %s", cid, e)
        if remaining_specs:
            try:
                await self.db.set_setting("pending_art_jobs", json.dumps(remaining_specs[:20], ensure_ascii=False))
            except Exception:
                pass
        if resumed:
            log.info("Resumed %d interrupted art job(s) after restart", resumed)
        return resumed

    async def _run_sticker_sheet_job(
        self,
        *,
        job: ArtJob,
        client: TelegramClient,
        chat: dict[str, Any],
        reply_to_msg_id: int,
        raw_request: str,
        count: int,
        emotions: list[str],
        participant_names: list[str],
        include_sender_avatar: bool,
        ref_msg_ids: list[int],
        ref_media_ids: list[int],
        ref_urls: Optional[list[str]] = None,
        custom_pack_title: str,
        thread_id: int = 0,
        ref_msg_chat_map: Optional[dict[int, int]] = None,
        allowed_ref_chat_ids: Optional[list[int]] = None,
        effective_allow_nsfw: Optional[bool] = None,
        render_service: Optional[ArtRenderService] = None,
    ) -> None:
        job.status = "running"
        t0 = time.monotonic()
        from .llm import current_ihkdev_safety_scope
        if effective_allow_nsfw is None:
            effective_allow_nsfw = await self._effective_allow_nsfw(chat, ref_msg_chat_map, ref_media_ids)
        allow_nsfw = bool(effective_allow_nsfw or chat.get("allow_nsfw") or current_ihkdev_safety_scope()["allow_nsfw"])
        chat = {**chat, "allow_nsfw": int(allow_nsfw)}
        _ref_cmap_s = {int(k): int(v) for k, v in (ref_msg_chat_map or {}).items()}
        _allowed_rcids_s = [int(x) for x in (allowed_ref_chat_ids or ()) if int(x) < 0]
        cols, rows = (3, 2) if count >= 6 else (2, 2)
        total = cols * rows
        default_emos = [
            ("😂", "laughing hysterically"),
            ("😱", "shocked wide eyes"),
            ("🤨", "suspicious squinting side-eye"),
            ("😎", "cool confident smirk in sunglasses"),
            ("😤", "angry puffed cheeks"),
            ("☕", "tired sipping coffee"),
        ]
        slot_spec: list[tuple[str, str]] = []
        for idx_s in range(total):
            if idx_s < len(emotions) and str(emotions[idx_s]).strip():
                raw_e = str(emotions[idx_s]).strip()
                em_ch = next((ch for ch in raw_e if ord(ch) > 127), default_emos[idx_s][0])
                slot_spec.append((em_ch, raw_e))
            else:
                slot_spec.append(default_emos[idx_s])

        try:
            ref_images: list[tuple[bytes, str]] = []
            ref_labels: list[str] = []
            sheet_ref_entries: list[dict[str, Any]] = []
            seen_uids: set[int] = set()

            slots: list[int] = []
            number = 0
            explicit_visual_req = bool((ref_msg_ids or []) or (ref_media_ids or []) or (ref_urls or []))
            if include_sender_avatar:
                av = await self._fetch_avatar(client, job.user_id)
                if av:
                    number += 1
                    ref_images.append(av)
                    slots.append(number)
                    ref_labels.append(f"Reference image #{number} is the avatar/character of {job.user_name}")
                    sheet_ref_entries.append({"kind": "avatar", "name": job.user_name, "username": ""})
                    seen_uids.add(job.user_id)

            for pname in participant_names[:3]:
                resolved = await self._resolve_participant_across_chats(client, job.chat_id, str(pname), _allowed_rcids_s)
                if resolved and int(resolved[0]) not in seen_uids:
                    uid_r, name_r, uname_r = resolved
                    av = await self._fetch_avatar(client, uid_r)
                    if av:
                        number += 1
                        ref_images.append(av)
                        slots.append(number)
                        ref_labels.append(f"Reference image #{number} is the avatar/character of {name_r} — preserve their recognizable look!")
                        sheet_ref_entries.append({"kind": "avatar", "name": name_r, "username": str(uname_r or "")})
                        seen_uids.add(uid_r)

            visual_start = number
            for mid in ref_msg_ids[:2]:
                if len(ref_images) >= 5:
                    break
                number += 1
                _src_cid_s = int(_ref_cmap_s.get(int(mid), job.chat_id))
                try:
                    raw_m = None
                    sn = None
                    cached_orig = await asyncio.to_thread(self.load_art_original_sync, _src_cid_s, int(mid))
                    if cached_orig:
                        raw_m, sn = cached_orig
                    else:
                        m = await client.get_messages(_src_cid_s, ids=int(mid))
                        if m and m.media:
                            raw_m, _m_mime = await download_best_visual(client, m, max_bytes=16_000_000)
                            sn = _sniff_image_mime(raw_m or b"") or _m_mime
                    if raw_m and sn and sn.startswith("image/"):
                        ref_images.append((raw_m, sn))
                        slots.append(number)
                        ref_labels.append(f"Reference image #{number} is a style/character reference from this chat — match its art style!")
                        sheet_ref_entries.append({"kind": "chat_msg", "msg_id": int(mid)})
                except Exception:
                    pass

            for mv_id in ref_media_ids[:2]:
                if len(ref_images) >= 5:
                    break
                number += 1
                it = await self._get_visible_media_for_job(int(mv_id), job.chat_id, _allowed_rcids_s)
                if it and it.get("file_path") and Path(it["file_path"]).is_file():
                    rb = await asyncio.to_thread(Path(it["file_path"]).read_bytes)
                    sn = _sniff_image_mime(rb)
                    if sn:
                        ref_images.append((rb, sn))
                        slots.append(number)
                        ref_labels.append(f"Reference image #{number} is from this chat's visual gallery ({it.get('title','')}).")
                        sheet_ref_entries.append({
                            "kind": "vault",
                            "media_id": int(mv_id),
                            "source_msg_id": int(it.get("source_msg_id") or 0),
                            "title": str(it.get("title") or "")[:35],
                        })

            for rurl in (ref_urls or [])[:2]:
                if len(ref_images) >= 5:
                    break
                number += 1
                got_r = await self._download_safe_ref_url(str(rurl), allow_nsfw=allow_nsfw, label="sticker_set_ref_url")
                if got_r:
                    ref_images.append(got_r)
                    slots.append(number)
                    ref_labels.append(f"Reference image #{number} is a Pinterest/web visual style reference — match its art style!")
                    sheet_ref_entries.append({"kind": "web_url", "url": str(rurl).strip()})

            _vis_slots = [s for s in slots if s > visual_start]
            if explicit_visual_req and not _vis_slots and not ref_images:
                _reference_gaps(number, slots, False, require_any=True)
            gaps_en = _reference_gaps_en(number, slots)
            if gaps_en:
                ref_labels.append(gaps_en)
            for entry, slot in zip(sheet_ref_entries, slots):
                entry["slot"] = slot

            # v4.9: Pure agency — no silent background chat ref mixing; only explicit agent-selected refs are used.

            panel_lines = "\n".join(f"- Panel {i+1}: {desc}" for i, (_, desc) in enumerate(slot_spec))
            sheet_prompt = (
                ("\n".join(ref_labels) + "\n\n" if ref_labels else "")
                + f"Create a clean die-cut Telegram sticker sheet arranged in a STRICT {cols} columns x {rows} rows grid ({total} distinct stickers total).\n"
                + f"Subject & style: {raw_request}\n"
                + "STRICT LAYOUT RULES:\n"
                + f"- Exactly {cols} evenly spaced columns and {rows} evenly spaced rows ({total} separate characters).\n"
                + "- Completely solid pure #FFFFFF white background everywhere.\n"
                + "- WIDE pure white empty margins between every sticker so none touch or overlap.\n"
                + "- NO dividing grid lines, NO boxes, NO borders, NO panel numbers, NO background scenery, NO floor shadows.\n"
                + "- Solid filled shapes only; avoid hollow enclosed background outlines, shock bubbles, or spiky frames around characters.\n"
                + "- 100% IDENTICAL character design, colors, line-weight, and art style across all stickers, changing ONLY expression/pose:\n"
                + panel_lines
            )

            job.refs_count = len(ref_images)
            img_model = await self._image_model_for(job, chat)
            job.model = img_model
            sheet_ar = "3:2" if cols == 3 else "1:1"

            sheet_bytes, mime = await _call_generate_image(
                self.llm, sheet_prompt, ref_images=ref_images, model=img_model,
                allow_nsfw=allow_nsfw, aspect_ratio=sheet_ar,
            )
            qa_verdict_sh = "off"
            if (await self.db.get_setting("visual_qa_enabled", "1")) == "1":
                ok_sh, hint_sh = True, ""
                vis_m_sh = ""
                _sh_req = f"Сет стикеров {cols}x{rows} ({total} шт.): {raw_request}"
                _sh_checks = [
                    f"Ровно {total} отдельных стикеров в аккуратной сетке {cols}x{rows} без пересечений и линий",
                    "Чистый белый фон вокруг каждого стикера",
                    "Единый узнаваемый персонаж и стиль во всех стикерах без сломанных рук/лиц",
                ]
                try:
                    vis_m_sh = await resolve_art_director_model(self.db, chat, self.settings, include_chat_override=False)
                    ok_sh, hint_sh = await self.visual_qa_check(
                        sheet_bytes, mime, sheet_prompt, vis_m_sh, allow_nsfw,
                        raw_request=_sh_req, checklist=_sh_checks,
                        ref_images=ref_images, ref_labels=ref_labels, ref_slots=slots,
                    )
                    if ok_sh and hint_sh == "qa_skipped":
                        qa_verdict_sh = "пропущена (ошибка проверки)"
                    elif ok_sh and hint_sh:
                        qa_verdict_sh = f"OK (замечания: {hint_sh[:220]})"
                    elif ok_sh:
                        qa_verdict_sh = "OK"
                    else:
                        qa_verdict_sh = f"НАЙДЕНО: {hint_sh[:300]}"
                except Exception as sh_qa_e:
                    log.warning("Sticker sheet QA failed: %s", sh_qa_e)
                    qa_verdict_sh = "пропущена (ошибка проверки)"
                if not ok_sh and hint_sh and hint_sh != "qa_skipped":
                    try:
                        sheet_bytes, mime = await _call_generate_image(
                            self.llm,
                            _build_qa_repair_prompt(
                                sheet_prompt,
                                f"{hint_sh}; pure solid #FFFFFF white background everywhere, NEVER gray backdrop",
                                edit_mode=False,
                            ),
                            ref_images=ref_images, model=img_model,
                            allow_nsfw=allow_nsfw, aspect_ratio=sheet_ar,
                        )
                    except Exception as sh_rep_e:
                        log.warning("Sticker sheet repair regeneration failed: %s", sh_rep_e)
                        qa_verdict_sh = f"НАЙДЕНО, переделать не получилось: {hint_sh[:220]}"
                    else:
                        try:
                            ok_sh2, hint_sh2 = await self.visual_qa_check(
                                sheet_bytes, mime, sheet_prompt, vis_m_sh, allow_nsfw,
                                raw_request=_sh_req, checklist=_sh_checks,
                                ref_images=ref_images, ref_labels=ref_labels, ref_slots=slots,
                            )
                            if ok_sh2 and hint_sh2 != "qa_skipped":
                                qa_verdict_sh = (
                                    f"ПЕРЕДЕЛАНО, замечания: {hint_sh2[:240]}"
                                    if hint_sh2
                                    else f"ПЕРЕДЕЛАНО, теперь OK. Было: {hint_sh[:240]}"
                                )
                            elif hint_sh2 == "qa_skipped":
                                qa_verdict_sh = f"ПЕРЕДЕЛАНО, повторная проверка пропущена. Было: {hint_sh[:200]}"
                            else:
                                qa_verdict_sh = f"ПЕРЕДЕЛАНО, осталось: {hint_sh2[:300]}"
                        except Exception as sh_qa2_e:
                            log.warning("Sticker sheet 2nd QA failed: %s", sh_qa2_e)
                            qa_verdict_sh = f"ПЕРЕДЕЛАНО, повторная проверка пропущена. Было: {hint_sh[:200]}"
            job.qa_verdict = qa_verdict_sh

            sliced_webps = await asyncio.to_thread(slice_sticker_sheet, sheet_bytes, cols=cols, rows=rows)
            if render_service:
                results = [await render_service.save(wb, "image/webp", job_id=job.job_id)
                           for wb in sliced_webps]
                job.artifact = dict(ok=True, staged_in_project=True, artifacts=results)
                job.touch("done")
                job.finished_at = time.time()
                if self.ops:
                    self.ops.update(job.job_id, status="done", stage="staged_in_project")
                return
            pack_items = [
                (wb, slot_spec[i][0], f"{raw_request[:110]} ({slot_spec[i][1][:40]})")
                for i, wb in enumerate(sliced_webps)
            ]

            pack_url = ""
            pack_title = custom_pack_title or "Стикеры Славика"
            pack_added = 0
            pack_err = ""
            input_docs = []
            if self.sticker_pack is not None and not allow_nsfw:
                try:
                    bres = await self.sticker_pack.add_stickers_batch(
                        client, pack_items, custom_pack_title=custom_pack_title, convert_die_cut=False
                    )
                    if bres.get("ok") and int(bres.get("added_count") or 0) > 0 and bres.get("input_docs"):
                        pack_url = bres.get("pack_url") or ""
                        pack_title = bres.get("pack_title") or pack_title
                        pack_added = int(bres.get("added_count") or 0)
                        input_docs = bres.get("input_docs") or []
                except Exception as pe:
                    pack_err = str(pe)
                    log.warning("Batch upload to @Stickers (custom_title=%r) failed: %s", custom_pack_title, pe)
                    if custom_pack_title:
                        # Automatic fallback: append the set to Slavik's verified main official pack instead of failing!
                        try:
                            bres2 = await self.sticker_pack.add_stickers_batch(
                                client, pack_items, custom_pack_title="", convert_die_cut=False
                            )
                            if bres2.get("ok") and int(bres2.get("added_count") or 0) > 0 and bres2.get("input_docs"):
                                pack_url = bres2.get("pack_url") or ""
                                pack_title = bres2.get("pack_title") or "Стикеры Славика"
                                pack_added = int(bres2.get("added_count") or 0)
                                input_docs = bres2.get("input_docs") or []
                                pack_err = ""
                        except Exception as pe2:
                            pack_err = str(pe2)
                            log.warning("Fallback upload to main Slavik pack also failed (sending standalone webps): %s", pe2)

            # Send up to 3 preview stickers from the pack so the chat isn't flooded + truthful status!
            job.status = "delivering"
            await self._sync_pending_art_jobs(timeout=2.0)
            sent_ids: list[int] = []
            preview_n = min(3, len(input_docs) if input_docs else len(sliced_webps))
            for i in range(preview_n):
                if input_docs:
                    sid = await self.sender.send_file_safe(
                        client, job.chat_id, input_docs[i], reply_to=(reply_to_msg_id if i == 0 else None), thread_id=thread_id, action="typing"
                    )
                else:
                    bio = io.BytesIO(sliced_webps[i])
                    bio.name = f"set_{job.job_id}_{i}.webp"
                    attrs = [
                        DocumentAttributeSticker(alt=slot_spec[i][0], stickerset=InputStickerSetEmpty()),
                        DocumentAttributeFilename(file_name="sticker.webp"),
                    ]
                    sid = await self.sender.send_file_safe(
                        client, job.chat_id, bio, reply_to=(reply_to_msg_id if i == 0 else None), thread_id=thread_id, action="typing", attributes=attrs
                    )
                if sid:
                    job.delivered = True
                    sent_ids.append(int(sid))
                    job.receipt_ids = list(sent_ids)

            allow_links = bool(chat.get("allow_tg_links", 1))
            if pack_url and pack_added > 0 and input_docs:
                link_part = (
                    f":\n👉 <a href=\"{_html.escape(pack_url)}\">{_html.escape(pack_url)}</a>"
                    if allow_links else
                    f" (нажми прямо на любой стикер выше, чтобы открыть пак <b>{_html.escape(pack_title)}</b>!)"
                )
                summary_msg = (
                    f"🎨 Готово! Нарисовал и нарезал сет из <b>{len(sliced_webps)} стикеров</b> в едином стиле "
                    f"и реально залил <b>{pack_added} шт.</b> в <b>{_html.escape(pack_title)}</b>{link_part}"
                )
            elif allow_nsfw:
                summary_msg = (
                    f"🎨 Нарисовал и нарезал <b>{len(sliced_webps)} стикеров</b> и кинул файлами выше "
                    f"(в общий публичный пак из 18+ чата не заливаю)."
                )
            else:
                reason_tail = f" ({_html.escape(pack_err[:120])})" if pack_err else ""
                summary_msg = (
                    f"🎨 Нарисовал и нарезал <b>{len(sliced_webps)} стикеров</b> (кинул файлами выше), "
                    f"но залить их в официальный пак Telegram сейчас не вышло{reason_tail}"
                )
            from .tool_domains.batch_helpers import format_art_refs_caption
            _sheet_refs_html = format_art_refs_caption(
                sheet_ref_entries,
                chat_id=job.chat_id,
                chat_username=str(chat.get("username") or ""),
                allow_tg_links=allow_links,
                as_html=True,
            )
            if _sheet_refs_html:
                summary_msg = f"{summary_msg}\n\n{_sheet_refs_html}"
            sum_ids = await self.sender.send_burst(
                client, job.chat_id, summary_msg, reply_to=reply_to_msg_id, thread_id=thread_id,
                burst_enabled=False, parse_mode="html", allow_tg_links=allow_links,
            )
            try:
                me = await client.get_me()
                me_id = me.id if me else 0
                me_un = (getattr(me, "username", "") or "") if me else ""
                for idx_s, sid_s in enumerate(sent_ids):
                    await self.db.save_message(
                        chat_id=job.chat_id, msg_id=int(sid_s), sender_id=me_id,
                        sender_name=self.settings.bot_name, sender_username=me_un,
                        reply_to_msg_id=(reply_to_msg_id if idx_s == 0 else None),
                        text="", media_type="sticker",
                        media_desc=f"Стикер #{idx_s+1}/{len(sliced_webps)} из сета: {raw_request[:420]}",
                        is_bot=True, max_keep=self.settings.max_stored_msgs_per_chat,
                        thread_id=int(thread_id or 0),
                    )
                if sent_ids:
                    try:
                        await self.db.save_art_generation(
                            chat_id=job.chat_id,
                            msg_id=int(sent_ids[0]),
                            job_id=job.job_id,
                            kind="sticker_set",
                            model=img_model,
                            edit_mode=False,
                            raw_request=raw_request,
                            scene_prompt=f"Пак «{pack_title}» ({len(sliced_webps)} шт.): {raw_request}",
                            refs=sheet_ref_entries,
                            participants=participant_names,
                            qa_verdict=qa_verdict_sh,
                        )
                        from .memory_engine.visual_memory import record_sent_media
                        await record_sent_media(
                            self.db,
                            chat_id=int(job.chat_id),
                            msg_id=int(sent_ids[0]),
                            media_source="art_gen",
                            media_key=f"art:{int(job.chat_id)}:{int(sent_ids[0])}",
                        )
                    except Exception:
                        pass
                if sum_ids:
                    plain_sum = re.sub(r"<[^>]+>", "", summary_msg)
                    await self.db.save_message(
                        chat_id=job.chat_id, msg_id=int(sum_ids[-1]), sender_id=me_id,
                        sender_name=self.settings.bot_name, sender_username=me_un,
                        reply_to_msg_id=reply_to_msg_id, text=plain_sum,
                        is_bot=True, max_keep=self.settings.max_stored_msgs_per_chat,
                        thread_id=int(thread_id or 0),
                    )
                    if self.vec_mem is not None:
                        await self.vec_mem.index_single_message(
                            chat_id=job.chat_id, msg_id=int(sum_ids[-1]),
                            author=self.settings.bot_name, text=plain_sum,
                            thread_id=int(thread_id or 0),
                        )
            except Exception:
                pass
            try:
                await self.db.save_turn_trace(
                    chat_id=job.chat_id,
                    user_id=job.user_id,
                    trigger_msg_id=int(reply_to_msg_id or 0),
                    model=img_model,
                    steps=[{
                        "step": 1,
                        "tool": "sticker_set_delivered",
                        "args": f"count={len(sliced_webps)} refs={job.refs_count} pack={pack_url or 'standalone'}",
                        "out": f"запрос: {raw_request[:150]} | пак: {pack_title[:60]}",
                        "ms": int((time.monotonic() - t0) * 1000),
                        "ok": True,
                        "out_len": len(raw_request),
                    }],
                    prompt_tokens=0,
                    cached_tokens=0,
                    completion_tokens=0,
                    total_ms=int((time.monotonic() - t0) * 1000),
                    trigger_kind="art_bg", turn_id="art-"+job.job_id, sent_msg_ids=sent_ids,
                    operation_id=job.job_id, delivery_kind="sticker_set", delivery_group_id=job.job_id,
                    source_msg_id=int((job.ask or {}).get("msg_id") or reply_to_msg_id or 0),
                    delivery_revision=job.delivered_revision or 1,
                    bot_version=get_bot_version(),
                )
            except Exception as tr_err:
                log.warning("save_turn_trace(sticker_set_delivered) failed: %s", tr_err)

            # Archive first sticker of set to THIS chat's visual gallery
            if not allow_nsfw and sliced_webps:
                await self._archive_generated_to_chat_gallery(
                    job.chat_id, job.user_id, (sent_ids[0] if sent_ids else 0),
                    sliced_webps[0], "image/webp",
                    title=f"Сет стикеров: {raw_request[:100]}",
                    tags=", ".join(filter(None, ["стикер", "сет", *participant_names[:3]])),
                    desc=f"Сет из {len(sliced_webps)} стикеров ({pack_title}): {raw_request[:220]}",
                    kind="sticker",
                )
            job.status = "done"
            job.finished_at = time.time()
            await self.db.log_audit(
                "sticker_set_job", chat_id=job.chat_id, user_id=job.user_id, model=img_model,
                latency_ms=int((time.monotonic() - t0) * 1000),
                summary=f"[{job.job_id}] x{len(sliced_webps)} refs={job.refs_count} pack={pack_url or 'standalone'} | {raw_request[:90]}",
            )
        except asyncio.CancelledError:
            job.status = "interrupted"
            job.finished_at = time.time()
            raise
        except Exception as e:
            job.status = "failed"
            job.error = str(e)
            job.finished_at = time.time()
            await _refund_job_quota(job)
            log.warning("Sticker sheet job %s failed: %s", job.job_id, e)
            await self.db.log_audit("sticker_set_error", chat_id=job.chat_id, user_id=job.user_id, model=job.model, summary=raw_request[:120], error=str(e))
            if render_service:
                return
            try:
                await self.sender.send_burst(
                    client, job.chat_id, f"Не вышло собрать сет стикеров, сорян ({_user_facing_error(e)})",
                    reply_to=reply_to_msg_id, thread_id=thread_id, burst_enabled=False,
                )
            except Exception:
                pass

    async def generate_sync(
        self,
        *,
        client: TelegramClient,
        chat: dict[str, Any],
        user_id: int,
        user_name: str,
        raw_request: str,
        extra_ref_paths: Optional[list[Path]] = None,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        use_prompt_master: bool = True,
        aspect_ratio: str = "",
        report: Optional[dict[str, Any]] = None,
    ) -> tuple[bytes, str]:
        """Synchronous art pipeline for Python Sandbox generate_image() / generate_art_to_file() RPC.

        A remark of the visual self-check goes into `report["self_check"]`: redrawing is the caller's decision."""
        from . import art_evidence
        from .llm import ihkdev_safety_scope
        chat_id = int(chat.get("chat_id") or 0)
        from .llm import current_ihkdev_safety_scope
        allow_nsfw = bool(chat.get("allow_nsfw", 0)) or bool(current_ihkdev_safety_scope().get("allow_nsfw", False))
        with ihkdev_safety_scope(allow_nsfw=allow_nsfw, chat_id=chat_id):
            return await self._generate_sync_scoped(
                client=client,
                chat=chat,
                user_id=user_id,
                user_name=user_name,
                raw_request=raw_request,
                extra_ref_paths=extra_ref_paths,
                ref_msg_ids=ref_msg_ids,
                ref_media_ids=ref_media_ids,
                ref_urls=ref_urls,
                ref_notes=ref_notes,
                edit_mode=edit_mode,
                use_prompt_master=use_prompt_master,
                aspect_ratio=aspect_ratio,
                report=report,
            )

    async def _generate_sync_scoped(
        self,
        *,
        client: TelegramClient,
        chat: dict[str, Any],
        user_id: int,
        user_name: str,
        raw_request: str,
        extra_ref_paths: Optional[list[Path]] = None,
        ref_msg_ids: Optional[list[int]] = None,
        ref_media_ids: Optional[list[int]] = None,
        ref_urls: Optional[list[str]] = None,
        ref_notes: str = "",
        edit_mode: bool = False,
        use_prompt_master: bool = True,
        aspect_ratio: str = "",
        report: Optional[dict[str, Any]] = None,
    ) -> tuple[bytes, str]:
        from . import art_evidence
        chat_id = int(chat.get("chat_id") or 0)
        from .llm import current_ihkdev_safety_scope
        allow_nsfw = bool(chat.get("allow_nsfw", 0)) or bool(current_ihkdev_safety_scope().get("allow_nsfw", False))
        lore_rows = [
            r for r in await self.db.list_lore_for_chat(chat_id)
            if not str(r.get("slug") or "").startswith("self_")
        ]
        ref_images: list[tuple[bytes, str]] = []
        ref_labels: list[str] = []
        gen_ref_labels: list[str] = []
        ref_ctx: list[str] = []
        ref_notes_clean = re.sub(r"\s+", " ", str(ref_notes or "")).strip()[:1400]

        slots: list[int] = []
        sn = 0

        def _sync_dir(slot_n: int) -> str:
            if edit_mode and slot_n == 1:
                return "BASE IMAGE TO EDIT — visibly apply the requested edits cleanly, redrawing affected regions/backgrounds as needed while keeping the rest consistent."
            if edit_mode:
                return "ADDITIONAL REFERENCE — extract only the requested character/object/style detail."
            if ref_notes_clean:
                return "REFERENCE IMAGE — follow scene instructions for what to preserve."
            return "CHARACTER/STYLE REFERENCE — preserve recognizable appearance in a fresh scene."

        for mid in (ref_msg_ids or [])[:6]:
            if len(ref_images) >= 6:
                break
            sn += 1
            if client is None:
                continue
            try:
                m = await client.get_messages(chat_id, ids=int(mid))
                if m and m.media:
                    raw_m, _m_mime = await download_best_visual(client, m, max_bytes=16_000_000)
                    sniffed = _sniff_image_mime(raw_m or b"") or _m_mime
                    if raw_m and sniffed and sniffed.startswith("image/"):
                        ds = _sync_dir(sn)
                        art_gen_s = await self.db.get_art_generation(chat_id, int(mid))
                        if art_gen_s:
                            from .tool_domains.batch_helpers import format_art_generation_meta
                            orig_req_s = re.sub(r"\s+", " ", str(art_gen_s.get("raw_request") or "")).strip()[:520]
                            orig_prm_s = re.sub(r"\s+", " ", str(art_gen_s.get("scene_prompt") or "")).strip()[:700]
                            desc_s = (
                                f" [PREVIOUS GENERATION PLAN (verify against actual pixels — pixels win if they differ)"
                                f" — request: {orig_req_s} | scene: {orig_prm_s}]"
                                if (edit_mode and sn == 1)
                                else f" [ORIGINAL GENERATION METADATA — request: {orig_req_s} | scene: {orig_prm_s}]"
                            )
                            ref_ctx.append(
                                f"сообщ.#{int(mid)} (прошлый арт Славика — ПОЛНЫЕ МЕТАДАННЫЕ): "
                                + format_art_generation_meta(art_gen_s, max_req=800, max_prompt=900)
                            )
                        else:
                            desc_s = ""
                            ref_ctx.append(f"сообщ.#{int(mid)}")
                        ref_images.append((raw_m, sniffed))
                        slots.append(sn)
                        ref_labels.append(f"Reference image #{sn} (chat msg #{int(mid)}{desc_s}) — {ds}")
                        gen_ref_labels.append(f"Image #{sn}: {ds}")
            except Exception:
                pass
        for mv_id in (ref_media_ids or [])[:6]:
            if len(ref_images) >= 6:
                break
            sn += 1
            item = await self.db.get_media_item_for_chat(int(mv_id), chat_id)
            if item and item.get("file_path") and Path(item["file_path"]).is_file():
                p = Path(item["file_path"])
                raw_v = await asyncio.to_thread(p.read_bytes)
                mime_m = _sniff_image_mime(raw_v) or item.get("mime_type") or ("image/png" if p.suffix.lower() == ".png" else "image/jpeg")
                if raw_v and mime_m.startswith("image/"):
                    ref_images.append((raw_v, mime_m))
                    slots.append(sn)
                    ds = _sync_dir(sn)
                    v_title = str(item.get("title") or p.name)[:50]
                    ref_labels.append(f"Reference image #{sn} (vault #{int(mv_id)}: {v_title}) — {ds}")
                    gen_ref_labels.append(f"Image #{sn}: {ds}")
                    ref_ctx.append(f"сейф#{int(mv_id)} ({v_title})")
        for rurl in (ref_urls or [])[:4]:
            if len(ref_images) >= 6:
                break
            sn += 1
            got_r = await self._download_safe_ref_url(str(rurl), allow_nsfw=allow_nsfw, label="sync_ref_url")
            if got_r:
                ref_images.append(got_r)
                slots.append(sn)
                ds = _sync_dir(sn)
                ref_labels.append(f"Reference image #{sn} (web visual reference) — {ds}")
                gen_ref_labels.append(f"Image #{sn}: {ds}")
                ref_ctx.append(f"веб-реф ({str(rurl)[:60]})")
        for ep in (extra_ref_paths or [])[:4]:
            if len(ref_images) >= 6:
                break
            sn += 1
            p = Path(ep)
            if p.is_file():
                raw_e = await asyncio.to_thread(p.read_bytes)
                mime_e = _sniff_image_mime(raw_e) or ("image/png" if p.suffix.lower() == ".png" else ("image/webp" if p.suffix.lower() == ".webp" else "image/jpeg"))
                ref_images.append((raw_e, mime_e))
                slots.append(sn)
                ds = _sync_dir(sn)
                ref_labels.append(f"Reference image #{sn} (file {p.name}) — {ds}")
                gen_ref_labels.append(f"Image #{sn}: {ds}")
                ref_ctx.append(f"файл {p.name}")
        gaps = _reference_gaps(sn, slots, edit_mode)
        gaps_en = _reference_gaps_en(sn, slots, reindexed=True)
        if gaps:
            ref_ctx.insert(0, gaps)
            if report is not None:
                report["missing_refs"] = gaps
        if use_prompt_master:
            _sync_prefs_note = ""
            _sync_dossier_ctx: list[str] = []
            _sync_mem = getattr(self, "memory_engine", None) or getattr(self.db, "memory_engine", None)
            if _sync_mem is not None and int(user_id or 0) > 0:
                try:
                    from .memory_engine.dossiers import get_requester_art_preferences
                    _spb = await get_requester_art_preferences(_sync_mem, chat_id, int(user_id))
                    if _spb.get("summary_line"):
                        _sync_prefs_note = f"Постоянные предпочтения заказчика ({_spb.get('display_name') or user_name}): {_spb['summary_line']}."
                        _sync_dossier_ctx.append(_sync_prefs_note)
                except Exception:
                    pass
            plan = await self.run_prompt_master(
                raw_request, chat, user_name, [r["title"] for r in lore_rows],
                ref_context=ref_ctx, ref_notes=ref_notes_clean, edit_mode=edit_mode,
                ref_images=ref_images, ref_image_labels=ref_labels,
                order_context=_sync_prefs_note,
                lessons=[await self._art_defaults(chat_id, user_id, True)],
                dossier_context=_sync_dossier_ctx,
            )
        else:
            style_prefix = await self.db.get_setting("art_style_prefix", "")
            defaults = await self._art_defaults(chat_id, user_id, False)
            plan = {"prompt": "\n".join(filter(None, (style_prefix, defaults, raw_request))), "include_sender_avatar": False, "participant_names": [], "fandom_queries": [], "web_ref_query": "", "checklist": []}
        cropped_slots_sync: list[int] = []
        if not edit_mode and plan.get("crops"):
            for i, (raw_c, _) in enumerate(ref_images):
                box = _extract_isolation_crop(plan.get("crops"), slots[i])
                if box:
                    try:
                        reg = await asyncio.to_thread(art_evidence.crop, raw_c, box)
                        if reg:
                            ref_images[i] = reg
                            ref_labels[i] += " (isolated target subject from group reference)"
                            gen_ref_labels[i] += " (isolated target subject from group reference)"
                            cropped_slots_sync.append(slots[i])
                    except Exception:
                        pass
        prompt = str(plan.get("prompt") or raw_request).strip()
        scene_prompt = prompt
        gen_ref_indexed: list[str] = []
        slot_to_phys_sync: dict[int, int] = {}
        for phys_i, (orig_slot, raw_lbl) in enumerate(zip(slots, gen_ref_labels), 1):
            slot_to_phys_sync[orig_slot] = phys_i
            if orig_slot != phys_i:
                lbl_fixed = re.sub(r"^(?:Reference image|Image)\s*#\d+", f"Image #{phys_i} (requested slot #{orig_slot})", raw_lbl)
            else:
                lbl_fixed = raw_lbl
            gen_ref_indexed.append(lbl_fixed)
        if gaps or any(orig != phys for orig, phys in slot_to_phys_sync.items()):
            prompt = _remap_prompt_ref_slots(prompt, slot_to_phys_sync)
        if gaps_en:
            gen_ref_indexed.append(gaps_en)
        if gen_ref_indexed:
            _hdr_s = (
                "REFERENCE INDEX (EDIT MODE — Image #1 is the base image to edit cleanly):"
                if edit_mode
                else "REFERENCE INDEX (NEW SCENE — attached images are numbered sequentially Image #1..N as listed below):"
            )
            _dir_s = f"\nAdditional ref directives: {ref_notes_clean}" if (ref_notes_clean and not use_prompt_master) else ""
            _crop_phys_s = [slot_to_phys_sync.get(s, s) for s in cropped_slots_sync]
            _crop_s = (
                f"\nNote: Image(s) {', '.join(f'#{p}' for p in _crop_phys_s)} were isolated cleanly from group photos."
                if _crop_phys_s else ""
            )
            prompt = f"{prompt}\n\n{_hdr_s}\n" + "\n".join(gen_ref_indexed) + _dir_s + _crop_s
        img_model = chat.get("image_model_override") or await self.db.get_setting("image_model", self.settings.default_image_model)
        eff_ar = str(aspect_ratio or plan.get("aspect_ratio") or ("auto" if edit_mode else "1:1")).strip()
        gen_meta_sync: dict[str, Any] = {}
        eff_complexity_sync = _resolve_generation_complexity(
            edit_mode=bool(edit_mode), as_sticker=False,
            ref_images=ref_images, raw_request=raw_request, prompt=prompt, cast=plan.get("cast"),
        )
        img_bytes, mime = await _call_generate_image(
            self.llm, prompt, ref_images=ref_images, model=img_model,
            allow_nsfw=allow_nsfw, aspect_ratio=eff_ar, edit_mode=bool(edit_mode),
            complexity=eff_complexity_sync, meta_out=gen_meta_sync,
        )
        if report is not None and gen_meta_sync:
            report["generation_meta"] = dict(gen_meta_sync)
        if (await self.db.get_setting("visual_qa_enabled", "1")) == "1":
            vis_model = await resolve_art_director_model(self.db, chat, self.settings, include_chat_override=False)
            ok, hint = await self.visual_qa_check(
                img_bytes, mime, scene_prompt, vis_model, allow_nsfw,
                raw_request=raw_request, checklist=list(plan.get("checklist") or []),
                ref_images=ref_images, ref_labels=ref_labels, ref_slots=slots, ref_notes=ref_notes_clean, edit_mode=edit_mode,
            )
            if report is not None and hint:
                if hint == "qa_skipped":
                    report["self_check"] = "qa_skipped"
                elif not ok:
                    report["self_check"] = hint[:700]
        return img_bytes, mime
