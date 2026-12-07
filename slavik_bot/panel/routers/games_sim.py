"""Authenticated live Telegram Forum & multi-player Game Simulation router (/api/v2/games/sim/*).

Strictly behind panel `require_auth` and restricted to virtual test UIDs (999_000_000..999_000_999)
so production users and real DMs are never affected.
"""
from __future__ import annotations

import asyncio
import html
import io
import random
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from fastapi import APIRouter, HTTPException
from PIL import Image, ImageDraw
from pydantic import BaseModel

from ..deps import PanelContext

SIM_UID_MIN = 999_000_000
SIM_UID_MAX = 999_000_999


def _check_sim_uid(uid: int) -> int:
    u = int(uid)
    if not (SIM_UID_MIN <= u <= SIM_UID_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"Virtual UID must be in [{SIM_UID_MIN}..{SIM_UID_MAX}]",
        )
    return u


class CreateForumReq(BaseModel):
    title: str = "Игровой клуб Славика 🎲"
    about: str = "Супергруппа с разделами для живых игр со Славиком (Башня, Шпион, Данетки, Викторина, Кроп, Шоу) и общения."
    topics: list[str] = [
        "💬 Общение",
        "🏰 Башня (Секты и Фиалки)",
        "🕵️ Шпион",
        "🔎 Данетки",
        "🎯 Викторина",
        "🖼 Угадай по кропу",
        "🎭 Авторское шоу",
    ]
    invite_username: str = "Embir1"


class CreateTopicsReq(BaseModel):
    chat_id: int
    topics: list[str]


class RegisterPlayersReq(BaseModel):
    user_ids: list[int]


class InjectMsgReq(BaseModel):
    chat_id: int
    thread_id: int = 0
    sender_id: int
    sender_name: str
    sender_username: str = ""
    text: str
    is_dm: bool = False
    reply_to_msg_id: Optional[int] = None
    mirror_to_tg: bool = True
    as_owner: bool = False


class SimPollVoteReq(BaseModel):
    chat_id: int
    poll_id: str
    user_id: int
    user_name: str
    chosen_texts: list[str]


class SeedVaultReq(BaseModel):
    chat_id: int
    thread_id: int = 0
    title: str
    tags: str
    kind: str = "cat"  # cat | rocket | castle | coffee | dragon
    post_to_tg: bool = True


class _SimMessage:
    def __init__(
        self,
        *,
        msg_id: int,
        chat_id: int,
        sender_id: int,
        text: str,
        reply_to: Any = None,
        is_reply: bool = False,
    ):
        self.id = int(msg_id)
        self.chat_id = int(chat_id)
        self.sender_id = int(sender_id)
        self.raw_text = str(text)
        self.text = str(text)
        self.media = None
        self.reply_to = reply_to
        self.is_reply = bool(is_reply)
        self.fwd_from = None
        self.from_id = None
        self.post_author = None
        self.entities = []
        self.out = False
        self.grouped_id = None


class _SimEvent:
    def __init__(
        self,
        *,
        bot: Any,
        chat_id: int,
        chat_entity: Any,
        sender_entity: Any,
        msg: _SimMessage,
        is_dm: bool,
        reply_to_msg_id: Optional[int],
        thread_id: int,
    ):
        self._bot = bot
        self.chat_id = int(chat_id)
        self._chat_entity = chat_entity
        self._sender_entity = sender_entity
        self.chat = chat_entity
        self.sender = sender_entity
        self.sender_id = int(getattr(sender_entity, "id", 0) or 0)
        self.message = msg
        self.id = int(msg.id)
        self.raw_text = msg.raw_text
        self.text = msg.text
        self.media = None
        self.is_private = bool(is_dm)
        self.is_group = not is_dm
        self.is_channel = not is_dm
        self.is_reply = bool(reply_to_msg_id)
        self.reply_to = msg.reply_to
        self._reply_to_msg_id = int(reply_to_msg_id or 0)
        self._thread_id = int(thread_id or 0)

    async def get_chat(self):
        return self._chat_entity

    async def get_sender(self):
        return self._sender_entity

    async def get_reply_message(self):
        if self.is_private or not self._reply_to_msg_id:
            return None
        try:
            return await self._bot.client.get_messages(self.chat_id, ids=self._reply_to_msg_id)
        except Exception:
            return None

    async def reply(self, text: str, **kwargs):
        return await self._bot.sender.send_burst(
            self._bot.client,
            self.chat_id,
            str(text),
            reply_to=self.id,
            burst_enabled=False,
            thread_id=self._thread_id,
        )


def _draw_test_artwork(kind: str, title: str) -> bytes:
    """Render a crisp, high-detail recognizable test PNG (640x480) for crop_guess verification."""
    img = Image.new("RGB", (640, 480), (24, 30, 44))
    d = ImageDraw.Draw(img)
    k = (kind or "cat").lower()
    if k == "cat":
        d.rectangle([0, 0, 640, 480], fill=(240, 224, 196))
        d.polygon([(190, 180), (235, 80), (285, 165)], fill=(230, 140, 60), outline=(60, 40, 20), width=5)
        d.polygon([(450, 180), (405, 80), (355, 165)], fill=(230, 140, 60), outline=(60, 40, 20), width=5)
        d.ellipse([175, 130, 465, 395], fill=(238, 155, 72), outline=(60, 40, 20), width=6)
        d.ellipse([235, 210, 290, 265], fill=(40, 170, 85), outline=(25, 25, 25), width=4)
        d.ellipse([350, 210, 405, 265], fill=(40, 170, 85), outline=(25, 25, 25), width=4)
        d.ellipse([255, 225, 272, 252], fill=(15, 15, 15))
        d.ellipse([370, 225, 387, 252], fill=(15, 15, 15))
        d.polygon([(302, 285), (338, 285), (320, 310)], fill=(215, 95, 115))
        for dy in (-14, 0, 14):
            d.line([(120, 295 + dy), (240, 295 + dy // 2)], fill=(45, 35, 25), width=4)
            d.line([(400, 295 + dy // 2), (520, 295 + dy)], fill=(45, 35, 25), width=4)
    elif k == "rocket":
        d.rectangle([0, 0, 640, 480], fill=(15, 20, 48))
        for sx, sy in [(80, 70), (140, 160), (520, 90), (570, 210), (110, 360), (490, 380), (210, 60)]:
            d.ellipse([sx - 4, sy - 4, sx + 4, sy + 4], fill=(255, 245, 180))
        d.polygon([(320, 48), (250, 180), (390, 180)], fill=(225, 55, 55), outline=(245, 245, 250), width=4)
        d.rectangle([250, 180, 390, 340], fill=(236, 240, 248), outline=(45, 55, 75), width=5)
        d.ellipse([285, 210, 355, 280], fill=(65, 175, 245), outline=(45, 55, 75), width=6)
        d.polygon([(250, 275), (190, 365), (250, 340)], fill=(225, 55, 55), outline=(245, 245, 250), width=4)
        d.polygon([(390, 275), (450, 365), (390, 340)], fill=(225, 55, 55), outline=(245, 245, 250), width=4)
        d.polygon([(275, 340), (320, 455), (365, 340)], fill=(255, 165, 30))
        d.polygon([(295, 340), (320, 425), (345, 340)], fill=(255, 240, 90))
    else:
        # Medieval clocktower / castle
        d.rectangle([0, 0, 640, 480], fill=(32, 26, 56))
        d.ellipse([475, 45, 575, 145], fill=(248, 232, 165))
        d.rectangle([160, 210, 480, 450], fill=(115, 118, 134), outline=(35, 35, 48), width=5)
        d.rectangle([260, 90, 380, 450], fill=(138, 142, 160), outline=(35, 35, 48), width=5)
        d.polygon([(245, 95), (320, 20), (395, 95)], fill=(170, 48, 62), outline=(35, 35, 48), width=4)
        d.ellipse([282, 132, 358, 208], fill=(250, 244, 215), outline=(40, 35, 30), width=5)
        d.line([(320, 170), (320, 144)], fill=(25, 25, 30), width=5)
        d.line([(320, 170), (344, 176)], fill=(25, 25, 30), width=4)
        d.rectangle([292, 345, 348, 450], fill=(72, 46, 28), outline=(35, 22, 12), width=4)
    bio = io.BytesIO()
    img.save(bio, format="PNG")
    return bio.getvalue()


def build_router(pctx: PanelContext) -> APIRouter:
    router = APIRouter(tags=["games_sim"])

    @router.post("/games/sim/create-forum")
    async def sim_create_forum(req: CreateForumReq) -> dict[str, Any]:
        bot = pctx.bot
        if not bot or not getattr(bot, "client", None) or not getattr(bot, "authorized", False):
            raise HTTPException(status_code=503, detail="Telethon client not authorized")

        from telethon import utils as tl_utils
        from telethon.tl.functions.channels import (
            CreateChannelRequest,
            EditAdminRequest,
            InviteToChannelRequest,
            ToggleForumRequest,
        )
        from telethon.tl.functions.messages import CreateForumTopicRequest
        from telethon.tl.types import ChatAdminRights

        client = bot.client
        try:
            res = await client(
                CreateChannelRequest(
                    title=req.title[:120],
                    about=req.about[:250],
                    megagroup=True,
                    forum=True,
                )
            )
        except TypeError:
            res = await client(
                CreateChannelRequest(
                    title=req.title[:120],
                    about=req.about[:250],
                    megagroup=True,
                )
            )
            ch_tmp = res.chats[0]
            try:
                await client(ToggleForumRequest(channel=ch_tmp, enabled=True))
            except Exception:
                pass

        ch = res.chats[0]
        chat_id = int(tl_utils.get_peer_id(ch))

        # Invite Embro & promote to full Admin
        invited_ok = False
        admin_ok = False
        invite_err = ""
        uname = (req.invite_username or "").strip().lstrip("@")
        if uname:
            try:
                u_ent = await client.get_input_entity(uname)
                await client(InviteToChannelRequest(channel=ch, users=[u_ent]))
                invited_ok = True
                try:
                    rights = ChatAdminRights(
                        change_info=True,
                        post_messages=True,
                        edit_messages=True,
                        delete_messages=True,
                        ban_users=True,
                        invite_users=True,
                        pin_messages=True,
                        add_admins=True,
                        anonymous=False,
                        manage_call=True,
                        other=True,
                        manage_topics=True,
                    )
                    await client(EditAdminRequest(channel=ch, user_id=u_ent, admin_rights=rights, rank="Embro"))
                    admin_ok = True
                except Exception as ea:
                    invite_err = f"admin:{ea}"
            except Exception as ei:
                invite_err = f"invite:{ei}"

        # Create forum topics
        peer_ch = await client.get_input_entity(chat_id)
        topics_out: list[dict[str, Any]] = []
        for t_title in req.topics:
            tt = str(t_title or "").strip()[:120]
            if not tt:
                continue
            try:
                tres = await client(
                    CreateForumTopicRequest(
                        peer=peer_ch,
                        title=tt,
                        random_id=random.randint(1, (1 << 62) - 1),
                    )
                )
                tid = 0
                for u in getattr(tres, "updates", None) or []:
                    m = getattr(u, "message", None)
                    if m is not None and getattr(m, "id", None):
                        tid = int(m.id)
                        break
                    if getattr(u, "id", None) and isinstance(getattr(u, "id"), int):
                        tid = int(u.id)
                topics_out.append({"title": tt, "thread_id": tid})
                await asyncio.sleep(0.4)
            except Exception as te:
                topics_out.append({"title": tt, "thread_id": 0, "error": str(te)[:120]})

        # Register & configure in Slavik DB
        await pctx.db.upsert_chat(chat_id, title=req.title[:120], username="", chat_type="group")
        await pctx.db.update_chat(
            chat_id,
            enabled=1,
            allow_mentions=1,
            allow_context_ai=1,
            allow_spontaneous=0,
            allow_art=1,
            allow_voice=1,
            allow_stickers=1,
            allow_reactions=1,
            allow_tg_links=1,
            strict_hard_limits=0,
            daily_msg_limit=0,
            daily_art_limit=0,
            user_daily_msg_limit=200,
            user_daily_art_limit=30,
            active_hours="",
        )
        return {
            "ok": True,
            "chat_id": chat_id,
            "raw_channel_id": int(getattr(ch, "id", 0) or 0),
            "title": req.title,
            "invited_ok": invited_ok,
            "admin_ok": admin_ok,
            "invite_err": invite_err,
            "topics": topics_out,
        }

    @router.post("/games/sim/create-topics")
    async def sim_create_topics(req: CreateTopicsReq) -> dict[str, Any]:
        bot = pctx.bot
        if not bot or not getattr(bot, "client", None) or not getattr(bot, "authorized", False):
            raise HTTPException(status_code=503, detail="Telethon client not authorized")
        from telethon.tl.functions.messages import CreateForumTopicRequest
        client = bot.client
        peer_ch = await client.get_input_entity(int(req.chat_id))
        topics_out: list[dict[str, Any]] = []
        for t_title in req.topics:
            tt = str(t_title or "").strip()[:120]
            if not tt:
                continue
            try:
                tres = await client(
                    CreateForumTopicRequest(
                        peer=peer_ch,
                        title=tt,
                        random_id=random.randint(1, (1 << 62) - 1),
                    )
                )
                tid = 0
                for u in getattr(tres, "updates", None) or []:
                    m = getattr(u, "message", None)
                    if m is not None and getattr(m, "id", None):
                        tid = int(m.id)
                        break
                    if getattr(u, "id", None) and isinstance(getattr(u, "id"), int):
                        tid = int(u.id)
                topics_out.append({"title": tt, "thread_id": tid})
                await asyncio.sleep(0.4)
            except Exception as te:
                topics_out.append({"title": tt, "thread_id": 0, "error": str(te)[:120]})
        return {"ok": True, "chat_id": int(req.chat_id), "topics": topics_out}

    @router.post("/games/sim/register-players")
    async def sim_register_players(req: RegisterPlayersReq) -> dict[str, Any]:
        bot = pctx.bot
        if not bot or not getattr(bot, "sender", None):
            raise HTTPException(status_code=503, detail="Bot sender unavailable")
        reg = []
        for uid in req.user_ids:
            u = _check_sim_uid(uid)
            bot.sender._virtual_dm_inbox.setdefault(u, [])
            reg.append(u)
        return {"ok": True, "registered": reg}

    @router.post("/games/sim/clear")
    async def sim_clear() -> dict[str, Any]:
        bot = pctx.bot
        if bot and getattr(bot, "sender", None):
            bot.sender._virtual_dm_inbox.clear()
            bot.sender._sim_capture_chat_id = 0
            bot.sender._sim_capture_out.clear()
        return {"ok": True}

    @router.get("/games/sim/inbox/{uid}")
    async def sim_get_inbox(uid: int, clear: int = 0) -> dict[str, Any]:
        u = _check_sim_uid(uid)
        bot = pctx.bot
        msgs = list(bot.sender._virtual_dm_inbox.get(u, [])) if (bot and getattr(bot, "sender", None)) else []
        if clear and bot and getattr(bot, "sender", None) and u in bot.sender._virtual_dm_inbox:
            bot.sender._virtual_dm_inbox[u].clear()
        return {"user_id": u, "count": len(msgs), "messages": msgs}

    @router.post("/games/sim/seed-vault-image")
    async def sim_seed_vault_image(req: SeedVaultReq) -> dict[str, Any]:
        bot = pctx.bot
        cid = int(req.chat_id)
        png = _draw_test_artwork(req.kind, req.title)
        vault_dir = Path(pctx.settings.db_path).parent / "media_vault" / f"chat_{abs(cid)}"
        vault_dir.mkdir(parents=True, exist_ok=True)
        fname = f"sim_{req.kind}_{int(time.time() * 1000)}.png"
        fp = vault_dir / fname
        fp.write_bytes(png)

        tg_mid = 0
        if req.post_to_tg and bot and getattr(bot, "client", None) and getattr(bot, "authorized", False):
            bio = io.BytesIO(png)
            bio.name = fname
            sent = await bot.client.send_file(
                cid,
                bio,
                caption=f"🖼 [Тестовый реф для Кропа]: {req.title}",
                reply_to=(int(req.thread_id) if req.thread_id > 0 else None),
            )
            tg_mid = int(getattr(sent, "id", 0) or 0)

        vid = await pctx.db.save_media_item(
            chat_id=cid,
            source_msg_id=tg_mid,
            media_kind="photo",
            title=req.title,
            tags=req.tags,
            note="sim_seed",
            vision_desc=f"{req.title} ({req.tags})",
            file_path=str(fp),
            mime_type="image/png",
            added_by=int(pctx.settings.owner_id or 0),
            source_kind="manual",
            sender_name="Embro",
        )
        return {"ok": True, "vault_id": vid, "msg_id": tg_mid, "file_path": str(fp)}

    @router.post("/games/sim/poll-vote")
    async def sim_poll_vote(req: SimPollVoteReq) -> dict[str, Any]:
        u = _check_sim_uid(req.user_id)
        bot = pctx.bot
        if not bot or not getattr(bot, "games", None):
            raise HTTPException(status_code=503, detail="Games manager unavailable")
        res = await bot.games.handle_poll_vote_update(
            int(req.chat_id), str(req.poll_id), u, req.user_name, list(req.chosen_texts)
        )
        return {"ok": True, "result": res}

    @router.post("/games/sim/inject")
    async def sim_inject(req: InjectMsgReq) -> dict[str, Any]:
        bot = pctx.bot
        if not bot or not getattr(bot, "client", None) or not getattr(bot, "authorized", False):
            raise HTTPException(status_code=503, detail="Bot not ready")

        from telethon.tl.types import MessageReplyHeader, User

        uid = int(pctx.settings.owner_id) if req.as_owner else _check_sim_uid(req.sender_id)
        if not req.as_owner:
            bot.sender._virtual_dm_inbox.setdefault(uid, [])

        cid = int(uid) if req.is_dm else int(req.chat_id)
        tid = 0 if req.is_dm else int(req.thread_id or 0)

        # Snapshot DM inbox lengths & group capture (keep group capture active on DM too for Dawn PNG / Whisper notices!)
        dm_lens_before = {k: len(v) for k, v in bot.sender._virtual_dm_inbox.items()}
        bot.sender._sim_capture_chat_id = int(req.chat_id or 0)
        bot.sender._sim_capture_out.clear()

        real_msg_id = 0
        if not req.is_dm and req.mirror_to_tg:
            lbl = html.escape(req.sender_name[:40], quote=False)
            body = html.escape(req.text, quote=False)
            rt_arg = int(req.reply_to_msg_id) if req.reply_to_msg_id else (tid if tid > 0 else None)
            sent_m = await bot.client.send_message(
                cid,
                f"👤 <b>{lbl}</b>: {body}",
                reply_to=rt_arg,
                parse_mode="html",
                link_preview=False,
            )
            real_msg_id = int(getattr(sent_m, "id", 0) or 0)
        if not real_msg_id:
            bot.sender._virtual_msg_seq += 1
            real_msg_id = bot.sender._virtual_msg_seq

        if req.is_dm:
            chat_ent = SimpleNamespace(id=uid, first_name=req.sender_name, username=req.sender_username)
            reply_hdr = None
        else:
            chat_row = await pctx.db.get_chat(cid) or {}
            chat_ent = SimpleNamespace(
                id=abs(cid),
                title=str(chat_row.get("title") or f"Chat {cid}"),
                username=str(chat_row.get("username") or ""),
            )
            if tid > 0 and req.reply_to_msg_id:
                reply_hdr = MessageReplyHeader(
                    reply_to_msg_id=int(req.reply_to_msg_id),
                    reply_to_top_id=tid,
                    forum_topic=True,
                )
            elif tid > 0:
                reply_hdr = MessageReplyHeader(
                    reply_to_msg_id=tid,
                    reply_to_top_id=None,
                    forum_topic=True,
                )
            elif req.reply_to_msg_id:
                reply_hdr = MessageReplyHeader(
                    reply_to_msg_id=int(req.reply_to_msg_id),
                    forum_topic=False,
                )
            else:
                reply_hdr = None

        sender_ent = User(
            id=uid,
            first_name=req.sender_name,
            username=(req.sender_username or None),
            bot=False,
        )
        msg = _SimMessage(
            msg_id=real_msg_id,
            chat_id=cid,
            sender_id=uid,
            text=req.text,
            reply_to=reply_hdr,
            is_reply=bool(req.reply_to_msg_id),
        )
        ev = _SimEvent(
            bot=bot,
            chat_id=cid,
            chat_entity=chat_ent,
            sender_entity=sender_ent,
            msg=msg,
            is_dm=req.is_dm,
            reply_to_msg_id=req.reply_to_msg_id,
            thread_id=tid,
        )

        t0 = time.perf_counter()
        err_s = ""
        try:
            await bot._handle_incoming(ev)
        except Exception as e:
            err_s = f"{type(e).__name__}: {e}"
        elapsed_ms = int((time.perf_counter() - t0) * 1000)

        group_out = list(bot.sender._sim_capture_out)
        bot.sender._sim_capture_out.clear()
        bot.sender._sim_capture_chat_id = 0

        dm_deltas: dict[str, list[dict[str, Any]]] = {}
        for k, v in bot.sender._virtual_dm_inbox.items():
            prev_n = dm_lens_before.get(k, 0)
            if len(v) > prev_n:
                dm_deltas[str(k)] = v[prev_n:]

        ag = await pctx.db.get_active_game(int(req.chat_id))
        ag_st = (ag.get("state") if isinstance(ag, dict) and isinstance(ag.get("state"), dict) else {}) or {}
        ag_sum = (
            {
                "game_type": ag.get("game_type"),
                "phase": ag_st.get("phase"),
                "players_count": len(ag_st.get("players") or []),
                "night_idx": ag_st.get("night_idx"),
                "day_num": ag_st.get("day_num"),
                "night_num": ag_st.get("night_num"),
                "active_poll_id": ag_st.get("active_poll_id") or (ag_st.get("active_nomination") or {}).get("poll_id") or "",
                "winner": ag_st.get("winner"),
            }
            if ag
            else None
        )
        return {
            "ok": not err_s,
            "error": err_s,
            "msg_id": real_msg_id,
            "elapsed_ms": elapsed_ms,
            "group_replies": group_out,
            "dm_deltas": dm_deltas,
            "active_game": ag_sum,
        }

    return router
