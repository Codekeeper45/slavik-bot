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
from telethon.tl.functions.messages import GetStickerSetRequest
from telethon.tl.types import InputDocument, InputStickerSetShortName

from .art_pipeline import convert_image_to_sticker_webp
from .db import Database
from .memory import ru_to_lat

log = logging.getLogger("slavik.sticker_pack")

STICKERS_BOT = "Stickers"
DEFAULT_PACK_TITLE = "Стикеры Славика"
DEFAULT_PACK_BASE_SHORT = "slavik_userbot_pack"
MAX_STICKERS_PER_PACK = 118  # Telegram static sticker pack hard cap is 120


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


def _sanitize_emoji(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return "😎"
    # Keep only first emoji/non-ASCII symbol cluster; fall back to 😎 if ASCII
    for ch in s:
        if ord(ch) > 127:
            return s[:2].strip() or "😎"
    return "😎"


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
        return {
            "exists": exists,
            "pack_short": short,
            "pack_title": title,
            "pack_url": f"https://t.me/addstickers/{short}" if short else "",
            "count": count,
        }

    async def _fetch_set_docs(self, client: TelegramClient, short_name: str):
        try:
            ss = await client(GetStickerSetRequest(stickerset=InputStickerSetShortName(short_name=short_name), hash=0))
            return getattr(ss, "documents", None) or [], getattr(getattr(ss, "set", None), "title", DEFAULT_PACK_TITLE)
        except Exception:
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
            [DEFAULT_PACK_BASE_SHORT, "slavik_userbot_stickers", "slavik_bot_pack", "slavik_pack_v1"]
            if pack_index <= 1
            else [f"{DEFAULT_PACK_BASE_SHORT}_{pack_index}", f"slavik_userbot_stickers_{pack_index}"]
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
                uniq = f"slavik_userbot_{uuid.uuid4().hex[:6]}"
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
        em = _sanitize_emoji(emoji)
        fbytes, fname = await asyncio.to_thread(prepare_sticker_png_for_bot, raw_image_bytes, convert_die_cut=convert_die_cut)

        async with self._lock:
            short = (await self.db.get_setting("slavik_sticker_pack_short", "")).strip()
            pack_idx = int((await self.db.get_setting("slavik_sticker_pack_index", "1")) or "1")
            docs = None
            title = DEFAULT_PACK_TITLE

            if short:
                docs, title = await self._fetch_set_docs(client, short)

            if docs is None:
                # Pack doesn't exist yet -> create it with this sticker as sticker #1!
                short, title = await self._create_new_pack_locked(client, fbytes, fname, em, pack_index=pack_idx)
            elif len(docs) >= MAX_STICKERS_PER_PACK:
                # Pack reached Telegram 120-sticker cap -> smoothly roll over to Pack #N+1!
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
                    short, title = await self._create_new_pack_locked(client, fbytes, fname, em, pack_index=pack_idx)

            # Fetch updated pack to get the brand-new pack-bound InputDocument!
            await asyncio.sleep(0.5)
            new_docs, real_title = await self._fetch_set_docs(client, short)
            title = real_title or title
            if not new_docs:
                return {
                    "ok": True,
                    "pack_short": short,
                    "pack_title": title,
                    "pack_url": f"https://t.me/addstickers/{short}",
                    "count": 0,
                    "input_doc": None,
                    "doc_id": 0,
                }

            doc = new_docs[-1]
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

    async def add_stickers_batch(
        self,
        client: TelegramClient,
        items: list[tuple[bytes, str, str]],
        *,
        custom_pack_title: str = "",
        convert_die_cut: bool = False,
    ) -> dict[str, Any]:
        """Upload a batch of 2..8 stickers in ONE @Stickers conversation!
        - If custom_pack_title is provided, creates a brand-new standalone public Telegram sticker pack for this set.
        - Otherwise appends all stickers to Slavik's main official sticker pack (rolling over if near 120 cap)."""
        if not items:
            raise ValueError("Пустой список стикеров")
        prepared: list[tuple[bytes, str, str, str]] = []
        for raw_b, raw_em, desc in items[:8]:
            fb, fn = await asyncio.to_thread(prepare_sticker_png_for_bot, raw_b, convert_die_cut=convert_die_cut)
            prepared.append((fb, fn, _sanitize_emoji(raw_em), (desc or "")[:180]))

        async with self._lock:
            import uuid
            custom_t = (custom_pack_title or "").strip()[:60]
            if custom_t:
                # Create a dedicated standalone public sticker pack for this themed set!
                slug_base = re.sub(r"[^a-z0-9]+", "_", ru_to_lat(custom_t).lower()).strip("_")[:28] or "set"
                cand_short = f"slavik_{slug_base}_{uuid.uuid4().hex[:4]}"
                async with client.conversation(STICKERS_BOT, timeout=35) as conv:
                    try:
                        await self._conv_exchange(conv, "/cancel")
                    except Exception:
                        pass
                    await self._conv_exchange(conv, "/newpack")
                    await self._conv_exchange(conv, custom_t)
                    for fb, fn, em, _ in prepared:
                        r_up = await self._conv_exchange(conv, file_bytes=fb, filename=fn)
                        if any(err in r_up.lower() for err in ("sorry", "invalid", "error", "dimensions")) and "emoji" not in r_up.lower():
                            raise RuntimeError(f"@Stickers rejected sheet sticker: {r_up[:180]}")
                        await self._conv_exchange(conv, em)
                    r_pub = await self._conv_exchange(conv, "/publish")
                    if "icon" in r_pub.lower() or "skip" in r_pub.lower() or "иконк" in r_pub.lower():
                        await self._conv_exchange(conv, "/skip")
                    r_sh = await self._conv_exchange(conv, cand_short)
                    m_url = re.search(r"t\.me/addstickers/([A-Za-z0-9_]+)", r_sh)
                    short = m_url.group(1) if m_url else cand_short
                title = custom_t
            else:
                short = (await self.db.get_setting("slavik_sticker_pack_short", "")).strip()
                pack_idx = int((await self.db.get_setting("slavik_sticker_pack_index", "1")) or "1")
                docs, title = (await self._fetch_set_docs(client, short)) if short else (None, DEFAULT_PACK_TITLE)
                if docs is None or len(docs) + len(prepared) >= MAX_STICKERS_PER_PACK:
                    new_idx = pack_idx if docs is None else (pack_idx + 1)
                    fb0, fn0, em0, _ = prepared[0]
                    short, title = await self._create_new_pack_locked(client, fb0, fn0, em0, pack_index=new_idx)
                    rest = prepared[1:]
                else:
                    rest = prepared

                if rest:
                    async with client.conversation(STICKERS_BOT, timeout=35) as conv:
                        try:
                            await self._conv_exchange(conv, "/cancel")
                        except Exception:
                            pass
                        await self._conv_exchange(conv, "/addsticker")
                        r_sel = await self._conv_exchange(conv, short)
                        if "invalid set" in r_sel.lower() or "не найден" in r_sel.lower():
                            raise RuntimeError(f"@Stickers set not found: {short}")
                        for fb, fn, em, _ in rest:
                            r_up = await self._conv_exchange(conv, file_bytes=fb, filename=fn)
                            if any(err in r_up.lower() for err in ("sorry", "invalid", "error", "dimensions")) and "emoji" not in r_up.lower():
                                log.warning("Skipping one sheet sticker rejected by @Stickers: %s", r_up[:140])
                                continue
                            await self._conv_exchange(conv, em)
                        await self._conv_exchange(conv, "/done")

            await asyncio.sleep(0.6)
            new_docs, real_title = await self._fetch_set_docs(client, short)
            title = real_title or title
            added_docs = list((new_docs or [])[-len(prepared):])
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
            return {
                "ok": True,
                "pack_short": short,
                "pack_title": title,
                "pack_url": f"https://t.me/addstickers/{short}",
                "added_count": len(added_docs),
                "total_count": len(new_docs or []),
                "input_docs": input_docs,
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
                        await self.db.conn.execute("DELETE FROM stickers WHERE doc_id = ?", (int(doc.id),))
                        await self.db.conn.commit()
                    except Exception:
                        pass
                return {"ok": ok, "reply": txt[:200]}
