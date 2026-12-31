"""Hermetic Telegram, Outbox, Art, Voice, Sticker & Diagnostics shadow doubles.

Guarantees ZERO real Telegram MTProto network traffic, ZERO messages sent to live chats,
ZERO @Stickers mutations, ZERO DM alerts to Embro, and ZERO paid art/TTS calls in `mock` mode,
while exercising the FULL real `SlavikUserbot._generate_and_send_reply()` + `ToolExecutor` loop!
"""
from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, AsyncIterator, Callable, Optional

from telethon.tl.functions.messages import GetCommonChatsRequest
from telethon.tl.types import ChannelParticipantsAdmins, InputDocument
from telethon.utils import resolve_id

from ..art_pipeline import ArtJob, ArtPipeline
from ..burst_sender import AntiBanSender, render_telegram_html, split_into_burst
from ..diagnostics import DiagnosticsMonitor
from ..sticker_pack import SlavikStickerPackManager
from .. import telemetry as telemetry_mod


class ChatSendDocsForbiddenError(Exception):
    """Exact Telethon exception class name so tools.py error handlers recognize it identically."""


# Minimal valid 1-frame OGG header bytes so mock voice artifacts have clean metadata
_MOCK_OGG_BYTES = b"OggS\x00\x02" + b"\x00" * 22 + b"OpusHead\x01\x01\x38\x01\x80\xbb\x00\x00\x00\x00\x00"


@dataclass
class ShadowOutbox:
    """Captures EVERY outbound side effect Slavik attempts during a shadow case."""
    artifacts_dir: Path
    case_prefix: str = "case"
    next_msg_id: int = 900000
    messages: list[dict[str, Any]] = field(default_factory=list)
    files: list[dict[str, Any]] = field(default_factory=list)
    voices: list[dict[str, Any]] = field(default_factory=list)
    stickers: list[dict[str, Any]] = field(default_factory=list)
    reactions: list[dict[str, Any]] = field(default_factory=list)
    edits: list[dict[str, Any]] = field(default_factory=list)
    deletes: list[dict[str, Any]] = field(default_factory=list)
    art_jobs: list[dict[str, Any]] = field(default_factory=list)
    sticker_sheet_jobs: list[dict[str, Any]] = field(default_factory=list)
    sticker_pack_ops: list[dict[str, Any]] = field(default_factory=list)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    errors_injected: list[dict[str, Any]] = field(default_factory=list)

    def alloc_msg_id(self) -> int:
        mid = int(self.next_msg_id)
        self.next_msg_id += 1
        return mid

    def save_artifact_bytes(self, raw: bytes, ext: str = ".bin", label: str = "file") -> str:
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        safe_ext = ext if ext.startswith(".") else f".{ext}"
        fname = f"{self.case_prefix}_{label}_{len(self.files) + len(self.voices) + 1}_{uuid.uuid4().hex[:5]}{safe_ext}"
        dest = self.artifacts_dir / fname
        dest.write_bytes(raw)
        return fname

    def to_dict(self) -> dict[str, Any]:
        return {
            "messages": self.messages,
            "files": self.files,
            "voices": self.voices,
            "stickers": self.stickers,
            "reactions": self.reactions,
            "edits": self.edits,
            "deletes": self.deletes,
            "art_jobs": self.art_jobs,
            "sticker_sheet_jobs": self.sticker_sheet_jobs,
            "sticker_pack_ops": self.sticker_pack_ops,
            "alerts": self.alerts,
            "errors_injected": self.errors_injected,
        }


class _ShadowActionCM:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class ShadowSenderEntity:
    def __init__(self, uid: int, name: str, username: str = ""):
        self.id = int(uid or 0)
        parts = (name or "User").strip().split(" ", 1)
        self.first_name = parts[0]
        self.last_name = parts[1] if len(parts) > 1 else ""
        self.username = (username or "").lstrip("@")
        self.bot = False


class _ShadowReplyHeader:
    def __init__(self, reply_to_msg_id: int, thread_id: int = 0):
        self.reply_to_msg_id = int(reply_to_msg_id)
        self.reply_to_top_id = int(thread_id) if thread_id else None
        self.forum_topic = bool(thread_id)


class _ShadowDocAttr:
    def __init__(self, file_name: str = "file.bin", alt: str = ""):
        self.file_name = file_name
        self.alt = alt


class _ShadowDoc:
    def __init__(self, doc_id: int, mime_type: str = "application/octet-stream", file_name: str = "file.bin", size: int = 0):
        self.id = int(doc_id)
        self.access_hash = 123456789
        self.file_reference = b"shadow_ref"
        self.mime_type = mime_type
        self.size = size
        self.attributes = [_ShadowDocAttr(file_name=file_name)]


# The live DB stores the Russian labels the bot writes (`фото`, `стикер`, `голосовое`…); English ones come from fixtures.
_SHADOW_MEDIA_KINDS: dict[str, str] = {
    "photo": "photo", "фото": "photo", "картинка-файл": "photo",
    "sticker": "sticker", "стикер": "sticker",
    "voice": "voice", "голосовое": "voice", "аудио": "voice",
    "video": "video", "видео": "video", "video_note": "video_note", "кружок": "video_note",
    "gif": "gif", "гифка": "gif", "animation": "animation",
    "document": "document",
}


def _shadow_media_kind(media_type: str) -> str:
    mt = (media_type or "").strip().lower()
    if mt.startswith("файл:"):
        return "document"
    return _SHADOW_MEDIA_KINDS.get(mt, "")


class ShadowMessage:
    """Telethon Message duck-type hydrated from Shadow SQLite `messages` rows."""
    def __init__(
        self,
        *,
        msg_id: int,
        chat_id: int,
        sender_id: int,
        sender_name: str,
        sender_username: str = "",
        text: str = "",
        ts: float = 0.0,
        reply_to_msg_id: Optional[int] = None,
        thread_id: int = 0,
        media_type: str = "",
        media_desc: str = "",
        file_bytes: Optional[bytes] = None,
        file_path: Optional[str] = None,
    ):
        self.id = int(msg_id)
        self.chat_id = int(chat_id)
        self.sender_id = int(sender_id or 0)
        self.sender = ShadowSenderEntity(self.sender_id, sender_name, sender_username)
        self.text = text or ""
        self.raw_text = text or ""
        self.message = text or ""
        self.date = datetime.fromtimestamp(float(ts or time.time()), tz=timezone.utc)
        self.reply_to_msg_id = int(reply_to_msg_id) if reply_to_msg_id else None
        self.reply_to = _ShadowReplyHeader(self.reply_to_msg_id or 0, thread_id) if self.reply_to_msg_id or thread_id else None
        self.media_type = media_type or ""
        self.media_desc = media_desc or ""
        self._file_bytes = file_bytes
        self._file_path = file_path
        kind = _shadow_media_kind(self.media_type)
        self.photo = object() if kind == "photo" else None
        self.sticker = _ShadowDoc(self.id, "image/webp", "sticker.webp") if kind == "sticker" else None
        self.voice = _ShadowDoc(self.id, "audio/ogg", "voice.ogg") if kind == "voice" else None
        self.video = _ShadowDoc(self.id, "video/mp4", "video.mp4") if kind in ("video", "video_note", "gif", "animation") else None
        self.gif = self.video if kind in ("gif", "animation") else None
        self.document = self.sticker or self.voice or self.video or (_ShadowDoc(self.id) if kind == "document" else None)
        self.media = self.photo or self.document
        self.file = type("ShadowFile", (), {"mime_type": getattr(self.document, "mime_type", "image/jpeg"), "ext": ".jpg" if self.photo else ".bin", "size": len(file_bytes or b"")})() if self.media else None

    async def get_sender(self):
        return self.sender


class ShadowTelegramClient:
    """Zero-network Telethon double: reads from Shadow SQLite + fixtures, intercepts 100% of writes."""
    def __init__(
        self,
        *,
        db_path: Path,
        outbox: ShadowOutbox,
        bot_user_id: int = 777000111,
        bot_name: str = "Славик",
        bot_username: str = "slavik_sweet",
        prod_data_dir: Optional[Path] = None,
        fixtures_dir: Optional[Path] = None,
        forbid_docs: bool = False,
        forbid_voice: bool = False,
        media_fixture_map: Optional[dict[int, str]] = None,
        forum_topics: Optional[list[dict[str, Any]]] = None,
    ):
        self.db_path = Path(db_path)
        self.outbox = outbox
        self.me = ShadowSenderEntity(bot_user_id, bot_name, bot_username)
        self.prod_data_dir = Path(prod_data_dir) if prod_data_dir else None
        self.fixtures_dir = Path(fixtures_dir) if fixtures_dir else None
        self.forbid_docs = bool(forbid_docs)
        self.forbid_voice = bool(forbid_voice)
        self.media_fixture_map = dict(media_fixture_map or {})
        self.visual_bytes: dict[tuple[int, int], bytes] = {}
        self.forum_topics = list(forum_topics or [])

    def is_connected(self) -> bool:
        return True

    async def get_me(self):
        return self.me

    async def get_input_entity(self, entity: Any):
        return getattr(entity, "id", entity)

    async def get_entity(self, entity: Any):
        if isinstance(entity, int):
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                if entity > 0:
                    sender = conn.execute(
                        "SELECT sender_name, sender_username FROM messages WHERE sender_id=? ORDER BY ts DESC LIMIT 1",
                        (entity,),
                    ).fetchone()
                    if sender:
                        return ShadowSenderEntity(entity, *sender)
                r = conn.execute("SELECT title, chat_type FROM chats WHERE chat_id=?", (entity,)).fetchone()
                title = r["title"] if r else f"Chat {entity}"
            finally:
                conn.close()
            return type("ShadowChatEntity", (), {"id": entity, "title": title, "username": None, "forum": bool(self.forum_topics)})()
        return ShadowSenderEntity(999, str(entity), str(entity).lstrip("@"))

    def action(self, chat_id: int, action: str = "typing"):
        return _ShadowActionCM()

    async def send_read_acknowledge(self, *args, **kwargs):
        return True

    def _hydrate_row(self, r: sqlite3.Row) -> ShadowMessage:
        mid = int(r["msg_id"])
        fbytes = self.visual_bytes.get((int(r["chat_id"]), mid))
        fpath = None
        if not fbytes and mid in self.media_fixture_map:
            cand = Path(self.media_fixture_map[mid])
            if not cand.is_absolute() and self.fixtures_dir:
                cand = self.fixtures_dir / cand
            if cand.exists():
                fpath = str(cand)
                fbytes = cand.read_bytes()
        return ShadowMessage(
            msg_id=mid,
            chat_id=int(r["chat_id"]),
            sender_id=int(r["sender_id"] or 0),
            sender_name=str(r["sender_name"] or "Участник"),
            sender_username=str(r["sender_username"] or ""),
            text=str(r["text"] or ""),
            ts=float(r["ts"] or time.time()),
            reply_to_msg_id=r["reply_to_msg_id"],
            thread_id=int(r["thread_id"] or 0),
            media_type=str(r["media_type"] or ""),
            media_desc=str(r["media_desc"] or ""),
            file_bytes=fbytes,
            file_path=fpath,
        )

    def _query_messages_sync(
        self,
        chat_id: int,
        *,
        ids: Any = None,
        limit: Optional[int] = None,
        offset_id: int = 0,
        min_id: int = 0,
        max_id: int = 0,
        reverse: bool = False,
        search: Optional[str] = None,
        offset_date: Any = None,
        reply_to: Optional[int] = None,
        from_user: Any = None,
        filter: Any = None,
        **_extra: Any,
    ) -> Any:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            if ids is not None:
                if isinstance(ids, (list, tuple, set)):
                    id_list = [int(x) for x in ids]
                    if not id_list:
                        return []
                    ph = ",".join("?" for _ in id_list)
                    rows = conn.execute(
                        f"SELECT * FROM messages WHERE chat_id=? AND msg_id IN ({ph})",
                        (int(chat_id), *id_list),
                    ).fetchall()
                    by_id = {int(r["msg_id"]): self._hydrate_row(r) for r in rows}
                    return [by_id.get(i) for i in id_list]
                row = conn.execute(
                    "SELECT * FROM messages WHERE chat_id=? AND msg_id=?",
                    (int(chat_id), int(ids)),
                ).fetchone()
                return self._hydrate_row(row) if row else None

            wheres = ["chat_id=?"]
            params: list[Any] = [int(chat_id)]
            if offset_id and int(offset_id) > 0:
                if reverse:
                    wheres.append("msg_id > ?")
                else:
                    wheres.append("msg_id < ?")
                params.append(int(offset_id))
            if min_id and int(min_id) > 0:
                wheres.append("msg_id > ?")
                params.append(int(min_id))
            if max_id and int(max_id) > 0:
                wheres.append("msg_id < ?")
                params.append(int(max_id))
            if reply_to and int(reply_to) > 0:
                wheres.append("thread_id=?")
                params.append(int(reply_to))
            if from_user is not None:
                if isinstance(from_user, int):
                    wheres.append("sender_id=?")
                    params.append(int(from_user))
                elif hasattr(from_user, "id") and getattr(from_user, "id", None) is not None:
                    wheres.append("sender_id=?")
                    params.append(int(getattr(from_user, "id")))
                elif isinstance(from_user, str) and from_user.strip():
                    fu = from_user.strip().lstrip("@").lower()
                    wheres.append("(LOWER(sender_username)=? OR LOWER(sender_name) LIKE ?)")
                    params.extend([fu, f"%{fu}%"])
            if filter is not None:
                fname = type(filter).__name__.lower() if not isinstance(filter, type) else filter.__name__.lower()
                if "photo" in fname:
                    wheres.append("LOWER(media_type) IN ('photo','фото','картинка-файл')")
                elif "video" in fname:
                    wheres.append("LOWER(media_type) IN ('video','video_note','animation','видео','кружок','гифка')")
                elif "voice" in fname or "audio" in fname:
                    wheres.append("LOWER(media_type) IN ('voice','audio','голосовое','аудио')")
                elif "document" in fname:
                    wheres.append("(LOWER(media_type) IN ('document','sticker','animation','file','стикер','гифка','документ') OR LOWER(media_type) LIKE 'файл:%')")
            if offset_date is not None:
                ts_d = offset_date.timestamp() if hasattr(offset_date, "timestamp") else float(offset_date)
                wheres.append("ts <= ?")
                params.append(ts_d)
            if search:
                wheres.append("(LOWER(text) LIKE ? OR LOWER(media_desc) LIKE ?)")
                pat = f"%{str(search).lower()}%"
                params.extend([pat, pat])
            order = "ASC" if reverse else "DESC"
            lim_sql = f"LIMIT {max(1, min(2000, int(limit)))}" if limit is not None else "LIMIT 200"
            rows = conn.execute(
                f"SELECT * FROM messages WHERE {' AND '.join(wheres)} ORDER BY msg_id {order} {lim_sql}",
                tuple(params),
            ).fetchall()
            out = [self._hydrate_row(r) for r in rows]
            # Telethon TotalList has `.total` attribute used by count_mentions!
            class _ShadowList(list):
                pass
            res_list = _ShadowList(out)
            cnt_row = conn.execute(
                f"SELECT COUNT(*) FROM messages WHERE {' AND '.join(wheres)}",
                tuple(params),
            ).fetchone()
            res_list.total = int(cnt_row[0] or 0)
            return res_list
        finally:
            conn.close()

    async def get_messages(self, chat_id: int, limit: Optional[int] = None, **kwargs):
        return self._query_messages_sync(int(chat_id), limit=limit, **kwargs)

    async def iter_messages(self, chat_id: int, limit: Optional[int] = None, **kwargs) -> AsyncIterator[ShadowMessage]:
        items = self._query_messages_sync(int(chat_id), limit=limit, **kwargs)
        for m in items or ():
            yield m

    async def get_participants(self, entity, search="", limit=100, **kwargs):
        # Message history provides no evidence of admin privileges.
        if isinstance(kwargs.get("filter"), ChannelParticipantsAdmins):
            return []
        chat_id = int(getattr(entity, "id", entity))
        query = (search or "").strip().lstrip("@").casefold()
        participants = []
        with contextlib.closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
            rows = conn.execute(
                """
                SELECT sender_id, sender_name, sender_username, MAX(msg_id)
                FROM messages WHERE chat_id=? AND is_bot=0 AND sender_id > 0
                GROUP BY sender_id ORDER BY COUNT(*) DESC, sender_id
                """,
                (chat_id,),
            )
            for uid, name, username, _ in rows:
                if limit is not None and len(participants) >= limit:
                    break
                if not query or query in (name or "").casefold() or query in (username or "").casefold():
                    participants.append(ShadowSenderEntity(uid, name, username))
        return participants

    async def iter_participants(self, chat_id: int, limit: int = 25) -> AsyncIterator[ShadowSenderEntity]:
        for participant in await self.get_participants(chat_id, limit=limit):
            yield participant

    async def download_media(self, msg: Any, file: Any = bytes) -> Any:
        raw: Optional[bytes] = getattr(msg, "_file_bytes", None)
        if raw is None and isinstance(msg, ShadowMessage):
            # Look up any matching media_vault entry for this source_msg_id (CoW read-through to prod vault!)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                vr = conn.execute(
                    "SELECT file_path FROM media_vault WHERE chat_id=? AND source_msg_id=? ORDER BY id DESC LIMIT 1",
                    (msg.chat_id, msg.id),
                ).fetchone()
            finally:
                conn.close()
            if vr and vr["file_path"]:
                fp = Path(vr["file_path"])
                if not fp.exists() and self.prod_data_dir:
                    for alt in (
                        self.prod_data_dir / "media_vault" / f"chat_{msg.chat_id}" / fp.name,
                        self.prod_data_dir / "media_vault" / fp.name,
                    ):
                        if alt.exists():
                            fp = alt
                            break
                if fp.exists():
                    raw = fp.read_bytes()
        if raw is None:
            return None
        if file is bytes:
            return raw
        if isinstance(file, (str, Path)):
            p = Path(file)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            return str(p)
        if hasattr(file, "write"):
            file.write(raw)
            return file
        return raw

    async def download_profile_photo(self, *args, **kwargs):
        return None

    # ---- INTERCEPTED WRITES (100% captured in ShadowOutbox, NEVER sent to Telegram!) ----

    async def send_message(self, chat_id: int, message: str, *, reply_to: Optional[int] = None, parse_mode: Optional[str] = None, **kwargs):
        mid = self.outbox.alloc_msg_id()
        rec = {
            "msg_id": mid,
            "chat_id": int(chat_id),
            "text": str(message or ""),
            "reply_to": reply_to,
            "parse_mode": parse_mode,
            "ts": time.time(),
        }
        self.outbox.messages.append(rec)
        return ShadowMessage(msg_id=mid, chat_id=int(chat_id), sender_id=self.me.id, sender_name=self.me.first_name, text=rec["text"], reply_to_msg_id=reply_to)

    async def forward_messages(self, entity, messages, from_peer=None, **kwargs):
        target = int(getattr(entity, "id", entity))
        source = getattr(from_peer, "id", from_peer)
        sent = []
        for message in messages if isinstance(messages, (list, tuple)) else [messages]:
            mid = self.outbox.alloc_msg_id()
            self.outbox.messages.append({
                "kind": "forward", "msg_id": mid, "chat_id": target,
                "from_peer": source if source is not None else getattr(message, "chat_id", None),
                "source_msg_id": int(getattr(message, "id", message)),
                "drop_author": bool(kwargs.get("drop_author")), "text": getattr(message, "raw_text", ""),
                "ts": time.time(),
            })
            sent.append(SimpleNamespace(id=mid, chat_id=target))
        return sent

    async def send_file(
        self,
        chat_id: int,
        file: Any,
        *,
        caption: str = "",
        reply_to: Optional[int] = None,
        voice_note: bool = False,
        force_document: bool = False,
        **kwargs,
    ):
        # v9.6.2 Native Telegram Poll / Quiz (`InputMediaPoll`): capture structured poll instead of 0-byte artifact.bin
        if hasattr(file, "poll") and getattr(file, "poll", None) is not None:
            mid = self.outbox.alloc_msg_id()
            _pl = file.poll
            _q_obj = getattr(_pl, "question", "")
            _q_txt = getattr(_q_obj, "text", None) or str(_q_obj or "")
            _ans = [
                (getattr(getattr(a, "text", ""), "text", None) or str(getattr(a, "text", "")))
                for a in (getattr(_pl, "answers", None) or [])
            ]
            _is_quiz = bool(getattr(_pl, "quiz", False))
            self.outbox.messages.append({
                "msg_id": mid,
                "chat_id": int(chat_id),
                "text": f"[{'quiz' if _is_quiz else 'poll'}: {_q_txt} | {' / '.join(_ans)}]",
                "reply_to": reply_to,
                "kind": "poll",
                "is_quiz": _is_quiz,
                "options": _ans,
                "ts": time.time(),
            })
            return ShadowMessage(msg_id=mid, chat_id=int(chat_id), sender_id=self.me.id, sender_name=self.me.first_name, text=_q_txt, reply_to_msg_id=reply_to)

        is_doc_ext = False
        fname = "artifact.bin"
        raw: Optional[bytes] = None
        if isinstance(file, (str, Path)):
            p = Path(file)
            fname = p.name
            is_doc_ext = p.suffix.lower() in (".pdf", ".docx", ".xlsx", ".csv", ".txt", ".zip", ".json", ".py")
            if p.exists():
                raw = p.read_bytes()
        elif isinstance(file, (bytes, bytearray)):
            raw = bytes(file)
        elif hasattr(file, "read"):
            fname = getattr(file, "name", "upload.bin") or "upload.bin"
            pos = file.tell() if hasattr(file, "tell") else None
            if hasattr(file, "seek"):
                file.seek(0)
            raw = file.read()
            if pos is not None and hasattr(file, "seek"):
                file.seek(pos)
            is_doc_ext = Path(fname).suffix.lower() in (".pdf", ".docx", ".xlsx", ".csv", ".txt", ".zip", ".json", ".py")

        if self.forbid_docs and (force_document or is_doc_ext):
            self.outbox.errors_injected.append({"error": "ChatSendDocsForbiddenError", "file": fname, "chat_id": int(chat_id)})
            raise ChatSendDocsForbiddenError("You can't send documents in this chat (caused by SendMediaRequest)")

        mid = self.outbox.alloc_msg_id()
        if isinstance(file, InputDocument) and raw is None:
            # Existing Telegram document reference: no upload or local artifact.
            self.outbox.stickers.append({
                "msg_id": mid, "chat_id": int(chat_id), "doc_id": file.id,
                "reply_to": reply_to, "caption": str(caption or ""), "ts": time.time(),
            })
            return ShadowMessage(msg_id=mid, chat_id=int(chat_id), sender_id=self.me.id,
                                 sender_name=self.me.first_name, media_type="sticker", reply_to_msg_id=reply_to)
        ext = Path(fname).suffix or (".ogg" if voice_note else ".bin")
        saved_name = self.outbox.save_artifact_bytes(raw or b"", ext=ext, label="voice" if voice_note else "file")
        rec = {
            "msg_id": mid,
            "chat_id": int(chat_id),
            "filename": fname,
            "artifact": saved_name,
            "size_bytes": len(raw or b""),
            "caption": str(caption or ""),
            "reply_to": reply_to,
            "voice_note": bool(voice_note),
            "force_document": bool(force_document),
            "ts": time.time(),
        }
        if voice_note:
            self.outbox.voices.append(rec)
        else:
            self.outbox.files.append(rec)
        return ShadowMessage(msg_id=mid, chat_id=int(chat_id), sender_id=self.me.id, sender_name=self.me.first_name, text=str(caption or ""), reply_to_msg_id=reply_to)

    async def edit_message(self, chat_id: int, msg_id: int, text: str, **kwargs):
        self.outbox.edits.append({"chat_id": int(chat_id), "msg_id": int(msg_id), "text": str(text or ""), "ts": time.time()})
        return ShadowMessage(msg_id=int(msg_id), chat_id=int(chat_id), sender_id=self.me.id, sender_name=self.me.first_name, text=str(text or ""))

    async def delete_messages(self, chat_id: int, msg_ids: Any, **kwargs):
        ids = [int(x) for x in (msg_ids if isinstance(msg_ids, (list, tuple, set)) else [msg_ids])]
        self.outbox.deletes.append({"chat_id": int(chat_id), "msg_ids": ids, "ts": time.time()})
        return True

    async def __call__(self, request: Any):
        if isinstance(request, GetCommonChatsRequest):
            # In the shadow fixture, participants are represented by group senders.
            with contextlib.closing(sqlite3.connect(str(self.db_path), timeout=5.0)) as conn:
                rows = conn.execute(
                    "SELECT DISTINCT chat_id FROM messages WHERE sender_id=? AND chat_id<0 AND is_bot=0",
                    (int(request.user_id),),
                )
                peers = [resolve_id(cid) for (cid,) in rows]
            chats = [kind(raw) for raw, kind in sorted(peers, key=lambda p: -p[0])
                     if not request.max_id or raw < request.max_id]
            return SimpleNamespace(chats=chats[:request.limit])
        rname = type(request).__name__
        if "Reaction" in rname:
            emo = ""
            try:
                rx = getattr(request, "reaction", None) or []
                if rx:
                    emo = str(getattr(rx[0], "emoticon", "") or "")
            except Exception:
                pass
            self.outbox.reactions.append({
                "chat_id": int(getattr(request, "peer", 0) or 0) if isinstance(getattr(request, "peer", 0), int) else 0,
                "msg_id": int(getattr(request, "msg_id", 0) or 0),
                "emoji": emo,
                "ts": time.time(),
            })
            return True
        if "ForumTopics" in rname:
            topics = [
                type("ShadowTopic", (), {"id": int(t["id"]), "title": str(t["title"]), "closed": False, "pinned": False})()
                for t in self.forum_topics
            ]
            return type("ShadowTopicsResult", (), {"topics": topics, "count": len(topics)})()
        if "StickerSet" in rname:
            return type("ShadowStickerSetResult", (), {"documents": []})()
        return None


class ShadowAntiBanSender(AntiBanSender):
    """Zero-sleep, zero-Telegram sender exercising real `render_telegram_html` into ShadowOutbox."""
    def __init__(self, outbox: ShadowOutbox):
        super().__init__(max_msgs_per_min=9999, min_cross_chat_gap_sec=0.0)
        self.outbox = outbox

    async def _wait_rate_limit(self, chat_id: int, weight: int = 1) -> None:
        return None

    async def _send_one_text(
        self,
        client: Any,
        chat_id: int,
        text: str,
        *,
        reply_to: Optional[int] = None,
        quote_text: Optional[str] = None,
        quote_offset: Optional[int] = None,
        parse_mode: Optional[str] = None,
        link_preview: bool = True,
    ) -> Optional[int]:
        msg = await client.send_message(chat_id, text, reply_to=reply_to, parse_mode=parse_mode)
        return int(msg.id) if msg else None

    async def send_burst(
        self,
        client: Any,
        chat_id: int,
        text: str,
        reply_to: Optional[int] = None,
        burst_enabled: bool = True,
        max_burst: int = 3,
        parse_mode: Optional[str] = None,
        human_typos: bool = False,
        quote_lookup: Optional[dict[int, str]] = None,
        chat_username: str = "",
        auto_collapse: bool = False,
        allow_tg_links: bool = True,
        thread_id: int = 0,
        msg_thread_map: Optional[dict[int, int]] = None,
        return_receipts: bool = False,
        valid_msg_ids: Optional[set[int]] = None,
        already_typed_ms: int = 0,
        is_dm: bool = False,
        hard_max_burst: int = 0,
    ) -> list:
        chunks = split_into_burst(
            text,
            burst_enabled=burst_enabled,
            max_burst=max_burst,
            is_dm=is_dm,
            hard_max_burst=hard_max_burst,
        )
        sent_ids: list[int] = []
        receipts: list[dict[str, Any]] = []
        for idx, ch in enumerate(chunks):
            rt = reply_to if idx == 0 else (thread_id or None)
            eff_pm = parse_mode
            rendered = ch
            if eff_pm is None:
                rendered, eff_pm = render_telegram_html(
                    ch,
                    chat_id=chat_id,
                    chat_username=chat_username,
                    auto_collapse=auto_collapse,
                    allow_tg_links=allow_tg_links,
                    valid_msg_ids=valid_msg_ids,
                )
            mid = await self._send_one_text(client, chat_id, rendered, reply_to=rt, parse_mode=eff_pm)
            if mid:
                self._mark_sent(chat_id, mid, remember_own=True)
                sent_ids.append(mid)
                receipts.append({"msg_id": mid, "text": rendered, "clean_text": ch, "reply_to": rt})
        return receipts if return_receipts else sent_ids

    async def send_file_safe(
        self,
        client: Any,
        chat_id: int,
        file_obj: Any,
        *,
        caption: str = "",
        reply_to: Optional[int] = None,
        voice_note: bool = False,
        action: str = "document",
        force_document: bool = False,
        **kwargs,
    ) -> Optional[int]:
        sent = await client.send_file(
            chat_id,
            file_obj,
            caption=caption,
            reply_to=reply_to,
            voice_note=voice_note,
            force_document=force_document,
            **kwargs,
        )
        mid = int(sent.id)
        self._mark_sent(chat_id, mid, remember_own=True)
        return mid

    async def send_album_safe(
        self,
        client: Any,
        chat_id: int,
        files: list[Any],
        *,
        caption: str = "",
        reply_to: Optional[int] = None,
        **kwargs,
    ) -> list[int]:
        ids: list[int] = []
        for i, f in enumerate(files or ()):
            mid = await self.send_file_safe(
                client, chat_id, f, caption=(caption if i == 0 else ""), reply_to=(reply_to if i == 0 else None)
            )
            if mid:
                ids.append(mid)
        return ids

    async def run_action_safe(self, chat_id: int, coro_factory: Callable[[], Any], *, remember_own: bool = True):
        res = await coro_factory()
        mid = getattr(res, "id", None)
        if mid:
            self._mark_sent(chat_id, int(mid), remember_own=remember_own)
        return res


class ShadowArtPipeline(ArtPipeline):
    """ArtPipeline double supporting `media_mode='mock'` (0₽ prompt capture) and `'real'` (full render)."""
    def __init__(self, *args, outbox: ShadowOutbox, media_mode: str = "mock", **kwargs):
        super().__init__(*args, **kwargs)
        self.outbox = outbox
        self.media_mode = media_mode

    def spawn_background_art(self, **kwargs) -> ArtJob:
        if self.media_mode == "real":
            return super().spawn_background_art(**kwargs)
        alb, slot = kwargs.get("album"), int(kwargs.get("album_slot", -1) or -1)
        if alb is not None and slot >= 0:
            asyncio.ensure_future(alb.withdraw(slot))  # mock art never renders: do not hold the turn album
        jid = f"mock_art_{uuid.uuid4().hex[:8]}"
        raw_req = str(kwargs.get("raw_request") or kwargs.get("direct_prompt") or "")
        job = ArtJob(
            job_id=jid,
            chat_id=int(kwargs.get("chat_id") or 0),
            user_id=int(kwargs.get("user_id") or 0),
            user_name=str(kwargs.get("user_name") or "ShadowUser"),
            raw_request=raw_req,
            refs_planned=list(kwargs.get("refs_planned") or [])[:6],
            status="done",
            finished_at=time.time(),
        )
        self.jobs.append(job)
        if getattr(self, "hold_mock_orders", False):
            job.status = "running"
            task = asyncio.create_task(asyncio.Event().wait())
            self._tasks.add(task)
            self._task_specs[task] = (job, {"kind": "art"})
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(lambda t: self._task_specs.pop(t, None))
        self.outbox.art_jobs.append({
            "job_id": jid,
            "mocked": True,
            "chat_id": job.chat_id,
            "raw_request": raw_req,
            "direct_prompt": str(kwargs.get("direct_prompt") or ""),
            "as_sticker": bool(kwargs.get("as_sticker")),
            "sticker_emoji": str(kwargs.get("sticker_emoji") or ""),
            "edit_mode": bool(kwargs.get("edit_mode")),
            "ref_msg_ids": list(kwargs.get("ref_msg_ids") or []),
            "ref_media_ids": list(kwargs.get("ref_media_ids") or []),
            "ref_urls": list(kwargs.get("ref_urls") or []),
            "extra_ref_paths": [str(p) for p in (kwargs.get("extra_ref_paths") or [])],
            "participant_names": list(kwargs.get("participant_names") or []),
            "ref_notes": str(kwargs.get("ref_notes") or ""),
            "ts": time.time(),
        })
        return job

    def spawn_sticker_pack_sheet(self, **kwargs) -> ArtJob:
        if self.media_mode == "real":
            return super().spawn_sticker_pack_sheet(**kwargs)
        jid = f"mock_sheet_{uuid.uuid4().hex[:8]}"
        n = 6 if int(kwargs.get("count") or 4) >= 5 else 4
        raw_req = str(kwargs.get("raw_request") or "")
        job = ArtJob(
            job_id=jid,
            chat_id=int(kwargs.get("chat_id") or 0),
            user_id=int(kwargs.get("user_id") or 0),
            user_name=str(kwargs.get("user_name") or "ShadowUser"),
            raw_request=f"[SET x{n}] {raw_req}"[:140],
            status="done",
            finished_at=time.time(),
        )
        self.jobs.append(job)
        self.outbox.sticker_sheet_jobs.append({
            "job_id": jid,
            "mocked": True,
            "chat_id": job.chat_id,
            "raw_request": raw_req,
            "count": n,
            "emotions": list(kwargs.get("emotions") or []),
            "participant_names": list(kwargs.get("participant_names") or []),
            "ref_msg_ids": list(kwargs.get("ref_msg_ids") or []),
            "ref_media_ids": list(kwargs.get("ref_media_ids") or []),
            "ref_urls": list(kwargs.get("ref_urls") or []),
            "custom_pack_title": str(kwargs.get("custom_pack_title") or ""),
            "ts": time.time(),
        })
        return job


class ShadowStickerPackManager(SlavikStickerPackManager):
    """Never talks to @Stickers bot during shadow benchmarks."""
    def __init__(self, db: Any, outbox: ShadowOutbox):
        super().__init__(db)
        self.outbox = outbox

    async def get_pack_info(self, client: Optional[Any] = None) -> dict[str, Any]:
        self.outbox.sticker_pack_ops.append({"op": "get_pack_info", "ts": time.time()})
        return {
            "short_name": "slavik_shadow_pack_by_bot",
            "title": "Стикеры Славика (Shadow)",
            "url": "https://t.me/addstickers/slavik_shadow_pack_by_bot",
            "count": 12,
        }

    async def add_sticker(self, client: Any, raw_bytes: bytes, emoji: str = "😎", **kwargs) -> dict[str, Any]:
        fname = self.outbox.save_artifact_bytes(raw_bytes or b"", ext=".png", label="pack_sticker")
        self.outbox.sticker_pack_ops.append({"op": "add_sticker", "emoji": emoji, "artifact": fname, "ts": time.time()})
        return {
            "ok": True,
            "url": "https://t.me/addstickers/slavik_shadow_pack_by_bot",
            "short_name": "slavik_shadow_pack_by_bot",
            "count": 13,
            "input_doc": _ShadowDoc(99913, "image/webp", "sticker.webp"),
        }

    async def add_stickers_batch(self, client: Any, items: list[tuple[bytes, str]], **kwargs) -> dict[str, Any]:
        self.outbox.sticker_pack_ops.append({"op": "add_stickers_batch", "count": len(items or ()), "ts": time.time()})
        return {
            "ok": True,
            "added": len(items or ()),
            "url": "https://t.me/addstickers/slavik_shadow_pack_by_bot",
            "short_name": "slavik_shadow_pack_by_bot",
        }


class ShadowDiagnosticsMonitor(DiagnosticsMonitor):
    """Records shadow turn traces into Shadow DB while capturing owner DM alerts in ShadowOutbox."""
    def __init__(self, db: Any, owner_id: int, outbox: ShadowOutbox):
        super().__init__(db, owner_id)
        self.outbox = outbox

    async def _send_owner_dm(self, client: Any, text: str) -> None:
        self.outbox.alerts.append({"kind": "owner_dm_suppressed", "text": str(text or "")[:400], "ts": time.time()})


def install_mock_voice_synthesis(llm: Any, outbox: ShadowOutbox) -> None:
    """Wrap `llm.synthesize_voice_ogg` in `media_mode='mock'` so TTS costs 0₽ while recording full params."""
    async def _mock_synth(text: str, *, provider: str = "fish", voice: str = "", style: str = "", scene: str = "", pace: str = "", accent: str = "", speakers: Any = None) -> bytes:
        outbox.voices.append({
            "kind": "tts_synth_mock",
            "mocked": True,
            "text": str(text or ""),
            "provider": provider,
            "voice": voice,
            "style": style,
            "scene": scene,
            "pace": pace,
            "accent": accent,
            "speakers": speakers,
            "ts": time.time(),
        })
        return _MOCK_OGG_BYTES

    llm.synthesize_voice_ogg = _mock_synth


@contextlib.contextmanager
def isolated_shadow_telemetry(branch_root: Path):
    """Redirect `slavik_bot.telemetry` writes strictly to `<branch>/logs/slavik_events.jsonl`."""
    prev = getattr(telemetry_mod, "_TELEMETRY", None)
    shadow_tel = telemetry_mod.SlavikTelemetry(branch_root, enabled=True)
    telemetry_mod._TELEMETRY = shadow_tel
    try:
        yield shadow_tel
    finally:
        try:
            for h in list(shadow_tel._file_logger.handlers):
                h.flush()
                h.close()
        except Exception:
            pass
        telemetry_mod._TELEMETRY = prev
