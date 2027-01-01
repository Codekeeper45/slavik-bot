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

from .art_spec import CastMember, format_cast_line
from .burst_sender import AntiBanSender
from .project_artifacts import OutputTarget, ProjectTarget, registry_for, staged
from .config import Settings
from .db import Database, is_bot_generated_media_item, is_bot_generated_message
from .media_utils import download_best_visual
from .image_utils import resolve_art_director_model, resolve_art_qa_model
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
from .avatar_catalog import AvatarCatalog, AvatarUnavailable, load_avatar
from .reference_plan import ReferencePlan, image_profile
from .reference_boards import build_edit_box_mask, validate_mask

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
    ref_entries: Sequence[dict] = (),
    pack: str = "auto",
    size: str = "",
    edit_box: Optional[Sequence[float]] = None,
    mask_bytes: Optional[bytes] = None,
) -> tuple[bytes, str]:
    """Invoke llm.generate_image forwarding rich generation controls whenever the client accepts them
    (stays 100% compatible with narrow unit-test stub callables)."""
    fn = llm.generate_image
    extra: dict[str, Any] = {}
    plan = ReferencePlan.from_images(ref_images or [], ref_entries, edit_mode=edit_mode, pack=pack)
    if isinstance(llm, LLMClient):
        extra.update(reference_plan=plan, size=size, edit_box=edit_box, mask_bytes=mask_bytes)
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
        sig = inspect.signature(fn)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        # Without a route-aware adapter the conservative legacy profile applies.
        profile = image_profile("", (model or "") if has_varkw or "reference_plan" in sig.parameters else "legacy")
        ref_images, prompt, physical = await asyncio.to_thread(plan.render, profile, prompt)
        if meta_out is not None:
            meta_out.update(physical, actual_model=model)
        if edit_box is not None or mask_bytes is not None:
            if not edit_mode or not ref_images or (mask_bytes is not None and edit_box is not None):
                raise ValueError("mask requires edit_mode, one mask and base")
            if edit_box is not None:
                mask_bytes = await asyncio.to_thread(build_edit_box_mask, ref_images[0][0], edit_box)
            await asyncio.to_thread(validate_mask, mask_bytes, ref_images[0][0])
        for k, v in (
            ("size", size), ("mask_bytes", mask_bytes),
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


def _changed_pct(after: bytes, before: bytes) -> Optional[float]:
    """How much of the picture differs, in percent. None when either side cannot be measured, so nobody reads a made-up 100%."""
    is_noop, mean_diff, ratio = _check_noop_edit_diff(after, before)
    return None if not is_noop and (mean_diff, ratio) == (99.0, 1.0) else round(ratio * 100.0, 1)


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


def _reference_gaps_en(count: int, slots: list[int], *, reindexed: bool = False,
                       attached_count: int | None = None) -> str:
    missing = [f"#{i}" for i in range(1, count + 1) if i not in slots]
    if not missing:
        return ""
    if reindexed:
        total = len(slots) if attached_count is None else attached_count
        return (
            f"Note: Requested reference slot(s) {', '.join(missing)} failed to load; "
            f"attached images are re-indexed sequentially Image #1..{total} above."
        )
    return f"Note: Reference(s) {', '.join(missing)} failed to load; attached images keep their original slot numbers above."


def _scene_with_cast(prompt: str, cast: list, *, groups=None) -> str:
    """Replace legacy CAST sections with the structured roster."""
    if groups:
        prompt = prompt.strip() + "\n\nGROUPS (blocking):\n" + "\n".join(
            f"- {format_cast_line(group)}" for group in groups)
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
        f"- {format_cast_line(member)}" for member in cast)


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
    qa_status: str = ""  # passed | passed_with_notes | failed | unverified | off
    stage: str = "accepted"  # accepted | prepared | director | rendering | reviewing | qa_repair | delivering | delivered | failed | cancelled
    director_model: str = ""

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
            "stage": self.stage,
            "model": self.model,
            "director_model": self.director_model,
            "qa_status": self.qa_status,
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
            "elapsed_sec": max(0, int((self.finished_at or time.time()) - float(self.created_at or time.time()))),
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
    """Remap `Image #N`, `Images 2, 3 and 5`, `Images 6 through 9` inside a prompt body when reference slots were skipped."""
    from .reference_plan import remap_ref_numbers

    def _name(nums: list[int]) -> str:
        there = [f"#{slot_to_phys[n]}" for n in nums if n in slot_to_phys]
        gone = [f"#{n}" for n in nums if n not in slot_to_phys]
        parts = []
        if there:
            parts.append(f"Image{'s' if len(there) > 1 else ''} {', '.join(there)}")
        if gone:
            parts.append(f"unavailable reference{'s' if len(gone) > 1 else ''} (requested slot{'s' if len(gone) > 1 else ''} {', '.join(gone)})")
        return " and ".join(parts)

    return remap_ref_numbers(str(prompt_text or ""), _name)


def _build_qa_repair_prompt(
    prompt: str,
    hint: str,
    *,
    edit_mode: bool = False,
    in_place: bool = False,
    ref_labels: Optional[list[str]] = None,
    repose_targets: Optional[Sequence[str]] = None,
    preserve_ids: Optional[Sequence[str]] = None,
) -> str:
    """Build a direct, front-loaded repair prompt so the image model applies the fix visibly.
    `in_place=True`: Image #1 is the finished render, `ref_labels` name only the references chosen for this fix, `prompt` is not used.
    Explicit `repose_targets` / `preserve_ids` come from the model (zero regex intent guessing on `hint`)."""
    raw_h = re.sub(r"\s+", " ", str(hint or "")).strip()
    if "|| FIX:" in raw_h:
        prob_p, fix_p = (s.strip() for s in raw_h.split("|| FIX:", 1))
        fix_clean = f"{fix_p} | Issues to eliminate: {prob_p}" if (fix_p and prob_p) else (fix_p or prob_p)
    else:
        fix_clean = raw_h
    base = str(prompt or "").strip()
    explicit_repose = [str(x).strip() for x in (repose_targets or ()) if str(x).strip()]
    explicit_preserve = [str(x).strip() for x in (preserve_ids or ()) if str(x).strip()]
    if in_place:
        # The scene prompt stays out on purpose. In #840198 it still said "Change: add these participants", so fixing one letter
        # ran the whole edit again over the finished picture: 89% of it changed, a tree, a moustache and a cap were gone.
        # Same order on the same base, 01.01: 90% changed with the scene prompt and seven pictures, 10% with this text and one.
        preserve_line = (
            "Preserve: " + ", ".join(explicit_preserve) + "; keep all other unaffected people, objects, framing, lighting, colours and rendering intact."
            if explicit_preserve else
            "Preserve: everything else in Image #1 exactly as it is: the same people and objects in the same places, every face, "
            "outfit and lettering, the framing, lighting, colours and rendering."
        )
        lines = [
            "IN-PLACE TARGETED REPAIR OF IMAGE #1.",
            f"Change only this: {fix_clean}",
            *(["Repose freely (do NOT lock prior pose for these): " + ", ".join(explicit_repose)] if explicit_repose else []),
            "Style & anatomy harmony: any newly drawn or adjusted hands, fingers, limbs or props must seamlessly match the character's palette, proportions and rendering style (clean 5-finger gloved/human hands on humans, cohesive cartoon hands when requested — never mismatched grey or patchy stubs), resolving every noted defect cleanly.",
            preserve_line,
        ]
        if ref_labels:
            lines += ["", "REFERENCE INDEX:", "Image #1: the picture to repair."]
            for idx_r, lbl in enumerate(ref_labels, 2):
                short_l = re.sub(r"^(?:Reference image|Image)\s*#\d+\s*:?\s*", "", str(lbl), flags=re.I).strip()
                lines.append(f"Image #{idx_r}: original reference {short_l}, for this fix only".rstrip())
        return "\n".join(lines)
    if edit_mode:
        base = _NOOP_EDIT_HEDGES_RE.sub("", base).strip()
        if explicit_repose:
            base = _strip_conflicting_preserve_clauses(base)
        repose_hdr = (
            f"\nREPOSE TARGETS (redraw pose cleanly instead of locking old contact position): {', '.join(explicit_repose)}"
            if explicit_repose else ""
        )
        return (
            f"PRIORITY EDIT FIX (MUST BE VISIBLY APPLIED — redraw the affected region cleanly instead of leaving it unchanged): "
            f"{fix_clean}{repose_hdr}\n\n{base}"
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
    max_extra: int = MUSE_IMAGE_MAX_REFS - 1,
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


def _uses_slot(member, slot, entry):
    if isinstance(member, str):
        # Legacy protocol only. Never search an object's free-form appearance.
        return bool(re.search(rf"\bImage\s*#?{slot}\b", member, re.I))
    if isinstance(member, CastMember):
        member = member.to_dict()
    if not isinstance(member, dict):
        return False
    keys = {str(slot)}
    if entry.get("ref_id"):
        keys.add(str(entry["ref_id"]))
    for field_name in ("refs", "ref_ids"):
        values = member.get(field_name) or []
        if any(str(v) in keys for v in (values if isinstance(values, list) else [values])):
            return True
    return False


def _isolation_boxes(crops, slot):
    if not isinstance(crops, list):
        box = _extract_isolation_crop(crops, slot)
        return [("", box)] if box else []
    boxes = []
    for row in crops:
        box = _extract_isolation_crop([row], slot)
        if box:
            subject = str(row.get("subject") or "").strip()
            if not any(subject == prev or box == other for prev, other in boxes):
                boxes.append((subject, box))
    return boxes


@dataclass
class _ArtRefs:
    images: list
    labels: list
    gen_labels: list
    entries: list
    slots: list
    sources: list
    context: list
    gaps: str
    gaps_en: str
    loaded: list
    unresolved: list
    uids: list
    names: list
    reasons: dict = field(default_factory=dict)  # why each unresolved person has no avatar here
    requested_count: int = field(default=0, kw_only=True)

    async def apply_direction(self, plan, edit_mode):
        """Apply only the director's explicit exclusions and isolation crops, on both targets."""
        from . import art_evidence
        if edit_mode:
            return []
        loaded_slots = list(self.slots)
        next_slot = max([self.requested_count, *loaded_slots]) + 1
        drop = plan.get("drop_ref_slots")
        if isinstance(drop, list):
            removed = {int(i) for i in drop if str(i).isdecimal()}
            for i in reversed(range(len(self.slots))):
                if self.slots[i] in removed:
                    for values in (self.slots, self.images, self.labels, self.gen_labels, self.entries, self.sources):
                        values.pop(i)
            self.loaded = [e["name"] for e in self.entries if e["kind"] == "avatar"]
        cropped = []
        for i, slot in enumerate(tuple(self.slots)):
            entry = self.entries[i]
            if entry["kind"] not in ("chat_msg", "vault", "web_url", "file"):
                continue
            boxes = _isolation_boxes(plan.get("crops"), slot)
            if not boxes:
                continue
            multi = len(boxes) > 1
            if multi:
                if not all(subject for subject, _ in boxes):
                    continue
            elif sum(_uses_slot(m, slot, entry) for m in plan.get("cast") or ()) >= 2:
                continue
            raw = self.images[i][0]
            for subject, box in boxes:
                try:
                    region = await asyncio.to_thread(art_evidence.crop, raw, box, padding=0 if multi else 0.05)
                except Exception:
                    log.info("Invalid reference region, retaining source")
                    continue
                if not region:
                    continue
                if not multi:
                    self.images[i] = region
                    entry["crop"] = box
                    self.labels[i] += " (isolated target subject from group reference)"
                    self.gen_labels[i] += " (isolated target subject from group reference)"
                    cropped.append(slot)
                    continue
                # Keep the group available to all other cast members. Append only:
                # existing logical numbers, including missing slots, never move.
                cast_name = ""
                for cm in (plan.get("cast") or ()):
                    if isinstance(cm, dict) and str(cm.get("id") or "").strip() == subject:
                        cast_name = str(cm.get("name") or "").strip()
                        break
                subj_note = f" ({cast_name})" if (cast_name and cast_name != subject) else ""
                label = (
                    f"Image #{next_slot}: isolated {subject}{subj_note} from group slot {slot} "
                    "(same character — design, colors & accessories reference ONLY; DO NOT copy static facial expression or pose, adapt expression freely to each moment/panel)"
                )
                derived = dict(entry, slot=next_slot, derived_from_slot=slot, subject=subject, crop=box)
                derived.pop("ref_id", None)
                self.slots.append(next_slot)
                self.images.append(region)
                self.entries.append(derived)
                self.labels.append(label)
                self.gen_labels.append(label)
                self.sources.insert(len(self.slots) - 1, self.sources[i])
                cropped.append(next_slot)
                next_slot += 1
        if self.gaps_en and self.requested_count:
            self.gaps_en = _reference_gaps_en(self.requested_count, loaded_slots, reindexed=True,
                                               attached_count=len(self.slots))
        return cropped


class ArtRenderService:
    """Share the existing director and synchronous sandbox renderer across output targets."""
    def __init__(self, ctx, target: OutputTarget):
        self.pipeline = ctx.art
        self.target = target
        self.registry = registry_for(ctx) if isinstance(target, ProjectTarget) else None

    def spawn(self, *, sheet=False, **kwargs):
        if self.registry:
            kwargs["render_service"] = self
        mask = kwargs.pop("mask_bytes", None)
        if mask is not None:
            import tempfile
            root = self.pipeline.settings.cache_dir
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=root, prefix="art_mask_", suffix=".png", delete=False) as f:
                f.write(mask)
                kwargs["mask_path"] = f.name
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


__all__ = [
    "ART_DIRECTOR_RETRY_SEC",
    "AntiBanSender",
    "Any",
    "ArtJob",
    "ArtRenderService",
    "AvatarCatalog",
    "AvatarUnavailable",
    "Database",
    "DocumentAttributeFilename",
    "DocumentAttributeSticker",
    "Image",
    "ImageDraw",
    "ImageFilter",
    "ImageModelSafetyRefusal",
    "ImageOps",
    "InputStickerSetEmpty",
    "Iterable",
    "LLMClient",
    "MUSE_IMAGE_MAX_REFS",
    "MUSE_IMAGE_SPEC",
    "MessageMediaDocument",
    "MessageMediaPhoto",
    "ORDER_CONTEXT_LINES",
    "Optional",
    "OrderedDict",
    "OutputTarget",
    "Path",
    "ProjectTarget",
    "ReferencePlan",
    "Sequence",
    "Settings",
    "TelegramClient",
    "_AMENDABLE_STATUSES",
    "_ArtRefs",
    "_CONFLICTING_PRESERVE_RE",
    "_INTERNAL_URL_RE",
    "_LIMB_REPOSE_FIX_RE",
    "_MUSE_META_EDIT_VERBS_RE",
    "_NOOP_EDIT_HEDGES_RE",
    "_PRESERVE_POSE_ITEM_RE",
    "_REF_META_PREFIX_RE",
    "_apply_exact_crop_box",
    "_build_muse_repair_prompt",
    "_build_qa_quadrant_grid",
    "_build_qa_repair_prompt",
    "_build_qa_zoom_crops",
    "_call_generate_image",
    "_check_noop_edit_diff",
    "_clean_preserve_block",
    "_clean_ref_desc",
    "_clean_transparent_sticker_alpha",
    "_extract_isolation_crop",
    "_extract_json_obj",
    "_format_defect_location",
    "_has_caption",
    "_html",
    "_infer_aspect_ratio_from_bytes",
    "_inspect_sticker_alpha_sync",
    "_order_line",
    "_reference_gaps",
    "_reference_gaps_en",
    "_refund_job_quota",
    "_remap_prompt_ref_slots",
    "_resolve_generation_complexity",
    "_scene_with_cast",
    "_sniff_image_mime",
    "_strip_conflicting_preserve_clauses",
    "_truncate_clean",
    "_user_facing_error",
    "_vision_part",
    "asyncio",
    "base64",
    "build_edit_box_mask",
    "build_vision_fallback_chain",
    "compute_dhash",
    "convert_image_to_sticker_webp",
    "dataclass",
    "deque",
    "download_best_visual",
    "emit_event",
    "field",
    "flatten_image_for_vision",
    "get_bot_version",
    "get_pinterest_client",
    "httpx",
    "image_profile",
    "inspect",
    "io",
    "is_bot_generated_media_item",
    "is_bot_generated_message",
    "json",
    "load_avatar",
    "log",
    "logging",
    "name_match_score",
    "np",
    "os",
    "re",
    "registry_for",
    "resolve_art_director_model",
    "resolve_art_qa_model",
    "resolve_vision_model",
    "ru_to_lat",
    "safe_get",
    "slice_sticker_sheet",
    "staged",
    "time",
    "uuid",
    "validate_mask",
]
