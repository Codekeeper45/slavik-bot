from __future__ import annotations

import asyncio
import html as _html
import io
import logging
import random
import re
import time
from collections import OrderedDict, deque
from pathlib import Path
from typing import Any, Optional

from telethon import TelegramClient
from telethon.errors import FloodWaitError, RPCError
from telethon.extensions import html as tl_html
from telethon.tl.functions.messages import SendMessageRequest
from telethon.tl.types import InputReplyToMessage
from .forum_delivery import send_in_topic, topic_root
from .telemetry import emit_event
from .typos import maybe_inject_human_typo, sanitize_stray_foreign_tokens

log = logging.getLogger("slavik.sender")

TG_MAX_TEXT = 4000  # Telegram hard limit is 4096; keep headroom for entities
MAX_FLOOD_SLEEP_SEC = 120


class FloodCooldownActive(RuntimeError):
    """Raised immediately when global FloodWait cooldown exceeds MAX_FLOOD_SLEEP_SEC."""

    def __init__(self, remaining_sec: float):
        self.remaining_sec = float(remaining_sec)
        super().__init__(f"Telegram FloodWait cooldown active ({int(remaining_sec)}s remaining)")


class PartialSendError(RuntimeError):
    """Raised when a multi-chunk burst fails mid-way, carrying already-sent chunk receipts."""

    def __init__(self, receipts: list[dict], cause: BaseException):
        self.receipts = list(receipts)
        self.cause = cause
        super().__init__(f"Partial send failure after {len(self.receipts)} chunk(s): {cause}")


def _split_long(text: str, limit: int = TG_MAX_TEXT) -> list[str]:
    """Split text exceeding Telegram's message limit on clean boundaries, keeping fenced ``` blocks balanced."""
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
        head = rest[:cut].rstrip()
        tail = rest[cut:].lstrip()
        # If cut landed inside an unclosed ``` fenced block, close it on head and reopen on tail!
        if head.count("```") % 2 == 1:
            last_open = head.rfind("```")
            lang_line = head[last_open + 3 : head.find("\n", last_open)] if head.find("\n", last_open) != -1 else ""
            lang = re.sub(r"[^a-zA-Z0-9_+#.-]", "", lang_line.strip())[:24]
            head = head + "\n```"
            tail = f"```{lang}\n" + tail
        # A cut inside [expand]…[/expand] closes the fold on this message and opens it again on the next (20.12: the
        # raw tags leaked into the chat and nothing folded when a long list went out as two messages).
        if head.lower().count("[expand]") > head.lower().count("[/expand]"):
            head = head + "\n[/expand]"
            tail = "[expand]\n" + tail
        out.append(head)
        rest = tail
    if rest:
        out.append(rest)
    return out


def _split_burst_outside_code(raw: str) -> list[str]:
    """Split on `||` ONLY outside inline `code` spans (so `` `a || b` `` is never torn in half)."""
    if "||" not in raw:
        return [raw]
    parts: list[str] = []
    cur: list[str] = []
    in_tick = False
    i = 0
    n = len(raw)
    while i < n:
        ch = raw[i]
        if ch == "`":
            in_tick = not in_tick
            cur.append(ch)
            i += 1
            continue
        if not in_tick and ch == "|" and i + 1 < n and raw[i + 1] == "|":
            seg = "".join(cur).strip()
            if seg:
                parts.append(seg)
            cur = []
            i += 2
            continue
        cur.append(ch)
        i += 1
    seg = "".join(cur).strip()
    if seg:
        parts.append(seg)
    return parts or [raw]


_STRUCTURED_PARA_RE = re.compile(r"^(?:\d+[.)]\s|[-•*—–]\s|\||#{1,6}\s|\[expand\])", re.I)
_BURST_CAP_TAG_RE = re.compile(r"^\s*\[burst\s*[:=]?\s*(\d{1,2})\]\s*", re.I)
_BURST_CAP_ANY_RE = re.compile(r"\[burst\s*[:=]?\s*\d{1,2}\]\s*", re.I)
_MAX_AI_EXPLICIT_BURST = 16


def split_into_burst(
    text: str,
    burst_enabled: bool = True,
    max_burst: int = 3,
    *,
    is_dm: bool = False,
    hard_max_burst: int = 0,
) -> list[str]:
    """Split a Slavik response into 1..max_burst natural short Telegram messages.
    Supports an optional AI-controlled `[burst: N]` tag (2..16) at the start of the message when the user
    explicitly asked for a sequence of separate short messages, strictly capped by `hard_max_burst` when set."""
    raw = (text or "").strip()
    if not raw:
        return []
    ai_burst_n = 0
    m_bc = _BURST_CAP_TAG_RE.match(raw)
    if m_bc:
        try:
            ai_burst_n = max(1, min(_MAX_AI_EXPLICIT_BURST, int(m_bc.group(1))))
        except ValueError:
            ai_burst_n = 0
        raw = raw[m_bc.end():].strip()
    if not raw:
        return []

    eff_max_burst = max(1, int(max_burst or 1))
    if burst_enabled and ai_burst_n > eff_max_burst:
        eff_max_burst = min(_MAX_AI_EXPLICIT_BURST, ai_burst_n)
    if hard_max_burst and int(hard_max_burst) > 0:
        eff_max_burst = min(eff_max_burst, int(hard_max_burst))

    raw_len_cap = 1100 if is_dm else 900
    if ai_burst_n > 3 and burst_enabled:
        raw_len_cap = max(raw_len_cap, eff_max_burst * 180)
    # Never split if it contains fenced code blocks, explicit [expand]/<blockquote> folds, or long structured reports
    raw_low = raw.lower()
    if not burst_enabled or "```" in raw or "[expand]" in raw_low or "<blockquote" in raw_low or len(raw) > raw_len_cap:
        # Clean stray burst separators (||) outside fenced and inline code spans
        segs = re.split(r"(```.*?```|`[^`\n]+`)", raw, flags=re.S)
        raw = "".join(
            seg if seg.startswith("`") else re.sub(r"\s*\|\|\s*", "\n\n", seg)
            for seg in segs
        )
        return _split_long(raw)

    if "||" in raw:
        parts = _split_burst_outside_code(raw)
    else:
        paras = [p.strip() for p in re.split(r"\n{2,}", raw) if p.strip()]
        para_cap = 340 if is_dm else 180
        structured_list = is_dm and any(
            _STRUCTURED_PARA_RE.match(ln.strip())
            for p in paras
            for ln in p.splitlines()
            if ln.strip()
        )
        if 2 <= len(paras) <= eff_max_burst and all(len(p) <= para_cap for p in paras) and not structured_list:
            parts = paras
        else:
            parts = [raw]

    if len(parts) > eff_max_burst:
        head = parts[: eff_max_burst - 1]
        tail = "\n".join(parts[eff_max_burst - 1 :])
        parts = head + [tail]

    # Subtle Slavik punctuation hygiene: strip stray trailing single period on casual short lines
    cleaned: list[str] = []
    for p in parts:
        if len(p) <= 160 and p.endswith(".") and not p.endswith("...") and not p.endswith(".."):
            p = p[:-1]
        cleaned.append(p)
    return [c for c in cleaned if c]


# Support [reply #12345] target-reply override (works even for media/stickers without text!)
_REPLY_TAG_RE = re.compile(
    r"^\s*\[(?:reply|reply_to|реплай|ответ)(?:\s+to)?\s*[:=]?\s*(?:(?:msg_?)?id\s*=\s*|#)?(\d+)\]\s*",
    re.I,
)
_REPLY_TAG_ANY_RE = re.compile(
    r"\[(?:reply|reply_to|реплай|ответ)(?:\s+to)?\s*[:=]?\s*(?:(?:msg_?)?id\s*=\s*|#)?\d+\]\s*",
    re.I,
)
# Support nested brackets, ':' or '=', typo 'qoute', optional '#id' / 'msg_id=id', AND bare 'quote = ...' line!
_QUOTE_INNER_PAT = r"(?:[^\[\]\n]|\[[^\[\]\n]{0,60}\]){2,260}"
_QUOTE_TAG_RE = re.compile(
    rf"^\s*\[(?:quote|qoute|цитата)(?:\s+(?:(?:msg_?)?id\s*=\s*|#)?(\d+))?\s*[:=]\s*({_QUOTE_INNER_PAT})\]\s*",
    re.I,
)
_QUOTE_BARE_LINE_RE = re.compile(
    r'^\s*(?:quote|qoute)\s*=\s*(?:(?:#?(\d+)\s*[:,-]\s*)?["«]?([^"\n»]{2,260})["»]?)\s*(?:\n+|$)',
    re.I,
)
_QUOTE_TAG_ANY_RE = re.compile(
    rf"\[(?:quote|qoute|цитата)(?:\s+(?:(?:msg_?)?id\s*=\s*|#)?\d+)?\s*[:=]\s*(?:[^\[\]]|\[[^\[\]]{{0,60}}\]){{0,320}}\]\s*",
    re.I | re.S,
)
_QUOTE_RESIDUAL_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:\[(?:quote|qoute|цитата|reply|reply_to|реплай)\b[^\]]*|(?:quote|qoute)\s*=\s*[^\n]*)$\n?",
)
_MEDIA_PREFIX_IN_QUOTE_RE = re.compile(
    r"^(?:\[(?:гифка|фото|стикер|видео|кружок|голосовое|аудио|файл|переслано[^\]]*)\]\s*)+",
    re.I,
)


def strip_quote_tags(text: str) -> str:
    """Strip internal quote/reply/burst directive tags outside fenced and inline code spans."""
    raw = text or ""
    if not raw:
        return ""
    segs = re.split(r"(```.*?```|`[^`\n]+`)", raw, flags=re.S)
    out: list[str] = []
    for seg in segs:
        if seg.startswith("`"):
            out.append(seg)
            continue
        s = _BURST_CAP_ANY_RE.sub("", seg)
        s = _REPLY_TAG_ANY_RE.sub("", s)
        s = _QUOTE_TAG_ANY_RE.sub("", s)
        s = _QUOTE_RESIDUAL_LINE_RE.sub("", s)
        out.append(s)
    return "".join(out).strip()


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
    """Extract optional leading [reply #id] and/or [quote: ...], [quote = ...], [qoute: ...] or bare 'quote = ...' line,
    and strip ANY malformed/residual tag syntax so raw tags NEVER leak into chat."""
    s = chunk or ""
    reply_override: Optional[int] = None
    mr = _REPLY_TAG_RE.match(s)
    if mr:
        reply_override = int(mr.group(1))
        s = s[mr.end() :]
    m = _QUOTE_TAG_RE.match(s) or _QUOTE_BARE_LINE_RE.match(s)
    if not m:
        cleaned_only = strip_quote_tags(s)
        return cleaned_only, reply_override, None, None
    explicit_id = int(m.group(1)) if m.group(1) else None
    raw_q = _MEDIA_PREFIX_IN_QUOTE_RE.sub("", (m.group(2) or "").strip()).strip().strip('"\'«»')
    body = strip_quote_tags((s[m.end() :] or "").lstrip("]").strip())
    target_id = explicit_id or reply_override or default_reply_to
    if not target_id or not raw_q:
        return body, target_id, None, None
    src_txt = (quote_lookup or {}).get(int(target_id), "")
    exact_q, offset = _match_quote_in_source(raw_q, src_txt)
    return body, int(target_id), (exact_q or None), offset


_MD_LINK_RE = re.compile(r"\[([^\]\n]{1,200})\]\(((?:https?|tg)://[^\s)]+)\)")
_MD_MSG_LINK_RE = re.compile(r"\[([^\]\n]{1,180})\]\((?:#(?:msg[_:]?)?|msg[_:]|tg://msg/)(\d{1,12})\)")
_BARE_MSG_ID_RE = re.compile(r"(?<![A-Za-zА-Яа-яЁё0-9_/&])#(\d{3,10})(?![A-Za-z0-9_])")
_BARE_URL_RE = re.compile(r'(?<!["=])((?:https?|tg)://[^\s<>")\[\]]+)')
_TG_URL_RE = re.compile(
    r"(?:https?://(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s<>\"')]+|tg://[^\s<>\"')]+)",
    re.I,
)
_TG_SCHEMELESS_URL_RE = re.compile(
    r"(?<![A-Za-z0-9_@./-])(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s<>\"')]+",
    re.I,
)
_TG_MSG_URL_ID_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:c/\d+|[A-Za-z0-9_]{4,64})/(\d+)(?:\?[^\s<>\"')]*)?$",
    re.I,
)
_TG_CHAT_MSG_URL_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:c/(\d+)|([A-Za-z0-9_]{4,64}))/(\d+)(?:\?[^\s<>\"')]*)?$",
    re.I,
)


def _match_current_chat_tg_msg_url(
    raw_url: str, chat_id: Optional[int], chat_username: str = ""
) -> Optional[int]:
    """If `raw_url` is a Telegram message link pointing to THIS chat, return its integer msg_id; else None."""
    cleaned_u = (raw_url or "").strip().rstrip(".,;:!?)>]»\"'")
    m = _TG_CHAT_MSG_URL_RE.match(cleaned_u)
    if not m:
        return None
    url_cid, url_uname, mid_s = m.group(1), m.group(2), m.group(3)
    try:
        mid = int(mid_s)
    except (TypeError, ValueError):
        return None
    if mid <= 0:
        return None
    if url_cid and chat_id is not None:
        s_cid = str(int(chat_id))
        if s_cid.startswith("-100") and s_cid[4:] == url_cid:
            return mid
    if url_uname and chat_username:
        if url_uname.lower() == chat_username.strip().lstrip("@").lower():
            return mid
    return None


def extract_candidate_msg_ids(
    text: str, chat_id: Optional[int] = None, chat_username: str = ""
) -> set[int]:
    """Extract all candidate Telegram msg_ids referenced in `text` (outside code spans) for THIS chat."""
    raw = text or ""
    if not raw.strip():
        return set()
    work = strip_quote_tags(raw)
    work = re.sub(r"```.*?```", " ", work, flags=re.S)
    work = re.sub(r"`[^`\n]+`", " ", work)
    out: set[int] = set()
    for m in _MD_LINK_RE.finditer(work):
        cur_mid = _match_current_chat_tg_msg_url(m.group(2), chat_id, chat_username)
        if cur_mid:
            out.add(cur_mid)
    work_no_md_links = _MD_LINK_RE.sub(" ", work)
    for m in _MD_MSG_LINK_RE.finditer(work_no_md_links):
        try:
            mid = int(m.group(2))
            if mid > 0:
                out.add(mid)
        except (TypeError, ValueError):
            pass
    work_no_msg_links = _MD_MSG_LINK_RE.sub(" ", work_no_md_links)
    for m in _BARE_URL_RE.finditer(work_no_msg_links):
        cur_mid = _match_current_chat_tg_msg_url(m.group(1), chat_id, chat_username)
        if cur_mid:
            out.add(cur_mid)
    work_no_urls = _BARE_URL_RE.sub(" ", work_no_msg_links)
    for m in _TG_SCHEMELESS_URL_RE.finditer(work_no_urls):
        cur_mid = _match_current_chat_tg_msg_url(m.group(0), chat_id, chat_username)
        if cur_mid:
            out.add(cur_mid)
    work_no_urls = _TG_SCHEMELESS_URL_RE.sub(" ", work_no_urls)
    for m in _BARE_MSG_ID_RE.finditer(work_no_urls):
        try:
            mid = int(m.group(1))
            if mid > 0:
                out.add(mid)
        except (TypeError, ValueError):
            pass
    return out
_HTML_TG_ANCHOR_RE = re.compile(
    r'<a\s+href="(?:https?://(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/[^"]+|tg://[^"]+)"[^>]*>(.*?)</a>',
    re.I | re.S,
)
_MD_BOLD_STAR_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_MD_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_MD_ITALIC_STAR_RE = re.compile(r"(?<![\w\*])\*(?=\S)([^\*\n]+?)(?<=\S)\*(?![\w\*])")
_MD_HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.+?)\s*#*\s*$")
_MD_HR_RE = re.compile(r"^\s*([-\*_])\1{2,}\s*$")
_MD_BULLET_RE = re.compile(r"^(\s*)[\*\-]\s+(.+)$")


def build_tg_msg_url(chat_id: Optional[int], msg_id: int, chat_username: str = "", thread_id: int = 0) -> str:
    """Build a native clickable Telegram message deep-link for public (@username) or private supergroups (-100...),
    including forum topic path segment when `thread_id > 0` so links open directly inside the right topic."""
    try:
        mid = int(msg_id)
    except (TypeError, ValueError):
        return ""
    if mid <= 0:
        return ""
    try:
        tid = int(thread_id or 0)
    except (TypeError, ValueError):
        tid = 0
    uname = (chat_username or "").strip().lstrip("@")
    if uname and re.match(r"^[A-Za-z0-9_]{4,64}$", uname):
        if tid > 0 and tid != mid:
            return f"https://t.me/{uname}/{tid}/{mid}"
        return f"https://t.me/{uname}/{mid}"
    if chat_id is not None:
        s = str(int(chat_id))
        if s.startswith("-100") and len(s) > 4:
            if tid > 0 and tid != mid:
                return f"https://t.me/c/{s[4:]}/{tid}/{mid}"
            return f"https://t.me/c/{s[4:]}/{mid}"
    return ""


def _wrap_expandable_html(rendered: str, *, min_chars: int = 520, min_lines: int = 8) -> str:
    """Auto-collapse long rendered HTML replies into a native Telegram <blockquote expandable>
    while preserving an optional short lead-in line outside the collapsed quote."""
    if not rendered or "<blockquote" in rendered.lower() and "expandable" in rendered.lower():
        return rendered
    plain = strip_html_tags(rendered)
    non_empty = [ln for ln in plain.splitlines() if ln.strip()]
    if len(plain) < min_chars and len(non_empty) < min_lines:
        return rendered

    # Telegram forbids nested <blockquote> inside <blockquote expandable>
    def _flatten_inner_bq(s: str) -> str:
        return re.sub(
            r"<blockquote(?:\s+expandable)?\s*>(.*?)</blockquote>",
            lambda m: f"<i>«{m.group(1).strip()}»</i>",
            s,
            flags=re.S | re.I,
        )

    lines = rendered.splitlines()
    lead = ""
    body_lines = lines
    # Keep a crisp intro paragraph (1-2 lines before a blank line, or 1st line) outside the collapsed block
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is not None and first_idx + 1 < len(lines):
        blank_idx = next((i for i in range(first_idx + 1, min(len(lines), first_idx + 4)) if not lines[i].strip()), None)
        cand_end = blank_idx if blank_idx is not None else (first_idx + 1)
        cand_lead = "\n".join(lines[first_idx:cand_end]).strip()
        cand_plain = strip_html_tags(cand_lead).strip()
        if (
            10 <= len(cand_plain) <= 240
            and "<pre" not in cand_lead.lower()
            and "<blockquote" not in cand_lead.lower()
        ):
            rest = "\n".join(lines[cand_end:]).strip()
            if len(strip_html_tags(rest)) >= 200:
                lead = cand_lead
                body_lines = lines[cand_end:]

    body_html = _flatten_inner_bq("\n".join(body_lines).strip())
    if not body_html:
        return rendered
    if lead:
        return f"{lead}\n<blockquote expandable>{body_html}</blockquote>"
    return f"<blockquote expandable>{body_html}</blockquote>"


def _format_inline_md(escaped_line: str) -> str:
    """Convert inline Markdown inside already HTML-escaped text (links/URLs/code already stashed; preserves __init__ and 3*x)."""
    s = escaped_line
    # Bold **...** (intentionally do NOT touch __dunder__ so Python __init__/__main__ stay intact!)
    s = _MD_BOLD_STAR_RE.sub(r"<b>\1</b>", s)
    # Strike ~~...~~
    s = _MD_STRIKE_RE.sub(r"<s>\1</s>", s)
    # Italic *...* (safe against 3*x math!)
    s = _MD_ITALIC_STAR_RE.sub(r"<i>\1</i>", s)
    # Strip any leftover unclosed orphan ** so raw double-stars never leak to Telegram
    s = s.replace("**", "")
    return s


_TG_USER_MENTION_URL_RE = re.compile(r"^tg://user\?id=\d{3,16}$", re.I)
_HTML_TG_USER_MENTION_RE = re.compile(r'<a\s+href="tg://user\?id=\d{3,16}"[^>]*>.*?</a>', re.I | re.S)


def _sanitize_tg_links_html(rendered: str) -> str:
    """Strip any t.me / telegram.me / telegram.dog / tg:// anchors, bare URLs, or scheme-less t.me/...
    for strict chats (e.g. Iris anti-link), while preserving native `<a href="tg://user?id=...">` user mentions
    (Telegram compiles those into MessageEntityMentionName, never a URL entity)."""
    if not rendered:
        return rendered
    kept_mentions: list[tuple[str, str]] = []

    def _keep_mention(m: re.Match) -> str:
        key = f"\x00TGMNT{len(kept_mentions)}\x00"
        kept_mentions.append((key, m.group(0)))
        return key

    out = _HTML_TG_USER_MENTION_RE.sub(_keep_mention, rendered)
    out = _HTML_TG_ANCHOR_RE.sub(r"\1", out)

    def _repl_bare(m: re.Match) -> str:
        u = m.group(0)
        mm = _TG_MSG_URL_ID_RE.match(u)
        if mm:
            return f"#{mm.group(1)}"
        return "[TG-ссылка скрыта]"

    out = _TG_URL_RE.sub(_repl_bare, out)
    out = _TG_SCHEMELESS_URL_RE.sub(_repl_bare, out)
    for key, val in kept_mentions:
        out = out.replace(key, val)
    return out


def render_telegram_html(
    text: str,
    *,
    chat_id: Optional[int] = None,
    chat_username: str = "",
    thread_id: int = 0,
    msg_thread_map: Optional[dict[int, int]] = None,
    auto_collapse: bool = False,
    collapse_min_chars: int = 520,
    collapse_min_lines: int = 8,
    allow_tg_links: bool = True,
    valid_msg_ids: Optional[set[int]] = None,
) -> tuple[str, Optional[str]]:
    """Convert Markdown (headers, **bold**, *italic*, ~~strike~~, `code`, ```code```, > quotes, lists,
    [label](url), [label](#msg_id), bare #msg_id chat links, [expand]...[/expand], and auto-collapsed long replies)
    into clean native Telegram HTML with ZERO raw ** / ### leaks, ZERO double-escaped &amp;amp; URLs,
    ZERO broken __init__ identifiers, and ZERO nested <b> or nested <blockquote> tags."""
    raw = text or ""
    if not raw.strip():
        return raw, None

    def _target_thread_id(mid: int) -> int:
        """Resolve topic ID for a specific cited #msg_id.
        When `msg_thread_map` is supplied, strictly use that target message's own topic ID (or 0 if unknown)
        so cross-topic links NEVER receive the current reply's foreign `thread_id`."""
        if msg_thread_map is not None:
            return int(msg_thread_map.get(int(mid), 0) or 0)
        return int(thread_id or 0)

    placeholders: list[tuple[str, str]] = []

    def _stash(html_snippet: str) -> str:
        key = f"\x00TGPH{len(placeholders)}\x00"
        placeholders.append((key, html_snippet))
        return key

    work = raw

    # 0. Defense-in-depth: strip any residual malformed quote tags ('quote = ...', '[quote: ...]') before HTML rendering
    work = strip_quote_tags(work)

    # 1. Protect fenced code blocks (triple backticks) FIRST so links/#ids inside code are untouched
    def _stash_fence(m: re.Match) -> str:
        lang = re.sub(r"[^a-zA-Z0-9_+#.-]", "", (m.group(1) or "").strip())[:24]
        code_esc = _html.escape(m.group(2).strip("\n"), quote=False)
        if lang:
            return _stash(f'<pre><code class="language-{lang}">{code_esc}</code></pre>')
        return _stash(f"<pre>{code_esc}</pre>")

    work = re.sub(r"```([a-zA-Z0-9_+#.-]*)\n(.*?)```", _stash_fence, work, flags=re.S)
    work = re.sub(r"```([^`\n]+)```", lambda m: _stash(f"<code>{_html.escape(m.group(1).strip(), quote=False)}</code>"), work)

    # 2. Protect inline `code`
    work = re.sub(r"`([^`\n]+)`", lambda m: _stash(f"<code>{_html.escape(m.group(1), quote=False)}</code>"), work)

    # 3. Protect Markdown links [label](https://...) BEFORE general escape & inline regexes
    def _stash_md_link(m: re.Match) -> str:
        lbl = _format_inline_md(_html.escape(m.group(1), quote=False))
        raw_url = m.group(2)
        if valid_msg_ids is not None:
            cur_mid = _match_current_chat_tg_msg_url(raw_url, chat_id, chat_username)
            if cur_mid is not None and cur_mid not in valid_msg_ids:
                return _stash(lbl)
        if _TG_USER_MENTION_URL_RE.match(raw_url.strip()):
            href = _html.escape(raw_url.strip(), quote=True)
            return _stash(f'<a href="{href}">{lbl}</a>')
        if not allow_tg_links and _TG_URL_RE.match(raw_url):
            mm = _TG_MSG_URL_ID_RE.match(raw_url)
            if mm and f"#{mm.group(1)}" not in lbl:
                return _stash(f"{lbl} (<code>#{mm.group(1)}</code>)")
            return _stash(lbl)
        href = _html.escape(raw_url, quote=True)
        return _stash(f'<a href="{href}">{lbl}</a>')

    work = _MD_LINK_RE.sub(_stash_md_link, work)

    # 3b. Convert message-reference links [label](#12345) / [label](msg:12345) into clickable Telegram URLs!
    def _stash_msg_link(m: re.Match) -> str:
        lbl = _format_inline_md(_html.escape(m.group(1), quote=False))
        mid = int(m.group(2))
        if valid_msg_ids is not None and mid not in valid_msg_ids:
            return _stash(lbl)
        if not allow_tg_links:
            if f"#{mid}" in lbl:
                return _stash(lbl)
            return _stash(f"{lbl} (<code>#{mid}</code>)")
        url = build_tg_msg_url(chat_id, mid, chat_username, thread_id=_target_thread_id(mid))
        if url:
            return _stash(f'<a href="{_html.escape(url, quote=True)}">{lbl}</a>')
        return _stash(f"{lbl} (#{mid})")

    work = _MD_MSG_LINK_RE.sub(_stash_msg_link, work)

    # 3c. Native Telegram user mentions [Name](tg://user?id=123456) — works even for users without @username!
    def _stash_user_mention(m: re.Match) -> str:
        lbl = _format_inline_md(_html.escape(m.group(1), quote=False))
        uid = m.group(2)
        return _stash(f'<a href="tg://user?id={uid}">{lbl}</a>')

    work = re.sub(r"\[([^\[\]\n]{1,64})\]\(\s*tg://user\?id=(\d{3,16})\s*\)", _stash_user_mention, work)

    # 4. Protect bare URLs so * / _ / ~ / #anchors inside URLs are never mangled!
    def _stash_bare_url(m: re.Match) -> str:
        u = m.group(1)
        if valid_msg_ids is not None:
            cur_mid = _match_current_chat_tg_msg_url(u, chat_id, chat_username)
            if cur_mid is not None and cur_mid not in valid_msg_ids:
                u_core = u.rstrip(".,;:!?)>]»\"'")
                trail = u[len(u_core):]
                return _stash(f"(#{cur_mid}){_html.escape(trail, quote=False)}")
        if not allow_tg_links and _TG_URL_RE.match(u):
            mm = _TG_MSG_URL_ID_RE.match(u)
            if mm:
                return _stash(f"<code>#{mm.group(1)}</code>")
            return _stash("[TG-ссылка скрыта]")
        return _stash(_html.escape(u, quote=False))

    work = _BARE_URL_RE.sub(_stash_bare_url, work)

    if valid_msg_ids is not None and (chat_id is not None or chat_username):
        def _stash_schemeless_tg(m: re.Match) -> str:
            u = m.group(0)
            cur_mid = _match_current_chat_tg_msg_url(u, chat_id, chat_username)
            if cur_mid is not None and cur_mid not in valid_msg_ids:
                u_core = u.rstrip(".,;:!?)>]»\"'")
                trail = u[len(u_core):]
                return _stash(f"(#{cur_mid}){_html.escape(trail, quote=False)}")
            return u
        work = _TG_SCHEMELESS_URL_RE.sub(_stash_schemeless_tg, work)

    # 4b. Auto-link bare #msg_id references (e.g. #691906, #733025) into clickable Telegram chat message URLs!
    if allow_tg_links and (chat_id is not None or chat_username):
        def _stash_bare_mid(m: re.Match) -> str:
            mid = int(m.group(1))
            if valid_msg_ids is not None and mid not in valid_msg_ids:
                return m.group(0)
            url = build_tg_msg_url(chat_id, mid, chat_username, thread_id=_target_thread_id(mid))
            if url:
                return _stash(f'<a href="{_html.escape(url, quote=True)}">#{mid}</a>')
            return m.group(0)
        work = _BARE_MSG_ID_RE.sub(_stash_bare_mid, work)

    def _render_md_block(block_txt: str, *, allow_nested_bq: bool) -> str:
        b_out: list[str] = []
        bq_buf: list[str] = []

        def _flush_bq_buf() -> None:
            if bq_buf:
                inner_q = "\n".join(_format_inline_md(_html.escape(x, quote=False)) for x in bq_buf)
                if allow_nested_bq:
                    b_out.append(f"<blockquote>{inner_q}</blockquote>")
                else:
                    b_out.append(f"<i>«{inner_q}»</i>")
                bq_buf.clear()

        for ln in block_txt.splitlines():
            mq_i = re.match(r"^\s*>\s?(.*)$", ln)
            if mq_i and (mq_i.group(1).strip() or bq_buf):
                bq_buf.append(mq_i.group(1).strip())
                continue
            _flush_bq_buf()

            if _MD_HR_RE.match(ln):
                b_out.append("———")
                continue

            mh_i = _MD_HEADING_RE.match(ln)
            if mh_i:
                h_txt = _format_inline_md(_html.escape(mh_i.group(1).strip(), quote=False))
                h_txt = h_txt.replace("<b>", "").replace("</b>", "")
                b_out.append(f"<b>{h_txt}</b>")
                continue

            mb_i = _MD_BULLET_RE.match(ln)
            if mb_i:
                ind_i = mb_i.group(1)
                it_txt = _format_inline_md(_html.escape(mb_i.group(2).strip(), quote=False))
                b_out.append(f"{ind_i}• {it_txt}")
                continue

            b_out.append(_format_inline_md(_html.escape(ln, quote=False)))

        _flush_bq_buf()
        return "\n".join(b_out)

    # 5. Preserve explicit <blockquote>...</blockquote> and [expand]...[/expand] AFTER links/code are stashed
    # so links, bullets, headings & code inside blockquotes render cleanly without nested <blockquote>!
    def _stash_bq(m: re.Match) -> str:
        exp = " expandable" if "expandable" in m.group(0)[:30].lower() else ""
        inner_html = _render_md_block(m.group(1).strip(), allow_nested_bq=False)
        return _stash(f"<blockquote{exp}>{inner_html}</blockquote>")

    work = re.sub(r"<blockquote(?:\s+expandable)?\s*>(.*?)</blockquote>", _stash_bq, work, flags=re.S | re.I)
    work = re.sub(
        r"\[expand\](.*?)\[/expand\]",
        lambda m: _stash(f"<blockquote expandable>{_render_md_block(m.group(1).strip(), allow_nested_bq=False)}</blockquote>"),
        work,
        flags=re.S | re.I,
    )

    # 6. Line-by-line processing for outer body: blockquotes (> ...), headings (### ...), bullets (* / - ...), hr (---)
    rendered = _render_md_block(work, allow_nested_bq=True)

    # 7. Restore stashed HTML blocks (in reverse order in case nested — e.g. <a> inside <blockquote>)
    for key, val in reversed(placeholders):
        rendered = rendered.replace(key, val)

    # 7b. Defense-in-depth anti-Iris sanitization over final rendered text (catches scheme-less t.me/... & link labels!)
    if not allow_tg_links:
        rendered = _sanitize_tg_links_html(rendered)

    # 8. Optional auto-collapse for long replies into Telegram expandable blockquote
    if auto_collapse:
        rendered = _wrap_expandable_html(rendered, min_chars=collapse_min_chars, min_lines=collapse_min_lines)

    has_tags = bool(re.search(r"</?(?:b|i|s|u|code|pre|a|blockquote)\b", rendered))
    if not has_tags:
        return _html.unescape(rendered), None
    return rendered, "html"


# Backwards-compatible alias
render_inline_blockquotes = render_telegram_html


def strip_html_tags(text: str) -> str:
    return _html.unescape(re.sub(r"<[^>]+>", "", text or "")).strip()


_A_HREF_RE = re.compile(
    r'<a\s+[^>]*?href\s*=\s*(?:"([^"]+)"|\'([^\']+)\')[^>]*>(.*?)</a>',
    flags=re.IGNORECASE | re.DOTALL,
)


def strip_html_keep_links(text: str) -> str:
    """Strip Telegram HTML formatting for history storage while preserving clickable <a href> URLs as [label](url)."""
    if not text:
        return ""

    def _repl(m: re.Match) -> str:
        url = _html.unescape((m.group(1) or m.group(2) or "").strip())
        inner = _html.unescape(re.sub(r"<[^>]+>", "", m.group(3) or "")).strip()
        if not url or not re.match(r"^(?:https?://|tg://)", url, re.IGNORECASE):
            return inner
        if not inner:
            return url
        if url in inner:
            return inner
        return f"[{inner}]({url})"

    expanded = _A_HREF_RE.sub(_repl, text)
    return _html.unescape(re.sub(r"<[^>]+>", "", expanded)).strip()


def extract_text_with_entity_urls(message: Any, raw_text: Optional[str] = None) -> str:
    """Extract Telegram message text preserving hidden clickable MessageEntityTextUrl links as [label](url)."""
    txt = str(getattr(message, "raw_text", "") or "") if raw_text is None else str(raw_text or "")
    entities = getattr(message, "entities", None) or ()
    if not txt or not entities:
        return txt
    spans: list[tuple[int, int, str]] = []
    for ent in entities:
        url = str(getattr(ent, "url", "") or "").strip()
        if not url or not re.match(r"^(?:https?://|tg://)", url, re.IGNORECASE):
            continue
        off = getattr(ent, "offset", None)
        if not isinstance(off, int):
            continue
        length = int(getattr(ent, "length", 0) or 0)
        if off >= 0 and length > 0:
            spans.append((off, off + length, url))
    if not spans:
        return txt
    try:
        u16 = txt.encode("utf-16-le")
    except Exception:
        return txt
    total_units = len(u16) // 2
    spans.sort(key=lambda x: (x[0], -x[1]))
    out_parts: list[str] = []
    cursor = 0
    for start, end, url in spans:
        if start < cursor or start >= total_units:
            continue
        end = min(end, total_units)
        if end <= start:
            continue
        if start > cursor:
            out_parts.append(u16[cursor * 2 : start * 2].decode("utf-16-le", errors="replace"))
        label = u16[start * 2 : end * 2].decode("utf-16-le", errors="replace")
        if url in label or not label.strip():
            out_parts.append(label or url)
        else:
            out_parts.append(f"[{label}]({url})")
        cursor = end
    if cursor < total_units:
        out_parts.append(u16[cursor * 2 :].decode("utf-16-le", errors="replace"))
    return "".join(out_parts)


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
        min_cross_chat_gap_sec: float = 1.5,
    ):
        self.max_msgs_per_min = max_msgs_per_min
        self.min_cross_chat_gap_sec = min_cross_chat_gap_sec
        self._lock = asyncio.Lock()
        self._chat_locks: dict[int, asyncio.Lock] = {}
        self._recent_ts: deque[float] = deque()
        self._last_chat_id: Optional[int] = None
        self._last_send_ts: float = 0.0
        self._flood_until: float = 0.0
        # Bounded registry of our own outgoing message ids (reaction attribution, deletion awareness)
        self._own_msgs: "OrderedDict[tuple[int, int], float]" = OrderedDict()
        # Operator-authenticated virtual DM inbox sink (strictly empty in normal production)
        self._virtual_dm_inbox: dict[int, list[dict[str, Any]]] = {}
        self._virtual_msg_seq: int = 800_000_000
        self._sim_capture_chat_id: int = 0
        self._sim_capture_out: list[dict[str, Any]] = []

    def _chat_lock(self, chat_id: int) -> asyncio.Lock:
        cid = int(chat_id)
        lk = self._chat_locks.get(cid)
        if lk is None:
            if len(self._chat_locks) > 256:
                # Prune unlocked idle locks
                for k in [k for k, v in self._chat_locks.items() if not v.locked()][:128]:
                    self._chat_locks.pop(k, None)
            lk = asyncio.Lock()
            self._chat_locks[cid] = lk
        return lk

    # ---- own-message registry ----
    def _remember_own(self, chat_id: int, msg_id: Optional[int]) -> None:
        if not msg_id:
            return
        self._own_msgs[(int(chat_id), int(msg_id))] = time.time()
        while len(self._own_msgs) > 5000:
            self._own_msgs.popitem(last=False)

    def remember_own_message(self, chat_id: int, msg_id: Optional[int]) -> None:
        self._remember_own(chat_id, msg_id)

    def is_own_message(self, chat_id: int, msg_id: int) -> bool:
        return (int(chat_id), int(msg_id)) in self._own_msgs

    async def _wait_rate_limit(self, chat_id: int, weight: int = 1) -> None:
        now = time.monotonic()
        if self._flood_until > now:
            wait = self._flood_until - now
            if wait > MAX_FLOOD_SLEEP_SEC:
                emit_event(
                    "flood_wait",
                    chat_id=chat_id,
                    ok=False,
                    data={"action": "rejected_cooldown", "remaining_sec": round(wait, 1)},
                )
                raise FloodCooldownActive(wait)
            log.warning("FloodWait cooldown active, sleeping %.1fs", wait)
            await asyncio.sleep(wait)

        now = time.monotonic()
        # Cross-chat spacing: NEVER blast multiple chats simultaneously!
        if self._last_chat_id is not None and self._last_chat_id != chat_id:
            elapsed = now - self._last_send_ts
            if elapsed < self.min_cross_chat_gap_sec:
                await asyncio.sleep(self.min_cross_chat_gap_sec - elapsed + random.uniform(0.1, 0.5))

        # Global sliding 60s cap (accounting for multi-item albums via `weight`)
        need = max(1, min(int(weight or 1), self.max_msgs_per_min))
        now = time.monotonic()
        while self._recent_ts and (now - self._recent_ts[0]) > 60.0:
            self._recent_ts.popleft()
        if len(self._recent_ts) + need > self.max_msgs_per_min:
            overflow = len(self._recent_ts) + need - self.max_msgs_per_min
            ref_idx = min(len(self._recent_ts) - 1, max(0, overflow - 1))
            wait = 60.0 - (now - self._recent_ts[ref_idx]) + 0.5
            if wait > 0:
                log.info("Global rate limit hit (%d/min, need=%d), pacing %.1fs", self.max_msgs_per_min, need, wait)
                await asyncio.sleep(wait)

    async def _send_with_flood_guard(self, coro_factory, *, chat_id: int = 0):
        for attempt in range(2):
            try:
                from .project_runtime import sending_project
                runtime = sending_project.get()
                if runtime:
                    return await runtime.send(coro_factory)
                return await coro_factory()
            except FloodWaitError as e:
                secs = int(e.seconds)
                if secs > MAX_FLOOD_SLEEP_SEC or attempt == 1:
                    # Long FloodWait or consecutive FloodWait -> record cooldown and bail out cleanly
                    self._flood_until = max(self._flood_until, time.monotonic() + secs)
                    log.error("Telegram FloodWaitError %ss (attempt=%d) -> dropping message, global cooldown set", secs, attempt + 1)
                    emit_event(
                        "flood_wait",
                        chat_id=chat_id,
                        ok=False,
                        data={"seconds": secs, "attempt": attempt + 1, "action": "dropped"},
                    )
                    raise
                wait = secs + 2
                self._flood_until = max(self._flood_until, time.monotonic() + wait)
                log.warning("Telegram FloodWaitError %ss -> backing off %ss", secs, wait)
                emit_event(
                    "flood_wait",
                    chat_id=chat_id,
                    ok=False,
                    data={"seconds": secs, "wait_sec": wait, "attempt": attempt + 1, "action": "retry"},
                )
                await asyncio.sleep(wait)

    def _mark_sent(self, chat_id: int, msg_id: Optional[int], *, remember_own: bool = True) -> None:
        now = time.monotonic()
        self._recent_ts.append(now)
        self._last_chat_id = chat_id
        self._last_send_ts = now
        if remember_own:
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
        link_preview: bool = True,
        thread_id: int = 0,
    ) -> Optional[int]:
        if reply_to and quote_text:
            peer = await client.get_input_entity(chat_id)
            if parse_mode == "html":
                msg_plain, entities = tl_html.parse(text)
            else:
                msg_plain, entities = text, None
            reply_hdr = InputReplyToMessage(
                reply_to_msg_id=int(reply_to),
                top_msg_id=topic_root(thread_id, reply_to),
                quote_text=quote_text,
                quote_offset=quote_offset,
            )
            req = SendMessageRequest(
                peer=peer,
                message=msg_plain,
                reply_to=reply_hdr,
                entities=entities or None,
                no_webpage=(not link_preview),
            )
            res = await self._send_with_flood_guard(lambda r=req: client(r), chat_id=chat_id)
            return _extract_sent_msg_id(res)
        msg = await self._send_with_flood_guard(
            lambda c=text, rt=reply_to, pm=parse_mode, lp=link_preview: send_in_topic(
                client.send_message, chat_id, c, thread_id=thread_id, reply_to=rt, parse_mode=pm, link_preview=lp
            ),
            chat_id=chat_id,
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
        if parse_mode == "html" and not burst_enabled and len(strip_html_tags(text)) <= TG_MAX_TEXT:
            parts = [text.strip()] if (text or "").strip() else []
        else:
            parts = split_into_burst(
                text,
                burst_enabled=burst_enabled,
                max_burst=max_burst,
                is_dm=is_dm,
                hard_max_burst=hard_max_burst,
            )
        if not parts:
            return []
        sent_ids: list[int] = []
        receipts: list[dict] = []
        if int(chat_id) in self._virtual_dm_inbox:
            for idx, raw_chunk in enumerate(parts):
                self._virtual_msg_seq += 1
                mid = self._virtual_msg_seq
                plain_chunk = strip_html_tags(raw_chunk)
                stored_chunk = strip_html_keep_links(raw_chunk) if parse_mode == "html" else raw_chunk
                self._virtual_dm_inbox[int(chat_id)].append({
                    "msg_id": mid,
                    "ts": time.time(),
                    "text": plain_chunk,
                    "reply_to": reply_to,
                    "thread_id": int(thread_id or 0),
                })
                sent_ids.append(mid)
                receipts.append({
                    "msg_id": mid,
                    "text": plain_chunk,
                    "clean_text": stored_chunk,
                    "reply_to": reply_to,
                    "chunk_idx": idx,
                })
                self._remember_own(chat_id, mid)
            return receipts if return_receipts else sent_ids
        async with self._chat_lock(chat_id):
            for idx, raw_chunk in enumerate(parts):
                chunk, q_target, q_text, q_offset = parse_chunk_quote(
                    raw_chunk, reply_to, quote_lookup=quote_lookup
                )
                if q_target and q_target != reply_to and (msg_thread_map is not None or thread_id):
                    # An inline quote is never permission to switch forum topics.
                    if (msg_thread_map or {}).get(q_target) != int(thread_id or 0):
                        q_target, q_text, q_offset = None, "", 0
                chunk = sanitize_stray_foreign_tokens(chunk)
                if not chunk:
                    continue
                eff_pm = parse_mode
                pre_typo_chunk = chunk
                typo_injected = False
                if human_typos and burst_enabled and eff_pm is None and "```" not in chunk and "http" not in chunk and "#" not in chunk:
                    chunk = maybe_inject_human_typo(chunk)
                    typo_injected = (chunk != pre_typo_chunk)
                if eff_pm is None:
                    chunk, eff_pm = render_telegram_html(
                        chunk,
                        chat_id=chat_id,
                        chat_username=chat_username,
                        thread_id=int(thread_id or 0),
                        msg_thread_map=msg_thread_map,
                        auto_collapse=auto_collapse,
                        allow_tg_links=allow_tg_links,
                        valid_msg_ids=valid_msg_ids,
                    )
                    if typo_injected:
                        clean_html, clean_pm = render_telegram_html(
                            pre_typo_chunk,
                            chat_id=chat_id,
                            chat_username=chat_username,
                            thread_id=int(thread_id or 0),
                            msg_thread_map=msg_thread_map,
                            auto_collapse=auto_collapse,
                            allow_tg_links=allow_tg_links,
                            valid_msg_ids=valid_msg_ids,
                        )
                        clean_plain_chunk = strip_html_keep_links(clean_html) if clean_pm == "html" else clean_html
                    else:
                        clean_plain_chunk = None
                elif not allow_tg_links:
                    chunk = _sanitize_tg_links_html(chunk)
                    clean_plain_chunk = None
                else:
                    clean_plain_chunk = None
                stored_plain_chunk = (
                    clean_plain_chunk
                    if clean_plain_chunk is not None
                    else (strip_html_keep_links(chunk) if eff_pm == "html" else chunk)
                )
                # Suppress huge Telegram web-preview cards on multi-link lists, t.me message deep-links, or collapsed quotes
                disable_preview = bool(
                    re.search(r"t\.me/|<blockquote\s+expandable", chunk, re.I)
                    or len(re.findall(r'href="https?://|(?<!")https?://', chunk)) >= 2
                )
                try:
                    async with self._lock:
                        await self._wait_rate_limit(chat_id)
                except Exception as e:
                    if return_receipts and receipts:
                        raise PartialSendError(receipts, e) from e
                    raise
                # v9.6 Overlap Typing: if live typing pulse already ran >=800ms during LLM/tools, fire chunk #0 immediately!
                plain_chunk = strip_html_tags(chunk) if eff_pm == "html" else chunk
                if idx == 0 and int(already_typed_ms or 0) >= 800:
                    typing_sec = 0.0
                elif idx == 0:
                    typing_sec = min(0.65, max(0.18, len(plain_chunk) * 0.005 + random.uniform(0.08, 0.2)))
                else:
                    typing_sec = min(0.95, max(0.25, len(plain_chunk) * 0.009 + random.uniform(0.1, 0.25)))
                if typing_sec > 0.0:
                    try:
                        async with client.action(chat_id, "typing"):
                            await asyncio.sleep(typing_sec)
                    except Exception:
                        await asyncio.sleep(min(0.6, typing_sec))

                # Keep burst chunks 2..N inside the same Telegram Forum Topic!
                fallback_rt = int(thread_id) if (thread_id and int(thread_id) > 0) else None
                r_to = q_target or (reply_to if idx == 0 else None) or fallback_rt
                actual_rt = r_to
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
                        link_preview=(not disable_preview),
                        thread_id=int(thread_id or 0),
                    )
                except RPCError as e:
                    try:
                        if q_text and _is_reply_error(e):
                            # Quote rejected (e.g. edited/deleted target) -> fall back to plain reply or thread/no reply
                            try:
                                mid = await self._send_one_text(
                                    client, chat_id, chunk, thread_id=thread_id, reply_to=r_to, parse_mode=eff_pm, link_preview=(not disable_preview)
                                )
                            except RPCError as e2:
                                if not thread_id and _is_reply_error(e2):
                                    actual_rt = fallback_rt if fallback_rt != r_to else None
                                    mid = await self._send_one_text(
                                        client, chat_id, chunk, thread_id=thread_id, reply_to=actual_rt, parse_mode=eff_pm, link_preview=(not disable_preview)
                                    )
                                else:
                                    raise
                        elif r_to and not thread_id and _is_reply_error(e):
                            actual_rt = fallback_rt if fallback_rt != r_to else None
                            mid = await self._send_one_text(
                                client, chat_id, chunk, thread_id=thread_id, reply_to=actual_rt, parse_mode=eff_pm, link_preview=(not disable_preview)
                            )
                        elif eff_pm and "ENTIT" in str(e).upper():
                            mid = await self._send_one_text(
                                client, chat_id, plain_chunk, thread_id=thread_id, reply_to=r_to, parse_mode=None, link_preview=False
                            )
                        else:
                            raise
                    except Exception as e_inner:
                        if return_receipts and receipts:
                            raise PartialSendError(receipts, e_inner) from e_inner
                        raise
                except Exception as e_any:
                    if return_receipts and receipts:
                        raise PartialSendError(receipts, e_any) from e_any
                    raise
                if mid:
                    sent_ids.append(mid)
                    stored_rt = (
                        None
                        if (fallback_rt is not None and actual_rt == fallback_rt and not q_target)
                        else actual_rt
                    )
                    receipts.append({
                        "msg_id": int(mid),
                        "text": plain_chunk,
                        "clean_text": stored_plain_chunk,
                        "reply_to": stored_rt,
                        "chunk_idx": idx,
                    })
                self._mark_sent(chat_id, mid)
                if self._sim_capture_chat_id and int(chat_id) == self._sim_capture_chat_id:
                    self._sim_capture_out.append({
                        "kind": "text",
                        "msg_id": int(mid or 0),
                        "text": plain_chunk,
                        "thread_id": int(thread_id or 0),
                        "reply_to": actual_rt,
                    })
                emit_event(
                    "outbound_send",
                    chat_id=chat_id,
                    msg_id=int(mid or 0),
                    data={
                        "kind": "text",
                        "chunk": f"{idx + 1}/{len(parts)}",
                        "reply_to": actual_rt,
                        "thread_id": int(thread_id or 0),
                        "allow_tg_links": bool(allow_tg_links),
                        "preview": plain_chunk[:180],
                    },
                )
                if idx + 1 < len(parts):
                    await asyncio.sleep(random.uniform(0.15, 0.35))
        return receipts if return_receipts else sent_ids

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
        attributes: Optional[list] = None,
        allow_tg_links: bool = True,
        thread_id: int = 0,
        nosound_video: Optional[bool] = None,
        supports_streaming: bool = False,
        thumb: Optional[bytes] = None,
        video_note: bool = False,
        force_document: bool = False,
        spoiler: bool = False,
    ) -> Optional[int]:
        cap_pm: Optional[str] = None
        if caption:
            if "||" in caption:
                _segs = re.split(r"(```.*?```|`[^`\n]+`)", caption, flags=re.S)
                caption = "".join(
                    s if s.startswith("`") else re.sub(r"\s*\|\|\s*", "\n", s)
                    for s in _segs
                ).strip()
            raw_cap = caption
            if len(raw_cap) > 1024:
                raw_cap = raw_cap[:1020] + "…"
            caption, cap_pm = render_telegram_html(raw_cap, allow_tg_links=allow_tg_links)
            # Keep post-HTML caption strictly within Telegram's 1024-char limit without slicing mid-tag.
            if caption and len(caption) > 1024:
                shrink = max(180, int(len(raw_cap) * 980 / max(1, len(caption))) - 12)
                caption, cap_pm = render_telegram_html(raw_cap[:shrink].rstrip() + "…", allow_tg_links=allow_tg_links)
                if len(caption) > 1024:
                    caption = strip_html_tags(caption)[:1020].rstrip() + "…"
                    cap_pm = None

        # Sanitize single photo BytesIO uploads so Telegram never rejects oversized/WebP/extreme-aspect photos
        if (
            action == "photo"
            and not force_document
            and not voice_note
            and not video_note
            and not attributes
            and isinstance(file_obj, io.BytesIO)
        ):
            try:
                from PIL import Image as _PilImg, ImageOps as _PilOps

                cur_pos = file_obj.tell()
                file_obj.seek(0)
                raw_ph = file_obj.read()
                file_obj.seek(cur_pos)
                orig_name = str(getattr(file_obj, "name", "") or "photo.png")
                is_webp = (raw_ph[:4] == b"RIFF" and raw_ph[8:12] == b"WEBP") or orig_name.lower().endswith(".webp")
                with _PilImg.open(io.BytesIO(raw_ph)) as im_ph:
                    w_ph, h_ph = im_ph.size
                    too_big_dim = max(w_ph, h_ph) > 2560 or (w_ph + h_ph) > 4800
                    too_big_bytes = len(raw_ph) > 9_500_000
                    if is_webp or too_big_dim or too_big_bytes:
                        im_clean = _PilOps.exif_transpose(im_ph)
                        if too_big_dim:
                            im_clean.thumbnail((2560, 2560), _PilImg.Resampling.LANCZOS)
                        out_b = io.BytesIO()
                        if im_clean.mode in ("RGBA", "LA") and not too_big_bytes:
                            im_clean.save(out_b, format="PNG", optimize=True)
                            out_ext = ".png"
                        else:
                            if im_clean.mode in ("RGBA", "LA", "P"):
                                rgba_p = im_clean.convert("RGBA")
                                bg_p = _PilImg.new("RGB", rgba_p.size, (255, 255, 255))
                                bg_p.paste(rgba_p, mask=rgba_p.split()[-1])
                                rgb_p = bg_p
                            else:
                                rgb_p = im_clean.convert("RGB")
                            rgb_p.save(out_b, format="JPEG", quality=92, optimize=True)
                            out_ext = ".jpg"
                        if out_b.tell() <= 9_500_000:
                            out_b.seek(0)
                            stem = Path(orig_name).stem or "photo"
                            out_b.name = f"{stem}{out_ext}"
                            file_obj = out_b
            except Exception:
                pass

        def _factory(rt: Optional[int]):
            async def _do():
                # A BytesIO consumed by a failed attempt must be rewound before a retry
                if isinstance(file_obj, io.IOBase):
                    try:
                        file_obj.seek(0)
                    except Exception:
                        pass
                kw = dict(caption=caption, reply_to=rt, voice_note=voice_note, parse_mode=cap_pm)
                if attributes is not None:
                    kw["attributes"] = attributes
                if nosound_video is not None:
                    kw["nosound_video"] = bool(nosound_video)
                if supports_streaming:
                    kw["supports_streaming"] = True
                if thumb:
                    tb = io.BytesIO(thumb)
                    tb.name = "thumb.jpg"
                    kw["thumb"] = tb
                if video_note:
                    kw["video_note"] = True
                if force_document:
                    kw["force_document"] = True
                if spoiler:
                    kw["spoiler"] = True
                return await send_in_topic(client.send_file, chat_id, file_obj, thread_id=thread_id, **kw)
            return _do

        if int(chat_id) in self._virtual_dm_inbox:
            self._virtual_msg_seq += 1
            mid_v = self._virtual_msg_seq
            self._virtual_dm_inbox[int(chat_id)].append({
                "msg_id": mid_v,
                "ts": time.time(),
                "text": f"[file:{action}] {strip_html_keep_links(caption or '')}".strip(),
                "reply_to": reply_to,
                "thread_id": int(thread_id or 0),
            })
            self._remember_own(chat_id, mid_v)
            return mid_v
        fallback_rt = int(thread_id) if (thread_id and int(thread_id) > 0) else None
        eff_rt = int(reply_to) if (reply_to is not None and int(reply_to) > 0) else fallback_rt
        async with self._lock:
            await self._wait_rate_limit(chat_id)
            try:
                async with client.action(chat_id, action):
                    await asyncio.sleep(random.uniform(0.2, 0.45))
            except Exception:
                pass
            try:
                msg = await self._send_with_flood_guard(_factory(eff_rt), chat_id=chat_id)
            except RPCError as e:
                if eff_rt and not thread_id and _is_reply_error(e):
                    next_rt = fallback_rt if fallback_rt != eff_rt else None
                    msg = await self._send_with_flood_guard(_factory(next_rt), chat_id=chat_id)
                else:
                    raise
            mid = msg.id if msg else None
            self._mark_sent(chat_id, mid)
            if mid and self._sim_capture_chat_id and int(chat_id) == self._sim_capture_chat_id:
                self._sim_capture_out.append({
                    "kind": "voice" if voice_note else action,
                    "msg_id": int(mid),
                    "filename": str(getattr(file_obj, "name", "") or ""),
                    "text": strip_html_keep_links(caption or "")[:950],
                    "thread_id": int(thread_id or 0),
                    "reply_to": eff_rt,
                })
            emit_event(
                "outbound_send",
                chat_id=chat_id,
                msg_id=int(mid or 0),
                data={
                    "kind": "voice" if voice_note else action,
                    "reply_to": eff_rt,
                    "thread_id": int(thread_id or 0),
                    "caption": strip_html_keep_links(caption or "")[:120],
                },
            )
            return mid

    async def send_album_safe(
        self,
        client: TelegramClient,
        chat_id: int,
        file_objs: list,
        *,
        caption: Optional[str] = None,
        reply_to: Optional[int] = None,
        allow_tg_links: bool = True,
        thread_id: int = 0,
        captions: Optional[list[str]] = None,
        action: str = "photo",
        per_item_attrs: Optional[list[tuple[str, list]]] = None,
    ) -> list[int]:
        """Send a homogeneous 2..10 album (photo/video, audio playlist, or documents) through
        AntiBanSender rate-limit + FloodWait + Telegram HTML caption."""
        cap_pm: Optional[str] = None
        if captions is not None:
            rendered: list[str] = []
            for c_one in list(captions)[: len(file_objs)]:
                c_one = re.sub(r"\s*\|\|\s*", "\n", str(c_one or "")).strip()
                if len(c_one) > 1024:
                    c_one = c_one[:1020] + "…"
                if c_one:
                    c_html, pm_one = render_telegram_html(c_one, allow_tg_links=allow_tg_links)
                    # Keep final HTML within Telegram's 1024-char caption limit without slicing mid-tag.
                    if len(c_html) > 1024:
                        shrink = max(200, int(len(c_one) * 980 / max(1, len(c_html))) - 8)
                        c_html, pm_one = render_telegram_html(c_one[:shrink].rstrip() + "…", allow_tg_links=allow_tg_links)
                    cap_pm = cap_pm or pm_one
                    rendered.append(c_html)
                else:
                    rendered.append("")
            rendered += [""] * (len(file_objs) - len(rendered))
            caption = rendered  # type: ignore[assignment]
        elif caption:
            if "||" in caption:
                _segs = re.split(r"(```.*?```|`[^`\n]+`)", caption, flags=re.S)
                caption = "".join(
                    s if s.startswith("`") else re.sub(r"\s*\|\|\s*", "\n", s)
                    for s in _segs
                ).strip()
            if len(caption) > 1024:
                caption = caption[:1020] + "…"
            caption, cap_pm = render_telegram_html(caption, allow_tg_links=allow_tg_links)

        def _factory(rt: Optional[int]):
            async def _do():
                for fo in file_objs:
                    if isinstance(fo, io.IOBase):
                        try:
                            fo.seek(0)
                        except Exception:
                            pass
                payload_files = file_objs
                if (
                    per_item_attrs
                    and len(per_item_attrs) == len(file_objs)
                    and callable(getattr(client, "upload_file", None))
                ):
                    from telethon.tl.types import InputMediaUploadedDocument
                    uploaded = []
                    for fo, (mime_t, attrs) in zip(file_objs, per_item_attrs):
                        up = await client.upload_file(fo, file_name=getattr(fo, "name", "track.mp3"))
                        uploaded.append(
                            InputMediaUploadedDocument(file=up, mime_type=mime_t, attributes=list(attrs))
                        )
                    payload_files = uploaded
                return await send_in_topic(
                    client.send_file, chat_id, payload_files, thread_id=thread_id,
                    caption=caption, reply_to=rt, parse_mode=cap_pm, supports_streaming=True,
                )
            return _do

        fallback_rt = int(thread_id) if (thread_id and int(thread_id) > 0) else None
        eff_rt = int(reply_to) if (reply_to is not None and int(reply_to) > 0) else fallback_rt
        async with self._lock:
            await self._wait_rate_limit(chat_id, weight=max(1, len(file_objs)))
            try:
                async with client.action(chat_id, action or "photo"):
                    await asyncio.sleep(random.uniform(0.4, 0.9))
            except Exception:
                pass
            try:
                sent = await self._send_with_flood_guard(_factory(eff_rt), chat_id=chat_id)
            except RPCError as e:
                if eff_rt and not thread_id and _is_reply_error(e):
                    next_rt = fallback_rt if fallback_rt != eff_rt else None
                    sent = await self._send_with_flood_guard(_factory(next_rt), chat_id=chat_id)
                else:
                    raise
            items = sent if isinstance(sent, list) else ([sent] if sent else [])
            ids = [int(m.id) for m in items if m and getattr(m, "id", None)]
            for mid in ids:
                self._mark_sent(chat_id, mid)
            emit_event(
                "outbound_send",
                chat_id=chat_id,
                msg_id=ids[-1] if ids else 0,
                data={"kind": "album", "count": len(ids), "msg_ids": ids, "reply_to": eff_rt},
            )
            return ids

    async def run_action_safe(self, chat_id: int, coro_factory, *, remember_own: bool = True):
        """Run any Telegram send/react/poll/dice RPC through the shared AntiBanSender lock & FloodWait guard."""
        async with self._lock:
            await self._wait_rate_limit(chat_id)
            res = await self._send_with_flood_guard(coro_factory, chat_id=chat_id)
            mid = _extract_sent_msg_id(res) if remember_own else None
            self._mark_sent(chat_id, mid, remember_own=remember_own)
            return res
