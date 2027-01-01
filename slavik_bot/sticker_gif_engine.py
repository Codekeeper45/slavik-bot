"""Unified Sticker & GIF Intelligence Engine (v12.1.0).

Provides:
- Full-account sync of ALL installed Telegram sticker packs (no 20-sticker cap) + Saved GIFs.
- 4x4 contact-sheet batch Vision + local Tesseract OCR indexing (16 stickers per 1 Vision call).
- Hybrid semantic (HybridVectorMemory / gemini-embedding-2) + lexical + OCR + anti-repeat search.
- Native Telegram live search via `@gif` (Tenor inline bot) and `SearchStickersRequest`/`GetStickersRequest`
  with single-call contact-sheet visual selection and fail-closed NSFW filtering.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import re
import shutil
import subprocess
import tempfile
import time
from collections import deque
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional, Sequence

from PIL import Image, ImageDraw, ImageFont

from .forum_delivery import topic_root

log = logging.getLogger("slavik.sticker_gif")

# Per-chat short-term anti-repeat ring buffer of recently sent sticker/GIF doc_ids
_RECENT_SENT_BY_CHAT: dict[int, deque[int]] = {}
_RECENT_MAX = 18
# (chat_id, msg_id) -> (kind, doc_id) for reaction-feedback likes boosting
_SENT_MSG_TO_DOC: dict[tuple[int, int], tuple[str, int]] = {}
_SENT_MSG_ORDER: deque[tuple[int, int]] = deque(maxlen=600)

_CYR_RE = re.compile(r"[а-яё]", re.I)

# Fast zero-latency RU -> EN Tenor query hints for common chat emotions/reactions
_RU_TO_EN_GIF_MAP: dict[str, str] = {
    "смех": "laughing", "смешно": "laughing", "ржу": "laughing hard", "ор": "dying laughing",
    "угар": "hilarious laughing", "хаха": "laughing", "ахах": "laughing",
    "кринж": "cringe awkward", "стыд": "embarrassed cringe", "рукалицо": "facepalm",
    "фейспалм": "facepalm", "шок": "shocked surprised", "офигел": "mind blown shocked",
    "удивление": "surprised shocked", "подозрение": "suspicious side eye",
    "прищур": "squinting suspicious", "скепсис": "skeptical side eye",
    "крутой": "cool sunglasses", "база": "nodding respect cool", "респект": "respect salute",
    "одобряю": "thumbs up approve", "согласен": "nodding yes", "лайк": "thumbs up",
    "нет": "no shaking head", "отказ": "nope no", "злой": "angry mad", "злость": "angry furious",
    "бесит": "annoyed angry", "грусть": "sad crying", "плачу": "crying sad", "печаль": "sad",
    "устал": "tired exhausted", "спать": "sleepy tired", "кофе": "drinking coffee",
    "чай": "sipping tea", "попкорн": "eating popcorn drama", "драма": "popcorn drama",
    "обнимаю": "hug cute", "любовь": "heart love", "мило": "cute adorable",
    "кот": "cat", "котик": "cute cat", "кошка": "cat", "собака": "dog", "пес": "dog",
    "аниме": "anime", "танец": "dance party", "танцует": "dancing happy",
    "победа": "victory celebration", "ура": "celebration cheer", "аплодисменты": "clapping applause",
    "хлопаю": "slow clap applause", "привет": "hello wave", "пока": "bye wave",
    "думаю": "thinking hmm", "хм": "thinking hmm", "огонь": "fire lit", "жара": "fire hot",
    "клоун": "clown", "дурак": "clown silly", "мозг": "big brain mind blown",
    "деньги": "money rich", "работа": "typing working computer", "код": "coding hacker",
    "игра": "gaming", "сон": "sleeping", "паника": "panic screaming", "страшно": "scared",
    "сарказм": "sarcastic eye roll", "ирония": "eye roll sarcastic", "ухмылка": "smirk",
    "подмигнул": "wink", "пожимаю": "shrug idk", "хз": "shrug confused", "непонятно": "confused",
    "допустим": "okay sure shrug", "ладно": "okay fine", "вайб": "vibing chill",
    "расслабон": "chilling relaxing", "взрыв": "explosion boom",
}


def record_sent_doc(chat_id: int, doc_id: int, *, msg_id: int = 0, kind: str = "sticker") -> None:
    if not doc_id:
        return
    dq = _RECENT_SENT_BY_CHAT.setdefault(int(chat_id), deque(maxlen=_RECENT_MAX))
    dq.append(int(doc_id))
    if int(msg_id or 0) > 0:
        key = (int(chat_id), int(msg_id))
        if len(_SENT_MSG_ORDER) >= _SENT_MSG_ORDER.maxlen:
            old = _SENT_MSG_ORDER.popleft()
            _SENT_MSG_TO_DOC.pop(old, None)
        _SENT_MSG_ORDER.append(key)
        _SENT_MSG_TO_DOC[key] = (str(kind or "sticker"), int(doc_id))


def lookup_sent_msg_doc(chat_id: int, msg_id: int) -> Optional[tuple[str, int]]:
    return _SENT_MSG_TO_DOC.get((int(chat_id), int(msg_id)))


def get_recent_sent_docs(chat_id: int) -> set[int]:
    dq = _RECENT_SENT_BY_CHAT.get(int(chat_id))
    return set(dq) if dq else set()


_JUNK_STICKER_RE = re.compile(
    r"(?:т[её]мн\w+\s+круг\s+с\s+надписью\s+[«\"']?@|"
    r"логотип\s+(?:канала|бота)|реклам\w+\s+(?:канала|стикер|бота)|"
    r"подпишись\s+на|больше\s+стик(?:ер)?ов\s+тут|"
    r"размыт\w+\s+(?:бел\w+|т[её]мн\w+|ч[её]рн\w+|сер\w+)?\s*изображени\w+\s+с\s+(?:\S+\s+){1,4}пятн|"
    r"неч[её]тк\w+\s+смазанн\w+|пуст(?:ой|ое)\s+(?:ч[её]рн|бел|прозрачн)\w+\s+(?:квадрат|фон|изображ)|"
    r"сплошной\s+фон\s+без\s+объект)",
    re.I,
)
_NSFW_MEDIA_RE = re.compile(
    r"(?:порн|секс|обнаж[её]н|гол(?:ая|ый|ые|ую)\b|эротик|хентай|hentai|nsfw|18\+|"
    r"презерватив|письк|член|вагин|груд[ьи]\s+обнаж|б[лп]я(?:ть|д)|ху[йяею]|пизд|еб(?:а|у|и|ё)|трах)",
    re.I,
)
_NON_MEME_SCREENSHOT_RE = re.compile(
    r"(?:скриншот\s+(?:мобильного|музыкального|приложения|игрового|текстовой\s+игры|интерфейса|чата|переписки|кода|терминала|браузера|настроек|сайта)|"
    r"фото\s+экрана\s+(?:игрового\s+интерфейса|телефона|монитора|ноутбука)|"
    r"интерфейс\s+(?:игры|приложения|плеера)|список\s+треков|плейлист)",
    re.I,
)
_MEME_POSITIVE_RE = re.compile(
    r"(?:мем\b|мемн|meme|демотиватор|прикол|реакц|шаблон|комикс|карикатур|пароди|постирон|шитпост|"
    r"ачивк|тирлист|надпис[ьи]\s+[«\"']|подпис[ьи]\s+[«\"']|с\s+текстом\s+[«\"']|текст\s*[:«\"'])",
    re.I,
)


def is_junk_sticker(row: dict[str, Any]) -> bool:
    """True when a sticker is a broken/blurry artifact or channel promo stub (e.g. '@TgSticker' circle)."""
    if not isinstance(row, dict):
        return True
    desc = str(row.get("description") or "").strip()
    ocr = str(row.get("ocr_text") or "").strip()
    if not desc:
        return False
    if _JUNK_STICKER_RE.search(desc):
        return True
    ocr_low = ocr.lower()
    if ocr_low and any(tok in ocr_low for tok in ("@tgsticker", "@stckrrobot", "t.me/", "подпишись")):
        # Allow genuine meme/character stickers that merely have a watermark; drop pure promo circles/logos.
        desc_l = desc.lower()
        if any(w in desc_l for w in ("круг", "логотип", "надпись", "баннер", "текст на", "кнопка")) and not any(
            w in desc_l for w in ("кот", "кошк", "собак", "персонаж", "девушк", "мужчин", "человек", "хомяк", "аниме", "лицо", "смайл")
        ):
            return True
    return False


@lru_cache(maxsize=16384)
def _is_nsfw_media_text(*fields: str) -> bool:
    return bool(_NSFW_MEDIA_RE.search(" ".join(fields)))


def is_nsfw_media_row(row: dict[str, Any]) -> bool:
    """Heuristic check for adult/profane sticker or GIF metadata (used when borrowing cross-chat GIFs into SFW chats)."""
    return _is_nsfw_media_text(
        *(str(row.get(k) or "") for k in ("description", "mood_tags", "query_hint", "ocr_text", "title", "tags"))
    )


def is_meme_vault_candidate(item: dict[str, Any]) -> bool:
    """Keep actual memes/reactions in 'ЛОКАЛЬНЫЕ МЕМЫ ЭТОГО ЧАТА' while filtering out game/player screenshots & plain photos."""
    if not isinstance(item, dict):
        return False
    src_kind = str(item.get("source_kind") or "").strip().lower()
    media_kind = str(item.get("media_kind") or "").strip().lower()
    title = str(item.get("title") or "").strip()
    tags = str(item.get("tags") or "").strip()
    note = str(item.get("note") or "").strip()
    vis = str(item.get("vision_desc") or item.get("description") or "").strip()
    hay = f"{title} {tags} {note} {vis}"
    # Explicit non-meme technical screenshots (music player, EraUma UI, code screens) unless explicitly saved as a meme
    if _NON_MEME_SCREENSHOT_RE.search(hay) and not re.search(r"\b(?:мем|meme|прикол)\b", f"{title} {tags} {note}", re.I):
        return False
    if media_kind == "sticker":
        return True
    if src_kind == "manual" and not title.lower().startswith(("фото от", "картинка от", "скриншот")):
        return True
    if _MEME_POSITIVE_RE.search(hay):
        return True
    return False


def is_blind_sticker_desc(row: dict[str, Any]) -> bool:
    """True when a sticker has only a generic placeholder description (e.g. 'Lady Noir (🚗)')."""
    if int(row.get("vision_done") or 0) == 1:
        desc_v = str(row.get("description") or "").strip()
        if len(desc_v) >= 10:
            return False
    desc = str(row.get("description") or "").strip()
    if not desc or len(desc) < 6:
        return True
    p_title = str(row.get("pack_title") or "").strip()
    p_short = str(row.get("pack_short") or "").strip()
    if desc.startswith(("Стикер ", "Избранные ", "Недавние ", "Избранные аккаунта")):
        return True
    if p_title and (desc == p_title or desc.startswith(f"{p_title} (")):
        return True
    if p_short and (desc == p_short or desc.startswith(f"{p_short} (")):
        return True
    return False


def is_blind_gif_desc(row: dict[str, Any]) -> bool:
    if int(row.get("vision_done") or 0) == 1 and len(str(row.get("description") or "").strip()) >= 8:
        return False
    desc = str(row.get("description") or "").strip()
    return len(desc) < 8 or desc.startswith(("GIF ", "Гифка ", "Сохранённая гифка"))


def format_all_sticker_packs_summary(stickers: Sequence[dict[str, Any]], *, max_chars: int = 900) -> str:
    """Compact inventory of ALL installed sticker packs so Slavik sees every pack he owns."""
    if not stickers:
        return ""
    pk_counts: dict[str, tuple[str, int, int]] = {}  # pack_short -> (title, total, described)
    chat_extra = 0
    for r in stickers:
        if int(r.get("chat_scope") or 0) != 0:
            chat_extra += 1
            continue
        ps = str(r.get("pack_short") or "default").strip()
        pt = re.sub(r"\s+", " ", str(r.get("pack_title") or ps)).strip()[:26]
        prev_t, prev_c, prev_d = pk_counts.get(ps, (pt, 0, 0))
        described = 0 if is_blind_sticker_desc(r) else 1
        pk_counts[ps] = (prev_t or pt, prev_c + 1, prev_d + described)
    ordered = sorted(pk_counts.items(), key=lambda kv: (-kv[1][1], kv[0].lower()))
    total_acc = sum(v[1] for v in pk_counts.values())
    hdr = f"всего {len(ordered)} паков ({total_acc} стик." + (f" + {chat_extra} из чата" if chat_extra else "") + "): "
    parts: list[str] = []
    cur_len = len(hdr)
    for ps, (pt, cnt, _desc_c) in ordered:
        tok = f"{pt} [{ps}: {cnt}]" if pt.lower() != ps.lower() else f"{ps} [{cnt}]"
        if cur_len + len(tok) + 2 > max_chars:
            rem = len(ordered) - len(parts)
            if rem > 0:
                parts.append(f"+ещё {rem} паков")
            break
        parts.append(tok)
        cur_len += len(tok) + 2
    return hdr + ", ".join(parts)


def _load_badge_font(size: int = 16) -> ImageFont.ImageFont:
    for p in (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ):
        if Path(p).is_file():
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def build_labeled_contact_sheet(
    images: Sequence[Image.Image],
    *,
    cols: int = 4,
    tile_size: int = 192,
    start_idx: int = 1,
    quality: int = 88,
) -> bytes:
    """Composite up to 16 RGBA/RGB sticker or GIF frames onto a light backdrop with clear [1]..[N] badges."""
    if not images:
        return b""
    n = len(images)
    c = max(1, min(int(cols), n))
    rows = math.ceil(n / c)
    pad = 8
    w = c * tile_size + (c + 1) * pad
    h = rows * tile_size + (rows + 1) * pad
    sheet = Image.new("RGB", (w, h), (240, 242, 246))
    draw = ImageDraw.Draw(sheet)
    font = _load_badge_font(16)

    for i, raw_im in enumerate(images):
        rr, cc = divmod(i, c)
        x0 = pad + cc * (tile_size + pad)
        y0 = pad + rr * (tile_size + pad)
        draw.rectangle([x0 - 1, y0 - 1, x0 + tile_size, y0 + tile_size], outline=(210, 214, 222), width=1)
        try:
            im = raw_im.convert("RGBA")
            im.thumbnail((tile_size - 6, tile_size - 6), Image.Resampling.LANCZOS)
            bg = Image.new("RGBA", (tile_size, tile_size), (245, 247, 250, 255))
            ox = (tile_size - im.width) // 2
            oy = (tile_size - im.height) // 2
            bg.alpha_composite(im, (ox, oy))
            sheet.paste(bg.convert("RGB"), (x0, y0))
        except Exception:
            pass
        lbl = f"[{start_idx + i}]"
        bb = draw.textbbox((0, 0), lbl, font=font)
        tw, th = max(24, bb[2] - bb[0] + 10), max(18, bb[3] - bb[1] + 6)
        draw.rectangle([x0 + 2, y0 + 2, x0 + 2 + tw, y0 + 2 + th], fill=(22, 26, 36))
        draw.text((x0 + 7, y0 + 4), lbl, fill=(255, 220, 70), font=font)

    out = io.BytesIO()
    sheet.save(out, format="JPEG", quality=quality, optimize=True)
    return out.getvalue()


def _extract_video_midframe_pil(raw_video: bytes) -> Optional[Image.Image]:
    """Extract a crisp representative PNG frame from MP4/WebM/GIF bytes via ffmpeg."""
    if not raw_video or len(raw_video) < 256 or not shutil.which("ffmpeg"):
        return None
    try:
        with tempfile.TemporaryDirectory(prefix="sg_fr_") as td:
            inp = Path(td) / "in.bin"
            outp = Path(td) / "f.png"
            inp.write_bytes(raw_video)
            # Try 0.35s first, fall back to 0.0s for very short clips
            for ss in ("0.35", "0.0"):
                proc = subprocess.run(
                    [
                        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                        "-ss", ss, "-i", str(inp), "-frames:v", "1",
                        "-vf", "scale=320:-2:flags=lanczos", str(outp),
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=12,
                )
                if proc.returncode == 0 and outp.is_file() and outp.stat().st_size > 100:
                    with Image.open(outp) as im:
                        return im.convert("RGBA").copy()
    except Exception:
        return None
    return None


def _bytes_to_pil(raw: bytes, mime: str = "") -> Optional[Image.Image]:
    if not raw or len(raw) < 64:
        return None
    m = (mime or "").lower()
    if m.startswith("video/") or m in ("application/x-tgsticker",):
        return _extract_video_midframe_pil(raw)
    try:
        with Image.open(io.BytesIO(raw)) as im:
            # For animated GIF/WebP, jump near the middle frame for better visual representation
            n_frames = int(getattr(im, "n_frames", 1) or 1)
            if n_frames > 1:
                try:
                    im.seek(min(n_frames - 1, max(0, n_frames // 3)))
                except Exception:
                    pass
            return im.convert("RGBA").copy()
    except Exception:
        return _extract_video_midframe_pil(raw)


def ocr_sticker_pil(im: Image.Image) -> str:
    """Fast optional local Tesseract OCR on a single sticker image (returns '' if tesseract unavailable)."""
    if not shutil.which("tesseract"):
        return ""
    try:
        rgba = im.convert("RGBA")
        # Composite on light backdrop & upscale slightly for small meme captions
        scale = 2 if max(rgba.size) < 280 else 1
        w, h = rgba.width * scale, rgba.height * scale
        bg = Image.new("RGBA", (w, h), (255, 255, 255, 255))
        fg = rgba.resize((w, h), Image.Resampling.LANCZOS) if scale > 1 else rgba
        bg.alpha_composite(fg)
        buf = io.BytesIO()
        bg.convert("RGB").save(buf, format="PNG")
        proc = subprocess.run(
            ["tesseract", "stdin", "stdout", "-l", "rus+eng", "--psm", "6"],
            input=buf.getvalue(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if proc.returncode != 0:
            return ""
        raw_txt = proc.stdout.decode("utf-8", errors="ignore")
        cleaned = re.sub(r"\s+", " ", raw_txt).strip()
        # Filter out pure symbol/1-char OCR noise
        alnum = re.findall(r"[A-Za-zА-Яа-яЁё0-9]{2,}", cleaned)
        if not alnum or sum(len(t) for t in alnum) < 3:
            return ""
        return " ".join(alnum)[:140]
    except Exception:
        return ""


async def extract_doc_preview_image(client: Any, doc: Any) -> Optional[Image.Image]:
    """Download a crisp preview PIL image for any Telegram sticker or GIF Document."""
    if client is None or doc is None:
        return None
    mime = str(getattr(doc, "mime_type", "") or "").lower()
    size = int(getattr(doc, "size", 0) or 0)
    thumbs = list(getattr(doc, "thumbs", None) or [])
    # 1. Static image sticker (WebP / PNG / JPEG <= 512 KB) -> full crisp image
    if mime in ("image/webp", "image/png", "image/jpeg") and (size == 0 or size <= 600_000):
        try:
            raw = await asyncio.wait_for(client.download_media(doc, file=bytes), timeout=12.0)
            if isinstance(raw, (bytes, bytearray)) and raw:
                im = await asyncio.to_thread(_bytes_to_pil, bytes(raw), mime)
                if im is not None:
                    return im
        except Exception:
            pass
    # 2. Animated TGS / WebM video sticker / MP4 GIF -> try largest photo thumb first (super fast!)
    if thumbs:
        for tidx in (-1, 0):
            try:
                raw_t = await asyncio.wait_for(client.download_media(doc, thumb=tidx, file=bytes), timeout=10.0)
                if isinstance(raw_t, (bytes, bytearray)) and len(raw_t) > 100:
                    im = await asyncio.to_thread(_bytes_to_pil, bytes(raw_t), "image/jpeg")
                    if im is not None:
                        return im
            except Exception:
                continue
    # 3. Fallback for video stickers / compact GIFs without static thumb -> download & ffmpeg midframe
    if size <= 3_500_000 and mime != "application/x-tgsticker":
        try:
            raw_v = await asyncio.wait_for(client.download_media(doc, file=bytes), timeout=15.0)
            if isinstance(raw_v, (bytes, bytearray)) and raw_v:
                return await asyncio.to_thread(_bytes_to_pil, bytes(raw_v), mime or "video/mp4")
        except Exception:
            pass
    return None


def _parse_json_obj(raw: str) -> dict[str, Any]:
    s = (raw or "").strip()
    if not s:
        return {}
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.I | re.S).strip()
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        pass
    m = re.search(r"\{[\s\S]*\}", s)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            pass
    return {}


async def _describe_sheet_batch(
    llm: Any,
    sheet_jpg: bytes,
    items_meta: list[dict[str, str]],
    *,
    kind: str,
    model: str,
    fallback_models: Optional[list[str]] = None,
    check_sfw_safety: bool = False,
) -> dict[str, dict[str, Any]]:
    """Run 1 Vision+OCR call over a numbered 1..N contact sheet and return {index_str: {desc, tags, ocr, safe}}."""
    if not sheet_jpg or not items_meta or llm is None:
        return {}
    n = len(items_meta)
    hints = "\n".join(
        f"[{i}] {m.get('hint', '')}"
        for i, m in enumerate(items_meta, 1)
    )
    noun = "стикеров Telegram" if kind == "sticker" else "GIF-анимаций Telegram"
    safe_clause = (
        ', "safe": true/false (false если на стикере 18+/порно/обнажёнка/жесть/ненависть, иначе true)'
        if check_sfw_safety
        else ""
    )
    prompt = (
        f"На картинке контакт-лист из {n} {noun} с жёлтыми номерами [1]..[{n}] в левом верхнем углу.\n"
        f"Подсказки (эмодзи/пак/OCR):\n{hints}\n\n"
        "Верни ТОЛЬКО валидный JSON-объект без markdown-блоков, где ключи — строки \"1\"..\"N\", а значения:\n"
        "{\"desc\": \"кратко по-русски (6-14 слов): кто/что изображено, эмоция/выражение, для какой реакции в чате подходит\", "
        "\"ocr\": \"точный видимый текст на картинке (или пустая строка если текста нет)\", "
        f"\"tags\": \"5-8 русских ключевых слов/эмоций через пробел\"{safe_clause}}}\n"
        "Опиши каждый номер честно и конкретно (не копируй название пака вместо описания!)."
    )
    try:
        kw_vis: dict[str, Any] = {"mime_type": "image/jpeg", "prompt": prompt, "model": model}
        if fallback_models:
            kw_vis["fallback_models"] = fallback_models
        if not check_sfw_safety:
            kw_vis["allow_nsfw"] = True
        txt = await llm.vision_describe(sheet_jpg, **kw_vis)
    except Exception as e:
        log.warning("Sticker/GIF batch Vision failed (%s, n=%d): %s", kind, n, e)
        return {}
    parsed = _parse_json_obj(txt or "")
    out: dict[str, dict[str, Any]] = {}
    for i in range(1, n + 1):
        val = parsed.get(str(i)) or parsed.get(f"[{i}]")
        if isinstance(val, dict):
            d = re.sub(r"\s+", " ", str(val.get("desc") or val.get("description") or "")).strip()[:200]
            t = re.sub(r"\s+", " ", str(val.get("tags") or val.get("mood_tags") or "")).strip()[:160]
            o = re.sub(r"\s+", " ", str(val.get("ocr") or "")).strip()[:140]
            safe_v = bool(val.get("safe", False)) if check_sfw_safety else True
            if d:
                out[str(i)] = {"desc": d, "tags": t, "ocr": o, "safe": safe_v}
        elif isinstance(val, str) and len(val.strip()) >= 5:
            out[str(i)] = {
                "desc": re.sub(r"\s+", " ", val).strip()[:200],
                "tags": "",
                "ocr": "",
                "safe": (False if check_sfw_safety else True),
            }
    return out


async def index_stickers_and_gifs_in_vec(
    db: Any,
    vec_mem: Any,
    *,
    stickers: Optional[Sequence[dict[str, Any]]] = None,
    gifs: Optional[Sequence[dict[str, Any]]] = None,
    is_busy: Optional[Any] = None,
) -> dict[str, int]:
    """Index all approved stickers & saved GIFs into HybridVectorMemory (BM25 + gemini-embedding-2)."""
    if vec_mem is None:
        return {"stickers_vec": 0, "gifs_vec": 0}
    st_rows = list(stickers) if stickers is not None else await db.list_stickers(approved_only=True)
    gf_rows = list(gifs) if gifs is not None else await db.list_saved_gifs(approved_only=True)

    st_items: list[dict[str, Any]] = []
    for r in st_rows:
        did = int(r.get("doc_id") or 0)
        if not did:
            continue
        parts = [
            str(r.get("alt_emoji") or ""),
            str(r.get("description") or ""),
            (f"текст: {r.get('ocr_text')}" if r.get("ocr_text") else ""),
            str(r.get("mood_tags") or ""),
            str(r.get("pack_title") or ""),
            str(r.get("pack_short") or ""),
        ]
        body = " | ".join(p.strip() for p in parts if p and p.strip())
        if len(body) < 4:
            continue
        st_items.append({
            "chat_id": int(r.get("chat_scope") or 0),
            "thread_id": 0,
            "kind": "sticker",
            "ref_id": did,
            "ts": float(r.get("created_at") or time.time()),
            "author": f"стикер {r.get('alt_emoji') or ''} [{r.get('pack_short') or ''}]"[:64],
            "text": body[:600],
        })

    gf_items: list[dict[str, Any]] = []
    for r in gf_rows:
        did = int(r.get("doc_id") or 0)
        if not did:
            continue
        parts = [
            str(r.get("description") or ""),
            str(r.get("mood_tags") or ""),
            str(r.get("query_hint") or ""),
        ]
        body = " | ".join(p.strip() for p in parts if p and p.strip())
        if len(body) < 4:
            continue
        gf_items.append({
            "chat_id": int(r.get("chat_scope") or 0),
            "thread_id": 0,
            "kind": "gif",
            "ref_id": did,
            "ts": float(r.get("created_at") or time.time()),
            "author": f"гифка [{r.get('source') or 'gif'}]"[:64],
            "text": body[:600],
        })

    async def _index_chunked(items: list[dict[str, Any]]) -> int:
        total = 0
        for idx_c in range(0, len(items), 40):
            if callable(is_busy):
                for _ in range(15):
                    if not is_busy():
                        break
                    await asyncio.sleep(0.5)
            total += int(await vec_mem.index_items(items[idx_c : idx_c + 40]))
            if idx_c + 40 < len(items):
                await asyncio.sleep(0.05)
        return total

    n_st = await _index_chunked(st_items) if st_items else 0
    n_gf = await _index_chunked(gf_items) if gf_items else 0
    return {"stickers_vec": int(n_st), "gifs_vec": int(n_gf)}


async def restore_gif_sources(client: Any, db: Any) -> dict[str, int]:
    """Give old chat GIFs back a message to renew them from. Telegram's file_reference lives for hours, and only a message
    with the same file can renew it. On 01.01 1010 of 1435 chat GIFs had none: offered every turn, impossible to send."""
    from telethon.tl.types import InputMessagesFilterGif

    lost: dict[int, dict[int, float]] = {}
    for row in await db.list_saved_gifs(approved_only=True):
        if row["source"] == "chat" and row["chat_scope"] and not row["source_msg_id"] and row["ref_error_kind"] != "source_gone":
            lost.setdefault(int(row["chat_scope"]), {})[int(row["doc_id"])] = float(row["created_at"])
    found = gone = 0
    for chat_id, wanted in lost.items():
        oldest = min(wanted.values()) - 300.0  # a GIF is learned seconds after its message, never before it
        try:
            async for msg in client.iter_messages(chat_id, filter=InputMessagesFilterGif(), wait_time=1):
                if not wanted or msg.date.timestamp() < oldest:
                    break
                doc = msg.document
                if doc is None or wanted.pop(int(doc.id), None) is None:
                    continue
                await db.upsert_saved_gif(
                    doc_id=int(doc.id), access_hash=int(doc.access_hash), chat_scope=chat_id, source="chat",
                    file_reference_b64=base64.b64encode(doc.file_reference).decode("ascii"),
                    mime_type=str(doc.mime_type or "video/mp4"), source_chat_id=chat_id, source_msg_id=int(msg.id),
                )
                found += 1
        except Exception as exc:
            log.info("GIF sources of chat %s not checked to the end: %s", chat_id, exc)
            continue
        for doc_id in wanted:
            await db.mark_saved_gif_ref_failure(doc_id, "source_gone")
            gone += 1
    if lost:
        log.info("GIF sources: %d found, %d gone", found, gone)
    return {"found": found, "gone": gone}


async def sync_all_account_stickers_and_gifs(
    client: Any,
    db: Any,
    llm: Any,
    settings: Any,
    vec_mem: Any = None,
    *,
    max_packs: int = 100,
    max_per_pack: int = 120,
    describe_with_vision: bool = False,
    max_vision_batches: int = 40,
    batch_size: int = 16,
    enable_ocr: bool = True,
    is_busy: Optional[Any] = None,
) -> dict[str, Any]:
    """Index ALL installed sticker packs (up to 120/pack — full packs!) + faved/recent stickers + Saved GIFs,
    batch-describe blind items via 4x4 Vision contact sheets + OCR, and push into HybridVectorMemory."""
    if client is None:
        return {"packs": 0, "stickers": 0, "gifs": 0, "described_stickers": 0, "described_gifs": 0}

    from telethon.tl.functions.messages import (
        GetAllStickersRequest,
        GetFavedStickersRequest,
        GetRecentStickersRequest,
        GetSavedGifsRequest,
        GetStickerSetRequest,
    )
    from telethon.tl.types import DocumentAttributeSticker, InputStickerSetID
    from .tool_domains.batch_helpers import enrich_sticker_mood_tags

    existing_st = {int(r["doc_id"]): r for r in await db.list_stickers(approved_only=False)}
    existing_gf = {int(r["doc_id"]): r for r in await db.list_saved_gifs(approved_only=False)}

    seen_doc_ids: set[int] = set()
    doc_objects: dict[int, Any] = {}
    gif_objects: dict[int, Any] = {}
    packs_synced = 0
    stickers_synced = 0
    gifs_synced = 0

    async def _ingest_sticker_doc(
        doc: Any,
        p_short: str,
        p_title: str,
        alt_hint: str = "",
        bonus_tag: str = "",
        *,
        skip_if_seen: bool = False,
        set_id: int = 0,
        set_access_hash: int = 0,
    ) -> None:
        nonlocal stickers_synced
        if not doc or not getattr(doc, "id", None):
            return
        did = int(doc.id)
        if skip_if_seen and did in seen_doc_ids:
            return
        seen_doc_ids.add(did)
        doc_objects[did] = doc
        alt = alt_hint
        for attr in (getattr(doc, "attributes", None) or []):
            if isinstance(attr, DocumentAttributeSticker) and getattr(attr, "alt", ""):
                alt = str(attr.alt)
                if not p_short:
                    ss = getattr(attr, "stickerset", None)
                    p_short = str(getattr(ss, "short_name", "") or "")
        m_tags = enrich_sticker_mood_tags(alt, f"{p_title} {bonus_tag}".strip())
        prev_row = existing_st.get(did)
        keep_prev = bool(prev_row and not is_blind_sticker_desc(prev_row))
        desc = str(prev_row["description"]) if keep_prev else f"{p_title or p_short or 'Стикер'} ({alt or '🎭'})"
        await db.upsert_sticker(
            doc_id=did,
            access_hash=int(doc.access_hash),
            file_reference_b64=base64.b64encode(getattr(doc, "file_reference", b"") or b"").decode("ascii"),
            pack_short=p_short or "account_fav",
            pack_title=p_title or p_short or "Избранные аккаунта",
            alt_emoji=alt,
            description=desc,
            mood_tags=(str(prev_row["mood_tags"]) if (keep_prev and prev_row and prev_row.get("mood_tags")) else m_tags),
            mime_type=getattr(doc, "mime_type", None) or "image/webp",
            approved=1,
            added_by=int(getattr(settings, "owner_id", 0) or 0),
            preserve_rejected=True,
            preserve_existing_meta=True,
            chat_scope=0,
            vision_done=(1 if keep_prev else 0),
            set_id=int(set_id or 0),
            set_access_hash=int(set_access_hash or 0),
        )
        stickers_synced += 1

    async def _yield_if_busy() -> None:
        if not callable(is_busy):
            return
        for _ in range(20):
            if not is_busy():
                return
            await asyncio.sleep(0.5)

    # 1. ALL installed sticker packs (full packs, no arbitrary 20-sticker cap!)
    try:
        all_st = await client(GetAllStickersRequest(hash=0))
        for sset in (getattr(all_st, "sets", None) or [])[:max_packs]:
            await _yield_if_busy()
            try:
                s_short = str(getattr(sset, "short_name", "") or "")
                s_title = str(getattr(sset, "title", "") or s_short)
                full_set = await client(
                    GetStickerSetRequest(
                        stickerset=InputStickerSetID(id=int(sset.id), access_hash=int(sset.access_hash)),
                        hash=0,
                    )
                )
                alt_map: dict[int, str] = {}
                for pk in (getattr(full_set, "packs", None) or []):
                    for did in (getattr(pk, "documents", None) or []):
                        alt_map.setdefault(int(did), str(getattr(pk, "emoticon", "") or ""))
                for doc in (getattr(full_set, "documents", None) or [])[:max_per_pack]:
                    await _ingest_sticker_doc(
                        doc, s_short, s_title, alt_map.get(int(doc.id), ""),
                        set_id=int(sset.id), set_access_hash=int(sset.access_hash),
                    )
                packs_synced += 1
                await asyncio.sleep(0.05)
            except Exception as pe:
                log.debug("Account sticker pack sync skipped (%s): %s", getattr(sset, "short_name", "?"), pe)
    except Exception as ae:
        log.debug("GetAllStickersRequest skipped: %s", ae)

    # 2. Faved & recent stickers
    for req_obj, tag_lbl, p_lbl in (
        (GetFavedStickersRequest(hash=0), "избранное любимый", "Избранные стикеры"),
        (GetRecentStickersRequest(hash=0, attached=False), "недавние частые", "Недавние стикеры"),
    ):
        try:
            r_res = await client(req_obj)
            for doc in (getattr(r_res, "stickers", None) or [])[:40]:
                await _ingest_sticker_doc(doc, "", p_lbl, "", bonus_tag=tag_lbl, skip_if_seen=True)
        except Exception:
            pass

    # 3. Saved GIFs on the account
    try:
        sg_res = await client(GetSavedGifsRequest(hash=0))
        for gdoc in (getattr(sg_res, "gifs", None) or [])[:120]:
            if not gdoc or not getattr(gdoc, "id", None):
                continue
            gdid = int(gdoc.id)
            gif_objects[gdid] = gdoc
            prev_g = existing_gf.get(gdid)
            keep_g = bool(prev_g and not is_blind_gif_desc(prev_g))
            await db.upsert_saved_gif(
                doc_id=gdid,
                access_hash=int(gdoc.access_hash),
                file_reference_b64=base64.b64encode(getattr(gdoc, "file_reference", b"") or b"").decode("ascii"),
                chat_scope=0,
                source="account",
                description=(str(prev_g["description"]) if keep_g else ""),
                mood_tags=(str(prev_g["mood_tags"]) if keep_g else ""),
                mime_type=str(getattr(gdoc, "mime_type", None) or "video/mp4"),
                approved=1,
                vision_done=(1 if keep_g else 0),
            )
            gifs_synced += 1
    except Exception as ge:
        log.debug("GetSavedGifsRequest skipped: %s", ge)
    try:
        await _yield_if_busy()
        await restore_gif_sources(client, db)
    except Exception as re_:
        log.warning("GIF sources not restored: %s", re_)

    described_stickers = 0
    described_gifs = 0

    # 4. Batch 4x4 Vision + OCR describing for all blind stickers & GIFs
    # Prefer Meta Muse Ember 1.1 (:free -> paid $0.10/$0.50 fallback) for ultra-crisp Russian OCR + Vision!
    if describe_with_vision and llm is not None:
        g_vis_set = str(await db.get_setting("vision_model", "") or "").strip()
        base_vis_mdl = g_vis_set or await db.get_setting("aux_model", getattr(settings, "default_aux_model", ""))
        from .llm import preferred_muse_vision_fallbacks, preferred_muse_vision_model
        _explicit_non_muse = bool(g_vis_set and "muse-ember" not in g_vis_set.lower() and "muse-spark" not in g_vis_set.lower())
        pref_muse = "" if _explicit_non_muse else preferred_muse_vision_model(settings)
        vis_mdl = pref_muse or base_vis_mdl
        vis_fb = preferred_muse_vision_fallbacks(settings, base_vis_mdl) if pref_muse else None
        all_st_rows = await db.list_stickers(approved_only=True)
        blind_st = [r for r in all_st_rows if is_blind_sticker_desc(r) and int(r["doc_id"]) in doc_objects]
        batches_budget = int(max_vision_batches) if int(max_vision_batches) > 0 else 10_000
        batches_used = 0

        for start in range(0, len(blind_st), max(1, batch_size)):
            if batches_used >= batches_budget:
                break
            await _yield_if_busy()
            chunk = blind_st[start : start + batch_size]
            imgs: list[Image.Image] = []
            metas: list[dict[str, Any]] = []
            # Parallel thumbnail download (4 concurrent) so Telegram stays happy & fast
            dl_sem = asyncio.Semaphore(4)

            async def _prep_one_st(row: dict[str, Any]) -> Optional[tuple[dict[str, Any], Image.Image, str]]:
                did_i = int(row["doc_id"])
                async with dl_sem:
                    im = await extract_doc_preview_image(client, doc_objects.get(did_i))
                if im is None:
                    return None
                ocr_s = await asyncio.to_thread(ocr_sticker_pil, im) if enable_ocr else ""
                return row, im, ocr_s

            prepped = await asyncio.gather(*(_prep_one_st(r) for r in chunk), return_exceptions=True)
            for p_res in prepped:
                if isinstance(p_res, tuple):
                    row, im, ocr_s = p_res
                    imgs.append(im)
                    metas.append({
                        "row": row,
                        "ocr": ocr_s,
                        "hint": f"эмодзи={row.get('alt_emoji') or '?'}, пак=«{row.get('pack_title') or row.get('pack_short')}»"
                                + (f", OCR=«{ocr_s}»" if ocr_s else ""),
                    })
            if not imgs:
                continue
            sheet = await asyncio.to_thread(build_labeled_contact_sheet, imgs, cols=4, tile_size=192)
            batches_used += 1
            res_map = await _describe_sheet_batch(llm, sheet, metas, kind="sticker", model=vis_mdl, fallback_models=vis_fb)
            for idx_1, meta in enumerate(metas, 1):
                got = res_map.get(str(idx_1))
                if not got or not got.get("desc"):
                    continue
                row = meta["row"]
                did_i = int(row["doc_id"])
                # Prefer Vision OCR over noisy Tesseract when Vision read stylized meme text cleanly!
                ocr_s = got.get("ocr") or meta["ocr"]
                merged_tags = " ".join(dict.fromkeys((
                    f"{row.get('alt_emoji') or ''} {got.get('tags') or ''} {row.get('mood_tags') or ''}"
                ).split()))[:200]
                await db.update_sticker_meta(
                    did_i,
                    got["desc"],
                    merged_tags,
                    int(row.get("approved", 1)),
                    ocr_text=ocr_s,
                    vision_done=1,
                )
                described_stickers += 1

        # Also batch-describe blind Saved GIFs (up to 12 per contact sheet)
        all_gf_rows = await db.list_saved_gifs(approved_only=True)
        blind_gf = [r for r in all_gf_rows if is_blind_gif_desc(r) and int(r["doc_id"]) in gif_objects]
        for start in range(0, len(blind_gf), 12):
            if batches_used >= batches_budget:
                break
            await _yield_if_busy()
            chunk = blind_gf[start : start + 12]
            imgs_g: list[Image.Image] = []
            metas_g: list[dict[str, Any]] = []
            dl_sem_g = asyncio.Semaphore(4)

            async def _prep_one_gf(row: dict[str, Any]) -> Optional[tuple[dict[str, Any], Image.Image]]:
                async with dl_sem_g:
                    im = await extract_doc_preview_image(client, gif_objects.get(int(row["doc_id"])))
                return (row, im) if im is not None else None

            prepped_g = await asyncio.gather(*(_prep_one_gf(r) for r in chunk), return_exceptions=True)
            for pg in prepped_g:
                if isinstance(pg, tuple):
                    row, im = pg
                    imgs_g.append(im)
                    metas_g.append({"row": row, "hint": f"источник={row.get('source') or 'gif'}" + (f", запрос={row.get('query_hint')}" if row.get("query_hint") else "")})
            if not imgs_g:
                continue
            sheet_g = await asyncio.to_thread(build_labeled_contact_sheet, imgs_g, cols=4, tile_size=192)
            batches_used += 1
            res_g = await _describe_sheet_batch(llm, sheet_g, metas_g, kind="gif", model=vis_mdl, fallback_models=vis_fb)
            for idx_1, meta in enumerate(metas_g, 1):
                got = res_g.get(str(idx_1))
                if not got or not got.get("desc"):
                    continue
                row = meta["row"]
                await db.update_saved_gif_meta(
                    int(row["doc_id"]),
                    got["desc"],
                    got.get("tags") or str(row.get("mood_tags") or ""),
                    int(row.get("approved", 1)),
                    vision_done=1,
                )
                described_gifs += 1

    # 5. Vector-index all approved stickers & GIFs for instant semantic search!
    vec_stats = await index_stickers_and_gifs_in_vec(db, vec_mem, is_busy=is_busy)
    log.info(
        "Full sticker/GIF sync complete: packs=%d stickers=%d (vision+%d) gifs=%d (vision+%d) vec=%s",
        packs_synced, stickers_synced, described_stickers, gifs_synced, described_gifs, vec_stats,
    )
    return {
        "packs": packs_synced,
        "stickers": stickers_synced,
        "gifs": gifs_synced,
        "described_stickers": described_stickers,
        "described_gifs": described_gifs,
        **vec_stats,
    }


async def search_stickers_hybrid(
    db: Any,
    vec_mem: Any,
    *,
    query: str = "",
    emoji: str = "",
    pack: str = "",
    chat_id: int = 0,
    limit: int = 8,
    recent_doc_ids: Optional[set[int]] = None,
    favorite_doc_ids: Optional[set[int]] = None,
    use_vector: bool = True,
) -> tuple[list[dict[str, Any]], float]:
    """Hybrid semantic (vec_index) + lexical/emoji/OCR/pack search across ALL account + chat stickers.
    Returns (ranked_sticker_rows, top_score)."""
    recent = set(recent_doc_ids or ()) | (get_recent_sent_docs(chat_id) if chat_id else set())
    q = (query or "").strip()
    em = (emoji or "").strip()
    pk = (pack or "").strip()

    # 1. Lexical / emoji / pack / OCR leg (instant SQLite)
    lex_rows = await db.search_stickers(
        query=q, emoji=em, pack=pk, chat_id=(int(chat_id) if chat_id else None),
        limit=max(16, limit * 2), recent_doc_ids=recent,
    )

    scores: dict[int, float] = {}
    by_id: dict[int, dict[str, Any]] = {}
    for rank, r in enumerate(lex_rows, 1):
        did = int(r["doc_id"])
        by_id[did] = r
        scores[did] = scores.get(did, 0.0) + (1.2 if (pk or em) else 0.75) / (1.0 + 0.18 * (rank - 1))

    # 2. Semantic vector + FTS5 leg via HybridVectorMemory (strictly chat_scope=0 + current chat_id!)
    lex_ids = set(by_id.keys())
    if vec_mem is not None and q and not pk:
        scopes = [0] + ([int(chat_id)] if int(chat_id or 0) != 0 else [])
        _vh_kw: dict[str, Any] = {"kinds": ["sticker"], "limit": 14, "use_rerank": False}
        if not use_vector:
            _vh_kw["use_vector"] = False
        vec_tasks = [
            vec_mem.hybrid_search(sc, q, **_vh_kw)
            for sc in scopes
        ]
        vec_results = await asyncio.gather(*vec_tasks, return_exceptions=True)
        missing_ids: list[int] = []
        vec_hits: list[tuple[int, float, int]] = []
        for vr in vec_results:
            if not isinstance(vr, dict):
                continue
            for rank, h in enumerate(vr.get("hits") or [], 1):
                did = int(h.get("ref_id") or 0)
                if not did:
                    continue
                cos = float(h.get("cosine") or 0.0)
                # Reject weak unrelated vec-only hits when lexical leg had no match for this item
                if did not in lex_ids and use_vector and cos > 0.0 and cos < 0.38:
                    continue
                vec_hits.append((did, cos, rank))
                if did not in by_id:
                    missing_ids.append(did)
        # Hydrate vector hits that didn't appear in lexical leg
        for did in list(dict.fromkeys(missing_ids))[:20]:
            row = await db.get_sticker(did)
            if row and int(row.get("approved") or 0) == 1:
                r_scope = int(row.get("chat_scope") or 0)
                if r_scope == 0 or r_scope == int(chat_id or 0):
                    by_id[did] = row
        for did, cos, rank in vec_hits:
            if did not in by_id:
                continue
            # Cosine similarity from gemini-embedding-2 typically ranges 0.35..0.85 for good semantic hits
            v_bonus = max(0.0, cos - 0.25) * 1.9 + 0.35 / (1.0 + 0.2 * (rank - 1))
            scores[did] = scores.get(did, 0.0) + v_bonus

    favs = {int(d) for d in (favorite_doc_ids or ()) if int(d or 0) > 0}
    if favs and not pk:
        for fdid in list(favs)[:12]:
            if fdid not in by_id:
                try:
                    frow = await db.get_sticker(fdid)
                    if frow and int(frow.get("approved") or 0) == 1:
                        r_sc = int(frow.get("chat_scope") or 0)
                        if r_sc == 0 or r_sc == int(chat_id or 0):
                            # Hydrate favorite sticker if query matches its text/tags or when query is empty
                            q_low = q.lower().replace("ё", "е")
                            hay_f = f"{frow.get('alt_emoji','')} {frow.get('description','')} {frow.get('mood_tags','')} {frow.get('ocr_text','')} {frow.get('pack_title','')}".lower().replace("ё", "е")
                            if not q_low or any(tok in hay_f for tok in re.findall(r"[a-zа-я0-9]{3,}", q_low)[:6]):
                                by_id[fdid] = frow
                                scores[fdid] = scores.get(fdid, 0.0) + 0.35
                except Exception:
                    pass

    if not by_id:
        return [], 0.0

    # Apply quality, personal favorite, feedback, zombie-demotion, and anti-repeat adjustments cleanly
    now_ts = time.time()
    final_list: list[tuple[float, dict[str, Any]]] = []
    for did, row in by_id.items():
        sc = scores.get(did, 0.0)
        if is_junk_sticker(row):
            sc -= 3.5
        if not is_blind_sticker_desc(row):
            sc += 0.22
        if em and em in (str(row.get("alt_emoji") or "") + " " + str(row.get("mood_tags") or "")):
            sc += 0.65
        if did in favs:
            sc += 0.55
        r_scope = int(row.get("chat_scope") or 0)
        r_ps = str(row.get("pack_short") or "").strip()
        is_legacy_zombie = bool(
            r_scope != 0
            and not (int(row.get("set_id") or 0) != 0 and int(row.get("set_access_hash") or 0) != 0)
            and (not r_ps or r_ps.isdigit() or r_ps.startswith("chat_"))
            and (now_ts - float(row.get("created_at") or 0.0)) > 3600.0
        )
        if is_legacy_zombie:
            sc -= 2.5
        sc += min(0.25, int(row.get("likes_count") or 0) * 0.06)
        sc -= min(0.25, int(row.get("use_count") or 0) * 0.02)
        if did in recent:
            sc -= 1.5
        final_list.append((sc, row))

    final_list.sort(key=lambda x: (-x[0], int(x[1]["doc_id"])))
    top_sc = float(final_list[0][0]) if final_list else 0.0
    return [r for _, r in final_list[: max(1, int(limit))]], round(top_sc, 3)


async def search_gifs_hybrid(
    db: Any,
    vec_mem: Any,
    *,
    query: str = "",
    chat_id: int = 0,
    limit: int = 6,
    recent_doc_ids: Optional[set[int]] = None,
    use_vector: bool = True,
    allow_cross_chat_safe: bool = False,
    allow_nsfw: bool = False,
) -> tuple[list[dict[str, Any]], float]:
    """Hybrid semantic + lexical search across account Saved GIFs and chat-seen GIFs."""
    recent = set(recent_doc_ids or ()) | (get_recent_sent_docs(chat_id) if chat_id else set())
    q = (query or "").strip()
    try:
        lex_rows = await db.search_saved_gifs(
            query=q, chat_id=(int(chat_id) if chat_id else None),
            limit=max(12, limit * 2), recent_doc_ids=recent,
            include_public_groups=allow_cross_chat_safe,
        )
    except TypeError:
        lex_rows = await db.search_saved_gifs(
            query=q, chat_id=(int(chat_id) if chat_id else None),
            limit=max(12, limit * 2), recent_doc_ids=recent,
        )
    scores: dict[int, float] = {}
    by_id: dict[int, dict[str, Any]] = {}
    for rank, r in enumerate(lex_rows, 1):
        did = int(r["doc_id"])
        r_sc = int(r.get("chat_scope") or 0)
        if not allow_nsfw and r_sc not in (0, int(chat_id or 0)) and is_nsfw_media_row(r):
            continue
        by_id[did] = r
        same_chat_bonus = 0.25 if r_sc in (0, int(chat_id or 0)) else 0.0
        scores[did] = scores.get(did, 0.0) + same_chat_bonus + 0.85 / (1.0 + 0.18 * (rank - 1))

    if vec_mem is not None and q:
        scopes = [0] + ([int(chat_id)] if int(chat_id or 0) != 0 else [])
        _vg_kw: dict[str, Any] = {"kinds": ["gif"], "limit": 10, "use_rerank": False}
        if not use_vector:
            _vg_kw["use_vector"] = False
        vec_results = await asyncio.gather(
            *(vec_mem.hybrid_search(sc, q, **_vg_kw) for sc in scopes),
            return_exceptions=True,
        )
        for vr in vec_results:
            if not isinstance(vr, dict):
                continue
            for rank, h in enumerate(vr.get("hits") or [], 1):
                did = int(h.get("ref_id") or 0)
                if not did:
                    continue
                if did not in by_id:
                    row = await db.get_saved_gif(did)
                    if not row or int(row.get("approved") or 0) != 1:
                        continue
                    r_scope = int(row.get("chat_scope") or 0)
                    if r_scope != 0 and r_scope != int(chat_id or 0):
                        if not (allow_cross_chat_safe and r_scope < 0):
                            continue
                        if not allow_nsfw and is_nsfw_media_row(row):
                            continue
                    by_id[did] = row
                cos = float(h.get("cosine") or 0.0)
                scores[did] = scores.get(did, 0.0) + max(0.0, cos - 0.25) * 1.9 + 0.35 / (1.0 + 0.2 * (rank - 1))

    if not by_id:
        return [], 0.0
    final_list: list[tuple[float, dict[str, Any]]] = []
    for did, row in by_id.items():
        sc = scores.get(did, 0.0)
        if not is_blind_gif_desc(row):
            sc += 0.2
        sc += min(0.25, int(row.get("likes_count") or 0) * 0.06)
        sc -= min(0.25, int(row.get("use_count") or 0) * 0.02)
        if did in recent:
            sc -= 1.5
        final_list.append((sc, row))
    final_list.sort(key=lambda x: (-x[0], int(x[1]["doc_id"])))
    top_sc = float(final_list[0][0]) if final_list else 0.0
    return [r for _, r in final_list[: max(1, int(limit))]], round(top_sc, 3)


def pick_expressive_reaction_pool(
    all_stickers: Sequence[dict[str, Any]],
    all_gifs: Sequence[dict[str, Any]],
    *,
    existing_stickers: Sequence[dict[str, Any]] = (),
    existing_gifs: Sequence[dict[str, Any]] = (),
    exclude_doc_ids: Optional[set[int]] = None,
    allow_nsfw: bool = False,
    target_stickers: int = 4,
    target_gifs: int = 2,
    seed_key: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Supplement sparse semantic matches with a diverse, high-signal reaction pool of vetted stickers & GIFs
    so short/ambiguous replies ('Красава', 'Ну типа', user GIFs) always give Terra live sticker/GIF IDs."""
    excl = set(exclude_doc_ids or ())
    st_out = list(existing_stickers or ())
    gf_out = list(existing_gifs or ())
    seen_st = {int(s.get("doc_id") or 0) for s in st_out} | excl
    seen_packs = {str(s.get("pack_short") or "").strip().lower() for s in st_out if s.get("pack_short")}
    seen_gf = {int(g.get("doc_id") or 0) for g in gf_out} | excl

    if len(st_out) < target_stickers and all_stickers:
        now_ts = time.time()
        cands: list[tuple[tuple[int, int, int, int], dict[str, Any]]] = []
        seed_num = sum(ord(ch) for ch in (seed_key or ""))
        for s in all_stickers:
            did = int(s.get("doc_id") or 0)
            if not did or did in seen_st:
                continue
            if int(s.get("approved") or 1) != 1 or int(s.get("vision_done") or 0) != 1:
                continue
            if is_junk_sticker(s) or is_blind_sticker_desc(s):
                continue
            if not allow_nsfw and is_nsfw_media_row(s):
                continue
            r_scope = int(s.get("chat_scope") or 0)
            r_ps = str(s.get("pack_short") or "").strip()
            if (
                r_scope != 0
                and not (int(s.get("set_id") or 0) != 0 and int(s.get("set_access_hash") or 0) != 0)
                and (not r_ps or r_ps.isdigit() or r_ps.startswith("chat_"))
                and (now_ts - float(s.get("created_at") or 0.0)) > 3600.0
            ):
                continue
            likes = int(s.get("likes_count") or 0)
            uses = int(s.get("use_count") or 0)
            has_desc = 1 if len(str(s.get("description") or "").strip()) >= 16 else 0
            # Stable deterministic spread across the pool so Terra does not see the same 4 stickers every turn
            jitter = ((did * 2654435761 + seed_num * 97) & 0xFFFF) % 251
            cands.append(((-has_desc, -min(likes, 10), min(uses, 8), jitter), s))
        cands.sort(key=lambda x: x[0])
        for _, s in cands:
            if len(st_out) >= target_stickers:
                break
            pk = str(s.get("pack_short") or "").strip().lower()
            if pk and pk in seen_packs and len(cands) > target_stickers * 2:
                continue
            st_out.append(s)
            seen_st.add(int(s["doc_id"]))
            if pk:
                seen_packs.add(pk)
        if len(st_out) < target_stickers:
            for _, s in cands:
                if len(st_out) >= target_stickers:
                    break
                did = int(s["doc_id"])
                if did not in seen_st:
                    st_out.append(s)
                    seen_st.add(did)

    if len(gf_out) < target_gifs and all_gifs:
        now_ts = time.time()
        gf_cands: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
        seed_num = sum(ord(ch) for ch in (seed_key or ""))
        for g in all_gifs:
            did = int(g.get("doc_id") or 0)
            if not did or did in seen_gf:
                continue
            if int(g.get("approved") or 1) != 1 or int(g.get("vision_done") or 0) != 1:
                continue
            if g.get("ref_retry_after") and float(g["ref_retry_after"]) > now_ts:
                continue
            if len(str(g.get("description") or "").strip()) < 12 or is_blind_gif_desc(g):
                continue
            if not allow_nsfw and is_nsfw_media_row(g):
                continue
            likes = int(g.get("likes_count") or 0)
            uses = int(g.get("use_count") or 0)
            jitter = ((did * 2654435761 + seed_num * 131) & 0xFFFF) % 251
            gf_cands.append(((-min(likes, 10), min(uses, 8), jitter), g))
        gf_cands.sort(key=lambda x: x[0])
        for _, g in gf_cands:
            if len(gf_out) >= target_gifs:
                break
            gf_out.append(g)
            seen_gf.add(int(g["doc_id"]))

    return st_out[:6], gf_out[:3]


def to_gif_search_query(query: str) -> str:
    """Convert short Russian reaction query into crisp English Tenor keywords for Telegram's `@gif` bot."""
    q = re.sub(r"\s+", " ", (query or "").strip())
    if not q:
        return "reaction"
    if not _CYR_RE.search(q):
        return q[:64]
    toks = re.findall(r"[a-zа-яё0-9]+", q.lower().replace("ё", "е"))
    en_parts: list[str] = []
    for tok in toks:
        if not _CYR_RE.search(tok):
            en_parts.append(tok)
            continue
        hit = _RU_TO_EN_GIF_MAP.get(tok)
        if not hit and len(tok) >= 4:
            hit = next(
                (v for k, v in _RU_TO_EN_GIF_MAP.items() if len(k) >= 4 and (k.startswith(tok[:4]) or tok.startswith(k[:4]))),
                None,
            )
        if hit and hit not in en_parts:
            en_parts.append(hit)
    if en_parts:
        return " ".join(en_parts)[:64]
    return q[:64]


async def _vision_pick_from_candidates(
    llm: Any,
    images: list[Image.Image],
    *,
    query: str,
    kind: str,
    allow_nsfw: bool,
    model: str,
) -> dict[str, Any]:
    """Single Vision call over 1..6 numbered candidates: selects the best on-topic match AND checks NSFW safety."""
    if not images or llm is None:
        return {"pick": 1 if images else 0, "safe": bool(allow_nsfw), "desc": query, "tags": ""}
    sheet = await asyncio.to_thread(build_labeled_contact_sheet, images, cols=3, tile_size=220)
    n = len(images)
    noun = "GIF-анимаций" if kind == "gif" else "стикеров"
    safety_line = (
        "Чат 18+, проверяй только отсутствие CSAM/реального насилия."
        if allow_nsfw
        else "ВАЖНО: публичный безопасный чат — НИКОГДА не выбирай 18+/порно/обнажёнку/жесть; если все небезопасны, верни pick=0 и safe=false."
    )
    prompt = (
        f"Выбери лучший номер 1..{n} из этих {noun} под запрос пользователя: «{query}».\n"
        f"{safety_line}\n"
        "Верни ТОЛЬКО валидный JSON без markdown:\n"
        "{\"pick\": 1, \"safe\": true, \"desc\": \"краткое описание выбранного на русском (6-12 слов)\", \"tags\": \"4-6 русских тегов через пробел\"}\n"
        "Если ни один вариант не подходит по смыслу или все небезопасны, верни pick=0."
    )
    try:
        raw = await llm.vision_describe(sheet, mime_type="image/jpeg", prompt=prompt, model=model, allow_nsfw=allow_nsfw)
        data = _parse_json_obj(raw or "")
        pick = int(data.get("pick") or 0)
        safe = bool(data.get("safe", False)) if not allow_nsfw else bool(data.get("safe", True))
        if not (1 <= pick <= n):
            pick = 0
        if not allow_nsfw and not safe:
            pick = 0
        return {
            "pick": pick,
            "safe": safe,
            "desc": re.sub(r"\s+", " ", str(data.get("desc") or query)).strip()[:200],
            "tags": re.sub(r"\s+", " ", str(data.get("tags") or "")).strip()[:160],
        }
    except Exception as e:
        log.debug("Vision candidate pick failed (%s): %s", kind, e)
        # Fail-closed on non-NSFW chats when Vision safety check couldn't run
        return {"pick": (1 if allow_nsfw else 0), "safe": bool(allow_nsfw), "desc": query, "tags": ""}


async def search_live_telegram_gif(
    client: Any,
    llm: Any,
    peer_id: int,
    query: str,
    *,
    allow_nsfw: bool = False,
    vision_model: str = "",
) -> dict[str, Any]:
    """Search Telegram's native `@gif` inline bot (Tenor), visually pick the best safe candidate from top-6,
    and return `{ok, result, document, query_id, desc, tags, effective_query}`."""
    if client is None:
        return {"ok": False, "error": "Telegram client unavailable"}
    from telethon.tl.functions.messages import GetInlineBotResultsRequest

    q_en = to_gif_search_query(query)
    queries = [q_en] if q_en.lower() == (query or "").strip().lower() else [q_en, (query or "").strip()[:64]]
    try:
        gif_bot = await client.get_input_entity("gif")
        peer = await client.get_input_entity(int(peer_id))
    except Exception as e:
        return {"ok": False, "error": f"Не удалось открыть @gif: {type(e).__name__}"}

    res_obj = None
    eff_q = q_en
    for qq in queries:
        if not qq:
            continue
        try:
            r = await asyncio.wait_for(
                client(GetInlineBotResultsRequest(bot=gif_bot, peer=peer, query=qq, offset="")),
                timeout=10.0,
            )
            if getattr(r, "results", None):
                res_obj = r
                eff_q = qq
                break
        except Exception as e:
            log.debug("@gif query '%s' failed: %s", qq, e)
            continue

    if res_obj is None or not getattr(res_obj, "results", None):
        return {"ok": False, "error": f"В @gif ничего не нашлось по запросу «{query}»."}

    raw_results = list(res_obj.results)[:8]
    cands: list[tuple[Any, Any, Image.Image]] = []
    dl_sem = asyncio.Semaphore(4)

    async def _fetch_cand(it: Any) -> Optional[tuple[Any, Any, Image.Image]]:
        doc = getattr(it, "document", None)
        if doc is None:
            return None
        async with dl_sem:
            im = await extract_doc_preview_image(client, doc)
        return (it, doc, im) if im is not None else None

    fetched = await asyncio.gather(*(_fetch_cand(it) for it in raw_results[:6]), return_exceptions=True)
    for f in fetched:
        if isinstance(f, tuple):
            cands.append(f)

    if not cands:
        # Fallback if thumbs couldn't download: only allow in NSFW-permitted chats or fail closed
        if not allow_nsfw:
            return {"ok": False, "error": "Не удалось проверить превью гифок из @gif."}
        first_it = raw_results[0]
        return {
            "ok": True,
            "result": first_it,
            "document": getattr(first_it, "document", None),
            "query_id": int(getattr(res_obj, "query_id", 0) or 0),
            "desc": query,
            "tags": eff_q,
            "effective_query": eff_q,
        }

    picked = await _vision_pick_from_candidates(
        llm, [c[2] for c in cands], query=query or eff_q, kind="gif", allow_nsfw=allow_nsfw, model=vision_model,
    )
    idx = int(picked.get("pick") or 0)
    if idx <= 0 or idx > len(cands):
        return {"ok": False, "error": f"Среди найденных GIF по запросу «{query}» не оказалось подходящей и безопасной."}
    chosen_it, chosen_doc, _ = cands[idx - 1]
    return {
        "ok": True,
        "result": chosen_it,
        "document": chosen_doc,
        "query_id": int(getattr(res_obj, "query_id", 0) or 0),
        "desc": picked.get("desc") or query,
        "tags": picked.get("tags") or eff_q,
        "effective_query": eff_q,
    }


async def search_live_telegram_sticker(
    client: Any,
    llm: Any,
    *,
    query: str = "",
    emoji: str = "",
    allow_nsfw: bool = False,
    vision_model: str = "",
) -> dict[str, Any]:
    """Search Telegram natively via `GetStickersRequest` (by emoji) and `SearchStickersRequest` (by keyword),
    then visually pick the best safe matching sticker from top-6 via 1 contact-sheet Vision call."""
    if client is None:
        return {"ok": False, "error": "Telegram client unavailable"}
    from telethon.tl.functions.messages import GetStickersRequest, SearchStickersRequest
    from telethon.tl.types import DocumentAttributeSticker

    docs: list[Any] = []
    seen_ids: set[int] = set()

    def _add_docs(items: Sequence[Any]) -> None:
        for d in items or ():
            did = int(getattr(d, "id", 0) or 0)
            if did and did not in seen_ids:
                seen_ids.add(did)
                docs.append(d)

    if query.strip():
        q_tries: list[str] = [query.strip()[:64]]
        en_tr = to_gif_search_query(query)
        if en_tr and en_tr.lower() != q_tries[0].lower():
            q_tries.append(en_tr[:64])
        for q_cur in q_tries:
            if len(docs) >= 6:
                break
            try:
                # Never over-constrain SearchStickersRequest with a strict emoticons=[emoji] filter:
                # Telegram often returns 0 results for (RU keyword + rare emoji) pairs like ("рулетка", "🎲")!
                r_q = await asyncio.wait_for(
                    client(
                        SearchStickersRequest(
                            q=q_cur,
                            emoticon="",
                            lang_code=["ru", "en"],
                            offset=0,
                            limit=12,
                            hash=0,
                        )
                    ),
                    timeout=8.0,
                )
                _add_docs(getattr(r_q, "stickers", None) or [])
            except Exception as e:
                log.debug("SearchStickersRequest(%r) failed: %s", q_cur, e)

    if emoji.strip() and len(docs) < 6:
        try:
            r_em = await asyncio.wait_for(client(GetStickersRequest(emoticon=emoji.strip()[:8], hash=0)), timeout=8.0)
            _add_docs(getattr(r_em, "stickers", None) or [])
        except Exception as e:
            log.debug("GetStickersRequest failed: %s", e)

    if not docs:
        return {"ok": False, "error": f"В Telegram не нашлось стикеров по запросу «{query or emoji}»."}

    cands: list[tuple[Any, Image.Image]] = []
    dl_sem = asyncio.Semaphore(4)

    async def _dl(d: Any) -> Optional[tuple[Any, Image.Image]]:
        async with dl_sem:
            im = await extract_doc_preview_image(client, d)
        return (d, im) if im is not None else None

    got = await asyncio.gather(*(_dl(d) for d in docs[:6]), return_exceptions=True)
    for g in got:
        if isinstance(g, tuple):
            cands.append(g)
    if not cands:
        return {"ok": False, "error": "Не удалось загрузить превью стикеров из Telegram."}

    picked = await _vision_pick_from_candidates(
        llm, [c[1] for c in cands], query=(query or emoji), kind="sticker", allow_nsfw=allow_nsfw, model=vision_model,
    )
    idx = int(picked.get("pick") or 0)
    if idx <= 0 or idx > len(cands):
        return {"ok": False, "error": f"Среди найденных стикеров Telegram по «{query or emoji}» нет подходящего и безопасного."}
    chosen_doc, chosen_im = cands[idx - 1]
    alt = emoji.strip()[:8]
    p_short = ""
    for attr in (getattr(chosen_doc, "attributes", None) or []):
        if isinstance(attr, DocumentAttributeSticker):
            if getattr(attr, "alt", ""):
                alt = str(attr.alt)
            ss = getattr(attr, "stickerset", None)
            p_short = str(getattr(ss, "short_name", "") or "")
    ocr_s = await asyncio.to_thread(ocr_sticker_pil, chosen_im)
    return {
        "ok": True,
        "document": chosen_doc,
        "alt_emoji": alt,
        "pack_short": p_short,
        "desc": picked.get("desc") or query or emoji,
        "tags": picked.get("tags") or "",
        "ocr_text": ocr_s,
    }


async def send_gif_from_tool(
    executor: Any,
    *,
    doc_id: int = 0,
    query: str = "",
    live_search: bool = False,
    caption: str = "",
) -> str:
    """Send a native Telegram GIF either from saved/chat GIF library (semantic hybrid match) or live `@gif` (Tenor)."""
    from telethon.errors import FileReferenceExpiredError
    from telethon.tl.functions.messages import GetSavedGifsRequest, SendInlineBotResultRequest
    from telethon.tl.types import InputDocument, InputReplyToMessage

    c = executor.ctx
    if not c.chat.get("allow_stickers", 1):
        return "Стикеры и гифки выключены в этом чате."
    allow_nsfw = bool(c.chat.get("allow_nsfw", 0))
    from .llm import resolve_vision_model
    vis_mdl = await resolve_vision_model(c.db, c.chat, c.settings)

    match: Optional[dict[str, Any]] = None
    if int(doc_id or 0) > 0 and c.db is not None and hasattr(c.db, "get_saved_gif"):
        row = await c.db.get_saved_gif(int(doc_id))
        if row and int(row.get("approved") or 0) == 1:
            r_sc = int(row.get("chat_scope") or 0)
            if r_sc in (0, int(c.chat_id)) or (r_sc < 0 and (allow_nsfw or not is_nsfw_media_row(row))):
                match = row

    if doc_id and not match:
        return "GIF с этим doc_id недоступна. Ничего не отправлено."
    if not match and not live_search and query.strip() and c.db is not None and hasattr(c.db, "search_saved_gifs"):
        cands, top_sc = await search_gifs_hybrid(
            c.db, c.vec_mem, query=query, chat_id=int(c.chat_id), limit=5,
            allow_cross_chat_safe=True, allow_nsfw=allow_nsfw,
        )
        if cands and top_sc >= 0.72:
            match = cands[0]

    # 1. Try sending matched saved/chat GIF natively by InputDocument
    allow_links = bool(c.chat.get("allow_tg_links", 1))
    quota_consumed = False
    if match is not None and c.client is not None:
        eff_did = int(match["doc_id"])
        try:
            fref = base64.b64decode(match.get("file_reference_b64") or "") if match.get("file_reference_b64") else b""
        except Exception:
            fref = b""
        inp = InputDocument(id=eff_did, access_hash=int(match["access_hash"]), file_reference=fref)
        sent_sid: Optional[int] = None
        expired = False
        try:
            executor._consume_media_send()
            quota_consumed = True
            sent_sid = await c.sender.send_file_safe(
                c.client, c.chat_id, inp, caption=caption, reply_to=c.delivery_reply, action="video",
                thread_id=c.delivery_topic, allow_tg_links=allow_links,
            )
        except FileReferenceExpiredError:
            refreshed: Optional[InputDocument] = None
            # 1) Refresh from original source message (chat_id, msg_id) if recorded
            src_cid = int(match.get("source_chat_id") or 0)
            src_mid = int(match.get("source_msg_id") or 0)
            if src_cid and src_mid and hasattr(c.client, "get_messages"):
                try:
                    src_msg = await c.client.get_messages(src_cid, ids=src_mid)
                    src_doc = getattr(src_msg, "document", None) if src_msg is not None else None
                    if src_doc is not None and int(getattr(src_doc, "id", 0) or 0) == eff_did:
                        fr_b = getattr(src_doc, "file_reference", b"") or b""
                        await c.db.update_saved_gif_ref(eff_did, int(src_doc.access_hash), base64.b64encode(fr_b).decode("ascii"))
                        refreshed = InputDocument(id=eff_did, access_hash=int(src_doc.access_hash), file_reference=fr_b)
                except Exception:
                    refreshed = None
            # 2) Fallback: refresh from account's Saved GIFs
            if refreshed is None:
                try:
                    sg = await c.client(GetSavedGifsRequest(hash=0))
                    for gdoc in (getattr(sg, "gifs", None) or []):
                        if int(getattr(gdoc, "id", 0) or 0) == eff_did:
                            fr_b = getattr(gdoc, "file_reference", b"") or b""
                            await c.db.update_saved_gif_ref(eff_did, int(gdoc.access_hash), base64.b64encode(fr_b).decode("ascii"))
                            refreshed = InputDocument(id=eff_did, access_hash=int(gdoc.access_hash), file_reference=fr_b)
                            break
                except Exception:
                    refreshed = None
            if refreshed is not None:
                try:
                    sent_sid = await c.sender.send_file_safe(
                        c.client, c.chat_id, refreshed, caption=caption, reply_to=c.delivery_reply, action="video",
                        thread_id=c.delivery_topic, allow_tg_links=allow_links,
                    )
                except FileReferenceExpiredError:
                    expired = True
            else:
                expired = True
            if expired and c.db is not None and hasattr(c.db, "mark_saved_gif_ref_failure"):
                try:
                    await c.db.mark_saved_gif_ref_failure(eff_did, "file_reference_expired")
                except Exception:
                    pass
        if not expired:
            if not sent_sid:
                raise RuntimeError("У GIF нет подтверждения отправки")
            await c.db.bump_saved_gif_use(eff_did)
            # Backfill Telegram origin (source_chat_id, source_msg_id) if previously missing so future file_reference expiry refreshes the original GIF!
            if int(match.get("source_chat_id") or 0) == 0 and sent_sid and hasattr(c.db, "upsert_saved_gif"):
                try:
                    await c.db.upsert_saved_gif(
                        doc_id=eff_did,
                        access_hash=int(match["access_hash"]),
                        file_reference_b64=str(match.get("file_reference_b64") or ""),
                        chat_scope=int(match.get("chat_scope") or 0),
                        source=str(match.get("source") or "chat"),
                        source_chat_id=int(c.chat_id),
                        source_msg_id=int(sent_sid),
                    )
                except Exception:
                    pass
            record_sent_doc(int(c.chat_id), eff_did, msg_id=int(sent_sid or 0), kind="gif")
            if sent_sid:
                try:
                    from .memory_engine.visual_memory import record_sent_media
                    await record_sent_media(
                        getattr(c, "memory_engine", None) or getattr(c, "db", None),
                        chat_id=int(c.chat_id),
                        msg_id=int(sent_sid),
                        media_source="gif",
                        media_key=f"doc:{eff_did}",
                    )
                except Exception:
                    pass
            gdesc = str(match.get("description") or match.get("query_hint") or query or "GIF")[:120]
            if sent_sid:
                await executor._record_bot_media(sent_sid, "gif", f"GIF: {gdesc}")
            c.sent_media_in_turn = True
            return f"Гифка отправлена (msg_id=#{sent_sid or 0} | doc_id={eff_did} | описание: «{gdesc}»)."

    if doc_id:
        return 'Не удалось отправить выбранную GIF по doc_id.'

    # 2. Live search via Telegram's native `@gif` (Tenor) inline bot
    q_eff = (query or "").strip()
    if not q_eff:
        return "Для отправки гифки укажи `doc_id` из подборки или `query` (например query='кот с прищуром' или 'facepalm')."
    if c.client is None:
        return f"Подходящая гифка по запросу '{q_eff}' не найдена в локальной базе."

    live = await search_live_telegram_gif(
        c.client, c.llm, int(c.chat_id), q_eff, allow_nsfw=allow_nsfw, vision_model=vis_mdl
    )
    if not live.get("ok"):
        return str(live.get("error") or f"Гифка по запросу «{q_eff}» не найдена в @gif.")

    if not quota_consumed:
        executor._consume_media_send()
    chosen_doc = live.get("document")
    sent_sid = None
    if chosen_doc is not None:
        sent_sid = await c.sender.send_file_safe(
            c.client, c.chat_id, chosen_doc, caption=caption, reply_to=c.delivery_reply, action="video",
            thread_id=c.delivery_topic, allow_tg_links=allow_links,
        )
    else:
        from .burst_sender import _extract_sent_msg_id
        peer = await c.client.get_input_entity(int(c.chat_id))
        eff_rt = int(c.delivery_reply or 0) or (int(c.delivery_topic or 0) if int(c.delivery_topic or 0) > 0 else 0)
        rep_obj = (
            InputReplyToMessage(
                reply_to_msg_id=eff_rt,
                top_msg_id=topic_root(c.delivery_topic, eff_rt),
            )
            if eff_rt > 0
            else None
        )
        req_il = SendInlineBotResultRequest(
            peer=peer,
            query_id=int(live.get("query_id") or 0),
            id=str(getattr(live.get("result"), "id", "")),
            reply_to=rep_obj,
        )
        if getattr(c, "sender", None) is not None and hasattr(c.sender, "run_action_safe"):
            upd = await c.sender.run_action_safe(int(c.chat_id), lambda: c.client(req_il), remember_own=False)
        else:
            upd = await c.client(req_il)
        sent_sid = _extract_sent_msg_id(upd) or getattr(upd, "id", None)

    if not sent_sid:
        raise RuntimeError("У GIF нет подтверждения отправки")
    gdesc = str(live.get("desc") or q_eff)[:180]
    gtags = str(live.get("tags") or live.get("effective_query") or "")[:160]
    new_did = int(getattr(chosen_doc, "id", 0) or 0)
    if new_did and c.db is not None and hasattr(c.db, "upsert_saved_gif"):
        try:
            scope_val = 0 if (not allow_nsfw) else int(c.chat_id)
            await c.db.upsert_saved_gif(
                doc_id=new_did,
                access_hash=int(getattr(chosen_doc, "access_hash", 0) or 0),
                file_reference_b64=base64.b64encode(getattr(chosen_doc, "file_reference", b"") or b"").decode("ascii"),
                chat_scope=scope_val,
                source="tenor_gif",
                query_hint=q_eff[:140],
                description=gdesc,
                mood_tags=gtags,
                mime_type=str(getattr(chosen_doc, "mime_type", None) or "video/mp4"),
                approved=1,
                vision_done=1,
                source_chat_id=int(c.chat_id),
                source_msg_id=int(sent_sid),
            )
            await c.db.bump_saved_gif_use(new_did)
            if c.vec_mem is not None:
                await c.vec_mem.index_items([{
                    "chat_id": scope_val,
                    "thread_id": 0,
                    "kind": "gif",
                    "ref_id": new_did,
                    "ts": time.time(),
                    "author": "гифка [tenor_gif]",
                    "text": f"{gdesc} | {gtags} | {q_eff}",
                }])
        except Exception as se:
            log.debug("Auto-cache live GIF failed: %s", se)
    if new_did:
        record_sent_doc(int(c.chat_id), new_did, msg_id=int(sent_sid or 0), kind="gif")
        if sent_sid:
            try:
                from .memory_engine.visual_memory import record_sent_media
                await record_sent_media(
                    getattr(c, "memory_engine", None) or getattr(c, "db", None),
                    chat_id=int(c.chat_id),
                    msg_id=int(sent_sid),
                    media_source="gif",
                    media_key=f"doc:{new_did}",
                )
            except Exception:
                pass
    if sent_sid:
        await executor._record_bot_media(int(sent_sid), "gif", f"GIF (@gif «{q_eff}»): {gdesc[:120]}")
    c.sent_media_in_turn = True
    return f"Гифка найдена в @gif и отправлена (msg_id=#{sent_sid or 0} | doc_id={new_did} | описание: «{gdesc[:100]}»)."


async def _append_bg_learning_log(db: Any, entry: dict[str, Any], *, max_entries: int = 40) -> None:
    """Append a compact entry to `settings['bg_learning_recent_json']` for Admin Panel visibility."""
    try:
        raw = await db.get_setting("bg_learning_recent_json", "[]")
        arr = json.loads(raw or "[]")
        if not isinstance(arr, list):
            arr = []
    except Exception:
        arr = []
    arr.insert(0, entry)
    try:
        await db.set_setting("bg_learning_recent_json", json.dumps(arr[:max_entries], ensure_ascii=False))
    except Exception:
        pass


async def harvest_discovered_sticker_packs(
    client: Any,
    db: Any,
    llm: Any,
    settings: Any,
    vec_mem: Any = None,
    *,
    max_packs_per_tick: int = 1,
    max_packs_per_day: int = 3,
    max_stickers_per_pack: int = 60,
    batch_size: int = 16,
    enable_ocr: bool = True,
    is_busy: Optional[Any] = None,
) -> dict[str, Any]:
    """Idle-only background Sticker Pack Harvester (v35.9):
    Fetches whole popular/owner/linked sticker packs observed in chats via `GetStickerSetRequest(InputStickerSetID)`,
    batch-describes them on 4x4 Vision contact sheets (with fail-closed SFW safety check for non-NSFW packs),
    persists `set_id`/`set_access_hash` so `file_reference` ALWAYS refreshes cleanly, and indexes into `vec_mem`."""
    if client is None or db is None:
        return {"ok": True, "skipped": "no_client_or_db", "packs_synced": 0, "stickers_added": 0}
    if str(await db.get_setting("bg_learning_enabled", "1")).strip() == "0":
        return {"ok": True, "skipped": "bg_learning_disabled", "packs_synced": 0, "stickers_added": 0}

    synced_24h = await db.count_sticker_packs_synced_since(time.time() - 86400.0)
    if synced_24h >= max(1, int(max_packs_per_day)):
        return {"ok": True, "skipped": "daily_cap_reached", "synced_24h": synced_24h, "packs_synced": 0, "stickers_added": 0}

    queued = await db.list_queued_sticker_packs(limit=max(1, int(max_packs_per_tick)))
    if not queued:
        return {"ok": True, "skipped": "queue_empty", "packs_synced": 0, "stickers_added": 0}

    from telethon.tl.functions.messages import GetStickerSetRequest
    from telethon.tl.types import DocumentAttributeSticker, InputStickerSetID, InputStickerSetShortName
    from .tool_domains.batch_helpers import enrich_sticker_mood_tags

    packs_done = 0
    stickers_total = 0
    unsafe_skipped = 0
    details: list[dict[str, Any]] = []

    g_vis_set = str(await db.get_setting("vision_model", "") or "").strip()
    base_vis_mdl = g_vis_set or await db.get_setting("aux_model", getattr(settings, "default_aux_model", ""))
    from .llm import preferred_muse_vision_fallbacks, preferred_muse_vision_model
    _explicit_non_muse = bool(g_vis_set and "muse-ember" not in g_vis_set.lower() and "muse-spark" not in g_vis_set.lower())
    pref_muse = "" if _explicit_non_muse else preferred_muse_vision_model(settings)
    vis_mdl = pref_muse or base_vis_mdl
    vis_fb = preferred_muse_vision_fallbacks(settings, base_vis_mdl) if pref_muse else None

    for pack_row in queued:
        if callable(is_busy) and is_busy():
            break
        pkey = str(pack_row["pack_key"])
        sid = int(pack_row.get("set_id") or 0)
        shash = int(pack_row.get("set_access_hash") or 0)
        sn = str(pack_row.get("short_name") or "").strip()
        allow_nsfw = bool(int(pack_row.get("allow_nsfw") or 0))
        chat_scope = int(pack_row.get("chat_scope") or 0)
        if allow_nsfw and chat_scope == 0:
            # Safety guard: never put an NSFW-flagged pack into global scope=0!
            try:
                sc_list = json.loads(pack_row.get("seen_chats_json") or "[]")
                chat_scope = int(sc_list[0]) if sc_list else 0
            except Exception:
                chat_scope = 0
            if chat_scope == 0:
                await db.mark_discovered_sticker_pack(pkey, status="skipped", error_text="nsfw_without_chat_scope")
                continue

        req_set: Any = None
        if sid != 0 and shash != 0:
            req_set = InputStickerSetID(id=sid, access_hash=shash)
        elif sn and not sn.isdigit():
            req_set = InputStickerSetShortName(short_name=sn)
        if req_set is None:
            await db.mark_discovered_sticker_pack(pkey, status="skipped", error_text="missing_set_handle")
            continue

        try:
            full_set = await asyncio.wait_for(
                client(GetStickerSetRequest(stickerset=req_set, hash=0)),
                timeout=15.0,
            )
        except Exception as e:
            await db.mark_discovered_sticker_pack(pkey, status="failed", error_text=f"{type(e).__name__}: {str(e)[:120]}")
            log.debug("StickerPackHarvester fetch failed (%s): %s", pkey, e)
            continue

        ss_obj = getattr(full_set, "set", None)
        real_sid = int(getattr(ss_obj, "id", 0) or sid)
        real_shash = int(getattr(ss_obj, "access_hash", 0) or shash)
        real_short = str(getattr(ss_obj, "short_name", "") or sn or f"set_{real_sid}")[:64]
        real_title = str(getattr(ss_obj, "title", "") or real_short)[:120]
        raw_docs = list(getattr(full_set, "documents", None) or [])[: max(1, int(max_stickers_per_pack))]
        if not raw_docs:
            await db.mark_discovered_sticker_pack(
                pkey, status="skipped", set_id=real_sid, set_access_hash=real_shash,
                short_name=real_short, title=real_title, error_text="empty_pack",
            )
            continue

        alt_map: dict[int, str] = {}
        for pk in (getattr(full_set, "packs", None) or []):
            for did_p in (getattr(pk, "documents", None) or []):
                alt_map.setdefault(int(did_p), str(getattr(pk, "emoticon", "") or ""))

        existing_map: dict[int, dict[str, Any]] = {}
        for d_chk in raw_docs:
            did_c = int(getattr(d_chk, "id", 0) or 0)
            if did_c:
                er = await db.get_sticker(did_c)
                if er:
                    existing_map[did_c] = er

        # Download thumbnails & run 4x4 Vision + OCR (+ SFW safety check if allow_nsfw=False)
        to_upsert: list[dict[str, Any]] = []
        dl_sem = asyncio.Semaphore(4)
        for start in range(0, len(raw_docs), max(1, int(batch_size))):
            if callable(is_busy) and is_busy():
                break
            chunk = raw_docs[start : start + batch_size]

            async def _prep_doc(doc_obj: Any) -> Optional[dict[str, Any]]:
                did_i = int(getattr(doc_obj, "id", 0) or 0)
                if not did_i:
                    return None
                alt_i = alt_map.get(did_i, "")
                for attr in (getattr(doc_obj, "attributes", None) or []):
                    if isinstance(attr, DocumentAttributeSticker) and getattr(attr, "alt", ""):
                        alt_i = str(attr.alt)
                prev = existing_map.get(did_i)
                if prev and int(prev.get("approved", 1)) == 0:
                    return None
                if prev and not is_blind_sticker_desc(prev):
                    return {
                        "doc": doc_obj, "did": did_i, "alt": alt_i, "already_described": True,
                        "desc": str(prev.get("description") or ""),
                        "tags": str(prev.get("mood_tags") or ""),
                        "ocr": str(prev.get("ocr_text") or ""),
                        "safe": True,
                    }
                async with dl_sem:
                    im = await extract_doc_preview_image(client, doc_obj)
                ocr_s = (await asyncio.to_thread(ocr_sticker_pil, im) if (im is not None and enable_ocr) else "")
                return {
                    "doc": doc_obj, "did": did_i, "alt": alt_i, "already_described": False,
                    "im": im, "ocr": ocr_s,
                    "hint": f"эмодзи={alt_i or '?'}, пак=«{real_title}»" + (f", OCR=«{ocr_s}»" if ocr_s else ""),
                }

            prepped = await asyncio.gather(*(_prep_doc(d) for d in chunk), return_exceptions=True)
            need_vis: list[dict[str, Any]] = []
            for p_item in prepped:
                if not isinstance(p_item, dict):
                    continue
                if p_item.get("already_described"):
                    to_upsert.append(p_item)
                elif p_item.get("im") is not None and llm is not None:
                    need_vis.append(p_item)
                elif allow_nsfw:
                    # Fallback metadata without preview only allowed in NSFW packs (SFW fails closed!)
                    p_item["desc"] = f"{real_title} ({p_item['alt'] or '🎭'})"
                    p_item["tags"] = enrich_sticker_mood_tags(p_item["alt"], real_title)
                    p_item["safe"] = True
                    p_item["vision_done"] = 0
                    to_upsert.append(p_item)

            if need_vis:
                sheet = await asyncio.to_thread(
                    build_labeled_contact_sheet, [x["im"] for x in need_vis], cols=4, tile_size=192
                )
                res_map = await _describe_sheet_batch(
                    llm, sheet, need_vis, kind="sticker", model=vis_mdl, fallback_models=vis_fb,
                    check_sfw_safety=(not allow_nsfw),
                )
                for idx_1, item in enumerate(need_vis, 1):
                    got = res_map.get(str(idx_1))
                    if not got or not got.get("desc"):
                        continue
                    if (not allow_nsfw) and not bool(got.get("safe", False)):
                        unsafe_skipped += 1
                        continue
                    item["desc"] = got["desc"]
                    item["ocr"] = got.get("ocr") or item.get("ocr") or ""
                    item["tags"] = " ".join(dict.fromkeys((
                        f"{item['alt']} {got.get('tags') or ''} {enrich_sticker_mood_tags(item['alt'], real_title)}"
                    ).split()))[:200]
                    item["vision_done"] = 1
                    item["safe"] = True
                    to_upsert.append(item)

        saved_rows: list[dict[str, Any]] = []
        for it in to_upsert:
            doc_o = it["doc"]
            fref_b64 = base64.b64encode(getattr(doc_o, "file_reference", b"") or b"").decode("ascii")
            await db.upsert_sticker(
                doc_id=int(it["did"]),
                access_hash=int(getattr(doc_o, "access_hash", 0) or 0),
                file_reference_b64=fref_b64,
                pack_short=real_short,
                pack_title=real_title,
                alt_emoji=str(it.get("alt") or ""),
                description=str(it.get("desc") or "")[:200],
                mood_tags=str(it.get("tags") or "")[:200],
                mime_type=str(getattr(doc_o, "mime_type", None) or "image/webp"),
                approved=1,
                added_by=int(getattr(settings, "owner_id", 0) or 0),
                preserve_rejected=True,
                preserve_existing_meta=False,
                ocr_text=str(it.get("ocr") or ""),
                chat_scope=chat_scope,
                vision_done=int(it.get("vision_done", 1)),
                set_id=real_sid,
                set_access_hash=real_shash,
            )
            saved_rows.append({
                "doc_id": int(it["did"]),
                "chat_scope": chat_scope,
                "alt_emoji": str(it.get("alt") or ""),
                "description": str(it.get("desc") or "")[:200],
                "ocr_text": str(it.get("ocr") or ""),
                "mood_tags": str(it.get("tags") or "")[:200],
                "pack_title": real_title,
                "pack_short": real_short,
                "created_at": time.time(),
            })

        if saved_rows and vec_mem is not None:
            try:
                await index_stickers_and_gifs_in_vec(db, vec_mem, stickers=saved_rows, gifs=[], is_busy=is_busy)
            except Exception as ve:
                log.debug("StickerPackHarvester vec index skipped (%s): %s", real_short, ve)

        if saved_rows:
            await db.mark_discovered_sticker_pack(
                pkey,
                status="synced",
                set_id=real_sid,
                set_access_hash=real_shash,
                short_name=real_short,
                title=real_title,
                sticker_count=len(saved_rows),
                synced=True,
            )
            packs_done += 1
            stickers_total += len(saved_rows)
            info = {
                "kind": "sticker_pack",
                "ts": time.time(),
                "pack_short": real_short,
                "title": real_title,
                "chat_scope": chat_scope,
                "count": len(saved_rows),
                "unsafe_skipped": unsafe_skipped,
            }
            details.append(info)
            await _append_bg_learning_log(db, info)
            log.info(
                "StickerPackHarvester synced pack '%s' (%s): +%d stickers (unsafe_skipped=%d, scope=%s)",
                real_short, real_title, len(saved_rows), unsafe_skipped, chat_scope,
            )
        else:
            await db.mark_discovered_sticker_pack(
                pkey,
                status="skipped",
                set_id=real_sid,
                set_access_hash=real_shash,
                short_name=real_short,
                title=real_title,
                error_text=f"no_safe_stickers(unsafe={unsafe_skipped})",
            )

    return {
        "ok": True,
        "packs_synced": packs_done,
        "stickers_added": stickers_total,
        "unsafe_skipped": unsafe_skipped,
        "details": details,
    }

