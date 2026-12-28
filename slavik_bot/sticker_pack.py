"""Slavik's Own Official Public Telegram Sticker Pack Manager:
Creates and maintains a public Telegram sticker pack owned by Slavik's userbot account via @Stickers,
so every sticker Slavik generates or converts is automatically added to the pack and sent as a
real pack-bound InputDocument (clickable 'Add Sticker Pack' for every chat member!).
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging
import re
from typing import Any, Optional

from PIL import Image, ImageOps
from telethon import TelegramClient
from telethon.errors import StickersetInvalidError
from telethon.tl.functions.messages import GetStickerSetRequest
from telethon.tl.types import InputDocument, InputStickerSetShortName

from .art_pipeline import convert_image_to_sticker_webp
from .db import Database
from .memory import ru_to_lat
from .telemetry import emit_event

log = logging.getLogger("slavik.sticker_pack")

STICKERS_BOT = "Stickers"
DEFAULT_PACK_TITLE = "Стикеры Славика"
DEFAULT_PACK_BASE_SHORT = "slavik_sweet_pack"
DEFAULT_VIDEO_PACK_TITLE = "Видео-стикеры Славика"
DEFAULT_VIDEO_PACK_BASE_SHORT = "slavik_sweet_video"
MAX_STICKERS_PER_PACK = 118  # Telegram static sticker pack hard cap is 120
MAX_VIDEO_STICKERS_PER_PACK = 48  # Telegram video sticker pack hard cap is 50


def prepare_sticker_png_for_bot(raw_bytes: bytes, *, convert_die_cut: bool = False) -> tuple[bytes, str]:
    """Ensure image is strictly <=512x512 RGBA (one side == 512) and <=500 KB for @Stickers upload.
    Returns (file_bytes, filename)."""
    data = convert_image_to_sticker_webp(raw_bytes, outline=True) if convert_die_cut else raw_bytes
    with Image.open(io.BytesIO(data)) as raw_im:
        im = ImageOps.exif_transpose(raw_im).convert("RGBA")
        w, h = im.size
        if max(w, h) != 512:
            scale = 512.0 / float(max(w, h))
            nw = max(1, min(512, int(round(w * scale))))
            nh = max(1, min(512, int(round(h * scale))))
            if nw != 512 and nh != 512:
                if nw >= nh:
                    nw = 512
                else:
                    nh = 512
            im = im.resize((nw, nh), Image.Resampling.LANCZOS)

        # Prefer PNG (universal @Stickers format); fall back to WEBP if PNG exceeds 500 KB
        png_buf = io.BytesIO()
        im.save(png_buf, format="PNG", optimize=True)
        png_bytes = png_buf.getvalue()
        if len(png_bytes) <= 500_000:
            return png_bytes, "sticker.png"

        for q in (90, 80, 70):
            wp_buf = io.BytesIO()
            im.save(wp_buf, format="WEBP", quality=q, method=4)
            wp_bytes = wp_buf.getvalue()
            if len(wp_bytes) <= 500_000:
                return wp_bytes, "sticker.webp"
        return wp_bytes, "sticker.webp"


_EMOJI_CLUSTER_RE = re.compile(
    r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF][\uFE0F\u200D\U0001F3FB-\U0001F3FF\U0001F300-\U0001FAFF\U00002600-\U000027BF]*"
)


def _sanitize_emoji(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return "😎"
    m = _EMOJI_CLUSTER_RE.search(s)
    if m:
        return m.group(0)[:8] or "😎"
    return "😎"


def _check_public_pack_scope() -> None:
    from .llm import current_ihkdev_safety_scope
    if current_ihkdev_safety_scope()["allow_nsfw"]:
        raise PermissionError("Материалы 18+ не публикуются в открытом стикерпаке")


class SlavikStickerPackManager:
    """Manages Slavik's official Telegram sticker pack via @Stickers + local DB sync."""

    def __init__(self, db: Database):
        self.db = db
        self._lock = asyncio.Lock()

    async def get_pack_info(self, client: Optional[TelegramClient] = None) -> dict[str, Any]:
        short = (await self.db.get_setting("slavik_sticker_pack_short", "")).strip()
        title = (await self.db.get_setting("slavik_sticker_pack_title", DEFAULT_PACK_TITLE)).strip() or DEFAULT_PACK_TITLE
        count = 0
        exists = False
        if short and client is not None:
            try:
                ss = await client(GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=short), hash=0))
                docs = getattr(ss, "documents", None) or []
                count = len(docs)
                exists = True
                if getattr(ss, "set", None) and getattr(ss.set, "title", None):
                    title = ss.set.title
            except Exception:
                exists = False
        v_short = (await self.db.get_setting("slavik_video_sticker_pack_short", "")).strip()
        v_title = (await self.db.get_setting("slavik_video_sticker_pack_title", DEFAULT_VIDEO_PACK_TITLE)).strip() or DEFAULT_VIDEO_PACK_TITLE
        v_count = 0
        v_exists = False
        if v_short and client is not None:
            try:
                vss = await client(GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=v_short), hash=0))
                v_count = len(getattr(vss, "documents", None) or [])
                v_exists = True
                if getattr(vss, "set", None) and getattr(vss.set, "title", None):
                    v_title = vss.set.title
            except Exception:
                v_exists = False
        return {
            "exists": exists,
            "pack_short": short,
            "pack_title": title,
            "pack_url": f"https://t.me/addstickers/{short}" if short else "",
            "count": count,
            "video_exists": v_exists,
            "video_pack_short": v_short,
            "video_pack_title": v_title,
            "video_pack_url": f"https://t.me/addstickers/{v_short}" if v_short else "",
            "video_count": v_count,
        }

    async def _fetch_set_docs(self, client: TelegramClient, short_name: str):
        try:
            ss = await client(GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=short_name), hash=0))
            return getattr(ss, "documents", None) or [], getattr(getattr(ss, "set", None), "title", DEFAULT_PACK_TITLE)
        except StickersetInvalidError:
            return None, ""

    async def _conv_exchange(self, conv, text: Optional[str] = None, file_bytes: Optional[bytes] = None, filename: str = "sticker.png") -> str:
        if file_bytes is not None:
            bio = io.BytesIO(file_bytes)
            bio.name = filename
            await conv.send_file(bio, force_document=True)
        elif text is not None:
            await conv.send_message(text)
        resp = await conv.get_response()
        return (getattr(resp, "raw_text", None) or "").strip()

    async def _create_new_pack_locked(
        self,
        client: TelegramClient,
        file_bytes: bytes,
        filename: str,
        emoji: str,
        *,
        pack_index: int = 1,
    ) -> tuple[str, str]:
        title = DEFAULT_PACK_TITLE if pack_index <= 1 else f"{DEFAULT_PACK_TITLE} #{pack_index}"
        candidates = (
            [DEFAULT_PACK_BASE_SHORT, "slavik_sweet_stickers", "slavik_bot_pack", "slavik_pack_v1"]
            if pack_index <= 1
            else [f"{DEFAULT_PACK_BASE_SHORT}_{pack_index}", f"slavik_sweet_stickers_{pack_index}"]
        )
        async with client.conversation(STICKERS_BOT, timeout=25) as conv:
            try:
                await self._conv_exchange(conv, "/cancel")
            except Exception:
                pass
            r1 = await self._conv_exchange(conv, "/newpack")
            log.debug("@Stickers /newpack -> %s", r1[:120])
            r2 = await self._conv_exchange(conv, title)
            log.debug("@Stickers title -> %s", r2[:120])
            r3 = await self._conv_exchange(conv, file_bytes=file_bytes, filename=filename)
            log.debug("@Stickers file -> %s", r3[:120])
            if any(err in r3.lower() for err in ("sorry", "invalid", "error", "dimensions", "512")):
                if "emoji" not in r3.lower() and "thanks" not in r3.lower():
                    raise RuntimeError(f"@Stickers rejected sticker file: {r3[:180]}")
            r4 = await self._conv_exchange(conv, emoji)
            log.debug("@Stickers emoji -> %s", r4[:120])
            r5 = await self._conv_exchange(conv, "/publish")
            log.debug("@Stickers /publish -> %s", r5[:120])
            if "icon" in r5.lower() or "skip" in r5.lower() or "иконк" in r5.lower():
                r6 = await self._conv_exchange(conv, "/skip")
                log.debug("@Stickers /skip -> %s", r6[:120])

            chosen_short = ""
            last_resp = ""
            for cand in candidates:
                last_resp = await self._conv_exchange(conv, cand)
                log.debug("@Stickers short '%s' -> %s", cand, last_resp[:140])
                m_url = re.search(r"t\.me/addstickers/([A-Za-z0-9_]+)", last_resp)
                if m_url:
                    chosen_short = m_url.group(1)
                    break
                if "kaboom" in last_resp.lower() or "published" in last_resp.lower() or "опубликован" in last_resp.lower():
                    chosen_short = cand
                    break
            if not chosen_short:
                # Try one guaranteed unique suffix fallback
                import uuid
                uniq = f"slavik_sweet_{uuid.uuid4().hex[:6]}"
                last_resp = await self._conv_exchange(conv, uniq)
                m_url = re.search(r"t\.me/addstickers/([A-Za-z0-9_]+)", last_resp)
                if m_url:
                    chosen_short = m_url.group(1)
                elif "kaboom" in last_resp.lower() or "published" in last_resp.lower():
                    chosen_short = uniq
            if not chosen_short:
                raise RuntimeError(f"@Stickers failed to publish pack: {last_resp[:200]}")

        await self.db.set_setting("slavik_sticker_pack_short", chosen_short)
        await self.db.set_setting("slavik_sticker_pack_title", title)
        await self.db.set_setting("slavik_sticker_pack_index", str(pack_index))
        log.info("Created official Slavik sticker pack: https://t.me/addstickers/%s (%s)", chosen_short, title)
        return chosen_short, title

    async def add_sticker(
        self,
        client: TelegramClient,
        raw_image_bytes: bytes,
        *,
        emoji: str = "😎",
        description: str = "",
        convert_die_cut: bool = False,
    ) -> dict[str, Any]:
        """Add a sticker to Slavik's official Telegram sticker pack, sync to local DB, and return InputDocument."""
        _check_public_pack_scope()
        em = _sanitize_emoji(emoji)
        fbytes, fname = await asyncio.to_thread(prepare_sticker_png_for_bot, raw_image_bytes, convert_die_cut=convert_die_cut)

        async with self._lock:
            short = (await self.db.get_setting("slavik_sticker_pack_short", "")).strip()
            pack_idx = int((await self.db.get_setting("slavik_sticker_pack_index", "1")) or "1")
            docs = None
            title = DEFAULT_PACK_TITLE

            if short:
                docs, title = await self._fetch_set_docs(client, short)
            before_ids: set[int] = {int(d.id) for d in (docs or []) if getattr(d, "id", None)}

            if docs is None:
                # Pack doesn't exist yet -> create it with this sticker as sticker #1!
                before_ids = set()
                short, title = await self._create_new_pack_locked(client, fbytes, fname, em, pack_index=pack_idx)
            elif len(docs) >= MAX_STICKERS_PER_PACK:
                # Pack reached Telegram 120-sticker cap -> smoothly roll over to Pack #N+1!
                before_ids = set()
                short, title = await self._create_new_pack_locked(client, fbytes, fname, em, pack_index=pack_idx + 1)
            else:
                # Append sticker to existing official pack via @Stickers
                need_recreate = False
                async with client.conversation(STICKERS_BOT, timeout=25) as conv:
                    try:
                        await self._conv_exchange(conv, "/cancel")
                    except Exception:
                        pass
                    r1 = await self._conv_exchange(conv, "/addsticker")
                    log.debug("@Stickers /addsticker -> %s", r1[:120])
                    r2 = await self._conv_exchange(conv, short)
                    log.debug("@Stickers select '%s' -> %s", short, r2[:120])
                    if "invalid set" in r2.lower() or "не найден" in r2.lower():
                        need_recreate = True
                    else:
                        r3 = await self._conv_exchange(conv, file_bytes=fbytes, filename=fname)
                        log.debug("@Stickers upload -> %s", r3[:120])
                        if any(err in r3.lower() for err in ("sorry", "invalid", "error", "dimensions")) and "emoji" not in r3.lower():
                            raise RuntimeError(f"@Stickers rejected sticker: {r3[:180]}")
                        r4 = await self._conv_exchange(conv, em)
                        log.debug("@Stickers emoji -> %s", r4[:120])
                        r5 = await self._conv_exchange(conv, "/done")
                        log.debug("@Stickers /done -> %s", r5[:120])
                if need_recreate:
                    before_ids = set()
                    short, title = await self._create_new_pack_locked(client, fbytes, fname, em, pack_index=pack_idx)

            # Fetch updated pack and strictly diff against before_ids so a rejected upload NEVER returns an old sticker!
            await asyncio.sleep(0.5)
            new_docs, real_title = await self._fetch_set_docs(client, short)
            title = real_title or title
            added_only = [d for d in (new_docs or []) if int(getattr(d, "id", 0) or 0) not in before_ids]
            if not added_only:
                raise RuntimeError("@Stickers не добавил новый стикер в пак (возможно отклонён формат или лимит).")

            doc = added_only[-1]
            fref = doc.file_reference or b""
            inp = InputDocument(id=int(doc.id), access_hash=int(doc.access_hash), file_reference=fref)
            try:
                await self.db.upsert_sticker(
                    doc_id=int(doc.id),
                    access_hash=int(doc.access_hash),
                    file_reference_b64=base64.b64encode(fref).decode("ascii"),
                    alt_emoji=em,
                    pack_short=short,
                    pack_title=title,
                    description=(description or f"Стикер из пака Славика ({em})")[:200],
                    mood_tags=f"славик пак {em}".strip(),
                    approved=1,
                )
            except Exception as e:
                log.debug("upsert_sticker skipped: %s", e)

            return {
                "ok": True,
                "pack_short": short,
                "pack_title": title,
                "pack_url": f"https://t.me/addstickers/{short}",
                "count": len(new_docs),
                "input_doc": inp,
                "doc_id": int(doc.id),
            }

    @staticmethod
    def _make_short_candidates(custom_title: str) -> list[str]:
        """Generate valid Telegram @Stickers short_name candidates: ^[a-z][a-z0-9_]{4,30}$, no '__', ends with alnum."""
        import uuid
        raw = ru_to_lat(custom_title or "").lower()
        slug = re.sub(r"[^a-z0-9]+", "_", raw)
        slug = re.sub(r"_+", "_", slug).strip("_")[:18].strip("_")
        if not slug or not slug[0].isalpha():
            slug = f"set_{slug}" if slug else "set"
        h4 = uuid.uuid4().hex[:4]
        h6 = uuid.uuid4().hex[:6]
        h8 = uuid.uuid4().hex[:8]
        cands = [
            f"slavik_{slug}_{h4}",
            f"slavik_{slug[:12].strip('_')}_{h6}",
            f"slavik_set_{h8}",
        ]
        out: list[str] = []
        for c in cands:
            c = re.sub(r"_+", "_", c).strip("_")[:32].rstrip("_")
            if c and c not in out:
                out.append(c)
        return out

    async def add_stickers_batch(
        self,
        client: TelegramClient,
        items: list[tuple[bytes, str, str]],
        *,
        custom_pack_title: str = "",
        convert_die_cut: bool = False,
    ) -> dict[str, Any]:
        """Upload a batch of 2..8 stickers in ONE @Stickers conversation with strict verification!
        - If custom_pack_title is provided, creates a brand-new standalone public Telegram sticker pack.
        - Otherwise appends all stickers to Slavik's main official sticker pack (rolling over if near 120 cap).
        NEVER claims success or returns a dead t.me/addstickers URL if @Stickers rejected or GetStickerSet sees 0 new stickers."""
        _check_public_pack_scope()
        if not items:
            raise ValueError("Пустой список стикеров")
        prepared: list[tuple[bytes, str, str, str]] = []
        for raw_b, raw_em, desc in items[:8]:
            fb, fn = await asyncio.to_thread(prepare_sticker_png_for_bot, raw_b, convert_die_cut=convert_die_cut)
            prepared.append((fb, fn, _sanitize_emoji(raw_em), (desc or "")[:180]))

        async with self._lock:
            custom_t = (custom_pack_title or "").strip()[:60]
            before_ids_b: set[int] = set()
            uploaded_in_conv = 0
            if custom_t:
                candidates = self._make_short_candidates(custom_t)
                async with client.conversation(STICKERS_BOT, timeout=35) as conv:
                    try:
                        await self._conv_exchange(conv, "/cancel")
                    except Exception:
                        pass
                    r_np = await self._conv_exchange(conv, "/newpack")
                    log.info("@Stickers batch /newpack -> %s", r_np[:160])
                    if any(w in r_np.lower() for w in ("regular", "static", "type of sticker", "какие стикер")):
                        r_np = await self._conv_exchange(conv, "Regular")
                        log.info("@Stickers batch type -> %s", r_np[:160])
                    r_t = await self._conv_exchange(conv, custom_t)
                    log.info("@Stickers batch title '%s' -> %s", custom_t, r_t[:160])
                    for idx_p, (fb, fn, em, _) in enumerate(prepared, 1):
                        r_up = await self._conv_exchange(conv, file_bytes=fb, filename=fn)
                        log.info("@Stickers batch file #%d -> %s", idx_p, r_up[:140])
                        r_up_l = r_up.lower()
                        if any(err in r_up_l for err in ("sorry", "invalid", "error", "dimensions", "too big", "512")) and "emoji" not in r_up_l and "thanks" not in r_up_l:
                            log.warning("Skipping rejected batch sticker #%d: %s", idx_p, r_up[:160])
                            continue
                        r_em = await self._conv_exchange(conv, em)
                        log.info("@Stickers batch emoji #%d '%s' -> %s", idx_p, em, r_em[:140])
                        if any(err in r_em.lower() for err in ("sorry", "invalid", "error")) and "kudos" not in r_em.lower() and "added" not in r_em.lower() and "publish" not in r_em.lower():
                            # Retry once with guaranteed universal emoji
                            r_em2 = await self._conv_exchange(conv, "😎")
                            log.info("@Stickers batch emoji retry #%d -> %s", idx_p, r_em2[:140])
                        uploaded_in_conv += 1
                    if uploaded_in_conv == 0:
                        raise RuntimeError("@Stickers не принял ни одного стикера из сета.")
                    r_pub = await self._conv_exchange(conv, "/publish")
                    log.info("@Stickers batch /publish -> %s", r_pub[:160])
                    if "icon" in r_pub.lower() or "skip" in r_pub.lower() or "иконк" in r_pub.lower():
                        r_sk = await self._conv_exchange(conv, "/skip")
                        log.info("@Stickers batch /skip -> %s", r_sk[:160])
                    chosen_short = ""
                    last_sh_resp = ""
                    for cand in candidates:
                        last_sh_resp = await self._conv_exchange(conv, cand)
                        log.info("@Stickers batch short '%s' -> %s", cand, last_sh_resp[:180])
                        m_url = re.search(r"t\.me/addstickers/([A-Za-z0-9_]+)", last_sh_resp)
                        if m_url:
                            chosen_short = m_url.group(1)
                            break
                        low_sh = last_sh_resp.lower()
                        if not any(bad in low_sh for bad in ("sorry", "already", "taken", "invalid", "unacceptable", "занят", "недопуст")):
                            if any(k in low_sh for k in ("kaboom", "published", "опубликован")):
                                chosen_short = cand
                                break
                    if not chosen_short:
                        emit_event(
                            "sticker_pack", ok=False,
                            data={"op": "create_custom_batch", "title": custom_t, "uploaded": uploaded_in_conv, "last_resp": last_sh_resp[:220]},
                        )
                        raise RuntimeError(f"@Stickers не опубликовал новый пак: {last_sh_resp[:180]}")
                    short = chosen_short
                title = custom_t
            else:
                short = (await self.db.get_setting("slavik_sticker_pack_short", "")).strip()
                pack_idx = int((await self.db.get_setting("slavik_sticker_pack_index", "1")) or "1")
                docs, title = (await self._fetch_set_docs(client, short)) if short else (None, DEFAULT_PACK_TITLE)
                if docs is None or len(docs) + len(prepared) >= MAX_STICKERS_PER_PACK:
                    new_idx = pack_idx if docs is None else (pack_idx + 1)
                    fb0, fn0, em0, _ = prepared[0]
                    short, title = await self._create_new_pack_locked(client, fb0, fn0, em0, pack_index=new_idx)
                    uploaded_in_conv += 1
                    rest = prepared[1:]
                else:
                    before_ids_b = {int(d.id) for d in docs if getattr(d, "id", None)}
                    rest = prepared

                if rest:
                    async with client.conversation(STICKERS_BOT, timeout=35) as conv:
                        try:
                            await self._conv_exchange(conv, "/cancel")
                        except Exception:
                            pass
                        r_as = await self._conv_exchange(conv, "/addsticker")
                        log.info("@Stickers batch /addsticker -> %s", r_as[:140])
                        r_sel = await self._conv_exchange(conv, short)
                        log.info("@Stickers batch select '%s' -> %s", short, r_sel[:140])
                        if "invalid set" in r_sel.lower() or "не найден" in r_sel.lower():
                            raise RuntimeError(f"@Stickers set not found: {short}")
                        for idx_p, (fb, fn, em, _) in enumerate(rest, 1):
                            r_up = await self._conv_exchange(conv, file_bytes=fb, filename=fn)
                            log.info("@Stickers batch add #%d -> %s", idx_p, r_up[:140])
                            r_up_l = r_up.lower()
                            if any(err in r_up_l for err in ("sorry", "invalid", "error", "dimensions", "too big")) and "emoji" not in r_up_l and "thanks" not in r_up_l:
                                log.warning("Skipping one sheet sticker rejected by @Stickers: %s", r_up[:140])
                                continue
                            r_em = await self._conv_exchange(conv, em)
                            if any(err in r_em.lower() for err in ("sorry", "invalid", "error")) and "kudos" not in r_em.lower() and "added" not in r_em.lower():
                                await self._conv_exchange(conv, "😎")
                            uploaded_in_conv += 1
                        r_dn = await self._conv_exchange(conv, "/done")
                        log.info("@Stickers batch /done -> %s", r_dn[:140])

            # Strictly verify the pack actually exists on Telegram AND contains newly added sticker IDs!
            await asyncio.sleep(1.0)
            new_docs, real_title = await self._fetch_set_docs(client, short)
            added_docs = [d for d in (new_docs or []) if int(getattr(d, "id", 0) or 0) not in before_ids_b]
            if not new_docs or not added_docs:
                await asyncio.sleep(1.5)
                new_docs, real_title = await self._fetch_set_docs(client, short)
                added_docs = [d for d in (new_docs or []) if int(getattr(d, "id", 0) or 0) not in before_ids_b]
            if not new_docs or not added_docs:
                emit_event(
                    "sticker_pack", ok=False,
                    data={"op": "verify_batch", "short": short, "title": title, "uploaded": uploaded_in_conv, "verified_new": 0},
                )
                raise RuntimeError(f"@Stickers не подтвердил добавление стикеров в пак '{short}' (GetStickerSet вернул 0 новых стикеров).")

            title = real_title or title
            input_docs: list[InputDocument] = []
            for idx_d, doc in enumerate(added_docs):
                fref = doc.file_reference or b""
                input_docs.append(InputDocument(id=int(doc.id), access_hash=int(doc.access_hash), file_reference=fref))
                em_i = prepared[min(idx_d, len(prepared) - 1)][2]
                desc_i = prepared[min(idx_d, len(prepared) - 1)][3]
                try:
                    await self.db.upsert_sticker(
                        doc_id=int(doc.id),
                        access_hash=int(doc.access_hash),
                        file_reference_b64=base64.b64encode(fref).decode("ascii"),
                        alt_emoji=em_i,
                        pack_short=short,
                        pack_title=title,
                        description=desc_i or f"Стикер из сета ({title})",
                        mood_tags=f"славик сет {em_i}".strip(),
                        approved=1,
                    )
                except Exception:
                    pass
            emit_event(
                "sticker_pack", ok=True,
                data={"op": "add_batch", "short": short, "title": title, "added": len(added_docs), "total": len(new_docs)},
            )
            return {
                "ok": True,
                "pack_short": short,
                "pack_title": title,
                "pack_url": f"https://t.me/addstickers/{short}",
                "added_count": len(added_docs),
                "total_count": len(new_docs),
                "input_docs": input_docs,
            }

    async def _create_new_video_pack_locked(
        self,
        client: TelegramClient,
        webm_bytes: bytes,
        emoji: str,
        *,
        pack_index: int = 1,
    ) -> tuple[str, str]:
        import uuid
        title = DEFAULT_VIDEO_PACK_TITLE if pack_index <= 1 else f"{DEFAULT_VIDEO_PACK_TITLE} #{pack_index}"
        candidates = (
            [DEFAULT_VIDEO_PACK_BASE_SHORT, "slavik_video_stickers", f"slavik_vid_{uuid.uuid4().hex[:6]}"]
            if pack_index <= 1
            else [f"{DEFAULT_VIDEO_PACK_BASE_SHORT}_{pack_index}", f"slavik_vid_{uuid.uuid4().hex[:6]}"]
        )
        async with client.conversation(STICKERS_BOT, timeout=30) as conv:
            try:
                await self._conv_exchange(conv, "/cancel")
            except Exception:
                pass
            r1 = await self._conv_exchange(conv, "/newvideo")
            log.info("@Stickers /newvideo -> %s", r1[:140])
            if any(w in r1.lower() for w in ("regular", "type of sticker", "какие стикер")):
                r1 = await self._conv_exchange(conv, "Regular")
            r2 = await self._conv_exchange(conv, title)
            log.info("@Stickers video title -> %s", r2[:140])
            r3 = await self._conv_exchange(conv, file_bytes=webm_bytes, filename="sticker.webm")
            log.info("@Stickers video file -> %s", r3[:140])
            r3l = r3.lower()
            if any(err in r3l for err in ("sorry", "invalid", "error", "dimensions", "too big", "duration", "audio", "512", "256")) and "emoji" not in r3l and "thanks" not in r3l:
                raise RuntimeError(f"@Stickers rejected video sticker: {r3[:180]}")
            r4 = await self._conv_exchange(conv, emoji)
            log.info("@Stickers video emoji -> %s", r4[:140])
            r5 = await self._conv_exchange(conv, "/publish")
            log.info("@Stickers video /publish -> %s", r5[:140])
            if "icon" in r5.lower() or "skip" in r5.lower() or "иконк" in r5.lower():
                await self._conv_exchange(conv, "/skip")

            chosen_short = ""
            last_resp = ""
            for cand in candidates:
                last_resp = await self._conv_exchange(conv, cand)
                log.info("@Stickers video short '%s' -> %s", cand, last_resp[:160])
                m_url = re.search(r"t\.me/addstickers/([A-Za-z0-9_]+)", last_resp)
                if m_url:
                    chosen_short = m_url.group(1)
                    break
                low_r = last_resp.lower()
                if not any(bad in low_r for bad in ("sorry", "already", "taken", "invalid", "unacceptable", "занят", "недопуст")):
                    if any(k in low_r for k in ("kaboom", "published", "опубликован")):
                        chosen_short = cand
                        break
            if not chosen_short:
                raise RuntimeError(f"@Stickers не опубликовал видео-стикерпак: {last_resp[:200]}")

        await self.db.set_setting("slavik_video_sticker_pack_short", chosen_short)
        await self.db.set_setting("slavik_video_sticker_pack_title", title)
        await self.db.set_setting("slavik_video_sticker_pack_index", str(pack_index))
        log.info("Created official Slavik video sticker pack: https://t.me/addstickers/%s (%s)", chosen_short, title)
        return chosen_short, title

    async def add_video_sticker(
        self,
        client: TelegramClient,
        webm_bytes: bytes,
        *,
        emoji: str = "😂",
        description: str = "",
    ) -> dict[str, Any]:
        """Add a Telegram-compliant WEBM VP9 video sticker (<=512px, <=3s, <=256KB) to Slavik's official
        video sticker pack via @Stickers with strict GetStickerSet verification."""
        _check_public_pack_scope()
        if not webm_bytes or len(webm_bytes) > 256 * 1024:
            raise ValueError(f"Видео-стикер должен быть непустым и <= 256 КБ (сейчас {len(webm_bytes or b'')} Б).")
        em = _sanitize_emoji(emoji)

        async with self._lock:
            short = (await self.db.get_setting("slavik_video_sticker_pack_short", "")).strip()
            pack_idx = int((await self.db.get_setting("slavik_video_sticker_pack_index", "1")) or "1")
            docs = None
            title = DEFAULT_VIDEO_PACK_TITLE
            if short:
                docs, title = await self._fetch_set_docs(client, short)
            before_ids: set[int] = {int(d.id) for d in (docs or []) if getattr(d, "id", None)}

            if docs is None:
                before_ids = set()
                short, title = await self._create_new_video_pack_locked(client, webm_bytes, em, pack_index=pack_idx)
            elif len(docs) >= MAX_VIDEO_STICKERS_PER_PACK:
                before_ids = set()
                short, title = await self._create_new_video_pack_locked(client, webm_bytes, em, pack_index=pack_idx + 1)
            else:
                need_recreate = False
                async with client.conversation(STICKERS_BOT, timeout=30) as conv:
                    try:
                        await self._conv_exchange(conv, "/cancel")
                    except Exception:
                        pass
                    r1 = await self._conv_exchange(conv, "/addsticker")
                    log.info("@Stickers video /addsticker -> %s", r1[:140])
                    r2 = await self._conv_exchange(conv, short)
                    log.info("@Stickers video select '%s' -> %s", short, r2[:140])
                    if "invalid set" in r2.lower() or "не найден" in r2.lower():
                        need_recreate = True
                    else:
                        r3 = await self._conv_exchange(conv, file_bytes=webm_bytes, filename="sticker.webm")
                        log.info("@Stickers video upload -> %s", r3[:140])
                        r3l = r3.lower()
                        if any(err in r3l for err in ("sorry", "invalid", "error", "dimensions", "too big", "duration", "audio")) and "emoji" not in r3l and "thanks" not in r3l:
                            raise RuntimeError(f"@Stickers rejected video sticker: {r3[:180]}")
                        await self._conv_exchange(conv, em)
                        await self._conv_exchange(conv, "/done")
                if need_recreate:
                    before_ids = set()
                    short, title = await self._create_new_video_pack_locked(client, webm_bytes, em, pack_index=pack_idx)

            await asyncio.sleep(0.8)
            new_docs, real_title = await self._fetch_set_docs(client, short)
            added_only = [d for d in (new_docs or []) if int(getattr(d, "id", 0) or 0) not in before_ids]
            if not added_only:
                await asyncio.sleep(1.2)
                new_docs, real_title = await self._fetch_set_docs(client, short)
                added_only = [d for d in (new_docs or []) if int(getattr(d, "id", 0) or 0) not in before_ids]
            if not added_only:
                emit_event("sticker_pack", ok=False, data={"op": "add_video", "short": short, "verified_new": 0})
                raise RuntimeError("@Stickers не подтвердил добавление видео-стикера в пак.")

            title = real_title or title
            doc = added_only[-1]
            fref = doc.file_reference or b""
            inp = InputDocument(id=int(doc.id), access_hash=int(doc.access_hash), file_reference=fref)
            try:
                await self.db.upsert_sticker(
                    doc_id=int(doc.id),
                    access_hash=int(doc.access_hash),
                    file_reference_b64=base64.b64encode(fref).decode("ascii"),
                    alt_emoji=em,
                    pack_short=short,
                    pack_title=title,
                    description=(description or f"Видео-стикер Славика ({em})")[:200],
                    mood_tags=f"славик видео стикер {em}".strip(),
                    approved=1,
                )
            except Exception as e:
                log.debug("upsert_sticker(video) skipped: %s", e)

            emit_event("sticker_pack", ok=True, data={"op": "add_video", "short": short, "title": title, "total": len(new_docs)})
            return {
                "ok": True,
                "pack_short": short,
                "pack_title": title,
                "pack_url": f"https://t.me/addstickers/{short}",
                "count": len(new_docs),
                "input_doc": inp,
                "doc_id": int(doc.id),
            }

    async def delete_sticker(self, client: TelegramClient, sticker_msg) -> dict[str, Any]:
        """Owner-only: delete a sticker from Slavik's official pack via @Stickers /delsticker."""
        async with self._lock:
            async with client.conversation(STICKERS_BOT, timeout=25) as conv:
                try:
                    await self._conv_exchange(conv, "/cancel")
                except Exception:
                    pass
                await self._conv_exchange(conv, "/delsticker")
                await client.forward_messages(STICKERS_BOT, sticker_msg)
                resp = await conv.get_response()
                txt = (getattr(resp, "raw_text", None) or "").strip()
                try:
                    await self._conv_exchange(conv, "/done")
                except Exception:
                    pass
                ok = any(k in txt.lower() for k in ("deleted", "removed", "удалён", "удалил", "done", "ok", "gone"))
                doc = getattr(getattr(sticker_msg, "media", None), "document", None)
                if ok and doc and getattr(doc, "id", None):
                    try:
                        async with self.db._write_lock:
                            await self.db.conn.execute("DELETE FROM stickers WHERE doc_id = ?", (int(doc.id),))
                            await self.db.conn.commit()
                        if hasattr(self.db, "_invalidate_sticker_cache"):
                            self.db._invalidate_sticker_cache()
                    except Exception:
                        pass
                return {"ok": ok, "reply": txt[:200]}
