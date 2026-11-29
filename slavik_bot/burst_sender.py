from __future__ import annotations

import asyncio
import html as _html
import io
import logging
import random
import re
import time
from collections import OrderedDict, deque
from typing import Optional

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from telethon.extensions import html as tl_html
from telethon.tl.functions.messages import SendMessageRequest
from telethon.tl.types import InputReplyToMessage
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


_QUOTE_TAG_RE = re.compile(
    r"^\s*\[(?:quote|цитата)(?:\s+#?(\d+))?\s*:\s*([^\n\]]{2,260})\]\s*",
    re.I,
)
_QUOTE_TAG_ANY_RE = re.compile(
    r"\[(?:quote|цитата)(?:\s+#?\d+)?\s*:\s*[^\n\]]{2,260}\]\s*",
    re.I,
)


def strip_quote_tags(text: str) -> str:
    return _QUOTE_TAG_ANY_RE.sub("", text or "").strip()


def _utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _match_quote_in_source(query: str, source: str) -> tuple[str, Optional[int]]:
    """Locate exact substring & UTF-16 offset in source message so Telegram highlights the real quote."""
    q = (query or "").strip().strip("«»\"\x27`")
    if not q:
        return "", None
    if not source:
        return q[:200], None
    idx = source.find(q)
    if idx < 0:
        idx = source.lower().find(q.lower())
    if idx >= 0:
        exact = source[idx : idx + len(q)]
        return exact[:200], _utf16_len(source[:idx])
    # Fuzzy word-boundary match (handles minor punctuation/spacing differences from LLM)
    words = [w for w in re.findall(r"[\wёЁ]+", q) if w]
    if len(words) >= 2:
        pat = r"[^\wёЁ]{1,6}".join(re.escape(w) for w in words[:12])
        m = re.search(pat, source, flags=re.I)
        if m:
            exact = source[m.start() : m.end()]
            return exact[:200], _utf16_len(source[: m.start()])
    return q[:200], None


def parse_chunk_quote(
    chunk: str,
    default_reply_to: Optional[int],
    quote_lookup: Optional[dict[int, str]] = None,
) -> tuple[str, Optional[int], Optional[str], Optional[int]]:
    """Extract optional leading [quote: ...] or [quote #id: ...] from a burst chunk."""
    m = _QUOTE_TAG_RE.match(chunk or "")
    if not m:
        return chunk, None, None, None
    explicit_id = int(m.group(1)) if m.group(1) else None
    raw_q = m.group(2).strip()
    body = (chunk[m.end() :] or "").strip()
    target_id = explicit_id or default_reply_to
    if not target_id or not raw_q:
        return body, target_id, None, None
    src_txt = (quote_lookup or {}).get(int(target_id), "")
    exact_q, offset = _match_quote_in_source(raw_q, src_txt)
    return body, int(target_id), (exact_q or None), offset


def render_inline_blockquotes(text: str) -> tuple[str, Optional[str]]:
    """Convert Markdown `> quote` lines or `<blockquote>...</blockquote>` to safe Telegram HTML."""
    raw = text or ""
    if "```" in raw:
        return raw, None
    has_md_q = bool(re.search(r"(?m)^\s*>\s+\S", raw))
    has_tag_q = bool(re.search(r"<blockquote[^>]*>.*?</blockquote>", raw, flags=re.S | re.I))
    if not has_md_q and not has_tag_q:
        return raw, None

    if has_tag_q:
        # Escape everything outside <blockquote> tags, keep clean <blockquote>...</blockquote>
        parts: list[str] = []
        pos = 0
        for m in re.finditer(r"<blockquote(?:\s+expandable)?\s*>(.*?)</blockquote>", raw, flags=re.S | re.I):
            parts.append(_html.escape(raw[pos : m.start()], quote=False))
            inner = _html.escape(m.group(1).strip(), quote=False)
            exp = " expandable" if "expandable" in m.group(0)[:30].lower() else ""
            parts.append(f"<blockquote{exp}>{inner}</blockquote>")
            pos = m.end()
        parts.append(_html.escape(raw[pos:], quote=False))
        return "".join(parts), "html"

    # Markdown `> ...` line blocks
    out_lines: list[str] = []
    q_buf: list[str] = []

    def _flush_q() -> None:
        if q_buf:
            out_lines.append("<blockquote>" + "\n".join(_html.escape(x, quote=False) for x in q_buf) + "</blockquote>")
            q_buf.clear()

    for line in raw.splitlines():
        mq = re.match(r"^\s*>\s?(.*)$", line)
        if mq and (mq.group(1).strip() or q_buf):
            q_buf.append(mq.group(1).strip())
        else:
            _flush_q()
            out_lines.append(_html.escape(line, quote=False))
    _flush_q()
    return "\n".join(out_lines), "html"


def _extract_sent_msg_id(res) -> Optional[int]:
    if res is None:
        return None
    if hasattr(res, "id") and isinstance(getattr(res, "id"), int):
        return int(res.id)
    for u in getattr(res, "updates", None) or []:
        if hasattr(u, "id") and isinstance(getattr(u, "id"), int):
            return int(u.id)
        m = getattr(u, "message", None)
        if m is not None and hasattr(m, "id"):
            return int(m.id)
    return None


def _is_reply_error(e: BaseException) -> bool:
    msg = str(e).upper()
    return "REPLY" in msg or "MSG_ID_INVALID" in msg or "TOPIC" in msg or "QUOTE" in msg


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

    async def _send_one_text(
        self,
        client: TelegramClient,
        chat_id: int,
        text: str,
        *,
        reply_to: Optional[int] = None,
        quote_text: Optional[str] = None,
        quote_offset: Optional[int] = None,
        parse_mode: Optional[str] = None,
    ) -> Optional[int]:
        if reply_to and quote_text:
            peer = await client.get_input_entity(chat_id)
            if parse_mode == "html":
                msg_plain, entities = tl_html.parse(text)
            else:
                msg_plain, entities = text, None
            reply_hdr = InputReplyToMessage(
                reply_to_msg_id=int(reply_to),
                quote_text=quote_text,
                quote_offset=quote_offset,
            )
            req = SendMessageRequest(
                peer=peer,
                message=msg_plain,
                reply_to=reply_hdr,
                entities=entities or None,
            )
            res = await self._send_with_flood_guard(lambda r=req: client(r))
            return _extract_sent_msg_id(res)
        msg = await self._send_with_flood_guard(
            lambda c=text, rt=reply_to, pm=parse_mode: client.send_message(chat_id, c, reply_to=rt, parse_mode=pm)
        )
        return msg.id if msg else None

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
        quote_lookup: Optional[dict[int, str]] = None,
    ) -> list[int]:
        parts = split_into_burst(text, burst_enabled=burst_enabled, max_burst=max_burst)
        if not parts:
            return []
        sent_ids: list[int] = []
        async with self._lock:
            for idx, raw_chunk in enumerate(parts):
                chunk, q_target, q_text, q_offset = parse_chunk_quote(
                    raw_chunk, reply_to, quote_lookup=quote_lookup
                )
                if not chunk:
                    continue
                eff_pm = parse_mode
                if eff_pm is None:
                    chunk, eff_pm = render_inline_blockquotes(chunk)
                if human_typos and burst_enabled and not eff_pm:
                    chunk = maybe_inject_human_typo(chunk)
                await self._wait_rate_limit(chat_id)
                # Natural typing delay scaled to chunk length
                typing_sec = min(3.0, max(0.7, len(chunk) * 0.025 + random.uniform(0.25, 0.75)))
                try:
                    async with client.action(chat_id, "typing"):
                        await asyncio.sleep(typing_sec)
                except Exception:
                    await asyncio.sleep(min(1.2, typing_sec))

                r_to = q_target if q_target else (reply_to if idx == 0 else None)
                mid: Optional[int] = None
                try:
                    mid = await self._send_one_text(
                        client,
                        chat_id,
                        chunk,
                        reply_to=r_to,
                        quote_text=q_text,
                        quote_offset=q_offset,
                        parse_mode=eff_pm,
                    )
                except RPCError as e:
                    if q_text and _is_reply_error(e):
                        # Quote rejected (e.g. edited/deleted target) -> fall back to plain reply or no reply
                        try:
                            mid = await self._send_one_text(
                                client, chat_id, chunk, reply_to=r_to, parse_mode=eff_pm
                            )
                        except RPCError as e2:
                            if _is_reply_error(e2):
                                mid = await self._send_one_text(client, chat_id, chunk, parse_mode=eff_pm)
                            else:
                                raise
                    elif r_to and _is_reply_error(e):
                        mid = await self._send_one_text(client, chat_id, chunk, parse_mode=eff_pm)
                    elif eff_pm and "ENTIT" in str(e).upper():
                        mid = await self._send_one_text(client, chat_id, raw_chunk, reply_to=r_to, parse_mode=None)
                    else:
                        raise
                if mid:
                    sent_ids.append(mid)
                self._mark_sent(chat_id, mid)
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
