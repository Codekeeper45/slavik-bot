from __future__ import annotations

import asyncio
import io
import logging
import random
import re
import time
from collections import OrderedDict, deque
from typing import Optional

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from .typos import maybe_inject_human_typo

log = logging.getLogger("slavik.sender")

TG_MAX_TEXT = 4000  # Telegram hard limit is 4096; keep headroom for entities
MAX_FLOOD_SLEEP_SEC = 120


def _split_long(text: str, limit: int = TG_MAX_TEXT) -> list[str]:
    """Split text that exceeds Telegram's message limit on paragraph / line / word boundaries."""
    out: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = rest.rfind("\n\n", 0, limit)
        if cut < limit // 3:
            cut = rest.rfind("\n", 0, limit)
        if cut < limit // 3:
            cut = rest.rfind(" ", 0, limit)
        if cut < limit // 3:
            cut = limit
        out.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        out.append(rest)
    return out


def split_into_burst(text: str, burst_enabled: bool = True, max_burst: int = 3) -> list[str]:
    """Split a Slavik response into 1..max_burst natural short Telegram messages."""
    raw = (text or "").strip()
    if not raw:
        return []
    # Never split if it contains fenced code blocks or long structured reports
    if not burst_enabled or "```" in raw or len(raw) > 900:
        return _split_long(raw)

    if "||" in raw:
        parts = [p.strip() for p in raw.split("||") if p.strip()]
    else:
        # Keep short/medium replies as single msg unless naturally 2-3 short paragraphs
        paras = [p.strip() for p in re.split(r"\n{2,}", raw) if p.strip()]
        if 2 <= len(paras) <= max_burst and all(len(p) <= 180 for p in paras):
            parts = paras
        else:
            parts = [raw]

    max_burst = max(1, int(max_burst or 1))
    if len(parts) > max_burst:
        head = parts[: max_burst - 1]
        tail = "\n".join(parts[max_burst - 1 :])
        parts = head + [tail]

    # Subtle Slavik punctuation hygiene: strip stray trailing single period on casual short lines
    cleaned: list[str] = []
    for p in parts:
        if len(p) <= 160 and p.endswith(".") and not p.endswith("...") and not p.endswith(".."):
            p = p[:-1]
        cleaned.append(p)
    return [c for c in cleaned if c]


def _is_reply_error(e: BaseException) -> bool:
    msg = str(e).upper()
    return "REPLY" in msg or "MSG_ID_INVALID" in msg or "TOPIC" in msg


class AntiBanSender:
    """Global serialized outbound queue that mimics human typing and prevents multi-chat spam bans."""

    def __init__(
        self,
        max_msgs_per_min: int = 14,
        min_cross_chat_gap_sec: float = 2.5,
    ):
        self.max_msgs_per_min = max_msgs_per_min
        self.min_cross_chat_gap_sec = min_cross_chat_gap_sec
        self._lock = asyncio.Lock()
        self._recent_ts: deque[float] = deque()
        self._last_chat_id: Optional[int] = None
        self._last_send_ts: float = 0.0
        self._flood_until: float = 0.0
        # Bounded registry of our own outgoing message ids (reaction attribution, deletion awareness)
        self._own_msgs: "OrderedDict[tuple[int, int], float]" = OrderedDict()

    # ---- own-message registry ----
    def _remember_own(self, chat_id: int, msg_id: Optional[int]) -> None:
        if not msg_id:
            return
        self._own_msgs[(int(chat_id), int(msg_id))] = time.time()
        while len(self._own_msgs) > 5000:
            self._own_msgs.popitem(last=False)

    def is_own_message(self, chat_id: int, msg_id: int) -> bool:
        return (int(chat_id), int(msg_id)) in self._own_msgs

    async def _wait_rate_limit(self, chat_id: int) -> None:
        now = time.monotonic()
        if self._flood_until > now:
            wait = self._flood_until - now
            log.warning("FloodWait cooldown active, sleeping %.1fs", wait)
            await asyncio.sleep(wait)

        now = time.monotonic()
        # Cross-chat spacing: NEVER blast multiple chats simultaneously!
        if self._last_chat_id is not None and self._last_chat_id != chat_id:
            elapsed = now - self._last_send_ts
            if elapsed < self.min_cross_chat_gap_sec:
                await asyncio.sleep(self.min_cross_chat_gap_sec - elapsed + random.uniform(0.1, 0.5))

        # Global sliding 60s cap
        now = time.monotonic()
        while self._recent_ts and (now - self._recent_ts[0]) > 60.0:
            self._recent_ts.popleft()
        if len(self._recent_ts) >= self.max_msgs_per_min:
            wait = 60.0 - (now - self._recent_ts[0]) + 0.5
            if wait > 0:
                log.info("Global rate limit hit (%d/min), pacing %.1fs", self.max_msgs_per_min, wait)
                await asyncio.sleep(wait)

    async def _send_with_flood_guard(self, coro_factory):
        try:
            return await coro_factory()
        except FloodWaitError as e:
            if int(e.seconds) > MAX_FLOOD_SLEEP_SEC:
                # A long FloodWait means Telegram is seriously unhappy: do NOT retry (retrying early is
                # exactly what gets userbots banned). Remember the cooldown and drop this message.
                self._flood_until = time.monotonic() + int(e.seconds)
                log.error("Telegram FloodWaitError %ss -> dropping message, global cooldown set", e.seconds)
                raise
            wait = int(e.seconds) + 2
            self._flood_until = time.monotonic() + wait
            log.warning("Telegram FloodWaitError %ss -> backing off %ss", e.seconds, wait)
            await asyncio.sleep(wait)
            return await coro_factory()

    def _mark_sent(self, chat_id: int, msg_id: Optional[int]) -> None:
        now = time.monotonic()
        self._recent_ts.append(now)
        self._last_chat_id = chat_id
        self._last_send_ts = now
        self._remember_own(chat_id, msg_id)

    async def send_burst(
        self,
        client: TelegramClient,
        chat_id: int,
        text: str,
        reply_to: Optional[int] = None,
        burst_enabled: bool = True,
        max_burst: int = 3,
        parse_mode: Optional[str] = None,
        human_typos: bool = False,
    ) -> list[int]:
        parts = split_into_burst(text, burst_enabled=burst_enabled, max_burst=max_burst)
        if not parts:
            return []
        sent_ids: list[int] = []
        async with self._lock:
            for idx, chunk in enumerate(parts):
                if human_typos and burst_enabled and not parse_mode:
                    chunk = maybe_inject_human_typo(chunk)
                await self._wait_rate_limit(chat_id)
                # Natural typing delay scaled to chunk length
                typing_sec = min(3.0, max(0.7, len(chunk) * 0.025 + random.uniform(0.25, 0.75)))
                try:
                    async with client.action(chat_id, "typing"):
                        await asyncio.sleep(typing_sec)
                except Exception:
                    await asyncio.sleep(min(1.2, typing_sec))

                r_to = reply_to if idx == 0 else None
                try:
                    msg = await self._send_with_flood_guard(
                        lambda c=chunk, rt=r_to: client.send_message(chat_id, c, reply_to=rt, parse_mode=parse_mode)
                    )
                except RPCError as e:
                    if r_to and _is_reply_error(e):
                        # The message we answer was deleted meanwhile -> send without reply link
                        msg = await self._send_with_flood_guard(
                            lambda c=chunk: client.send_message(chat_id, c, parse_mode=parse_mode)
                        )
                    elif parse_mode and "ENTIT" in str(e).upper():
                        # Malformed HTML from dynamic content: fall back to plain text instead of failing
                        msg = await self._send_with_flood_guard(
                            lambda c=chunk, rt=r_to: client.send_message(chat_id, c, reply_to=rt, parse_mode=None)
                        )
                    else:
                        raise
                if msg:
                    sent_ids.append(msg.id)
                self._mark_sent(chat_id, msg.id if msg else None)
                if idx + 1 < len(parts):
                    await asyncio.sleep(random.uniform(0.35, 0.9))
        return sent_ids

    async def send_file_safe(
        self,
        client: TelegramClient,
        chat_id: int,
        file_obj,
        *,
        caption: Optional[str] = None,
        reply_to: Optional[int] = None,
        voice_note: bool = False,
        action: str = "photo",
    ) -> Optional[int]:
        if caption and len(caption) > 1024:
            caption = caption[:1020] + "…"

        def _factory(rt: Optional[int]):
            async def _do():
                # A BytesIO consumed by a failed attempt must be rewound before a retry
                if isinstance(file_obj, io.IOBase):
                    try:
                        file_obj.seek(0)
                    except Exception:
                        pass
                return await client.send_file(
                    chat_id, file_obj, caption=caption, reply_to=rt, voice_note=voice_note,
                )
            return _do

        async with self._lock:
            await self._wait_rate_limit(chat_id)
            try:
                async with client.action(chat_id, action):
                    await asyncio.sleep(random.uniform(0.5, 1.1))
            except Exception:
                pass
            try:
                msg = await self._send_with_flood_guard(_factory(reply_to))
            except RPCError as e:
                if reply_to and _is_reply_error(e):
                    msg = await self._send_with_flood_guard(_factory(None))
                else:
                    raise
            self._mark_sent(chat_id, msg.id if msg else None)
            return msg.id if msg else None
