from __future__ import annotations

import asyncio
import html as _html
import io
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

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
from .config import Settings
from .db import Database
from .llm import LLMClient, is_nsfw_prompt, is_unsafe_web_query_or_url
from .media_gate import compute_dhash
from .memory import name_match_score, ru_to_lat
from .netguard import safe_get
from .pinterest import get_pinterest_client
from .telemetry import emit_event

log = logging.getLogger("slavik.art")
_INTERNAL_URL_RE = re.compile(r"https?://\S+", re.I)


def _user_facing_error(e: BaseException) -> str:
    """Short, leak-free, natural Russian reason for a public chat (no raw safety tags / URLs / stack details)."""
    msg = str(e) or ""
    low = msg.lower()
    if isinstance(e, ValueError) and ("nsfw" in low or "заблок" in low or "фильтр" in low):
        if "nsfw" in low:
            return "чат публичный, фильтр такое не пропустит"
        if "hate_extremism" in low:
            return "фильтр перестраховался на этом варианте — переформулируй чуть мягче или скинь референс"
        return "фильтр безопасности завернул генерацию — попробуй описать сцену чуть мягче"
    if isinstance(e, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "генератор не ответил вовремя"
    if isinstance(e, httpx.HTTPError):
        return "генератор картинок сейчас недоступен"
    return _INTERNAL_URL_RE.sub("<url>", msg)[:90] or "внутренняя ошибка"


def _sniff_image_mime(raw: bytes) -> Optional[str]:
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def convert_image_to_sticker_webp(img_bytes: bytes, *, outline: bool = True, thresh: int = 38) -> bytes:
    """Convert any generated illustration into a crisp 512x512 RGBA die-cut Telegram WebP sticker.
    Uses Pillow's native C border floodfill to remove solid white/chroma backgrounds without touching
    interior whites (eyes, shirts, teeth), auto-crops to subject, adds a smooth white die-cut contour,
    and guarantees <=512 KB WebP output."""
    with Image.open(io.BytesIO(img_bytes)) as raw_im:
        im = ImageOps.exif_transpose(raw_im).convert("RGBA")

    # Downscale giant images before flood-fill for speed
    if max(im.size) > 768:
        im.thumbnail((768, 768), Image.Resampling.LANCZOS)

    w, h = im.size
    alpha = im.getchannel("A")
    already_transparent = (alpha.getextrema()[0] < 200)

    if not already_transparent:
        # Sample corners to check if the image has a reasonably uniform background
        corners = [im.getpixel((2, 2))[:3], im.getpixel((w - 3, 2))[:3], im.getpixel((2, h - 3))[:3], im.getpixel((w - 3, h - 3))[:3]]
        avg_bg = tuple(sum(c[i] for c in corners) / 4.0 for i in range(3))
        max_dev = max(abs(c[i] - avg_bg[i]) for c in corners for i in range(3))
        if max_dev <= 48:
            work = im.copy()
            seeds = [
                (0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1),
                (w // 2, 0), (w // 2, h - 1), (0, h // 2), (w - 1, h // 2),
            ]
            for sx, sy in seeds:
                px = work.getpixel((sx, sy))
                if px[3] > 0 and max(abs(px[i] - avg_bg[i]) for i in range(3)) <= 55:
                    try:
                        ImageDraw.floodfill(work, (sx, sy), (0, 0, 0, 0), thresh=thresh)
                    except Exception:
                        pass
            wa = work.getchannel("A")
            # Keep result only if floodfill removed background while preserving subject (10%..94% opaque)
            hist = wa.histogram()
            opaque_ratio = sum(hist[128:]) / float(max(1, w * h))
            if 0.08 <= opaque_ratio <= 0.94:
                # Feather edge slightly to remove jagged anti-alias halo
                smooth_a = wa.filter(ImageFilter.GaussianBlur(0.8))
                work.putalpha(smooth_a)
                im = work
            else:
                # Complex non-uniform scene fallback: clean rounded-square sticker mask
                mask = Image.new("L", (w, h), 0)
                ImageDraw.Draw(mask).rounded_rectangle((4, 4, w - 5, h - 5), radius=min(w, h) // 6, fill=255)
                im.putalpha(mask)
        else:
            mask = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mask).rounded_rectangle((4, 4, w - 5, h - 5), radius=min(w, h) // 6, fill=255)
            im.putalpha(mask)

    # Auto-crop transparent padding so subject fills the 512x512 sticker nicely
    bbox = im.getchannel("A").point(lambda v: 255 if v > 24 else 0).getbbox()
    if bbox:
        im = im.crop(bbox)

    pad = 24 if outline else 8
    max_side = 512 - 2 * pad
    im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)

    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    ox = (512 - im.width) // 2
    oy = (512 - im.height) // 2

    if outline:
        fg_a = im.getchannel("A")
        # Crisp smooth white die-cut sticker border
        expanded = fg_a.filter(ImageFilter.MaxFilter(15)).filter(ImageFilter.GaussianBlur(0.7))
        border_layer = Image.new("RGBA", im.size, (255, 255, 255, 255))
        border_layer.putalpha(expanded)
        canvas.alpha_composite(border_layer, (ox, oy))
    canvas.alpha_composite(im, (ox, oy))

    for q in (92, 84, 72):
        out = io.BytesIO()
        canvas.save(out, format="WEBP", quality=q, method=4)
        data = out.getvalue()
        if len(data) <= 500_000:
            return data
    return data


def slice_sticker_sheet(img_bytes: bytes, cols: int = 2, rows: int = 2) -> list[bytes]:
    """Smartly slice a generated 2x2 (4) or 3x2 (6) sticker sheet into individual 512x512 RGBA WebP die-cut stickers.
    Searches a +-6% band around each nominal grid seam for the brightest/whitest column or row so hats/ears never clip."""
    with Image.open(io.BytesIO(img_bytes)) as raw_im:
        rgb = ImageOps.exif_transpose(raw_im).convert("RGB")
    arr = np.asarray(rgb, dtype=np.float32)
    h, w, _ = arr.shape
    luma = arr.mean(axis=2)  # 0..255 (255 = pure white empty gutter)

    def _find_seams(length: int, parts: int, axis_profile: np.ndarray) -> list[int]:
        pts = [0]
        band = max(4, int(length * 0.06))
        for i in range(1, parts):
            nom = int(round(length * i / parts))
            lo = max(pts[-1] + 20, nom - band)
            hi = min(length - 20, nom + band)
            if hi > lo:
                best = lo + int(np.argmax(axis_profile[lo:hi]))
            else:
                best = nom
            pts.append(best)
        pts.append(length)
        return pts

    x_pts = _find_seams(w, max(1, int(cols)), luma.mean(axis=0))
    y_pts = _find_seams(h, max(1, int(rows)), luma.mean(axis=1))

    out_stickers: list[bytes] = []
    for r in range(len(y_pts) - 1):
        for c in range(len(x_pts) - 1):
            cell = rgb.crop((x_pts[c], y_pts[r], x_pts[c + 1], y_pts[r + 1]))
            # Tiny outer trim (2px) to drop any residual hairline from neighbor gutter
            cw, ch = cell.size
            if cw > 40 and ch > 40:
                cell = cell.crop((2, 2, cw - 2, ch - 2))
            cbuf = io.BytesIO()
            cell.save(cbuf, format="PNG")
            out_stickers.append(convert_image_to_sticker_webp(cbuf.getvalue(), outline=True))
    return out_stickers


@dataclass
class ArtJob:
    job_id: str
    chat_id: int
    user_id: int
    user_name: str
    raw_request: str
    status: str = "queued"  # queued | running | qa_repair | done | failed
    model: str = ""
    refs_count: int = 0
    refs_planned: list[str] = field(default_factory=list)
    qa_verdict: str = ""
    error: str = ""
    created_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "chat_id": self.chat_id,
            "user_id": self.user_id,
            "user_name": self.user_name,
            "raw_request": self.raw_request[:140],
            "status": self.status,
            "model": self.model,
            "refs_count": self.refs_count,
            "refs_planned": list(self.refs_planned[:6]),
            "qa_verdict": self.qa_verdict,
            "error": self.error[:200],
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class ArtPipeline:
    """Pocket_bitik-inspired art pipeline: Prompt Master + Avatars/Fandom/Web Refs + Visual QA + Background Jobs."""

    def __init__(self, settings: Settings, db: Database, llm: LLMClient, sender: AntiBanSender, media_gate: Any = None, sticker_pack: Any = None, vec_mem: Any = None, quotas: Any = None):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.sender = sender
        self.media_gate = media_gate
        self.sticker_pack = sticker_pack
        self.vec_mem = vec_mem
        self.quotas = quotas
        self.jobs: list[ArtJob] = []
        self._tasks: set[asyncio.Task] = set()
        self.fandom_dir = settings.db_path.parent / "fandom"
        self.fandom_dir.mkdir(parents=True, exist_ok=True)
        self.vault_dir = settings.db_path.parent / "media_vault"
        self.vault_dir.mkdir(parents=True, exist_ok=True)

    async def _archive_generated_to_chat_gallery(
        self, chat_id: int, user_id: int, sent_msg_id: int, img_bytes: bytes, mime: str, title: str, tags: str, desc: str, kind: str = "photo"
    ) -> None:
        """Save generated art/sticker into THIS chat's isolated visual gallery (with dHash dedup + vector indexing)."""
        try:
            dh = compute_dhash(img_bytes)
            if dh and await self.db.find_media_by_dhash(chat_id, dh):
                return
            cdir = self.vault_dir / f"chat_{int(chat_id)}"
            cdir.mkdir(parents=True, exist_ok=True)
            ext = "webp" if "webp" in mime else ("png" if "png" in mime else "jpg")
            fp = cdir / f"gen_{int(time.time())}_{uuid.uuid4().hex[:6]}.{ext}"
            fp.write_bytes(img_bytes)
            vid = await self.db.save_media_item(
                chat_id=chat_id,
                source_msg_id=int(sent_msg_id or 0),
                media_kind=kind,
                title=title[:140],
                tags=tags[:240],
                note=f"Создано Славиком по запросу",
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
    ) -> list[dict[str, Any]]:
        """Gemini Decision 1 Visual Reference Hunter (strictly scoped to THIS chat_id!):
        Scans:
          1) THIS chat's private visual gallery (media_vault WHERE chat_id = ?)
          2) Visual messages stored in DB for THIS chat (photos, stickers, GIFs)
          3) Live recent Telegram photos/stickers in THIS chat (including sticker pack names & senders!)
        Scores all candidates with opencode-go/gemini-decision-1 and optionally downloads top visual bytes."""
        q = (query or "").strip()
        if not q:
            return []
        candidates: list[dict[str, Any]] = []
        seen_msg_ids: set[int] = set()
        sh_low = (sender_hint or "").strip().lstrip("@").lower()

        # 1. Per-chat Visual Gallery (media_vault strictly for THIS chat_id)
        try:
            v_rows = await self.db.list_chat_media_only(chat_id, limit=120)
            for v in v_rows:
                mk = (v.get("media_kind") or "").lower()
                if media_kind != "all" and media_kind not in mk:
                    continue
                if sh_low and sh_low not in f"{v.get('sender_name','')} {v.get('tags','')} {v.get('title','')}".lower():
                    continue
                fp = str(v.get("file_path") or "")
                if not fp or not Path(fp).is_file():
                    continue
                if int(v.get("source_msg_id") or 0) > 0:
                    seen_msg_ids.add(int(v["source_msg_id"]))
                desc = (
                    f"[ГАЛЕРЕЯ #{v['id']} | {mk} | от: {v.get('sender_name') or '?'}] "
                    f"{v.get('title','')} | теги: {v.get('tags','')} | описание: {v.get('vision_desc','')} {v.get('note','')}"
                ).strip()
                candidates.append({
                    "source": "vault",
                    "vault_id": int(v["id"]),
                    "msg_id": int(v.get("source_msg_id") or 0),
                    "file_path": fp,
                    "mime_type": v.get("mime_type") or "image/jpeg",
                    "label": desc[:320],
                })
        except Exception as e:
            log.debug("Ref hunter vault scan skipped: %s", e)

        # 2. Stored visual messages in DB strictly for THIS chat_id
        try:
            m_rows = await self.db.list_media_messages_for_chat(chat_id, limit=100)
            for m in m_rows:
                mid = int(m["msg_id"])
                if mid in seen_msg_ids:
                    continue
                mt = (m.get("media_type") or "").lower()
                if media_kind == "sticker" and "стикер" not in mt and "sticker" not in mt:
                    continue
                if media_kind == "photo" and "фото" not in mt and "photo" not in mt and "картин" not in mt:
                    continue
                if sh_low and sh_low not in f"{m.get('sender_name','')} {m.get('sender_username','')}".lower():
                    continue
                seen_msg_ids.add(mid)
                desc = (
                    f"[ЧАТ #{mid} | {mt} | от: {m.get('sender_name') or '?'} (@{m.get('sender_username') or ''})] "
                    f"текст: {(m.get('text') or '')[:140]} | описание: {(m.get('media_desc') or '')[:180]}"
                ).strip()
                candidates.append({"source": "msg", "msg_id": mid, "label": desc[:320]})
        except Exception as e:
            log.debug("Ref hunter DB media scan skipped: %s", e)

        # 3. Live Telegram recent stickers & photos in THIS chat (catches sticker packs even if never described before!)
        if client is not None and len(candidates) < 160:
            try:
                tg_msgs = await client.get_messages(chat_id, limit=120)
                for m in (tg_msgs or []):
                    if not m or not m.media or int(m.id) in seen_msg_ids:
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
                    desc = f"[ЧАТ #{m.id} | {kind_s} | от: {sn or '?'} (@{su})] {st_info} {(m.raw_text or '')[:140]}".strip()
                    candidates.append({"source": "msg", "msg_id": int(m.id), "tg_msg": m, "label": desc[:320]})
            except Exception as e:
                log.debug("Ref hunter live TG scan skipped: %s", e)

        if not candidates:
            return []

        # Score ALL visual candidates via opencode-go/gemini-decision-1!
        ranked: list[tuple[dict[str, Any], float]] = []
        decision_succeeded = False
        if self.llm.settings.opencode_go_api_key:
            try:
                labels = [c["label"] for c in candidates[:96]]
                score_q = (
                    f"Подходит ли этот элемент (картинка, стикер, стиль или персонаж из чата) как визуальный референс "
                    f"для запроса: «{q}»" + (f" (от участника {sender_hint})" if sender_hint else "")
                )
                _fb_ap: list[str] = []
                try:
                    _cr = await self.db.get_chat(chat_id) or {}
                    _am = _cr.get("aux_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                    _mm = _cr.get("model_override") or await self.db.get_setting("chat_model", self.settings.default_chat_model)
                    for _x in (_am, _mm):
                        if _x and str(_x) not in _fb_ap:
                            _fb_ap.append(str(_x))
                except Exception:
                    pass
                scored, _ = await self.llm.score_chat_chunks(
                    labels, score_q, model="gemini-decision-1", batch_size=12, fallback_models=_fb_ap
                )
                decision_succeeded = True
                for idx_c, prob in scored:
                    if prob >= min_prob:
                        ranked.append((candidates[idx_c], float(prob)))
            except Exception as e:
                log.debug("Gemini Decision ref scoring fallback: %s", e)

        # Lexical fallback ONLY if Decision scoring failed or is not configured (never override a real low score!)
        if not ranked and not decision_succeeded:
            toks = [t for t in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}", q.lower()) if t not in ("стикер", "арт", "сделай", "нарисуй", "стиле", "для")]
            for c in candidates:
                low_l = c["label"].lower()
                hits = sum(1 for t in toks if t in low_l)
                if hits > 0:
                    ranked.append((c, min(0.85, 0.35 + 0.2 * hits)))
            ranked.sort(key=lambda x: x[1], reverse=True)

        results: list[dict[str, Any]] = []
        for cand, prob in ranked[: max(1, min(6, int(limit)))]:
            item = {
                "source": cand["source"],
                "vault_id": cand.get("vault_id", 0),
                "msg_id": cand.get("msg_id", 0),
                "prob": round(prob, 4),
                "label": cand["label"],
            }
            if download:
                raw_b = b""
                mime_b = "image/jpeg"
                if cand["source"] == "vault" and cand.get("file_path") and Path(cand["file_path"]).is_file():
                    raw_b = Path(cand["file_path"]).read_bytes()
                    mime_b = cand.get("mime_type") or _sniff_image_mime(raw_b) or "image/jpeg"
                elif cand["source"] == "msg" and client is not None and cand.get("msg_id"):
                    try:
                        m_obj = cand.get("tg_msg") or await client.get_messages(chat_id, ids=int(cand["msg_id"]))
                        if m_obj and m_obj.media:
                            mime_doc = (getattr(getattr(m_obj, "file", None), "mime_type", "") or "").lower()
                            size_doc = int(getattr(getattr(m_obj, "file", None), "size", 0) or 0)
                            if (getattr(m_obj, "photo", None) or mime_doc.startswith("image/")) and size_doc <= 6_000_000:
                                raw_b = await client.download_media(m_obj, file=bytes) or b""
                            else:
                                raw_b = await client.download_media(m_obj, file=bytes, thumb=-1) or b""
                            mime_b = _sniff_image_mime(raw_b) or "image/jpeg"
                    except Exception:
                        raw_b = b""
                if raw_b and _sniff_image_mime(raw_b):
                    item["bytes"] = raw_b
                    item["mime"] = mime_b
            results.append(item)
        return results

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

    async def extract_requested_participants(
        self, client: Optional[TelegramClient], chat_id: int, text: str, *, exclude_bot_id: int = 0
    ) -> list[tuple[int, str, str]]:
        """Auto-detect real chat members mentioned by name/declension/translit/@username in text (works even for Muuuuuuurs, 𝐉𝐞𝐧𝐧𝐢𝐟𝐞𝐫, 𝐕𝐮𝐥𝐜𝐚𝐧!)."""
        raw_t = str(text or "").strip()
        if not raw_t:
            return []
        roster = await self._get_chat_roster(client, chat_id, limit=35) if client else []
        if not roster:
            # Fallback to DB-only roster when client is None (unit tests / offline)
            try:
                recent = await self.db.get_recent_messages(chat_id, limit=250)
                seen_r: dict[int, dict[str, Any]] = {}
                for m in reversed(recent):
                    uid = int(m.get("sender_id") or 0)
                    if uid <= 0 or uid in seen_r:
                        continue
                    seen_r[uid] = {
                        "user_id": uid,
                        "name": (m.get("sender_name") or str(uid))[:64],
                        "username": (m.get("sender_username") or "")[:40],
                        "is_bot": bool(m.get("is_bot")),
                    }
                roster = list(seen_r.values())
            except Exception:
                return []
        req_tokens = re.findall(r"[@A-Za-zА-Яа-яЁё0-9_]{3,}", raw_t)
        _stop = {
            "славик", "славика", "славику", "славиком", "slavik",
            "мем", "арт", "аву", "авы", "авой", "аватар", "аватары", "аватарку", "аватарки",
            "про", "его", "него", "её", "нее", "них", "ещё", "еще", "все", "всех", "вместе",
            "нарисуй", "сгенерируй", "сделай", "добавь", "убери", "удали", "перерисуй", "переделай",
            "используй", "реф", "рефы", "реферов", "референс", "референсы", "стиле", "стиль",
            "комикс", "манга", "мангу", "стикер", "стикеры", "скейт", "скейте", "одном", "одной",
            "катаются", "едут", "рядом", "вместе", "чат", "чата", "чате", "участник", "участники",
            "участников", "портрет", "картинку", "арты", "парни", "парней", "ребята", "ребят",
            "four", "three", "young", "guys", "comic", "manga", "style", "panel", "skateboard",
            "together", "with", "from", "into", "over", "under", "train", "sunset", "panic",
        }
        hits: list[tuple[int, str, str]] = []
        seen_uids: set[int] = set()
        for tok in req_tokens:
            tl = tok.lower().lstrip("@")
            if len(tl) < 3 or tl in _stop:
                continue
            best_sc = 0.0
            best_item: Optional[dict[str, Any]] = None
            thr = 0.84 if tok.startswith("@") else 0.86
            for r_item in roster:
                uid_r = int(r_item.get("user_id") or 0)
                if uid_r <= 0 or uid_r in seen_uids:
                    continue
                if exclude_bot_id and uid_r == int(exclude_bot_id):
                    continue
                if r_item.get("is_bot"):
                    continue
                sc = name_match_score(tok, r_item.get("name") or "", r_item.get("username") or "")
                if sc >= thr and sc > best_sc:
                    best_sc = sc
                    best_item = r_item
            if best_item is not None:
                uid_b = int(best_item["user_id"])
                seen_uids.add(uid_b)
                hits.append((uid_b, str(best_item.get("name") or uid_b), str(best_item.get("username") or "")))
                if len(hits) >= 5:
                    break
        return hits

    async def resolve_participant_in_chat(
        self, client: TelegramClient, chat_id: int, query: str
    ) -> Optional[tuple[int, str, str]]:
        """Resolve a participant name / Cyrillic transliteration / Russian declension / @username in THIS chat."""
        q = (query or "").strip()
        if not q:
            return None

        # Self check ("Славик", "Slavik")
        q_low = q.lstrip("@").lower()
        if q_low in ("славик", "славика", "славику", "slavik", "slavik_userbot", "тебя", "твоя ава", "твою аву", "себя"):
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

        # 3. Fallback: user_dossiers ONLY if that user actually belongs to THIS chat!
        try:
            d = await self.db.find_dossier_by_name(q)
            if d:
                cand_uid = int(d["user_id"])
                recent_chat = await self.db.get_recent_messages(chat_id, limit=500)
                in_chat = any(int(m.get("sender_id") or 0) == cand_uid for m in recent_chat)
                if not in_chat:
                    try:
                        await client.get_permissions(chat_id, cand_uid)
                        in_chat = True
                    except Exception:
                        in_chat = False
                if in_chat:
                    return cand_uid, d.get("display_name") or q, d.get("username") or ""
        except Exception:
            pass
        return None

    async def _download_safe_ref_url(
        self, url: str, *, allow_nsfw: bool = False, label: str = "ref_url"
    ) -> Optional[tuple[bytes, str]]:
        """Download a public image URL (e.g. Pinterest pin) via SSRF-safe safe_get + fail-closed MediaEgressGate."""
        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")):
            return None
        bad_u, _ = is_unsafe_web_query_or_url(u)
        if bad_u and not allow_nsfw:
            return None
        try:
            ir = await safe_get(u, max_bytes=5_000_000, timeout=11.0)
        except Exception:
            return None
        if not ir.is_success or ir.truncated or len(ir.content) < 4000:
            return None
        ct = _sniff_image_mime(ir.content) or (ir.content_type if ir.content_type in ("image/jpeg", "image/png", "image/webp") else "")
        if ct not in ("image/jpeg", "image/png", "image/webp"):
            return None
        if not allow_nsfw:
            if self.media_gate is not None:
                v_ref = await self.media_gate.check_bytes(ir.content, mime_hint=ct, label=f"{label}:{u[:60]}")
            else:
                v_ref = await self.llm.check_image_safety(ir.content, mime_type=ct)
            if not v_ref.get("safe"):
                log.warning("Blocked unsafe reference URL %s (%s)", u[:80], v_ref.get("category"))
                return None
        return ir.content, ct

    async def _fetch_web_ref_images(self, public_subject: str, limit: int = 2) -> list[tuple[bytes, str]]:
        """Privacy-sanitized public visual reference search: tries Pinterest first, falls back to Tavily."""
        q = re.sub(r"@[A-Za-z0-9_]+", "", public_subject or "").strip()
        if not q or len(q) < 3:
            return []
        cand_urls: list[str] = []
        # 1. Public Pinterest visual references (best for art styles, aesthetics, character design)
        try:
            p_res = await get_pinterest_client().search_pins(f"{q} art reference", max_results=5)
            for pin in (p_res.get("pins") or []):
                u = str(pin.get("image_url") or "").strip()
                if u:
                    cand_urls.append(u)
        except Exception as e:
            log.debug("Pinterest web ref skipped: %s", e)

        # 2. Fallback: Tavily web image search
        if len(cand_urls) < limit and self.settings.tavily_api_key:
            try:
                async with httpx.AsyncClient(timeout=15.0) as hc:
                    r = await hc.post(
                        "https://api.tavily.com/search",
                        json={
                            "api_key": self.settings.tavily_api_key,
                            "query": f"{q} character official art reference",
                            "include_images": True,
                            "max_results": 3,
                        },
                    )
                    r.raise_for_status()
                    for u in (r.json().get("images") or [])[:5]:
                        url = str(u.get("url") if isinstance(u, dict) else u or "").strip()
                        if url and url not in cand_urls:
                            cand_urls.append(url)
            except Exception as e:
                log.debug("Tavily web ref search skipped: %s", e)

        out: list[tuple[bytes, str]] = []
        for url in cand_urls[:7]:
            got = await self._download_safe_ref_url(url, allow_nsfw=False, label="web_ref")
            if got:
                out.append(got)
                if len(out) >= limit:
                    break
        return out

    async def run_prompt_master(
        self,
        raw_request: str,
        chat: dict[str, Any],
        sender_name: str,
        lore_titles: list[str],
        roster_lines: Optional[list[str]] = None,
        as_sticker: bool = False,
        lore_context: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """Fast prompt-master: converts casual Russian art request into structured prompt + ref plan."""
        style_prefix = await self.db.get_setting("art_style_prefix", "")
        # "Промпт-мастер" model role from the panel (was configurable but never used)
        aux_model = (
            chat.get("supervisor_model_override")
            or chat.get("aux_model_override")
            or await self.db.get_setting("aux_model", self.settings.default_aux_model)
        )
        allow_nsfw = bool(chat.get("allow_nsfw", 0))

        sticker_rules = (
            "- ЭТО TELEGRAM-СТИКЕР (die-cut sticker)! В prompt ОБЯЗАТЕЛЬНО задай: "
            "'die-cut Telegram sticker illustration, single expressive centered character with clean crisp dark outline, "
            "isolated on a completely plain solid pure #FFFFFF white background, zero background scenery, no floor shadow, no border frame'. "
            "Никакого сложного фона — только персонаж на чистом однотонном белом фоне, чтобы он идеально вырезался в прозрачный 512x512 WebP!\n"
            if as_sticker else ""
        )
        sys_msg = (
            "Ты — быстрый промпт-мастер для генерации иллюстраций в Telegram-чате.\n"
            "Верни СТРОГО JSON-объект:\n"
            '{"prompt": "vivid English image prompt (60-120 words)", '
            '"include_sender_avatar": true/false, '
            '"participant_names": ["..."], '
            '"fandom_queries": ["..."], '
            '"web_ref_query": ""}\n'
            "ПРАВИЛА:\n"
            + sticker_rules
            + "- Если просят «нарисуй меня / со мной / мою аву» -> include_sender_avatar=true. ИНАЧЕ СТРОГО include_sender_avatar=false (НИКОГДА не добавляй автора запроса, если он себя не просил!).\n"
            "- Если упомянуты участники чата (даже кириллицей или в падеже, напр. «нурс» -> «Muuuuuuurs», «рофин» -> «Dofin 🫂», «назар» -> «Nestor») -> ОБЯЗАТЕЛЬНО сопоставь их со списком участников чата и добавь точные имена в participant_names! НИКОГДА не добавляй Славика или посторонних участников, которых не просили!\n"
            "- Если просят мем/комикс с конкретными надписями, репликами, вопросами или диалогом — ОБЯЗАТЕЛЬНО включи этот текст/надписи прямо в prompt (в кавычках, чётким читаемым шрифтом на русском языке).\n"
            "- Если будут переданы аватарки участников — явно укажи в prompt сохранить узнаваемую внешность/персонажа с приложенной референс-аватарки.\n"
            "- Если упомянуты персонажи из фандома чата -> добавь в fandom_queries.\n"
            "- Если нужен внешний каноничный персонаж (из аниме/игр/фильмов, НЕ из приватного чата) -> укажи короткий публичный запрос на английском в web_ref_query, иначе пустая строка.\n"
            + ("" if allow_nsfw else "- СТРОГО SFW! Никакой эротики, наготы, фетишей и жести.\n")
            + (f"- Обязательный стиль-префикс: {style_prefix}\n" if style_prefix else "")
        )
        canon_block = (
            "Каноны и лор чата (учитывай внешность и детали, если речь о них):\n"
            + "\n".join(f"- {c[:260]}" for c in (lore_context or [])[:4])
            + "\n"
            if lore_context else ""
        )
        user_msg = (
            f"Автор запроса: {sender_name}\n"
            f"Активные участники этого чата: {', '.join((roster_lines or [])[:25]) or 'неизвестно'}\n"
            f"Доступные карточки фандома: {', '.join(lore_titles[:20]) or 'нет'}\n"
            f"{canon_block}"
            f"Запрос: {raw_request}"
        )
        try:
            res = await self.llm.chat_complete(
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                model=aux_model,
                temperature=0.35,
                reasoning_effort="none",
                max_tokens=900,
                session_key="prompt_master",
            )
            m = re.search(r"\{.*\}", res.get("content") or "", flags=re.S)
            if m:
                data = json.loads(m.group(0))
                if isinstance(data, dict) and data.get("prompt"):
                    return data
        except Exception as e:
            log.warning("Prompt master fallback: %s", e)
        return {
            "prompt": f"{style_prefix} {raw_request}".strip(),
            "include_sender_avatar": any(w in raw_request.lower() for w in ("меня", "со мной", "мою аву", "себя")),
            "participant_names": [],
            "fandom_queries": [],
            "web_ref_query": "",
        }

    async def visual_qa_check(
        self, img_bytes: bytes, mime: str, prompt: str, vision_model: str, allow_nsfw: bool
    ) -> tuple[bool, str]:
        """Lightweight Visual QA inspired by Pocket_bitik gen_qa.py."""
        qa_prompt = (
            "Inspect this generated image against the requested scene.\n"
            f"Requested prompt: {prompt[:350]}\n"
            "Return STRICT JSON: {\"ok\": true/false, \"reason\": \"short reason\", \"repair_hint\": \"specific fix if ok=false\"}.\n"
            "Set ok=false ONLY for severe defects: blank/corrupted image, totally wrong subject, severe anatomical horror, unreadable garbled main text"
            + ("" if allow_nsfw else ", or NSFW/sexualized content")
            + ". Otherwise set ok=true."
        )
        try:
            txt = await self.llm.vision_describe(
                img_bytes, mime_type=mime, prompt=qa_prompt, model=vision_model, allow_fallback=False
            )
            m = re.search(r"\{.*\}", txt or "", flags=re.S)
            if m:
                j = json.loads(m.group(0))
                raw_ok = j.get("ok", True)
                if isinstance(raw_ok, bool):
                    ok = raw_ok
                elif isinstance(raw_ok, str):
                    ok = raw_ok.strip().lower() not in ("false", "0", "no", "нет")
                else:
                    ok = bool(raw_ok)
                hint = str(j.get("repair_hint") or j.get("reason") or "").strip()
                return ok, hint
        except Exception as e:
            log.debug("Visual QA skipped: %s", e)
        return True, "qa_skipped"

    def get_active_jobs(self, chat_id: int, max_age_sec: float = 180.0) -> list[dict[str, Any]]:
        """Return currently running/queued background art jobs for THIS chat so Slavik never spawns duplicates."""
        now = time.time()
        out: list[dict[str, Any]] = []
        for j in self.jobs:
            if int(j.chat_id) != int(chat_id):
                continue
            if j.status in ("queued", "running", "qa_repair") and (now - float(j.created_at or 0.0)) <= max_age_sec:
                d = j.to_dict()
                d["age_sec"] = max(0, int(now - float(j.created_at or now)))
                out.append(d)
        return out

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
    ) -> ArtJob:
        job = ArtJob(
            job_id=uuid.uuid4().hex[:8],
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            raw_request=raw_request,
            refs_planned=list(refs_planned or [])[:6],
        )
        self.jobs.append(job)
        if len(self.jobs) > 60:
            self.jobs = self.jobs[-60:]

        task = asyncio.create_task(
            self._run_job(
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
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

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
    ) -> None:
        job.status = "running"
        t0 = time.monotonic()
        allow_nsfw = bool(chat.get("allow_nsfw", 0))
        try:
            if not allow_nsfw and is_nsfw_prompt(job.raw_request + " " + direct_prompt):
                raise ValueError("Запрос заблокирован NSFW-фильтром этого чата")

            lore_rows = await self.db.list_lore_for_chat(int(job.chat_id))
            roster = await self._get_chat_roster(client, job.chat_id, limit=25)
            roster_lines = [
                f"{r['name']}{(' (@' + r['username'] + ')') if r.get('username') else ''}"
                for r in roster
            ]
            plan: dict[str, Any]
            pre_lore = await self.db.search_lore(job.raw_request, limit=4, chat_id=job.chat_id)
            pre_lore_ctx = [
                f"{lr.get('title', '')}: {str(lr.get('content') or '')[:220]}"
                for lr in pre_lore if str(lr.get("content") or "").strip()
            ]
            if use_prompt_master:
                plan = await self.run_prompt_master(
                    job.raw_request, chat, job.user_name, [r["title"] for r in lore_rows],
                    roster_lines=roster_lines, as_sticker=as_sticker, lore_context=pre_lore_ctx,
                )
            else:
                style_prefix = await self.db.get_setting("art_style_prefix", "")
                p_txt = direct_prompt or job.raw_request
                plan = {
                    "prompt": f"{style_prefix}\n{p_txt}".strip() if style_prefix else p_txt,
                    "include_sender_avatar": include_sender_avatar,
                    "participant_names": participant_names,
                    "fandom_queries": [],
                    "web_ref_query": "",
                }

            prompt = str(plan.get("prompt") or direct_prompt or job.raw_request).strip()
            scene_prompt = prompt  # Clean Prompt Master / scene description for provenance memory
            ref_images: list[tuple[bytes, str]] = []
            ref_labels: list[str] = []
            ref_sources: list[str] = []
            seen_uids: set[int] = set()

            # 1. Sender avatar (ONLY if explicitly requested — never hijack group scenes with requester's avatar!)
            req_low = (job.raw_request or "").lower()
            explicit_self_cue = bool(
                re.search(r"(?<![а-яёa-z])(?:меня|со\s+мной|мою\s+ав\w*|себя|мне\s+ав\w*)(?![а-яёa-z])", req_low)
                or (job.user_name and name_match_score(job.user_name, job.raw_request, "") >= 0.85)
            )
            if include_sender_avatar or (plan.get("include_sender_avatar") and explicit_self_cue):
                av = await self._fetch_avatar(client, job.user_id)
                if av:
                    ref_images.append(av)
                    ref_labels.append(f"Reference image #{len(ref_images)} is the Telegram avatar/character of {job.user_name}")
                    ref_sources.append(f"аватар {job.user_name}")
                    seen_uids.add(job.user_id)

            # 2. Mentioned chat participants' avatars (supports Cyrillic translit, stretched nicks, Unicode fonts & live Telegram roster!)
            me_uid = 0
            try:
                me_o = await client.get_me() if client else None
                me_uid = int(getattr(me_o, "id", 0) or 0)
            except Exception:
                me_uid = 0
            explicit_bot_cue = bool(
                any(str(x).strip().lower().lstrip("@") in ("славик", "slavik", "slavik_userbot", "тебя", "твою аву", "себя") for x in participant_names)
                or re.search(r"(?:со\s+славиком|славика\s+в\s+кадр|с\s+тобой|твою\s+ав\w*|аву\s+славика)", req_low)
            )
            all_pnames = list(dict.fromkeys([str(x).strip() for x in (participant_names + list(plan.get("participant_names") or [])) if str(x).strip()]))

            # Auto-detect mentioned roster members from raw_request if still under 5 participants
            if len(all_pnames) < 5:
                auto_p = await self.extract_requested_participants(client, job.chat_id, job.raw_request or "", exclude_bot_id=(0 if explicit_bot_cue else me_uid))
                for _, nm_a, _ in auto_p:
                    if nm_a not in all_pnames:
                        all_pnames.append(nm_a)

            for pname in all_pnames[:5]:
                resolved = await self.resolve_participant_in_chat(client, job.chat_id, str(pname))
                if resolved and int(resolved[0]) not in seen_uids:
                    uid_r, name_r, _ = resolved
                    # Never silently inject Slavik's own avatar unless user explicitly asked for Slavik in the art!
                    if me_uid and uid_r == me_uid and not explicit_bot_cue:
                        continue
                    av = await self._fetch_avatar(client, uid_r)
                    if av:
                        ref_images.append(av)
                        ref_labels.append(f"Reference image #{len(ref_images)} is the Telegram avatar/character of {name_r} — preserve their recognizable appearance/face/character style from this avatar!")
                        ref_sources.append(f"аватар {name_r}")
                        seen_uids.add(uid_r)

            if ref_labels:
                prompt = "\n".join(ref_labels) + "\n\n" + prompt

            # 2b. Explicit chat message image refs (ref_msg_ids)
            for mid in (ref_msg_ids or [])[:3]:
                if len(ref_images) >= 6:
                    break
                try:
                    m = await client.get_messages(job.chat_id, ids=int(mid))
                    if m and m.media:
                        size = int(getattr(getattr(m, "file", None), "size", 0) or 0)
                        mime_doc = (getattr(getattr(m, "file", None), "mime_type", "") or "").lower()
                        if mime_doc.startswith("image/") or getattr(m, "photo", None):
                            raw_m = await client.download_media(m, file=bytes) if size <= 6_000_000 else None
                        else:
                            # videos / GIFs / animated stickers: use the preview frame, never the whole file
                            raw_m = await client.download_media(m, file=bytes, thumb=-1)
                        sniffed = _sniff_image_mime(raw_m or b"")
                        if raw_m and sniffed and len(raw_m) < 6_000_000:
                            ref_images.append((raw_m, sniffed))
                            ref_sources.append(f"сообщ.#{int(mid)}")
                except Exception as e:
                    log.debug("ref msg %s skipped: %s", mid, e)

            # 2c. Explicit Media Vault refs (ref_media_ids), explicit ref_urls (e.g. Pinterest pins) & extra local paths
            for mv_id in (ref_media_ids or [])[:3]:
                if len(ref_images) >= 6:
                    break
                item = await self.db.get_media_item_for_chat(int(mv_id), job.chat_id)
                if item and item.get("file_path") and Path(item["file_path"]).is_file():
                    p = Path(item["file_path"])
                    mime_m = item.get("mime_type") or ("image/png" if p.suffix.lower() == ".png" else "image/jpeg")
                    if mime_m.startswith("image/"):
                        ref_images.append((p.read_bytes(), mime_m))
                        ref_sources.append(f"сейф#{int(mv_id)} ({str(item.get('title') or '')[:35]})")

            for rurl in (ref_urls or [])[:2]:
                if len(ref_images) >= 6:
                    break
                got_r = await self._download_safe_ref_url(str(rurl), allow_nsfw=allow_nsfw, label="explicit_ref_url")
                if got_r:
                    ref_images.append(got_r)
                    ref_sources.append(f"веб-реф ({str(rurl)[:60]})")
                    prompt = f"Reference image #{len(ref_images)} is a user/Pinterest visual style reference — match its aesthetic/composition!\n" + prompt

            for ep in (extra_ref_paths or [])[:3]:
                if len(ref_images) >= 6:
                    break
                if Path(ep).is_file():
                    p = Path(ep)
                    mime_e = "image/png" if p.suffix.lower() == ".png" else ("image/webp" if p.suffix.lower() == ".webp" else "image/jpeg")
                    ref_images.append((p.read_bytes(), mime_e))
                    ref_sources.append(f"файл {p.name}")

            # 3. Fandom DB local character reference images
            fq_hay = " ".join(str(x) for x in (plan.get("fandom_queries") or [])) + " " + job.raw_request
            matched_lore = await self.db.search_lore(fq_hay, limit=4, chat_id=job.chat_id)
            pre_slugs = {lr.get("slug") for lr in pre_lore}
            lore_text_notes: list[str] = []
            for lr in matched_lore:
                ip = (lr.get("image_path") or "").strip()
                if ip and Path(ip).is_file() and len(ref_images) < 6:
                    raw = Path(ip).read_bytes()
                    mime = "image/png" if ip.lower().endswith(".png") else "image/jpeg"
                    ref_images.append((raw, mime))
                    ref_sources.append(f"лор ({str(lr.get('title') or '')[:35]})")
                l_content = str(lr.get("content") or "").strip()
                if l_content and (not use_prompt_master or lr.get("slug") not in pre_slugs):
                    lore_text_notes.append(f"{lr.get('title', '')}: {l_content[:200]}")
            if lore_text_notes:
                prompt = "Canon lore context: " + " | ".join(lore_text_notes[:3]) + "\n" + prompt

            # 3b. Auto visual reference hunt across THIS chat's gallery & sticker/photo history via gemini-decision-1!
            # Skip any vault_id / msg_id already attached so we never duplicate the same image twice!
            used_vault_ids = {int(x) for x in (ref_media_ids or []) if str(x).isdigit()}
            used_msg_ids = {int(x) for x in (ref_msg_ids or []) if str(x).isdigit()}
            has_explicit_visual_ref = bool(
                ref_images and (ref_msg_ids or ref_media_ids or ref_urls or extra_ref_paths)
            )
            if not has_explicit_visual_ref and len(ref_images) < 5:
                try:
                    auto_refs = await self.find_chat_visual_refs(
                        client, job.chat_id, job.raw_request, limit=min(2, 5 - len(ref_images)), download=True, min_prob=0.52
                    )
                    for ar in auto_refs:
                        v_id = int(ar.get("vault_id") or 0)
                        m_id = int(ar.get("msg_id") or 0)
                        if (v_id and v_id in used_vault_ids) or (m_id and m_id in used_msg_ids):
                            continue
                        if ar.get("bytes") and len(ref_images) < 6:
                            if v_id:
                                used_vault_ids.add(v_id)
                            if m_id:
                                used_msg_ids.add(m_id)
                            ref_images.append((ar["bytes"], ar.get("mime") or "image/jpeg"))
                            ref_sources.append(f"авто-реф чата ({str(ar.get('label') or '')[:45]})")
                            prompt = (
                                f"Reference image #{len(ref_images)} is a style/subject visual reference found in THIS chat "
                                f"({ar.get('label', '')[:120]}) — match its relevant style/details where requested.\n"
                                + prompt
                            )
                except Exception as are:
                    log.debug("Auto chat ref hunter skipped: %s", are)

            # 4. Safe public web reference image (Pocket_bitik superpower!)
            web_q = str(plan.get("web_ref_query") or "").strip()
            web_refs_on = (await self.db.get_setting("web_refs_enabled", "1")) == "1"
            if web_refs_on and web_q and len(ref_images) < 4:
                wrefs = await self._fetch_web_ref_images(web_q, limit=1)
                if wrefs:
                    ref_images.extend(wrefs)
                    ref_sources.append(f"авто-веб ({web_q[:40]})")

            job.refs_count = len(ref_images)
            job.refs_planned = list(ref_sources[:6])
            img_model = chat.get("image_model_override") or await self.db.get_setting("image_model", self.settings.default_image_model)
            job.model = img_model

            img_bytes, mime = await self.llm.generate_image(prompt, ref_images=ref_images, model=img_model)

            # 5. Optional Visual QA + 1 auto-repair
            qa_on = (await self.db.get_setting("visual_qa_enabled", "1")) == "1"
            if qa_on:
                vis_model = chat.get("vision_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
                ok, hint = await self.visual_qa_check(img_bytes, mime, prompt, vis_model, allow_nsfw)
                job.qa_verdict = "OK" if ok else f"REPAIR: {hint[:80]}"
                if not ok and hint:
                    job.status = "qa_repair"
                    repaired_prompt = f"{prompt}\nImportant fix: {hint}"
                    try:
                        img_bytes, mime = await self.llm.generate_image(repaired_prompt, ref_images=ref_images, model=img_model)
                        job.qa_verdict = f"REPAIRED ({hint[:60]})"
                    except Exception as re_err:
                        log.warning("Visual QA repair failed, using original: %s", re_err)

            # Fail-closed safety gate on generated art before posting in SFW chats (H2 + Claude #1)
            if not allow_nsfw:
                if self.media_gate is not None:
                    v_gen = await self.media_gate.check_bytes(
                        img_bytes, mime_hint=mime, chat_id=job.chat_id, user_id=job.user_id, label=("gen_sticker" if as_sticker else "gen_art")
                    )
                else:
                    v_gen = await self.llm.check_image_safety(img_bytes, mime_type=mime)
                if not v_gen.get("safe"):
                    emit_event(
                        "art_safety_block", chat_id=job.chat_id, user_id=job.user_id, ok=False,
                        data={"job_id": job.job_id, "category": v_gen.get("category"), "score": v_gen.get("score"), "prompt": job.raw_request[:120]},
                    )
                    raise ValueError(f"Сгенерированный арт заблокирован фильтром безопасности ({v_gen.get('category')})")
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
                        client, job.chat_id, pack_doc, reply_to=reply_to_msg_id, action="typing",
                    )
                else:
                    bio = io.BytesIO(st_webp)
                    bio.name = f"slavik_sticker_{job.job_id}.webp"
                    attrs = [
                        DocumentAttributeSticker(alt=(sticker_emoji or "😎")[:4], stickerset=InputStickerSetEmpty()),
                        DocumentAttributeFilename(file_name="sticker.webp"),
                    ]
                    sent_id = await self.sender.send_file_safe(
                        client, job.chat_id, bio, reply_to=reply_to_msg_id, action="typing", attributes=attrs,
                    )
                refs_str = ", ".join(ref_sources[:6]) if ref_sources else "без рефов"
                mtype_saved = "sticker"
                mdesc_saved = (
                    f"Сгенерированный стикер [рефы: {refs_str}]: "
                    f"запрос=«{job.raw_request[:170]}» | итоговый промпт=«{scene_prompt[:320]}»"
                )
            else:
                ext = "png" if "png" in mime else "jpg"
                bio = io.BytesIO(img_bytes)
                bio.name = f"slavik_art_{job.job_id}.{ext}"
                sent_id = await self.sender.send_file_safe(
                    client, job.chat_id, bio, reply_to=reply_to_msg_id, action="photo"
                )
                refs_str = ", ".join(ref_sources[:6]) if ref_sources else "без рефов"
                mtype_saved = "photo"
                mdesc_saved = (
                    f"Сгенерированный арт [рефы: {refs_str}]: "
                    f"запрос=«{job.raw_request[:170]}» | итоговый промпт=«{scene_prompt[:320]}»"
                )
            if sent_id:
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
                        text="",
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
                            text="",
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
                            "args": f"msg=#{sent_id} refs=[{refs_str[:160]}]",
                            "out": f"запрос: {job.raw_request[:120]} | сцена: {scene_prompt[:220]}",
                            "ms": int((time.monotonic() - t0) * 1000),
                            "ok": True,
                            "out_len": len(scene_prompt),
                        }],
                        prompt_tokens=0,
                        cached_tokens=0,
                        completion_tokens=0,
                        total_ms=int((time.monotonic() - t0) * 1000),
                    )
                except Exception as tr_err:
                    log.warning("save_turn_trace(art_delivered) failed: %s", tr_err)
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
            await self.db.log_audit(
                "art_job",
                chat_id=job.chat_id,
                user_id=job.user_id,
                model=img_model,
                latency_ms=int((time.monotonic() - t0) * 1000),
                summary=f"[{job.job_id}] refs={job.refs_count} qa={job.qa_verdict or 'off'} | {job.raw_request[:110]}",
            )
        except Exception as e:
            job.status = "failed"
            job.error = str(e)
            job.finished_at = time.time()
            log.warning("Background art job %s failed: %s", job.job_id, e)
            await self.db.log_audit(
                "art_job_error", chat_id=job.chat_id, user_id=job.user_id,
                model=job.model, summary=job.raw_request[:120], error=str(e),
            )
            try:
                await self.sender.send_burst(
                    client, job.chat_id, f"Не вышло с картинкой, сорян ({_user_facing_error(e)})",
                    reply_to=reply_to_msg_id, burst_enabled=False,
                )
            except Exception:
                pass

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
    ) -> ArtJob:
        """Generate a consistent 2x2 (4) or 3x2 (6) sticker sheet in 1 single generation, slice into individual
        512x512 die-cut RGBA WebP stickers, upload ALL to Slavik's pack (or a brand-new themed pack), and post preview + link."""
        n = 6 if int(count or 4) >= 5 else 4
        job = ArtJob(
            job_id=uuid.uuid4().hex[:8],
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            raw_request=f"[SET x{n}] {raw_request}"[:140],
        )
        self.jobs.append(job)
        if len(self.jobs) > 60:
            self.jobs = self.jobs[-60:]
        task = asyncio.create_task(
            self._run_sticker_sheet_job(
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
            )
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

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
    ) -> None:
        job.status = "running"
        t0 = time.monotonic()
        allow_nsfw = bool(chat.get("allow_nsfw", 0))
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
            if not allow_nsfw and is_nsfw_prompt(raw_request):
                raise ValueError("Запрос заблокирован NSFW-фильтром этого чата")

            ref_images: list[tuple[bytes, str]] = []
            ref_labels: list[str] = []
            seen_uids: set[int] = set()

            if include_sender_avatar:
                av = await self._fetch_avatar(client, job.user_id)
                if av:
                    ref_images.append(av)
                    ref_labels.append(f"Reference image #{len(ref_images)} is the avatar/character of {job.user_name}")
                    seen_uids.add(job.user_id)

            for pname in participant_names[:3]:
                resolved = await self.resolve_participant_in_chat(client, job.chat_id, str(pname))
                if resolved and int(resolved[0]) not in seen_uids:
                    uid_r, name_r, _ = resolved
                    av = await self._fetch_avatar(client, uid_r)
                    if av:
                        ref_images.append(av)
                        ref_labels.append(f"Reference image #{len(ref_images)} is the avatar/character of {name_r} — preserve their recognizable look!")
                        seen_uids.add(uid_r)

            for mid in ref_msg_ids[:2]:
                if len(ref_images) >= 5:
                    break
                try:
                    m = await client.get_messages(job.chat_id, ids=int(mid))
                    if m and m.media:
                        mime_doc = (getattr(getattr(m, "file", None), "mime_type", "") or "").lower()
                        raw_m = await client.download_media(m, file=bytes) if (getattr(m, "photo", None) or mime_doc.startswith("image/")) else await client.download_media(m, file=bytes, thumb=-1)
                        sn = _sniff_image_mime(raw_m or b"")
                        if raw_m and sn:
                            ref_images.append((raw_m, sn))
                            ref_labels.append(f"Reference image #{len(ref_images)} is a style/character reference from this chat — match its art style!")
                except Exception:
                    pass

            for mv_id in ref_media_ids[:2]:
                if len(ref_images) >= 5:
                    break
                it = await self.db.get_media_item_for_chat(int(mv_id), job.chat_id)
                if it and it.get("file_path") and Path(it["file_path"]).is_file():
                    rb = Path(it["file_path"]).read_bytes()
                    sn = _sniff_image_mime(rb)
                    if sn:
                        ref_images.append((rb, sn))
                        ref_labels.append(f"Reference image #{len(ref_images)} is from this chat's visual gallery ({it.get('title','')}).")

            for rurl in (ref_urls or [])[:2]:
                if len(ref_images) >= 5:
                    break
                got_r = await self._download_safe_ref_url(str(rurl), allow_nsfw=allow_nsfw, label="sticker_set_ref_url")
                if got_r:
                    ref_images.append(got_r)
                    ref_labels.append(f"Reference image #{len(ref_images)} is a Pinterest/web visual style reference — match its art style!")

            # Auto-hunt style/character references across THIS chat using gemini-decision-1!
            if len(ref_images) < 4:
                try:
                    auto_refs = await self.find_chat_visual_refs(
                        client, job.chat_id, raw_request, limit=min(2, 4 - len(ref_images)), download=True, min_prob=0.50
                    )
                    for ar in auto_refs:
                        if ar.get("bytes") and len(ref_images) < 5:
                            ref_images.append((ar["bytes"], ar.get("mime") or "image/jpeg"))
                            ref_labels.append(f"Reference image #{len(ref_images)} is a visual style reference from THIS chat ({ar.get('label','')[:100]}).")
                except Exception:
                    pass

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
                + "- 100% IDENTICAL character design, colors, line-weight, and art style across all stickers, changing ONLY expression/pose:\n"
                + panel_lines
            )

            job.refs_count = len(ref_images)
            img_model = chat.get("image_model_override") or await self.db.get_setting("image_model", self.settings.default_image_model)
            job.model = img_model

            sheet_bytes, mime = await self.llm.generate_image(sheet_prompt, ref_images=ref_images, model=img_model)

            if not allow_nsfw:
                if self.media_gate is not None:
                    v_gen = await self.media_gate.check_bytes(
                        sheet_bytes, mime_hint=mime, chat_id=job.chat_id, user_id=job.user_id, label="gen_sticker_sheet"
                    )
                else:
                    v_gen = await self.llm.check_image_safety(sheet_bytes, mime_type=mime)
                if not v_gen.get("safe"):
                    raise ValueError(f"Сет стикеров заблокирован фильтром безопасности ({v_gen.get('category')})")

            sliced_webps = await asyncio.to_thread(slice_sticker_sheet, sheet_bytes, cols=cols, rows=rows)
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
            sent_ids: list[int] = []
            preview_n = min(3, len(input_docs) if input_docs else len(sliced_webps))
            for i in range(preview_n):
                if input_docs:
                    sid = await self.sender.send_file_safe(
                        client, job.chat_id, input_docs[i], reply_to=(reply_to_msg_id if i == 0 else None), action="typing"
                    )
                else:
                    bio = io.BytesIO(sliced_webps[i])
                    bio.name = f"set_{job.job_id}_{i}.webp"
                    attrs = [
                        DocumentAttributeSticker(alt=slot_spec[i][0], stickerset=InputStickerSetEmpty()),
                        DocumentAttributeFilename(file_name="sticker.webp"),
                    ]
                    sid = await self.sender.send_file_safe(
                        client, job.chat_id, bio, reply_to=(reply_to_msg_id if i == 0 else None), action="typing", attributes=attrs
                    )
                if sid:
                    sent_ids.append(int(sid))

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
            else:
                reason_tail = f" ({_html.escape(pack_err[:120])})" if pack_err else ""
                summary_msg = (
                    f"🎨 Нарисовал и нарезал <b>{len(sliced_webps)} стикеров</b> (кинул файлами выше), "
                    f"но залить их в официальный пак Telegram сейчас не вышло{reason_tail}"
                )
            sum_ids = await self.sender.send_burst(
                client, job.chat_id, summary_msg, reply_to=reply_to_msg_id,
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
                        media_desc=f"Стикер #{idx_s+1}/{len(sliced_webps)} из сета: {raw_request[:140]}",
                        is_bot=True, max_keep=self.settings.max_stored_msgs_per_chat,
                        thread_id=int(thread_id or 0),
                    )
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
        except Exception as e:
            job.status = "failed"
            job.error = str(e)
            job.finished_at = time.time()
            log.warning("Sticker sheet job %s failed: %s", job.job_id, e)
            await self.db.log_audit("sticker_set_error", chat_id=job.chat_id, user_id=job.user_id, model=job.model, summary=raw_request[:120], error=str(e))
            try:
                await self.sender.send_burst(
                    client, job.chat_id, f"Не вышло собрать сет стикеров, сорян ({_user_facing_error(e)})",
                    reply_to=reply_to_msg_id, burst_enabled=False,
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
        use_prompt_master: bool = True,
    ) -> tuple[bytes, str]:
        """Synchronous art pipeline for Python Sandbox generate_image() RPC."""
        allow_nsfw = bool(chat.get("allow_nsfw", 0))
        if not allow_nsfw and is_nsfw_prompt(raw_request):
            raise ValueError("Запрос заблокирован NSFW-фильтром")
        lore_rows = await self.db.list_lore_for_chat(int(chat.get('chat_id') or 0))
        if use_prompt_master:
            plan = await self.run_prompt_master(raw_request, chat, user_name, [r["title"] for r in lore_rows])
        else:
            style_prefix = await self.db.get_setting("art_style_prefix", "")
            plan = {"prompt": f"{style_prefix} {raw_request}".strip(), "include_sender_avatar": False, "participant_names": [], "fandom_queries": [], "web_ref_query": ""}
        prompt = str(plan.get("prompt") or raw_request).strip()
        ref_images: list[tuple[bytes, str]] = []
        for ep in (extra_ref_paths or [])[:4]:
            p = Path(ep)
            if p.is_file():
                mime_e = "image/png" if p.suffix.lower() == ".png" else ("image/webp" if p.suffix.lower() == ".webp" else "image/jpeg")
                ref_images.append((p.read_bytes(), mime_e))
        if plan.get("include_sender_avatar") and len(ref_images) < 4:
            av = await self._fetch_avatar(client, user_id)
            if av:
                ref_images.append(av)
        img_model = chat.get("image_model_override") or await self.db.get_setting("image_model", self.settings.default_image_model)
        img_bytes, mime = await self.llm.generate_image(prompt, ref_images=ref_images, model=img_model)
        if (await self.db.get_setting("visual_qa_enabled", "1")) == "1":
            vis_model = chat.get("vision_model_override") or await self.db.get_setting("aux_model", self.settings.default_aux_model)
            ok, hint = await self.visual_qa_check(img_bytes, mime, prompt, vis_model, allow_nsfw)
            if not ok and hint:
                try:
                    img_bytes, mime = await self.llm.generate_image(f"{prompt}\nImportant fix: {hint}", ref_images=ref_images, model=img_model)
                except Exception:
                    pass
        if not allow_nsfw:
            if self.media_gate is not None:
                v_gen = await self.media_gate.check_bytes(
                    img_bytes, mime_hint=mime, chat_id=int(chat.get("chat_id") or 0), user_id=user_id, label="gen_art_sync"
                )
            else:
                v_gen = await self.llm.check_image_safety(img_bytes, mime_type=mime)
            if not v_gen.get("safe"):
                raise ValueError(f"Сгенерированный арт заблокирован фильтром безопасности ({v_gen.get('category')})")
        return img_bytes, mime
