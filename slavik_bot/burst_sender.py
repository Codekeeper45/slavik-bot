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


def split_into_burst(text: str, burst_enabled: bool = True, max_burst: int = 3) -> list[str]:
    """Split a Slavik response into 1..max_burst natural short Telegram messages."""
    raw = (text or "").strip()
    if not raw:
        return []
    # Never split if it contains fenced code blocks or long structured reports
    if not burst_enabled or "```" in raw or len(raw) > 900:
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
    s = _REPLY_TAG_ANY_RE.sub("", text or "")
    s = _QUOTE_TAG_ANY_RE.sub("", s)
    s = _QUOTE_RESIDUAL_LINE_RE.sub("", s)
    return s.strip()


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
_BARE_URL_RE = re.compile(r'(?<!["=])((?:https?|tg)://[^\s<>")]+)')
_TG_URL_RE = re.compile(
    r"(?:https?://(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s<>\"')]+|tg://[^\s<>\"')]+)",
    re.I,
)
_TG_MSG_URL_ID_RE = re.compile(
    r"https?://(?:www\.)?(?:t\.me|telegram\.me|telegram\.dog)/(?:c/\d+|[A-Za-z0-9_]{4,64})/(\d+)(?:\?[^\s<>\"')]*)?$",
    re.I,
)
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


def build_tg_msg_url(chat_id: Optional[int], msg_id: int, chat_username: str = "") -> str:
    """Build a native clickable Telegram message deep-link for public (@username) or private supergroups (-100...)."""
    try:
        mid = int(msg_id)
    except (TypeError, ValueError):
        return ""
    if mid <= 0:
        return ""
    uname = (chat_username or "").strip().lstrip("@")
    if uname and re.match(r"^[A-Za-z0-9_]{4,64}$", uname):
        return f"https://t.me/{uname}/{mid}"
    if chat_id is not None:
        s = str(int(chat_id))
        if s.startswith("-100") and len(s) > 4:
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
    # Keep a crisp 1-line intro outside the collapsed block so the chat immediately sees the topic
    first_idx = next((i for i, ln in enumerate(lines) if ln.strip()), None)
    if first_idx is not None and first_idx + 1 < len(lines):
        first_line = lines[first_idx]
        first_plain = strip_html_tags(first_line).strip()
        if (
            10 <= len(first_plain) <= 220
            and "<pre" not in first_line.lower()
            and "<blockquote" not in first_line.lower()
        ):
            rest = "\n".join(lines[first_idx + 1 :]).strip()
            if len(strip_html_tags(rest)) >= 220:
                lead = first_line.strip()
                body_lines = lines[first_idx + 1 :]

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


def _sanitize_tg_links_html(rendered: str) -> str:
    """Strip any t.me / telegram.me / tg:// anchors or bare URLs for strict chats (e.g. Iris anti-link)."""
    if not rendered:
        return rendered
    out = _HTML_TG_ANCHOR_RE.sub(r"\1", rendered)

    def _repl_bare(m: re.Match) -> str:
        u = m.group(0)
        mm = _TG_MSG_URL_ID_RE.match(u)
        if mm:
            return f"#{mm.group(1)}"
        return "[TG-ссылка скрыта]"

    return _TG_URL_RE.sub(_repl_bare, out)


def render_telegram_html(
    text: str,
    *,
    chat_id: Optional[int] = None,
    chat_username: str = "",
    auto_collapse: bool = False,
    collapse_min_chars: int = 520,
    collapse_min_lines: int = 8,
    allow_tg_links: bool = True,
) -> tuple[str, Optional[str]]:
    """Convert Markdown (headers, **bold**, *italic*, ~~strike~~, `code`, ```code```, > quotes, lists,
    [label](url), [label](#msg_id), bare #msg_id chat links, [expand]...[/expand], and auto-collapsed long replies)
    into clean native Telegram HTML with ZERO raw ** / ### leaks, ZERO double-escaped &amp;amp; URLs,
    ZERO broken __init__ identifiers, and ZERO nested <b> or nested <blockquote> tags."""
    raw = text or ""
    if not raw.strip():
        return raw, None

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
        if not allow_tg_links:
            if f"#{mid}" in lbl:
                return _stash(lbl)
            return _stash(f"{lbl} (<code>#{mid}</code>)")
        url = build_tg_msg_url(chat_id, mid, chat_username)
        if url:
            return _stash(f'<a href="{_html.escape(url, quote=True)}">{lbl}</a>')
        return _stash(f"{lbl} (#{mid})")

    work = _MD_MSG_LINK_RE.sub(_stash_msg_link, work)

    # 4. Protect bare URLs so * / _ / ~ / #anchors inside URLs are never mangled!
    def _stash_bare_url(m: re.Match) -> str:
        u = m.group(1)
        if not allow_tg_links and _TG_URL_RE.match(u):
            mm = _TG_MSG_URL_ID_RE.match(u)
            if mm:
                return _stash(f"<code>#{mm.group(1)}</code>")
            return _stash("[TG-ссылка скрыта]")
        return _stash(_html.escape(u, quote=False))

    work = _BARE_URL_RE.sub(_stash_bare_url, work)

    # 4b. Auto-link bare #msg_id references (e.g. #691906, #733025) into clickable Telegram chat message URLs!
    if allow_tg_links and (chat_id is not None or chat_username):
        def _stash_bare_mid(m: re.Match) -> str:
            mid = int(m.group(1))
            url = build_tg_msg_url(chat_id, mid, chat_username)
            if url:
                return _stash(f'<a href="{_html.escape(url, quote=True)}">#{mid}</a>')
            return m.group(0)
        work = _BARE_MSG_ID_RE.sub(_stash_bare_mid, work)

    # 5. Preserve explicit <blockquote>...</blockquote> and [expand]...[/expand] AFTER links/code are stashed
    # so links & code inside blockquotes remain 100% clickable!
    def _stash_bq(m: re.Match) -> str:
        exp = " expandable" if "expandable" in m.group(0)[:30].lower() else ""
        inner_esc = _format_inline_md(_html.escape(m.group(1).strip(), quote=False))
        return _stash(f"<blockquote{exp}>{inner_esc}</blockquote>")

    work = re.sub(r"<blockquote(?:\s+expandable)?\s*>(.*?)</blockquote>", _stash_bq, work, flags=re.S | re.I)
    work = re.sub(
        r"\[expand\](.*?)\[/expand\]",
        lambda m: _stash(f"<blockquote expandable>{_format_inline_md(_html.escape(m.group(1).strip(), quote=False))}</blockquote>"),
        work,
        flags=re.S | re.I,
    )

    # 6. Line-by-line processing: blockquotes (> ...), headings (### ...), bullets (* / - ...), hr (---)
    out_lines: list[str] = []
    q_buf: list[str] = []

    def _flush_q() -> None:
        if q_buf:
            inner = "\n".join(_format_inline_md(_html.escape(x, quote=False)) for x in q_buf)
            out_lines.append(f"<blockquote>{inner}</blockquote>")
            q_buf.clear()

    for line in work.splitlines():
        mq = re.match(r"^\s*>\s?(.*)$", line)
        if mq and (mq.group(1).strip() or q_buf):
            q_buf.append(mq.group(1).strip())
            continue
        _flush_q()

        if _MD_HR_RE.match(line):
            out_lines.append("———")
            continue

        mh = _MD_HEADING_RE.match(line)
        if mh:
            heading_txt = _format_inline_md(_html.escape(mh.group(1).strip(), quote=False))
            # Strip any inner <b>/</b> so we NEVER emit nested <b><b>...</b></b>!
            heading_txt = heading_txt.replace("<b>", "").replace("</b>", "")
            out_lines.append(f"<b>{heading_txt}</b>")
            continue

        mb = _MD_BULLET_RE.match(line)
        if mb:
            indent = mb.group(1)
            item_txt = _format_inline_md(_html.escape(mb.group(2).strip(), quote=False))
            out_lines.append(f"{indent}• {item_txt}")
            continue

        out_lines.append(_format_inline_md(_html.escape(line, quote=False)))

    _flush_q()
    rendered = "\n".join(out_lines)

    # 7. Restore stashed HTML blocks (in reverse order in case nested — e.g. <a> inside <blockquote>)
    for key, val in reversed(placeholders):
        rendered = rendered.replace(key, val)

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

    def remember_own_message(self, chat_id: int, msg_id: Optional[int]) -> None:
        self._remember_own(chat_id, msg_id)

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
        link_preview: bool = True,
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
                no_webpage=(not link_preview),
            )
            res = await self._send_with_flood_guard(lambda r=req: client(r))
            return _extract_sent_msg_id(res)
        msg = await self._send_with_flood_guard(
            lambda c=text, rt=reply_to, pm=parse_mode, lp=link_preview: client.send_message(
                chat_id, c, reply_to=rt, parse_mode=pm, link_preview=lp
            )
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
    ) -> list[int]:
        if parse_mode == "html" and not burst_enabled and len(strip_html_tags(text)) <= TG_MAX_TEXT:
            parts = [text.strip()] if (text or "").strip() else []
        else:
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
                if human_typos and burst_enabled and eff_pm is None and "```" not in chunk and "http" not in chunk and "#" not in chunk:
                    chunk = maybe_inject_human_typo(chunk)
                if eff_pm is None:
                    chunk, eff_pm = render_telegram_html(
                        chunk,
                        chat_id=chat_id,
                        chat_username=chat_username,
                        auto_collapse=auto_collapse,
                        allow_tg_links=allow_tg_links,
                    )
                elif not allow_tg_links:
                    chunk = _sanitize_tg_links_html(chunk)
                # Suppress huge Telegram web-preview cards on multi-link lists, t.me message deep-links, or collapsed quotes
                disable_preview = bool(
                    re.search(r"t\.me/|<blockquote\s+expandable", chunk, re.I)
                    or len(re.findall(r'href="https?://|(?<!")https?://', chunk)) >= 2
                )
                await self._wait_rate_limit(chat_id)
                # Natural typing delay scaled to chunk length
                typing_sec = min(3.0, max(0.7, len(strip_html_tags(chunk)) * 0.025 + random.uniform(0.25, 0.75)))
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
                        link_preview=(not disable_preview),
                    )
                except RPCError as e:
                    if q_text and _is_reply_error(e):
                        # Quote rejected (e.g. edited/deleted target) -> fall back to plain reply or no reply
                        try:
                            mid = await self._send_one_text(
                                client, chat_id, chunk, reply_to=r_to, parse_mode=eff_pm, link_preview=(not disable_preview)
                            )
                        except RPCError as e2:
                            if _is_reply_error(e2):
                                mid = await self._send_one_text(client, chat_id, chunk, parse_mode=eff_pm, link_preview=(not disable_preview))
                            else:
                                raise
                    elif r_to and _is_reply_error(e):
                        mid = await self._send_one_text(client, chat_id, chunk, parse_mode=eff_pm, link_preview=(not disable_preview))
                    elif eff_pm and "ENTIT" in str(e).upper():
                        mid = await self._send_one_text(client, chat_id, strip_html_tags(chunk), reply_to=r_to, parse_mode=None, link_preview=False)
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
        attributes: Optional[list] = None,
        allow_tg_links: bool = True,
    ) -> Optional[int]:
        cap_pm: Optional[str] = None
        if caption:
            if len(caption) > 1024:
                caption = caption[:1020] + "…"
            caption, cap_pm = render_telegram_html(caption, allow_tg_links=allow_tg_links)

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
                return await client.send_file(chat_id, file_obj, **kw)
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

    async def send_album_safe(
        self,
        client: TelegramClient,
        chat_id: int,
        file_objs: list,
        *,
        caption: Optional[str] = None,
        reply_to: Optional[int] = None,
        allow_tg_links: bool = True,
    ) -> list[int]:
        """Send a multi-photo album through AntiBanSender rate-limit + FloodWait + Telegram HTML caption."""
        cap_pm: Optional[str] = None
        if caption:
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
                return await client.send_file(
                    chat_id, file_objs, caption=caption, reply_to=rt, parse_mode=cap_pm,
                )
            return _do

        async with self._lock:
            await self._wait_rate_limit(chat_id)
            try:
                async with client.action(chat_id, "photo"):
                    await asyncio.sleep(random.uniform(0.5, 1.0))
            except Exception:
                pass
            try:
                sent = await self._send_with_flood_guard(_factory(reply_to))
            except RPCError as e:
                if reply_to and _is_reply_error(e):
                    sent = await self._send_with_flood_guard(_factory(None))
                else:
                    raise
            items = sent if isinstance(sent, list) else ([sent] if sent else [])
            ids = [int(m.id) for m in items if m and getattr(m, "id", None)]
            for mid in ids:
                self._mark_sent(chat_id, mid)
            return ids

    async def run_action_safe(self, chat_id: int, coro_factory):
        """Run any Telegram send/react/poll/dice RPC through the shared AntiBanSender lock & FloodWait guard."""
        async with self._lock:
            await self._wait_rate_limit(chat_id)
            res = await self._send_with_flood_guard(coro_factory)
            mid = _extract_sent_msg_id(res)
            self._mark_sent(chat_id, mid)
            return res
