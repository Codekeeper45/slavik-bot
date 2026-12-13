"""One album per turn: every picture a turn produces (several generated arts plus found web images) goes out together.

Flow: each `generate_art` call and each `send_web_image` made after it in the same turn reserves a slot in the turn's
`TurnAlbum`. Web images are ready at once; arts become ready when their background job finishes (or drop out on
failure). When the turn ends the album is sealed, and as soon as no slot is pending everything ready is sent as one
native Telegram album (10 per album, in call order). A job that is still running 6 minutes after the first item was
ready does not hold the rest hostage: the ready items go, the straggler is sent alone when it is done.

Every album item is stored with its own description plus «альбом N шт., #a–#b, это k-я», so a reply to any one picture
tells Slavik it belongs to a set (06.12: «на русском» on the first of three memes translated only that one).
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from .media_utils import album_photo_bytes

log = logging.getLogger("slavik.album")

MAX_ART_JOBS_PER_TURN = 6
STRAGGLER_WAIT_SEC = 360.0
STRAGGLER_POLL_SEC = 5.0

OnSent = Callable[[int, str], Awaitable[None]]


@dataclass
class _Slot:
    kind: str  # "art" | "web"
    label: str
    state: str = "pending"  # pending | ready | failed | sent
    raw: bytes = b""
    name: str = "image.jpg"
    caption: str = ""
    on_sent: Optional[OnSent] = None
    future: Optional[asyncio.Future] = None
    ready_at: float = 0.0


@dataclass
class TurnAlbum:
    sender: Any
    client: Any
    chat_id: int
    reply_to: Optional[int]
    thread_id: int = 0
    allow_tg_links: bool = True
    slots: list[_Slot] = field(default_factory=list)
    sealed: bool = False
    flushed: bool = False
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _timer: Optional[asyncio.Task] = None

    # ---- registration -------------------------------------------------------------------------------------------
    def reserve(self, kind: str, label: str) -> int:
        self.slots.append(_Slot(kind=kind, label=label[:80]))
        return len(self.slots) - 1

    def art_slots(self) -> int:
        return sum(1 for s in self.slots if s.kind == "art")

    def add_ready(self, kind: str, label: str, raw: bytes, *, name: str, caption: str = "", on_sent: Optional[OnSent] = None) -> int:
        """A picture that is ready now (a found web image). Never blocks the caller."""
        idx = self.reserve(kind, label)
        sl = self.slots[idx]
        sl.state, sl.raw, sl.name, sl.caption, sl.on_sent, sl.ready_at = "ready", raw, name, caption, on_sent, time.time()
        return idx

    async def fulfil(self, idx: int, raw: bytes, *, name: str, caption: str = "") -> tuple[int, str]:
        """An art job delivers its picture and waits for the album to go out. Returns (msg_id, album note)."""
        loop = asyncio.get_running_loop()
        send_alone = False
        batch_to_send: list[int] = []
        async with self._lock:
            sl = self.slots[idx]
            sl.future = loop.create_future()
            sl.raw, sl.name, sl.caption, sl.ready_at = raw, name, caption, time.time()
            if self.flushed:
                # The album already left without this straggler: claim solo send atomically so timer cannot double-send.
                sl.state = "sending"
                send_alone = True
            else:
                sl.state = "ready"
                if self.sealed and not any(s.state == "pending" for s in self.slots):
                    self.flushed = True
                    batch_to_send = [i for i, s in enumerate(self.slots) if s.state == "ready"]
                    for i in batch_to_send:
                        self.slots[i].state = "sending"
        if send_alone:
            await self._send([idx])
        elif batch_to_send:
            if self._timer is not None and not self._timer.done() and self._timer is not asyncio.current_task():
                self._timer.cancel()
            await self._send(batch_to_send)
        return await self.slots[idx].future

    async def withdraw(self, idx: int) -> None:
        async with self._lock:
            if 0 <= idx < len(self.slots) and self.slots[idx].state == "pending":
                self.slots[idx].state = "failed"
        await self._maybe_flush()

    async def seal(self) -> None:
        async with self._lock:
            self.sealed = True
        await self._maybe_flush()
        if not self.flushed and self._timer is None:
            self._timer = asyncio.create_task(self._straggler_timer())

    # ---- sending --------------------------------------------------------------------------------------------------
    async def _straggler_timer(self) -> None:
        try:
            while not self.flushed:
                await asyncio.sleep(STRAGGLER_POLL_SEC)
                to_send: list[int] = []
                done = False
                async with self._lock:
                    if self.flushed:
                        return
                    ready_ts = [s.ready_at for s in self.slots if s.state == "ready"]
                    if ready_ts and time.time() - min(ready_ts) >= STRAGGLER_WAIT_SEC:
                        self.flushed = True
                        to_send = [i for i, s in enumerate(self.slots) if s.state == "ready"]
                        for i in to_send:
                            self.slots[i].state = "sending"
                        done = True
                    elif not ready_ts and not any(s.state == "pending" for s in self.slots):
                        done = True
                if to_send:
                    await self._send(to_send)
                if done:
                    return
        except asyncio.CancelledError:
            return

    async def _maybe_flush(self) -> None:
        ready: list[int] = []
        async with self._lock:
            if self.flushed or not self.sealed:
                return
            if any(s.state == "pending" for s in self.slots):
                return
            self.flushed = True
            ready = [i for i, s in enumerate(self.slots) if s.state == "ready"]
            for i in ready:
                self.slots[i].state = "sending"
        if self._timer is not None and not self._timer.done() and self._timer is not asyncio.current_task():
            self._timer.cancel()
        if ready:
            await self._send(ready)

    async def _send(self, idxs: list[int]) -> None:
        for start in range(0, len(idxs), 10):
            part = idxs[start:start + 10]
            ids: list[int] = []
            err: Optional[BaseException] = None
            try:
                if len(part) == 1:
                    sl = self.slots[part[0]]
                    bio = io.BytesIO(sl.raw)
                    bio.name = sl.name
                    sid = await self.sender.send_file_safe(
                        self.client, self.chat_id, bio, caption=sl.caption or None, reply_to=self.reply_to, thread_id=self.thread_id,
                        action="photo", allow_tg_links=self.allow_tg_links,
                    )
                    ids = [int(sid)] if sid else []
                else:
                    files: list[io.BytesIO] = []
                    for n, i in enumerate(part, 1):
                        try:
                            raw = await asyncio.to_thread(album_photo_bytes, self.slots[i].raw)
                        except Exception:
                            raw = self.slots[i].raw
                        bio = io.BytesIO(raw)
                        bio.name = f"album_{n}.jpg"
                        files.append(bio)
                    ids = await self.sender.send_album_safe(
                        self.client, self.chat_id, files, reply_to=self.reply_to, thread_id=self.thread_id,
                        allow_tg_links=self.allow_tg_links, captions=[self.slots[i].caption for i in part],
                    )
            except Exception as e:
                err = e
                log.warning("turn album send failed chat=%s items=%s: %s", self.chat_id, len(part), e)
            note = ""
            if len(ids) == len(part) and len(part) > 1:
                note = f"часть альбома из {len(part)} шт. (#{ids[0]}–#{ids[-1]})"
            for pos, i in enumerate(part):
                sl = self.slots[i]
                mid = ids[pos] if pos < len(ids) else 0
                sl.state = "sent" if mid else "failed"
                item_note = f"{note}, это {pos + 1}-я" if note else ""
                if sl.on_sent is not None and mid:
                    try:
                        await sl.on_sent(mid, item_note)
                    except Exception as cb_e:
                        log.debug("album on_sent callback failed: %s", cb_e)
                if sl.future is not None and not sl.future.done():
                    if mid:
                        sl.future.set_result((mid, item_note))
                    else:
                        sl.future.set_exception(err or RuntimeError("album item was not sent"))
