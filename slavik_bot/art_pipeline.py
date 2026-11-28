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
from telethon import TelegramClient

from .burst_sender import AntiBanSender
from .config import Settings
from .db import Database
from .llm import LLMClient, is_nsfw_prompt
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

    def __init__(self, settings: Settings, db: Database, llm: LLMClient, sender: AntiBanSender):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.sender = sender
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
                url = u.get("url") if isinstance(u, dict) else str(u)
                try:
                    # Image URLs come from arbitrary web pages: fetch through the SSRF guard
                    ir = await safe_get(str(url or ""), max_bytes=4_500_000, timeout=10.0)
                except Exception:
                    continue
                ct = ir.content_type
                if ir.is_success and not ir.truncated and ct in ("image/jpeg", "image/png", "image/webp") and len(ir.content) > 4000:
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

        sys_msg = (
            "Ты — быстрый промпт-мастер для генерации иллюстраций в Telegram-чате.\n"
            "Верни СТРОГО JSON-объект:\n"
            '{"prompt": "vivid English image prompt (60-120 words)", '
            '"include_sender_avatar": true/false, '
            '"participant_names": ["..."], '
            '"fandom_queries": ["..."], '
            '"web_ref_query": ""}\n'
            "ПРАВИЛА:\n"
            "- Если просят «нарисуй меня / со мной» -> include_sender_avatar=true.\n"
            "- Если упомянуты участники чата -> добавь их имена в participant_names.\n"
            "- Если упомянуты персонажи из фандома чата -> добавь в fandom_queries.\n"
            "- Если нужен внешний каноничный персонаж (из аниме/игр/фильмов, НЕ из приватного чата) -> укажи короткий публичный запрос на английском в web_ref_query, иначе пустая строка.\n"
            + ("" if allow_nsfw else "- СТРОГО SFW! Никакой эротики, наготы, фетишей и жести.\n")
            + (f"- Обязательный стиль-префикс: {style_prefix}\n" if style_prefix else "")
        )
        user_msg = (
            f"Автор запроса: {sender_name}\n"
            f"Доступные карточки фандома: {', '.join(lore_titles[:20]) or 'нет'}\n"
            f"Запрос: {raw_request}"
        )
        try:
            res = await self.llm.chat_complete(
                [{"role": "system", "content": sys_msg}, {"role": "user", "content": user_msg}],
                model=aux_model,
                temperature=0.35,
                reasoning_effort="none",
                max_tokens=450,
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
    ) -> None:
        job.status = "running"
        t0 = time.monotonic()
        allow_nsfw = bool(chat.get("allow_nsfw", 0))
        try:
            if not allow_nsfw and is_nsfw_prompt(job.raw_request + " " + direct_prompt):
                raise ValueError("Запрос заблокирован NSFW-фильтром этого чата")

            lore_rows = await self.db.list_lore()
            plan: dict[str, Any]
            if use_prompt_master:
                plan = await self.run_prompt_master(
                    job.raw_request, chat, job.user_name, [r["title"] for r in lore_rows]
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
            seen_uids: set[int] = set()

            # 1. Sender avatar
            if plan.get("include_sender_avatar") or include_sender_avatar:
                av = await self._fetch_avatar(client, job.user_id)
                if av:
                    ref_images.append(av)
                    seen_uids.add(job.user_id)

            # 2. Mentioned chat participants' avatars
            all_pnames = list(dict.fromkeys((plan.get("participant_names") or []) + participant_names))
            for pname in all_pnames[:4]:
                d = await self.db.find_dossier_by_name(str(pname))
                if d and int(d["user_id"]) not in seen_uids:
                    av = await self._fetch_avatar(client, int(d["user_id"]))
                    if av:
                        ref_images.append(av)
                        seen_uids.add(int(d["user_id"]))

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

            ext = "png" if "png" in mime else "jpg"
            bio = io.BytesIO(img_bytes)
            bio.name = f"slavik_art_{job.job_id}.{ext}"
            sent_id = await self.sender.send_file_safe(
                client, job.chat_id, bio, reply_to=reply_to_msg_id, action="photo"
            )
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
                        media_type="photo",
                        media_desc=f"Сгенерированный арт: {job.raw_request[:180]}",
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
        lore_rows = await self.db.list_lore()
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
        return img_bytes, mime
