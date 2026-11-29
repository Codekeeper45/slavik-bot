from __future__ import annotations

import asyncio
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
from PIL import Image, ImageDraw, ImageFilter, ImageOps
from telethon import TelegramClient
from telethon.tl.types import DocumentAttributeFilename, DocumentAttributeSticker, InputStickerSetEmpty

from .burst_sender import AntiBanSender
from .config import Settings
from .db import Database
from .llm import LLMClient, is_nsfw_prompt, is_unsafe_web_query_or_url
from .memory import name_match_score, ru_to_lat
from .netguard import safe_get

log = logging.getLogger("slavik.art")
_INTERNAL_URL_RE = re.compile(r"https?://\S+", re.I)


def _user_facing_error(e: BaseException) -> str:
    """Short, leak-free reason for a public chat (no proxy URLs / hosts / stack details)."""
    if isinstance(e, ValueError) and ("NSFW" in str(e) or "заблок" in str(e).lower()):
        return str(e)[:90]
    if isinstance(e, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "генератор не ответил вовремя"
    if isinstance(e, httpx.HTTPError):
        return "генератор картинок сейчас недоступен"
    return _INTERNAL_URL_RE.sub("<url>", str(e))[:90] or "внутренняя ошибка"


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
            "qa_verdict": self.qa_verdict,
            "error": self.error[:200],
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


class ArtPipeline:
    """Pocket_bitik-inspired art pipeline: Prompt Master + Avatars/Fandom/Web Refs + Visual QA + Background Jobs."""

    def __init__(self, settings: Settings, db: Database, llm: LLMClient, sender: AntiBanSender, media_gate: Any = None, sticker_pack: Any = None):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.sender = sender
        self.media_gate = media_gate
        self.sticker_pack = sticker_pack
        self.jobs: list[ArtJob] = []
        self._tasks: set[asyncio.Task] = set()
        self.fandom_dir = settings.db_path.parent / "fandom"
        self.fandom_dir.mkdir(parents=True, exist_ok=True)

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

    async def _fetch_web_ref_images(self, public_subject: str, limit: int = 2) -> list[tuple[bytes, str]]:
        """Privacy-sanitized public web reference search via Tavily (never passes private chat lore)."""
        q = re.sub(r"@[A-Za-z0-9_]+", "", public_subject or "").strip()
        if not q or len(q) < 3 or not self.settings.tavily_api_key:
            return []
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
                imgs = r.json().get("images") or []
            out: list[tuple[bytes, str]] = []
            for u in imgs[:6]:
                url = str(u.get("url") if isinstance(u, dict) else u or "").strip()
                bad_u, _ = is_unsafe_web_query_or_url(url)
                if bad_u:
                    continue
                try:
                    # Image URLs come from arbitrary web pages: fetch through the SSRF guard
                    ir = await safe_get(url, max_bytes=4_500_000, timeout=10.0)
                except Exception:
                    continue
                ct = ir.content_type
                if ir.is_success and not ir.truncated and ct in ("image/jpeg", "image/png", "image/webp") and len(ir.content) > 4000:
                    if self.media_gate is not None:
                        v_ref = await self.media_gate.check_bytes(ir.content, mime_hint=ct, label=f"web_ref:{url[:60]}")
                    else:
                        v_ref = await self.llm.check_image_safety(ir.content, mime_type=ct)
                    if not v_ref.get("safe"):
                        log.warning("Blocked unsafe web reference image %s (%s)", url[:80], v_ref.get("category"))
                        continue
                    out.append((ir.content, ct))
                    if len(out) >= limit:
                        break
            return out
        except Exception as e:
            log.debug("Web ref image search skipped: %s", e)
            return []

    async def run_prompt_master(
        self,
        raw_request: str,
        chat: dict[str, Any],
        sender_name: str,
        lore_titles: list[str],
        roster_lines: Optional[list[str]] = None,
        as_sticker: bool = False,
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
            + "- Если просят «нарисуй меня / со мной / мою аву» -> include_sender_avatar=true.\n"
            "- Если упомянуты участники чата (даже кириллицей или в падеже, напр. «про ареле», «с авой стрелка», «оунер») -> ОБЯЗАТЕЛЬНО сопоставь их со списком участников чата и добавь точные имена в participant_names!\n"
            "- Если просят мем/комикс с конкретными надписями, репликами, вопросами или диалогом — ОБЯЗАТЕЛЬНО включи этот текст/надписи прямо в prompt (в кавычках, чётким читаемым шрифтом на русском языке).\n"
            "- Если будут переданы аватарки участников — явно укажи в prompt сохранить узнаваемую внешность/персонажа с приложенной референс-аватарки.\n"
            "- Если упомянуты персонажи из фандома чата -> добавь в fandom_queries.\n"
            "- Если нужен внешний каноничный персонаж (из аниме/игр/фильмов, НЕ из приватного чата) -> укажи короткий публичный запрос на английском в web_ref_query, иначе пустая строка.\n"
            + ("" if allow_nsfw else "- СТРОГО SFW! Никакой эротики, наготы, фетишей и жести.\n")
            + (f"- Обязательный стиль-префикс: {style_prefix}\n" if style_prefix else "")
        )
        user_msg = (
            f"Автор запроса: {sender_name}\n"
            f"Активные участники этого чата: {', '.join((roster_lines or [])[:25]) or 'неизвестно'}\n"
            f"Доступные карточки фандома: {', '.join(lore_titles[:20]) or 'нет'}\n"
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
            txt = await self.llm.vision_describe(img_bytes, mime_type=mime, prompt=qa_prompt, model=vision_model)
            m = re.search(r"\{.*\}", txt or "", flags=re.S)
            if m:
                j = json.loads(m.group(0))
                ok = bool(j.get("ok", True))
                hint = str(j.get("repair_hint") or j.get("reason") or "").strip()
                return ok, hint
        except Exception as e:
            log.debug("Visual QA skipped: %s", e)
        return True, "qa_skipped"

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
        extra_ref_paths: Optional[list[Path]] = None,
        use_prompt_master: bool = True,
        as_sticker: bool = False,
        sticker_emoji: str = "😎",
    ) -> ArtJob:
        job = ArtJob(
            job_id=uuid.uuid4().hex[:8],
            chat_id=chat_id,
            user_id=user_id,
            user_name=user_name,
            raw_request=raw_request,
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
                extra_ref_paths=extra_ref_paths or [],
                use_prompt_master=use_prompt_master,
                as_sticker=bool(as_sticker),
                sticker_emoji=(sticker_emoji or "😎")[:4],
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
        extra_ref_paths: list[Path],
        use_prompt_master: bool,
        as_sticker: bool = False,
        sticker_emoji: str = "😎",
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
            if use_prompt_master:
                plan = await self.run_prompt_master(
                    job.raw_request, chat, job.user_name, [r["title"] for r in lore_rows],
                    roster_lines=roster_lines, as_sticker=as_sticker,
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
            ref_images: list[tuple[bytes, str]] = []
            ref_labels: list[str] = []
            seen_uids: set[int] = set()

            # 1. Sender avatar
            if plan.get("include_sender_avatar") or include_sender_avatar:
                av = await self._fetch_avatar(client, job.user_id)
                if av:
                    ref_images.append(av)
                    ref_labels.append(f"Reference image #{len(ref_images)} is the Telegram avatar/character of {job.user_name}")
                    seen_uids.add(job.user_id)

            # 2. Mentioned chat participants' avatars (supports Cyrillic translit, Russian declensions & live Telegram roster!)
            all_pnames = list(dict.fromkeys([str(x).strip() for x in (participant_names + list(plan.get("participant_names") or [])) if str(x).strip()]))

            # Auto-detect mentioned roster members ONLY when prompt mentions avatars/memes/participants or uses @username / strong match
            req_low = (job.raw_request or "").lower()
            has_av_cue = bool(re.search(r"(ав[ауойы]|аватар|мем\s+про|про\s+|участник|портрет|@\w+)", req_low))
            if len(all_pnames) < 4 and has_av_cue:
                req_tokens = re.findall(r"[@A-Za-zА-Яа-яЁё0-9_]{4,}", job.raw_request or "")
                _stop_art = {
                    "славик", "славика", "мем", "арт", "аву", "авой", "аватар", "аватарку",
                    "про", "его", "него", "вопросы", "нужно", "сказать", "нарисуй", "сгенерируй",
                    "сделай", "кота", "котик", "кот", "мафия", "совет", "стиле", "нуар", "комикс",
                }
                for r_item in roster:
                    if int(r_item["user_id"]) in seen_uids:
                        continue
                    for tok in req_tokens:
                        if tok.lower().lstrip("@") in _stop_art:
                            continue
                        thr = 0.84 if tok.startswith("@") else 0.88
                        if name_match_score(tok, r_item["name"], r_item.get("username") or "") >= thr:
                            if r_item["name"] not in all_pnames:
                                all_pnames.append(r_item["name"])
                            break

            for pname in all_pnames[:4]:
                resolved = await self.resolve_participant_in_chat(client, job.chat_id, str(pname))
                if resolved and int(resolved[0]) not in seen_uids:
                    uid_r, name_r, _ = resolved
                    av = await self._fetch_avatar(client, uid_r)
                    if av:
                        ref_images.append(av)
                        ref_labels.append(f"Reference image #{len(ref_images)} is the Telegram avatar/character of {name_r} — preserve their recognizable appearance/face/character style from this avatar!")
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
                except Exception as e:
                    log.debug("ref msg %s skipped: %s", mid, e)

            # 2c. Explicit Media Vault refs (ref_media_ids) & extra local paths
            for mv_id in (ref_media_ids or [])[:3]:
                if len(ref_images) >= 6:
                    break
                item = await self.db.get_media_item_for_chat(int(mv_id), job.chat_id)
                if item and item.get("file_path") and Path(item["file_path"]).is_file():
                    p = Path(item["file_path"])
                    mime_m = item.get("mime_type") or ("image/png" if p.suffix.lower() == ".png" else "image/jpeg")
                    if mime_m.startswith("image/"):
                        ref_images.append((p.read_bytes(), mime_m))

            for ep in (extra_ref_paths or [])[:3]:
                if len(ref_images) >= 6:
                    break
                if Path(ep).is_file():
                    p = Path(ep)
                    mime_e = "image/png" if p.suffix.lower() == ".png" else ("image/webp" if p.suffix.lower() == ".webp" else "image/jpeg")
                    ref_images.append((p.read_bytes(), mime_e))

            # 3. Fandom DB local character reference images
            fq_hay = " ".join(str(x) for x in (plan.get("fandom_queries") or [])) + " " + job.raw_request
            matched_lore = await self.db.search_lore(fq_hay, limit=4, chat_id=job.chat_id)
            for lr in matched_lore:
                ip = (lr.get("image_path") or "").strip()
                if ip and Path(ip).is_file() and len(ref_images) < 6:
                    raw = Path(ip).read_bytes()
                    mime = "image/png" if ip.lower().endswith(".png") else "image/jpeg"
                    ref_images.append((raw, mime))

            # 4. Safe public web reference image (Pocket_bitik superpower!)
            web_q = str(plan.get("web_ref_query") or "").strip()
            web_refs_on = (await self.db.get_setting("web_refs_enabled", "1")) == "1"
            if web_refs_on and web_q and len(ref_images) < 4:
                wrefs = await self._fetch_web_ref_images(web_q, limit=1)
                ref_images.extend(wrefs)

            job.refs_count = len(ref_images)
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
                mtype_saved = "sticker"
                mdesc_saved = f"Сгенерированный стикер: {job.raw_request[:180]}"
            else:
                ext = "png" if "png" in mime else "jpg"
                bio = io.BytesIO(img_bytes)
                bio.name = f"slavik_art_{job.job_id}.{ext}"
                sent_id = await self.sender.send_file_safe(
                    client, job.chat_id, bio, reply_to=reply_to_msg_id, action="photo"
                )
                mtype_saved = "photo"
                mdesc_saved = f"Сгенерированный арт: {job.raw_request[:180]}"
            if sent_id:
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
                    )
                except Exception:
                    pass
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
