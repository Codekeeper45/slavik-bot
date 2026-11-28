from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from collections import deque
from typing import Optional

from telethon import TelegramClient
from telethon.errors import FloodWaitError
from .typos import maybe_inject_human_typo

log = logging.getLogger("slavik.sender")


def split_into_burst(text: str, burst_enabled: bool = True, max_burst: int = 3) -> list[str]:
    """Split a Slavik response into 1..max_burst natural short Telegram messages."""
    raw = (text or "").strip()
    if not raw:
        return []
    # Never split if it contains fenced code blocks or long structured reports
    if not burst_enabled or "```" in raw or len(raw) > 900:
        return [raw]

    if "||" in raw:
        parts = [p.strip() for p in raw.split("||") if p.strip()]
    else:
        # Keep short/medium replies as single msg unless naturally 2-3 short paragraphs
        paras = [p.strip() for p in re.split(r"\n{2,}", raw) if p.strip()]
        if 2 <= len(paras) <= max_burst and all(len(p) <= 180 for p in paras):
            parts = paras
        else:
            parts = [raw]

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
            wait = min(int(e.seconds) + 2, 120)
            self._flood_until = time.monotonic() + wait
            log.warning("Telegram FloodWaitError %ss -> backing off %ss", e.seconds, wait)
            await asyncio.sleep(wait)
            return await coro_factory()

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
                msg = await self._send_with_flood_guard(
                    lambda c=chunk, rt=r_to: client.send_message(
                        chat_id, c, reply_to=rt, parse_mode=parse_mode
                    )
                )
                if msg:
                    sent_ids.append(msg.id)
                now = time.monotonic()
                self._recent_ts.append(now)
                self._last_chat_id = chat_id
                self._last_send_ts = now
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
        async with self._lock:
            await self._wait_rate_limit(chat_id)
            try:
                async with client.action(chat_id, action):
                    await asyncio.sleep(random.uniform(0.5, 1.1))
            except Exception:
                pass
            msg = await self._send_with_flood_guard(
                lambda: client.send_file(
                    chat_id,
                    file_obj,
                    caption=caption,
                    reply_to=reply_to,
                    voice_note=voice_note,
                )
            )
            now = time.monotonic()
            self._recent_ts.append(now)
            self._last_chat_id = chat_id
            self._last_send_ts = now
            return msg.id if msg else None
