"""Social media post & media extraction ported from Raxel_bot / raxel-mvp into Slavik.

Supports public, sanctioned extraction (ZERO CAPTCHA / anti-bot bypass, ZERO secrets):
  - Instagram (/p/, /reel/, /reels/, /tv/, /share/):
      1. Official public embed (`instagram.com/p/{sc}/embed/captioned/`) + PolarisEmbedSimple JSON /
         EmbeddedMediaImage HTML parsing (handles single posts + full 10-slide carousels + caption).
      2. Bounded `yt-dlp --dump-single-json --no-download` fallback for Reels / videos.
  - X / Twitter (x.com / twitter.com /status/{id}):
      1. Public FxTwitter JSON API (`api.fxtwitter.com`) — full tweet text, author, stats, quoted tweet,
         direct `pbs.twimg.com` photo URLs (1..4) and video thumbnails.
      2. Official X embed syndication endpoint (`cdn.syndication.twimg.com/tweet-result`) fallback.
      3. Bounded `yt-dlp --dump-single-json --no-download` fallback.
  - TikTok (tiktok.com/@user/(video|photo)/id, vm/vt.tiktok.com):
      1. Official public oEmbed API (`tiktok.com/oembed`) — title/caption, author, thumbnail.
      2. Bounded `yt-dlp --dump-single-json --no-download` fallback.

All HTTP requests go through `slavik_bot.netguard.safe_get` (SSRF + DNS pin + byte cap).
All subprocess calls go through `AsyncSubprocessRunner` (semaphore, process-group SIGKILL, sanitized env).
"""
from __future__ import annotations

import asyncio
import html as _html
import json
import logging
import math
import os
import re
import shutil
import signal
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import quote, urlsplit, urlunsplit

from .netguard import SSRFError, safe_get

log = logging.getLogger("slavik.social_media")

# ------------------------------------------------------------------------------
# Platform domain & URL canonicalization (ported from Raxel_bot & raxel-mvp)
# ------------------------------------------------------------------------------

SOCIAL_PLATFORM_DOMAINS: dict[str, list[str]] = {
    "x": ["x.com", "twitter.com"],
    "twitter": ["x.com", "twitter.com"],
    "instagram": ["instagram.com"],
    "ig": ["instagram.com"],
    "tiktok": ["tiktok.com"],
    "telegram": ["t.me", "telegram.me"],
    "tg": ["t.me", "telegram.me"],
    "youtube": ["youtube.com", "youtu.be"],
    "yt": ["youtube.com", "youtu.be"],
    "reddit": ["reddit.com"],
    "github": ["github.com"],
}

_INSTAGRAM_HOSTS = frozenset({
    "instagram.com", "www.instagram.com", "m.instagram.com",
    "instagr.am", "www.instagr.am", "ig.me", "www.ig.me",
    "ddinstagram.com", "www.ddinstagram.com", "kkinstagram.com", "www.kkinstagram.com",
})
_INSTAGRAM_MEDIA_HOST_SUFFIXES = (".cdninstagram.com", ".fbcdn.net", ".instagram.com")
_INSTAGRAM_MEDIA_HOSTS = frozenset({"cdninstagram.com", "fbcdn.net", "instagram.com"})
_INSTAGRAM_SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]{5,64}$")

_X_HOSTS = frozenset({
    "x.com", "www.x.com", "mobile.x.com", "m.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com", "m.twitter.com",
    "fxtwitter.com", "www.fxtwitter.com", "vxtwitter.com", "www.vxtwitter.com",
    "fixupx.com", "www.fixupx.com",
})
_X_STATUS_ID_RE = re.compile(r"^\d{1,25}$")
_X_USER_RE = re.compile(r"^[A-Za-z0-9_]{1,30}$")

_TIKTOK_HOSTS = frozenset({
    "tiktok.com", "www.tiktok.com", "m.tiktok.com",
    "vm.tiktok.com", "vt.tiktok.com",
})

_TELEGRAM_HOSTS = frozenset({
    "t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog", "www.telegram.dog",
})
_TELEGRAM_MEDIA_HOST_SUFFIXES = (".telesco.pe", ".telegram-cdn.org", ".cdn-telegram.org")
_TELEGRAM_MEDIA_HOSTS = frozenset({"telesco.pe", "telegram-cdn.org", "cdn-telegram.org"})
_TELEGRAM_RESERVED_SEGS = frozenset({
    "s", "c", "joinchat", "addstickers", "addemoji", "addtheme", "addlist",
    "proxy", "socks", "bg", "iv", "share", "login", "setlanguage", "contact",
    "confirmphone", "boost", "giftcode", "invoice", "nft",
})
_TELEGRAM_CHANNEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_TELEGRAM_POST_ID_RE = re.compile(r"^\d{1,12}$")

_SUBPROCESS_SEM = asyncio.Semaphore(2)
_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "HOME", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR")


@dataclass(frozen=True)
class SocialMediaItem:
    url: str
    kind: str = "photo"  # "photo" | "video"
    thumbnail_url: str = ""
    width: int = 0
    height: int = 0
    alt: str = ""


@dataclass
class SocialPostResult:
    ok: bool
    platform: str  # "instagram" | "x" | "tiktok"
    canonical_url: str
    author: str = ""
    author_handle: str = ""
    text: str = ""
    published_at: str = ""
    stats: dict[str, Any] = field(default_factory=dict)
    quoted_text: str = ""
    quoted_author: str = ""
    media: list[SocialMediaItem] = field(default_factory=list)
    backend: str = ""
    error_code: str = ""
    error: str = ""

    @property
    def video_urls(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for m in self.media:
            if m.kind == "video" and m.url and m.url.startswith(("http://", "https://")) and m.url not in seen:
                seen.add(m.url)
                out.append(m.url)
        return out

    @property
    def image_urls(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for m in self.media:
            cand = m.url if m.kind == "photo" else (m.thumbnail_url or "")
            if cand and cand.startswith(("http://", "https://")) and cand not in seen:
                seen.add(cand)
                out.append(cand)
        return out

    def format_text(self, *, max_text_chars: int = 2400) -> str:
        """Render a compact, readable post card + direct image URLs for LLM tools."""
        if not self.ok:
            return f"[{self.platform.upper()}] Не удалось прочитать пост ({self.canonical_url}): {self.error or self.error_code or 'недоступно'}"
        head_bits = [f"[{self.platform.upper()}]"]
        if self.author_handle:
            who = f"{self.author} (@{self.author_handle.lstrip('@')})" if self.author and self.author.lower() != self.author_handle.lstrip("@").lower() else f"@{self.author_handle.lstrip('@')}"
            head_bits.append(who)
        elif self.author:
            head_bits.append(self.author)
        if self.published_at:
            head_bits.append(f"📅 {self.published_at[:32]}")
        lines = [" ".join(head_bits), f"URL: {self.canonical_url}"]
        if self.stats:
            st_parts = [f"{k}={v}" for k, v in self.stats.items() if v is not None and v != ""]
            if st_parts:
                lines.append("Статистика: " + ", ".join(st_parts))
        if self.text:
            lines.append("\nТекст / подпись:\n" + self.text.strip()[:max_text_chars])
        if self.quoted_text:
            qa = f" ({self.quoted_author})" if self.quoted_author else ""
            lines.append(f"\nЦитируемый пост{qa}:\n" + self.quoted_text.strip()[:800])
        imgs = self.image_urls
        vids = self.video_urls
        if vids:
            lines.append(f"\n🎬 Видео в посте ({len(vids)}, можно смотреть через inspect_video или скачать через download_media):")
            for idx, v_u in enumerate(vids[:4], 1):
                lines.append(f"  {idx}. {v_u}")
        vids = [m for m in self.media if m.kind == "video"]
        if imgs:
            lines.append(f"\nИзображения ({len(imgs)} шт. — можно смотреть через web_inspect_image / отправлять send_web_image):")
            for idx, iu in enumerate(imgs[:10], 1):
                lines.append(f"  {idx}. {iu}")
        if vids:
            lines.append(f"\nВидео ({len(vids)} шт.):")
            for idx, vm in enumerate(vids[:4], 1):
                lines.append(f"  {idx}. {vm.url}" + (f" (превью: {vm.thumbnail_url})" if vm.thumbnail_url else ""))
        return "\n".join(lines)


@dataclass
class SocialFeedResult(SocialPostResult):
    """Public channel/profile feed containing ordered posts and pagination links."""

    description: str = ""
    posts: list[SocialPostResult] = field(default_factory=list)
    next_before: str = ""
    next_after: str = ""

    def format_text(self, *, max_text_chars: int = 2400) -> str:
        if not self.ok:
            return f"[{self.platform.upper()}] Не удалось прочитать ленту ({self.canonical_url}): {self.error or self.error_code or 'недоступно'}"
        who = f"{self.author} (@{self.author_handle.lstrip('@')})" if (self.author and self.author_handle) else (self.author or f"@{self.author_handle.lstrip('@')}" if self.author_handle else self.platform)
        lines = [f"[{self.platform.upper()} ЛЕНТА] {who}", f"URL: {self.canonical_url}"]
        if self.description:
            lines.append(f"Описание: {self.description[:300]}")
        lines.append(f"Публикаций на странице: {len(self.posts)}")
        per_post_cap = max(140, min(420, max_text_chars // max(1, min(len(self.posts), 8))))
        for idx, p in enumerate(self.posts[:12], 1):
            dt = f" | 📅 {p.published_at[:25]}" if p.published_at else ""
            vw = f" | views={p.stats['views']}" if p.stats.get("views") else ""
            fwd = f" | fwd={p.quoted_author}" if p.quoted_author else ""
            lines.append(f"\n{idx}. {p.canonical_url}{dt}{vw}{fwd}")
            if p.text:
                lines.append("   " + p.text.strip().replace("\n", " ")[:per_post_cap])
            for mi_i, iu in enumerate(p.image_urls[:3], 1):
                lines.append(f"   🖼 Фото #{mi_i}: {iu}")
            for mv_i, vu in enumerate(p.video_urls[:2], 1):
                lines.append(f"   🎬 Видео #{mv_i}: {vu}")
        pag_bits = []
        if self.next_before:
            pag_bits.append(f"earlier={self.next_before}")
        if self.next_after:
            pag_bits.append(f"newer={self.next_after}")
        if pag_bits:
            lines.append("\nПагинация: " + " | ".join(pag_bits))
        return "\n".join(lines)[: max(max_text_chars + 1600, 3200)]


def _strip_host(url: str) -> str:
    try:
        return (urlsplit((url or "").strip()).hostname or "").lower().rstrip(".")
    except Exception:
        return ""


def is_instagram_media_host(url: str) -> bool:
    host = _strip_host(url)
    if not host:
        return False
    return host in _INSTAGRAM_MEDIA_HOSTS or any(host.endswith(suf) for suf in _INSTAGRAM_MEDIA_HOST_SUFFIXES)


def is_x_media_host(url: str) -> bool:
    host = _strip_host(url)
    return host == "twimg.com" or host.endswith(".twimg.com")


def is_telegram_media_host(url: str) -> bool:
    host = _strip_host(url)
    if not host:
        return False
    return host in _TELEGRAM_MEDIA_HOSTS or any(host.endswith(suf) for suf in _TELEGRAM_MEDIA_HOST_SUFFIXES)


def social_download_headers(url: str) -> dict[str, str]:
    """Return polite CDN Referer/UA headers needed for Instagram / X / Telegram direct image fetches."""
    if is_instagram_media_host(url):
        return {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.instagram.com/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
    if is_x_media_host(url):
        return {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://x.com/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
    if is_telegram_media_host(url):
        return {
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://t.me/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
    host = (urlsplit(url or "").hostname or "").lower().rstrip(".")
    if host == "i.pximg.net" or host.endswith(".pximg.net"):
        return {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://www.pixiv.net/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
    if host.endswith("zerochan.net"):
        return {
            "User-Agent": "SlavikBot/1.0 (art-reference; +https://t.me/slavik_sweet)",
            "Referer": "https://www.zerochan.net/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
    if host.endswith("artstation.com"):
        return {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://www.artstation.com/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
    if host.endswith(("wixmp.com", "deviantart.net", "deviantart.com")):
        return {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://www.deviantart.com/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
    if host.endswith(("ngfiles.com", "newgrounds.com")):
        return {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": "https://www.newgrounds.com/",
            "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
        }
    return {}


def canonicalize_instagram_url(url: str) -> Optional[tuple[str, str, str]]:
    """Return (canonical_url, kind, shortcode) for a public Instagram post/reel URL, else None."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return None
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in _INSTAGRAM_HOSTS:
        return None
    segs = [s for s in (parts.path or "").split("/") if s]
    if not segs:
        return None
    # Handle /{username}/p/{shortcode} or /{username}/reel/{shortcode}
    if len(segs) >= 3 and segs[1].lower() in ("p", "reel", "reels", "tv"):
        kind_raw, sc = segs[1].lower(), segs[2]
    elif len(segs) >= 2 and segs[0].lower() in ("p", "reel", "reels", "tv"):
        kind_raw, sc = segs[0].lower(), segs[1]
    elif len(segs) >= 2 and segs[0].lower() == "share":
        # Share URL needs redirect resolution; return as share kind
        sc = segs[-1]
        if not _INSTAGRAM_SHORTCODE_RE.fullmatch(sc):
            return None
        return (f"https://www.instagram.com/share/{'/'.join(segs[1:])}/", "share", sc)
    else:
        return None
    if not _INSTAGRAM_SHORTCODE_RE.fullmatch(sc):
        return None
    kind = "reel" if kind_raw in ("reel", "reels") else kind_raw
    return (f"https://www.instagram.com/{kind}/{sc}/", kind, sc)


def canonicalize_x_url(url: str) -> Optional[tuple[str, str, str]]:
    """Return (canonical_url, username_or_i, tweet_id) for an X/Twitter status URL, else None."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return None
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in _X_HOSTS:
        return None
    segs = [s for s in (parts.path or "").split("/") if s]
    if len(segs) >= 4 and segs[0].lower() == "i" and segs[1].lower() == "web" and segs[2].lower() == "status":
        tid = segs[3]
        if _X_STATUS_ID_RE.fullmatch(tid):
            return (f"https://x.com/i/status/{tid}", "i", tid)
    if len(segs) >= 3 and segs[1].lower() in ("status", "statuses"):
        user, tid = segs[0], segs[2]
        if (_X_USER_RE.fullmatch(user) or user.lower() == "i") and _X_STATUS_ID_RE.fullmatch(tid):
            return (f"https://x.com/{user}/status/{tid}", user, tid)
    return None


def canonicalize_tiktok_url(url: str) -> Optional[str]:
    """Return canonical TikTok post URL or None."""
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return None
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in _TIKTOK_HOSTS:
        return None
    segs = [s for s in (parts.path or "").split("/") if s]
    if not segs:
        return None
    if host in ("vm.tiktok.com", "vt.tiktok.com"):
        return urlunsplit(("https", host, "/" + segs[0] + "/", "", ""))
    if len(segs) >= 3 and segs[0].startswith("@") and segs[1] in ("video", "photo") and segs[2].isdigit():
        return f"https://www.tiktok.com/{segs[0]}/{segs[1]}/{segs[2]}"
    if len(segs) >= 2 and segs[0] in ("t", "v"):
        return f"https://www.tiktok.com/{segs[0]}/{segs[1]}"
    return None


def is_private_telegram_url(url: str) -> bool:
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return False
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in _TELEGRAM_HOSTS:
        return False
    segs = [s for s in (parts.path or "").split("/") if s]
    if not segs:
        return False
    first = segs[0]
    return first.startswith("+") or first.lower() in ("joinchat", "c")


_is_private_telegram_url = is_private_telegram_url


def canonicalize_telegram_url(url: str) -> Optional[tuple[str, str, str, Optional[str]]]:
    """Return (canonical_url, kind, channel, post_id) for public Telegram post/feed URLs, else None.

    kind is 'post' for t.me/<ch>/<id> or t.me/s/<ch>/<id>, or 'feed' for t.me/s/<ch> or t.me/<ch>.
    Explicitly returns None for private links (t.me/+..., t.me/joinchat/..., t.me/c/...).
    """
    raw = (url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return None
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().rstrip(".")
    if host not in _TELEGRAM_HOSTS:
        return None
    segs = [s for s in (parts.path or "").split("/") if s]
    if not segs:
        return None
    first = segs[0]
    if first.startswith("+") or first.lower() in ("joinchat", "c"):
        return None
    if first.lower() == "s":
        if len(segs) < 2:
            return None
        ch = segs[1]
        if ch.lower() in _TELEGRAM_RESERVED_SEGS or not _TELEGRAM_CHANNEL_RE.fullmatch(ch):
            return None
        if len(segs) >= 3 and _TELEGRAM_POST_ID_RE.fullmatch(segs[2]):
            pid = segs[2]
            return (f"https://t.me/{ch}/{pid}", "post", ch, pid)
        # Preserve safe pagination/search query params on public channel feed
        from urllib.parse import parse_qsl, urlencode
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if k in ("before", "after", "q") and v]
        qs = f"?{urlencode(kept)}" if kept else ""
        return (f"https://t.me/s/{ch}{qs}", "feed", ch, None)
    ch = first
    if ch.lower() in _TELEGRAM_RESERVED_SEGS or not _TELEGRAM_CHANNEL_RE.fullmatch(ch):
        return None
    if len(segs) >= 2 and _TELEGRAM_POST_ID_RE.fullmatch(segs[1]):
        pid = segs[1]
        return (f"https://t.me/{ch}/{pid}", "post", ch, pid)
    if len(segs) == 1:
        return (f"https://t.me/s/{ch}", "feed", ch, None)
    return None


def detect_social_platform(url: str) -> Optional[str]:
    if canonicalize_instagram_url(url) is not None:
        return "instagram"
    if canonicalize_x_url(url) is not None:
        return "x"
    if canonicalize_tiktok_url(url) is not None:
        return "tiktok"
    if canonicalize_telegram_url(url) is not None:
        return "telegram"
    return None


def resolve_platform_domains(platform: str) -> list[str]:
    """Map user/LLM platform shorthand ('x', 'instagram', 'tiktok', 'reddit', 'github') to domain list."""
    p = (platform or "").strip().lower()
    if not p or p in ("web", "all", "general"):
        return []
    return list(SOCIAL_PLATFORM_DOMAINS.get(p, []))


# ------------------------------------------------------------------------------
# Bounded Async Subprocess Runner (ported from raxel-mvp/social/process.py)
# ------------------------------------------------------------------------------

async def _run_bounded_command(
    argv: list[str],
    *,
    timeout_s: float = 18.0,
    max_stdout_bytes: int = 512_000,
    max_stderr_bytes: int = 64_000,
) -> tuple[int, bytes, bytes, bool]:
    """Run a read-only external helper (e.g. yt-dlp --dump-single-json) with process-group cleanup & clean env."""
    env = {k: v for k, v in os.environ.items() if k in _SAFE_ENV_KEYS and v}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    async with _SUBPROCESS_SEM:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env=env,
        )

        async def _drain(stream: Optional[asyncio.StreamReader], cap: int) -> bytes:
            if stream is None:
                return b""
            buf = bytearray()
            while True:
                chunk = await stream.read(16384)
                if not chunk:
                    break
                if len(buf) < cap:
                    buf.extend(chunk[: cap - len(buf)])
            return bytes(buf)

        t_out = asyncio.create_task(_drain(proc.stdout, max_stdout_bytes))
        t_err = asyncio.create_task(_drain(proc.stderr, max_stderr_bytes))
        timed_out = False
        try:
            await asyncio.wait_for(proc.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.wait()
        out_b, err_b = await asyncio.gather(t_out, t_err, return_exceptions=False)
        return int(proc.returncode or 0), out_b, err_b, timed_out


async def _yt_dlp_metadata(url: str, *, timeout_s: float = 18.0) -> Optional[dict[str, Any]]:
    """Invoke `yt-dlp --dump-single-json --no-download` safely (zero media files written to disk)."""
    exe = shutil.which("yt-dlp")
    if not exe:
        return None
    argv = [
        exe,
        "--dump-single-json",
        "--no-download",
        "--no-warnings",
        "--no-playlist",
        "--socket-timeout",
        "10",
        "--",
        url,
    ]
    rc, out_b, _err_b, timed_out = await _run_bounded_command(argv, timeout_s=timeout_s)
    if timed_out or rc != 0 or not out_b.strip():
        return None
    for line in out_b.decode("utf-8", errors="replace").splitlines():
        s = line.strip()
        if s.startswith("{"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                continue
    return None


# ------------------------------------------------------------------------------
# Instagram Official Public Embed Parser (ported directly from Raxel_bot)
# ------------------------------------------------------------------------------

def _extract_balanced_json(text: str, start_idx: int) -> Optional[str]:
    if start_idx < 0 or start_idx >= len(text) or text[start_idx] != "{":
        return None
    depth = 0
    in_str = False
    esc = False
    for i in range(start_idx, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        else:
            if ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start_idx : i + 1]
    return None


def parse_instagram_embed_html(html_text: str, canonical_url: str) -> SocialPostResult:
    """Parse Instagram's official public `/p/{shortcode}/embed/captioned/` HTML (Raxel_bot technique)."""
    media: list[SocialMediaItem] = []
    seen_urls: set[str] = set()
    caption = ""
    author = ""
    author_handle = ""
    stats: dict[str, Any] = {}

    def _add_media(u: str, kind: str = "photo", thumb: str = "") -> None:
        cu = _html.unescape((u or "").replace("\\/", "/").strip())
        if not cu.startswith(("http://", "https://")) or not is_instagram_media_host(cu):
            return
        if cu in seen_urls:
            return
        seen_urls.add(cu)
        th = _html.unescape((thumb or "").replace("\\/", "/").strip())
        if th and not is_instagram_media_host(th):
            th = ""
        media.append(SocialMediaItem(url=cu, kind=kind, thumbnail_url=th))

    # 1. Try PolarisEmbedSimple / contextJSON (has full carousel slides + caption + likes)
    for m_ctx in re.finditer(r'"contextJSON"\s*:\s*"((?:\\.|[^"\\])*)"', html_text):
        raw_escaped = m_ctx.group(1)
        try:
            unescaped = json.loads(f'"{raw_escaped}"')
            ctx_obj = json.loads(unescaped)
        except Exception:
            continue
        if not isinstance(ctx_obj, dict):
            continue
        ctx = ctx_obj.get("context") if isinstance(ctx_obj.get("context"), dict) else ctx_obj
        node = ctx.get("media") if isinstance(ctx.get("media"), dict) else ctx
        if not isinstance(node, dict):
            continue
        owner = node.get("owner") if isinstance(node.get("owner"), dict) else {}
        if not author_handle:
            author_handle = str(owner.get("username") or ctx.get("username") or "").strip()
        if not author:
            author = str(owner.get("full_name") or author_handle).strip()
        # Caption
        if not caption:
            cap_edges = ((node.get("edge_media_to_caption") or {}).get("edges") or [])
            if isinstance(cap_edges, list) and cap_edges:
                cap_node = (cap_edges[0] or {}).get("node") or {}
                caption = str(cap_node.get("text") or "").strip()
            if not caption:
                caption = str(ctx.get("caption") or "").strip()
        # Likes / comments
        likes = ((node.get("edge_liked_by") or {}).get("count") or ctx.get("likes_count"))
        comments = ((node.get("edge_media_to_comment") or {}).get("count") or ctx.get("comments_count"))
        if likes is not None:
            stats["likes"] = likes
        if comments is not None:
            stats["comments"] = comments
        # Carousel slides (edge_sidecar_to_children)
        sidecar = ((node.get("edge_sidecar_to_children") or {}).get("edges") or [])
        if isinstance(sidecar, list) and sidecar:
            for edge in sidecar[:10]:
                sn = (edge or {}).get("node") if isinstance(edge, dict) else None
                if not isinstance(sn, dict):
                    continue
                if sn.get("is_video") and sn.get("video_url"):
                    _add_media(str(sn["video_url"]), kind="video", thumb=str(sn.get("display_url") or ""))
                elif sn.get("display_url"):
                    _add_media(str(sn["display_url"]), kind="photo")
        else:
            if node.get("is_video") and node.get("video_url"):
                _add_media(str(node["video_url"]), kind="video", thumb=str(node.get("display_url") or ""))
            elif node.get("display_url"):
                _add_media(str(node["display_url"]), kind="photo")

    # 2. Fallback: look for EmbeddedMediaImage & Caption div in server-rendered HTML
    if not media:
        for m_img in re.finditer(
            r'<img[^>]+class="[^"]*EmbeddedMediaImage[^"]*"[^>]+src="([^"]+)"',
            html_text,
            flags=re.I,
        ):
            _add_media(m_img.group(1), kind="photo")
        if not media:
            for m_img2 in re.finditer(
                r'<img[^>]+src="([^"]+)"[^>]+class="[^"]*EmbeddedMediaImage[^"]*"',
                html_text,
                flags=re.I,
            ):
                _add_media(m_img2.group(1), kind="photo")
    if not author_handle:
        m_u = re.search(r'<span[^>]*class="[^"]*UsernameText[^"]*"[^>]*>([^<]+)</span>', html_text, flags=re.I)
        if m_u:
            author_handle = _html.unescape(m_u.group(1)).strip()
    if not caption:
        m_cap = re.search(
            r'<div[^>]*class="[^"]*Caption[^"]*"[^>]*>(.*?)</div>',
            html_text,
            flags=re.I | re.S,
        )
        if m_cap:
            inner = re.sub(r"<a[^>]*class=\"[^\"]*CaptionUsername[^\"]*\"[^>]*>.*?</a>", "", m_cap.group(1), flags=re.I | re.S)
            inner = re.sub(r"<div[^>]*class=\"[^\"]*CaptionComments[^\"]*\"[^>]*>.*$", "", inner, flags=re.I | re.S)
            inner = re.sub(r"<br\s*/?>", "\n", inner, flags=re.I)
            inner = re.sub(r"<[^>]+>", " ", inner)
            caption = re.sub(r"\s+", " ", _html.unescape(inner)).strip()

    if not media and not caption:
        low = html_text.lower()
        if "broken" in low or "removed" in low or "page isn't available" in low:
            return SocialPostResult(
                ok=False, platform="instagram", canonical_url=canonical_url,
                backend="ig_embed", error_code="unavailable", error="Пост Instagram удалён или закрыт.",
            )
        return SocialPostResult(
            ok=False, platform="instagram", canonical_url=canonical_url,
            backend="ig_embed", error_code="no_media", error="Instagram не отдал публичный embed-контент для этого поста.",
        )

    return SocialPostResult(
        ok=True,
        platform="instagram",
        canonical_url=canonical_url,
        author=author or author_handle,
        author_handle=author_handle,
        text=caption,
        stats=stats,
        media=media[:10],
        backend="ig_embed",
    )


async def extract_instagram_post(url: str) -> SocialPostResult:
    parsed = canonicalize_instagram_url(url)
    if not parsed:
        return SocialPostResult(
            ok=False, platform="instagram", canonical_url=url,
            error_code="unsupported", error="Нераспознанная ссылка Instagram.",
        )
    canon, kind, sc = parsed
    # Resolve /share/ redirect first if needed
    if kind == "share":
        try:
            r_sh = await safe_get(canon, max_bytes=200_000, timeout=10.0, headers={"User-Agent": "Mozilla/5.0"})
            re_parsed = canonicalize_instagram_url(r_sh.url)
            if re_parsed and re_parsed[1] != "share":
                canon, kind, sc = re_parsed
        except Exception:
            pass

    # 1. Official public embed (fast, handles carousels & captions without login)
    embed_url = f"https://www.instagram.com/p/{sc}/embed/captioned/"
    try:
        r = await safe_get(
            embed_url,
            max_bytes=1_500_000,
            timeout=14.0,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        if r.status_code == 200:
            res = parse_instagram_embed_html(r.text(), canon)
            if res.ok:
                return res
    except SSRFError as se:
        return SocialPostResult(
            ok=False, platform="instagram", canonical_url=canon,
            error_code="unsupported", error=str(se),
        )
    except Exception as e:
        log.debug("IG embed fetch failed for %s: %s", canon, e)

    # 2. Fallback: yt-dlp metadata (especially useful for Reels)
    meta = await _yt_dlp_metadata(canon, timeout_s=18.0)
    if meta:
        cap = str(meta.get("description") or meta.get("title") or "").strip()
        uploader = str(meta.get("uploader") or meta.get("channel") or "").strip()
        handle = str(meta.get("uploader_id") or "").strip()
        med: list[SocialMediaItem] = []
        thumb = str(meta.get("thumbnail") or "").strip()
        if thumb and is_instagram_media_host(thumb):
            med.append(SocialMediaItem(url=thumb, kind="photo"))
        if cap or med:
            return SocialPostResult(
                ok=True,
                platform="instagram",
                canonical_url=canon,
                author=uploader or handle,
                author_handle=handle,
                text=cap,
                stats={
                    k: meta.get(src)
                    for k, src in (("likes", "like_count"), ("comments", "comment_count"), ("views", "view_count"))
                    if meta.get(src) is not None
                },
                media=med,
                backend="yt_dlp",
            )

    return SocialPostResult(
        ok=False, platform="instagram", canonical_url=canon,
        backend="ig_embed+yt_dlp", error_code="unavailable",
        error="Не удалось извлечь публичный пост Instagram (возможно, аккаунт закрытый или требует входа).",
    )


# ------------------------------------------------------------------------------
# X / Twitter Extractor (FxTwitter public API + X Syndication + yt-dlp fallback)
# ------------------------------------------------------------------------------

def _syndication_token(tweet_id: str) -> str:
    """Compute public Twitter/X embed syndication token for cdn.syndication.twimg.com."""
    num = (float(int(tweet_id)) / 1e15) * math.pi
    # Base-36 style compact representation matching X embed widget
    chars = "0123456789abcdefghijklmnopqrstuvwxyz"
    int_part = int(num)
    frac = num - int_part
    out = ""
    n = int_part
    if n == 0:
        out = "0"
    else:
        while n > 0:
            out = chars[n % 36] + out
            n //= 36
    frac_chars = []
    for _ in range(10):
        frac *= 36
        d = int(frac)
        frac_chars.append(chars[d % 36])
        frac -= d
    raw = (out + "".join(frac_chars)).replace("0", "").replace(".", "")
    return raw[:16] or "a"


def parse_fxtwitter_json(payload: dict[str, Any], canonical_url: str) -> SocialPostResult:
    """Parse response from api.fxtwitter.com/{user}/status/{id}."""
    tw = payload.get("tweet")
    if not isinstance(tw, dict):
        return SocialPostResult(
            ok=False, platform="x", canonical_url=canonical_url,
            backend="fxtwitter", error_code="unavailable",
            error=str(payload.get("message") or "Твит не найден или недоступен."),
        )
    author_obj = tw.get("author") if isinstance(tw.get("author"), dict) else {}
    author = str(author_obj.get("name") or "").strip()
    handle = str(author_obj.get("screen_name") or "").strip()
    text = str(tw.get("text") or "").strip()
    created = str(tw.get("created_at") or "").strip()
    stats: dict[str, Any] = {}
    for k, src in (("likes", "likes"), ("retweets", "retweets"), ("replies", "replies"), ("views", "views")):
        if tw.get(src) is not None:
            stats[k] = tw[src]

    media: list[SocialMediaItem] = []
    seen_u: set[str] = set()

    def _collect_media(m_obj: Any) -> None:
        if not isinstance(m_obj, dict):
            return
        for ph in (m_obj.get("photos") or []):
            if not isinstance(ph, dict):
                continue
            u = str(ph.get("url") or "").strip()
            if u.startswith(("http://", "https://")) and u not in seen_u:
                seen_u.add(u)
                media.append(SocialMediaItem(
                    url=u, kind="photo",
                    width=int(ph.get("width") or 0),
                    height=int(ph.get("height") or 0),
                    alt=str(ph.get("altText") or "")[:200],
                ))
        for vd in (m_obj.get("videos") or []):
            if not isinstance(vd, dict):
                continue
            u = str(vd.get("url") or "").strip()
            th = str(vd.get("thumbnail_url") or "").strip()
            if u.startswith(("http://", "https://")) and u not in seen_u:
                seen_u.add(u)
                media.append(SocialMediaItem(url=u, kind="video", thumbnail_url=th))
            elif th.startswith(("http://", "https://")) and th not in seen_u:
                seen_u.add(th)
                media.append(SocialMediaItem(url=th, kind="photo"))
        # Fallback if only `all` list is present
        if not media:
            for item in (m_obj.get("all") or []):
                if not isinstance(item, dict):
                    continue
                u = str(item.get("url") or "").strip()
                tp = str(item.get("type") or "photo").lower()
                if u.startswith(("http://", "https://")) and u not in seen_u:
                    seen_u.add(u)
                    media.append(SocialMediaItem(
                        url=u,
                        kind="video" if tp in ("video", "gif") else "photo",
                        thumbnail_url=str(item.get("thumbnail_url") or ""),
                    ))

    _collect_media(tw.get("media"))
    q_text = ""
    q_author = ""
    quote_obj = tw.get("quote")
    if isinstance(quote_obj, dict):
        q_text = str(quote_obj.get("text") or "").strip()
        qa = quote_obj.get("author") if isinstance(quote_obj.get("author"), dict) else {}
        q_author = str(qa.get("screen_name") or qa.get("name") or "").strip()
        if not media:
            _collect_media(quote_obj.get("media"))

    return SocialPostResult(
        ok=True,
        platform="x",
        canonical_url=str(tw.get("url") or canonical_url),
        author=author or handle,
        author_handle=handle,
        text=text,
        published_at=created,
        stats=stats,
        quoted_text=q_text,
        quoted_author=q_author,
        media=media[:8],
        backend="fxtwitter",
    )


def parse_x_syndication_json(payload: dict[str, Any], canonical_url: str) -> SocialPostResult:
    """Parse response from cdn.syndication.twimg.com/tweet-result."""
    text = str(payload.get("text") or "").strip()
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    author = str(user.get("name") or "").strip()
    handle = str(user.get("screen_name") or "").strip()
    created = str(payload.get("created_at") or "").strip()
    media: list[SocialMediaItem] = []
    seen_u: set[str] = set()
    for md in (payload.get("mediaDetails") or []):
        if not isinstance(md, dict):
            continue
        u = str(md.get("media_url_https") or md.get("media_url") or "").strip()
        tp = str(md.get("type") or "photo").lower()
        if u.startswith(("http://", "https://")) and u not in seen_u:
            seen_u.add(u)
            media.append(SocialMediaItem(url=u, kind="photo" if tp == "photo" else "video", thumbnail_url=u))
    if not text and not media:
        return SocialPostResult(
            ok=False, platform="x", canonical_url=canonical_url,
            backend="x_syndication", error_code="unavailable", error="Твит не найден через syndication.",
        )
    stats: dict[str, Any] = {}
    if payload.get("favorite_count") is not None:
        stats["likes"] = payload["favorite_count"]
    if payload.get("conversation_count") is not None:
        stats["replies"] = payload["conversation_count"]
    return SocialPostResult(
        ok=True,
        platform="x",
        canonical_url=canonical_url,
        author=author or handle,
        author_handle=handle,
        text=text,
        published_at=created,
        stats=stats,
        media=media[:8],
        backend="x_syndication",
    )


async def extract_x_post(url: str) -> SocialPostResult:
    parsed = canonicalize_x_url(url)
    if not parsed:
        return SocialPostResult(
            ok=False, platform="x", canonical_url=url,
            error_code="unsupported", error="Нераспознанная ссылка X/Twitter (ожидается ссылка на статус /status/ID).",
        )
    canon, user, tid = parsed

    # 1. Primary: FxTwitter public JSON API (fast, rich metadata + direct pbs.twimg.com images)
    fx_url = f"https://api.fxtwitter.com/{user}/status/{tid}"
    try:
        r = await safe_get(
            fx_url,
            max_bytes=512_000,
            timeout=12.0,
            headers={"User-Agent": "SlavikBot/1.0", "Accept": "application/json"},
        )
        if r.status_code == 200:
            data = json.loads(r.text())
            if isinstance(data, dict):
                res = parse_fxtwitter_json(data, canon)
                if res.ok:
                    return res
    except SSRFError as se:
        return SocialPostResult(ok=False, platform="x", canonical_url=canon, error_code="unsupported", error=str(se))
    except Exception as e:
        log.debug("FxTwitter failed for %s: %s", canon, e)

    # 2. Fallback 1: Official X embed syndication endpoint
    syn_url = f"https://cdn.syndication.twimg.com/tweet-result?id={tid}&lang=en&token={_syndication_token(tid)}"
    try:
        r2 = await safe_get(
            syn_url,
            max_bytes=512_000,
            timeout=10.0,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        )
        if r2.status_code == 200:
            data2 = json.loads(r2.text())
            if isinstance(data2, dict):
                res2 = parse_x_syndication_json(data2, canon)
                if res2.ok:
                    return res2
    except Exception as e:
        log.debug("X syndication failed for %s: %s", canon, e)

    # 3. Fallback 2: yt-dlp metadata
    meta = await _yt_dlp_metadata(canon, timeout_s=18.0)
    if meta:
        txt = str(meta.get("description") or meta.get("title") or "").strip()
        med: list[SocialMediaItem] = []
        th = str(meta.get("thumbnail") or "").strip()
        if th.startswith(("http://", "https://")):
            med.append(SocialMediaItem(url=th, kind="photo"))
        if txt or med:
            return SocialPostResult(
                ok=True,
                platform="x",
                canonical_url=canon,
                author=str(meta.get("uploader") or ""),
                author_handle=str(meta.get("uploader_id") or user),
                text=txt,
                stats={k: meta.get(src) for k, src in (("likes", "like_count"), ("retweets", "repost_count")) if meta.get(src) is not None},
                media=med,
                backend="yt_dlp",
            )

    return SocialPostResult(
        ok=False, platform="x", canonical_url=canon,
        backend="fxtwitter+syndication+yt_dlp", error_code="unavailable",
        error="Не удалось прочитать пост X/Twitter (возможно, удалён, защищён или недоступен публично).",
    )


# ------------------------------------------------------------------------------
# TikTok Extractor (official public oEmbed + yt-dlp fallback)
# ------------------------------------------------------------------------------

async def extract_tiktok_post(url: str) -> SocialPostResult:
    canon = canonicalize_tiktok_url(url)
    if not canon:
        return SocialPostResult(
            ok=False, platform="tiktok", canonical_url=url,
            error_code="unsupported", error="Нераспознанная ссылка TikTok.",
        )

    # 1. Official TikTok public oEmbed
    oembed_url = f"https://www.tiktok.com/oembed?url={quote(canon, safe='')}"
    try:
        r = await safe_get(
            oembed_url,
            max_bytes=256_000,
            timeout=10.0,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        )
        if r.status_code == 200:
            data = json.loads(r.text())
            if isinstance(data, dict) and (data.get("title") or data.get("thumbnail_url")):
                med: list[SocialMediaItem] = []
                th = str(data.get("thumbnail_url") or "").strip()
                if th.startswith(("http://", "https://")):
                    med.append(SocialMediaItem(url=th, kind="photo"))
                return SocialPostResult(
                    ok=True,
                    platform="tiktok",
                    canonical_url=canon,
                    author=str(data.get("author_name") or "").strip(),
                    author_handle=str(data.get("author_unique_id") or "").strip(),
                    text=str(data.get("title") or "").strip(),
                    media=med,
                    backend="tiktok_oembed",
                )
    except Exception as e:
        log.debug("TikTok oEmbed failed for %s: %s", canon, e)

    # 2. Fallback: yt-dlp metadata
    meta = await _yt_dlp_metadata(canon, timeout_s=18.0)
    if meta:
        txt = str(meta.get("description") or meta.get("title") or "").strip()
        med = []
        th = str(meta.get("thumbnail") or "").strip()
        if th.startswith(("http://", "https://")):
            med.append(SocialMediaItem(url=th, kind="photo"))
        if txt or med:
            return SocialPostResult(
                ok=True,
                platform="tiktok",
                canonical_url=canon,
                author=str(meta.get("uploader") or meta.get("creator") or ""),
                author_handle=str(meta.get("uploader_id") or ""),
                text=txt,
                stats={k: meta.get(src) for k, src in (("likes", "like_count"), ("views", "view_count"), ("comments", "comment_count")) if meta.get(src) is not None},
                media=med,
                backend="yt_dlp",
            )

    return SocialPostResult(
        ok=False, platform="tiktok", canonical_url=canon,
        backend="tiktok_oembed+yt_dlp", error_code="unavailable",
        error="Не удалось извлечь пост TikTok (возможно, удалён или закрыт).",
    )


# ------------------------------------------------------------------------------
# Telegram Public Post & Channel Feed Extractor (t.me/<ch>/<id>?embed=1 & t.me/s/<ch>)
# ------------------------------------------------------------------------------

_TG_MSG_SPLIT_RE = re.compile(
    r'(?=<div\b[^>]*class="[^"]*\btgme_widget_message\b[^"]*"[^>]*data-post=")',
    re.I,
)
_TG_DATA_POST_RE = re.compile(r'data-post="([A-Za-z][A-Za-z0-9_]{3,31})/(\d{1,12})"', re.I)
_TG_OWNER_NAME_RE = re.compile(r'class="[^"]*tgme_widget_message_owner_name[^"]*"[^>]*>(.*?)</a>', re.I | re.S)
_TG_FWD_NAME_RE = re.compile(r'class="[^"]*tgme_widget_message_forwarded_from_name[^"]*"[^>]*>(.*?)</(?:a|span)>', re.I | re.S)
_TG_TEXT_RE = re.compile(r'class="[^"]*tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', re.I | re.S)
_TG_VIEWS_RE = re.compile(r'class="[^"]*tgme_widget_message_views[^"]*"[^>]*>([^<]+)<', re.I)
_TG_TIME_RE = re.compile(r'<time\b[^>]*datetime="([^"]+)"', re.I)
_TG_PHOTO_BG_RE = re.compile(
    r'class="[^"]*tgme_widget_message_photo_wrap[^"]*"[^>]*style="[^"]*background-image\s*:\s*url\(\s*[\'"]?(https?://[^\'")]+)[\'"]?\s*\)',
    re.I | re.S,
)
_TG_VIDEO_THUMB_RE = re.compile(
    r'class="[^"]*tgme_widget_message_video_thumb[^"]*"[^>]*style="[^"]*background-image\s*:\s*url\(\s*[\'"]?(https?://[^\'")]+)[\'"]?\s*\)',
    re.I | re.S,
)
_TG_VIDEO_SRC_RE = re.compile(r'<video\b[^>]*src="(https?://[^"]+)"', re.I)
_TG_ERROR_RE = re.compile(r'class="[^"]*tgme_widget_message_error[^"]*"[^>]*>(.*?)</div>', re.I | re.S)
_TG_META_RE = re.compile(
    r'<meta\b[^>]+(?:property|name)="([^"]+)"[^>]+content="([^"]*)"',
    re.I,
)
_TG_PAGINATION_RE = re.compile(r'href="([^"]*/s/[^"?]+\?(?:[^"]*&amp;)?(?:before|after)=\d+[^"]*)"', re.I)


def _tg_clean_html_text(fragment: str) -> str:
    if not fragment:
        return ""
    s = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    s = re.sub(r"</p\s*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in s.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _parse_single_tg_message_block(block: str, fallback_channel: str = "", fallback_post_id: str = "") -> Optional[SocialPostResult]:
    m_dp = _TG_DATA_POST_RE.search(block)
    ch = m_dp.group(1) if m_dp else fallback_channel
    pid = m_dp.group(2) if m_dp else fallback_post_id
    if not ch or not pid:
        return None
    canon = f"https://t.me/{ch}/{pid}"

    m_err = _TG_ERROR_RE.search(block)
    if m_err:
        err_txt = _tg_clean_html_text(m_err.group(1))
        err_low = err_txt.lower()
        code = "deleted" if any(k in err_low for k in ("not found", "deleted", "не найден")) else "unavailable"
        return SocialPostResult(
            ok=False, platform="telegram", canonical_url=canon, author_handle=ch,
            backend="telegram_web", error_code=code, error=err_txt or "Публикация недоступна.",
        )

    m_owner = _TG_OWNER_NAME_RE.search(block)
    author = _tg_clean_html_text(m_owner.group(1)) if m_owner else ""
    m_fwd = _TG_FWD_NAME_RE.search(block)
    fwd_author = _tg_clean_html_text(m_fwd.group(1)) if m_fwd else ""

    # Multiple .tgme_widget_message_text divs can appear (e.g., reply quote vs body); take the last/body text
    text_matches = _TG_TEXT_RE.findall(block)
    text = _tg_clean_html_text(text_matches[-1]) if text_matches else ""

    m_time = _TG_TIME_RE.search(block)
    published_at = _html.unescape(m_time.group(1)).strip() if m_time else ""

    stats: dict[str, Any] = {}
    m_views = _TG_VIEWS_RE.search(block)
    if m_views:
        v_s = _html.unescape(m_views.group(1)).strip()
        if v_s:
            stats["views"] = v_s

    media: list[SocialMediaItem] = []
    seen_u: set[str] = set()
    for raw_p in _TG_PHOTO_BG_RE.findall(block):
        pu = _html.unescape(raw_p).strip()
        if pu.startswith(("http://", "https://")) and pu not in seen_u:
            seen_u.add(pu)
            media.append(SocialMediaItem(url=pu, kind="photo"))

    vid_thumbs = [_html.unescape(u).strip() for u in _TG_VIDEO_THUMB_RE.findall(block)]
    vid_srcs = [_html.unescape(u).strip() for u in _TG_VIDEO_SRC_RE.findall(block)]
    dedup_vids: list[str] = []
    for vs in vid_srcs:
        if vs.startswith(("http://", "https://")) and vs not in dedup_vids:
            dedup_vids.append(vs)
    for idx_v, vs in enumerate(dedup_vids):
        th = vid_thumbs[idx_v] if idx_v < len(vid_thumbs) else (vid_thumbs[0] if vid_thumbs else "")
        media.append(SocialMediaItem(url=vs, kind="video", thumbnail_url=th))
    if not dedup_vids:
        for th in vid_thumbs:
            if th.startswith(("http://", "https://")) and th not in seen_u:
                seen_u.add(th)
                media.append(SocialMediaItem(url=th, kind="photo", alt="video_thumb"))

    if not text and not media:
        return SocialPostResult(
            ok=False, platform="telegram", canonical_url=canon, author=author, author_handle=ch,
            published_at=published_at, backend="telegram_web", error_code="empty",
            error="Пост не содержит публичного текста или медиа.",
        )

    return SocialPostResult(
        ok=True,
        platform="telegram",
        canonical_url=canon,
        author=author,
        author_handle=ch,
        text=text,
        published_at=published_at,
        stats=stats,
        quoted_author=fwd_author,
        media=media,
        backend="telegram_web",
    )


def parse_telegram_post_html(
    html_text: str,
    canonical_url: str,
    channel: str,
    post_id: str,
) -> SocialPostResult:
    """Parse a public Telegram post from ?embed=1 or /s/<ch>/<id> HTML."""
    raw = html_text or ""
    m_top_err = _TG_ERROR_RE.search(raw)
    chunks = _TG_MSG_SPLIT_RE.split(raw)
    msg_blocks = [c for c in chunks if _TG_DATA_POST_RE.search(c)]
    target_key = f"{channel.lower()}/{post_id}"
    selected = ""
    for blk in msg_blocks:
        m_dp = _TG_DATA_POST_RE.search(blk)
        if m_dp and f"{m_dp.group(1).lower()}/{m_dp.group(2)}" == target_key:
            selected = blk
            break
    if not selected and msg_blocks:
        selected = msg_blocks[-1]
    if selected:
        parsed = _parse_single_tg_message_block(selected, fallback_channel=channel, fallback_post_id=post_id)
        if parsed is not None:
            return parsed
    if m_top_err:
        err_txt = _tg_clean_html_text(m_top_err.group(1))
        err_low = err_txt.lower()
        code = "deleted" if any(k in err_low for k in ("not found", "deleted", "не найден")) else "unavailable"
        return SocialPostResult(
            ok=False, platform="telegram", canonical_url=canonical_url, author_handle=channel,
            backend="telegram_embed", error_code=code, error=err_txt or "Пост недоступен.",
        )
    return SocialPostResult(
        ok=False, platform="telegram", canonical_url=canonical_url, author_handle=channel,
        backend="telegram_embed", error_code="unavailable",
        error="Публикация Telegram не найдена или недоступна публично.",
    )


def parse_telegram_feed_html(
    html_text: str,
    canonical_url: str,
    channel: str,
) -> SocialFeedResult:
    """Parse a public Telegram channel feed (/s/<channel>) into SocialFeedResult."""
    raw = html_text or ""
    metas = {k.lower(): _html.unescape(v).strip() for k, v in _TG_META_RE.findall(raw)}
    title = metas.get("og:title") or ""
    if title.lower().startswith("telegram: contact @"):
        title = ""
    description = metas.get("og:description") or ""

    chunks = _TG_MSG_SPLIT_RE.split(raw)
    posts: list[SocialPostResult] = []
    agg_media: list[SocialMediaItem] = []
    seen_media: set[str] = set()
    for blk in chunks:
        if not _TG_DATA_POST_RE.search(blk):
            continue
        p = _parse_single_tg_message_block(blk, fallback_channel=channel)
        if p and p.ok:
            posts.append(p)
            for m in p.media:
                if m.url not in seen_media and len(agg_media) < 20:
                    seen_media.add(m.url)
                    agg_media.append(m)

    next_before = ""
    next_after = ""
    for raw_href in _TG_PAGINATION_RE.findall(raw):
        href = _html.unescape(raw_href).strip()
        full_href = f"https://t.me{href}" if href.startswith("/") else href
        if "before=" in full_href and not next_before:
            next_before = full_href
        elif "after=" in full_href and not next_after:
            next_after = full_href

    if not posts:
        return SocialFeedResult(
            ok=False,
            platform="telegram",
            canonical_url=canonical_url,
            author=title,
            author_handle=channel,
            description=description,
            backend="telegram_feed",
            error_code="unavailable",
            error="У канала нет публичной веб-ленты (/s/) или публикации отсутствуют.",
        )

    summary_lines = []
    for p in posts[-8:]:
        snip = (p.text or "").replace("\n", " ").strip()[:200]
        summary_lines.append(f"[{p.canonical_url}] {snip}" if snip else f"[{p.canonical_url}] ({len(p.media)} медиа)")
    return SocialFeedResult(
        ok=True,
        platform="telegram",
        canonical_url=canonical_url,
        author=title or (posts[-1].author if posts else ""),
        author_handle=channel,
        text="\n".join(summary_lines),
        published_at=posts[-1].published_at if posts else "",
        stats={"posts": len(posts)},
        media=agg_media,
        backend="telegram_feed",
        description=description,
        posts=posts,
        next_before=next_before,
        next_after=next_after,
    )


async def extract_telegram_post(url: str) -> SocialPostResult:
    """Extract a public Telegram post (t.me/<ch>/<id>) or public channel feed (t.me/s/<ch>)."""
    if _is_private_telegram_url(url):
        return SocialPostResult(
            ok=False,
            platform="telegram",
            canonical_url=url,
            backend="telegram_web",
            error_code="private",
            error="Приватная ссылка Telegram (инвайт или /c/) недоступна через публичный веб.",
        )
    parsed = canonicalize_telegram_url(url)
    if not parsed:
        return SocialPostResult(
            ok=False,
            platform="telegram",
            canonical_url=url,
            backend="telegram_web",
            error_code="unsupported",
            error="Нераспознанная публичная ссылка Telegram.",
        )
    canon, kind, channel, post_id = parsed
    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
        "Accept-Language": "ru,en;q=0.9",
    }

    if kind == "feed":
        try:
            r = await safe_get(canon, max_bytes=1_500_000, timeout=14.0, headers=headers)
            if r.status_code != 200:
                return SocialFeedResult(
                    ok=False, platform="telegram", canonical_url=canon, author_handle=channel,
                    backend="telegram_feed", error_code=f"http_{r.status_code}",
                    error=f"Telegram вернул HTTP {r.status_code}.",
                )
            return parse_telegram_feed_html(r.text(), canon, channel)
        except SSRFError as se:
            return SocialFeedResult(ok=False, platform="telegram", canonical_url=canon, error_code="unsupported", error=str(se))
        except Exception as e:
            log.debug("Telegram feed fetch failed for %s: %s", canon, e)
            return SocialFeedResult(
                ok=False, platform="telegram", canonical_url=canon, author_handle=channel,
                backend="telegram_feed", error_code="network_error", error=f"Ошибка загрузки Telegram: {type(e).__name__}",
            )

    # kind == "post": 1) try ?embed=1&mode=tme first (fast, lightweight), 2) fallback to /s/<ch>/<id>
    assert post_id is not None
    embed_url = f"https://t.me/{channel}/{post_id}?embed=1&mode=tme"
    last_res: Optional[SocialPostResult] = None
    try:
        r_emb = await safe_get(embed_url, max_bytes=512_000, timeout=12.0, headers=headers)
        if r_emb.status_code == 200:
            res_emb = parse_telegram_post_html(r_emb.text(), canon, channel, post_id)
            if res_emb.ok or res_emb.error_code == "deleted":
                return res_emb
            last_res = res_emb
    except SSRFError as se:
        return SocialPostResult(ok=False, platform="telegram", canonical_url=canon, error_code="unsupported", error=str(se))
    except Exception as e:
        log.debug("Telegram embed failed for %s: %s", canon, e)

    try:
        r_s = await safe_get(f"https://t.me/s/{channel}/{post_id}", max_bytes=1_500_000, timeout=14.0, headers=headers)
        if r_s.status_code == 200:
            res_s = parse_telegram_post_html(r_s.text(), canon, channel, post_id)
            if res_s.ok:
                res_s.backend = "telegram_s_post"
                return res_s
            last_res = res_s
    except Exception as e:
        log.debug("Telegram /s/ post fallback failed for %s: %s", canon, e)

    return last_res or SocialPostResult(
        ok=False, platform="telegram", canonical_url=canon, author_handle=channel,
        backend="telegram_embed+s", error_code="unavailable",
        error="Не удалось прочитать публикацию Telegram (возможно, удалена или канал закрыт).",
    )


async def extract_social_post(url: str) -> Optional[SocialPostResult]:
    """Dispatch Instagram / X / TikTok / Telegram URLs to their dedicated safe extractor; returns None for non-social URLs."""
    plat = detect_social_platform(url)
    if plat == "instagram":
        return await extract_instagram_post(url)
    if plat == "x":
        return await extract_x_post(url)
    if plat == "tiktok":
        return await extract_tiktok_post(url)
    if plat == "telegram":
        return await extract_telegram_post(url)
    return None


async def enrich_social_urls(urls: list[str], *, max_urls: int = 3) -> list[SocialPostResult]:
    """Concurrently extract up to `max_urls` unique supported social URLs (Instagram/X/TikTok)."""
    targets: list[str] = []
    seen: set[str] = set()
    for u in urls:
        us = str(u or "").strip()
        if not us or detect_social_platform(us) is None:
            continue
        if us not in seen:
            seen.add(us)
            targets.append(us)
        if len(targets) >= max_urls:
            break
    if not targets:
        return []
    raw_res = await asyncio.gather(*(extract_social_post(u) for u in targets), return_exceptions=True)
    return [r for r in raw_res if isinstance(r, SocialPostResult) and r.ok]
