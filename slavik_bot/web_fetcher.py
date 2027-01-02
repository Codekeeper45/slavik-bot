"""Universal 5-engine SSRF-safe public file, media & gallery downloader (v42.1).

Engine cascade (zero CAPTCHA bypass, strict public-IP SSRF checks on every hop):
  1. Deterministic URL rewrites & official public APIs:
     Wikimedia Commons, GitHub (blob / releases / repo archive), GitLab, Gist, HuggingFace,
     Google Drive, Google Docs/Sheets/Slides export, Dropbox, Yandex Disk, Internet Archive,
     Pixeldrain, Pastebin, SourceForge, Gofile, MediaFire.
  2. Domain-aware SSRF-pinned httpx (`netguard.safe_get`: polite RFC UA for Wikimedia/Archive,
     modern Chrome UA elsewhere + profile-switch retry on 403/406/429/503).
  3. `curl_cffi` Chrome TLS/JA3/HTTP2 impersonation (fast fallback for Cloudflare/CDN TLS checks).
  4. HTML5 embedded asset extraction (`<audio>`, `<video>`, `<source>`, `og:audio/video`,
     `<a download>`, MediaFire button, direct file links, HLS `.m3u8`) + `yt-dlp` (~1,800 sites)
     + `gallery-dl` (~350 art/image/comic/gallery sites).
  5. Live Camofox Firefox browser context (`browser.fetch_bytes_via_browser`) for JS/cookie gates.
"""
from __future__ import annotations

import asyncio
import html as _html
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

from .netguard import (
    BROWSER_UA,
    POLITE_BOT_UA,
    SafeResponse,
    SSRFError,
    assert_public_url,
    check_url_static,
    safe_get,
)

_DIRECT_FILE_EXTS = frozenset({
    # Audio
    ".mp3", ".ogg", ".opus", ".m4a", ".wav", ".flac", ".aac", ".mid", ".midi",
    # Video
    ".mp4", ".webm", ".mkv", ".mov", ".m4v", ".gif",
    # Images
    ".png", ".jpg", ".jpeg", ".webp", ".svg", ".bmp", ".tiff", ".avif", ".heic",
    # Documents, Archives, Binaries, Fonts, 3D
    ".pdf", ".zip", ".tar", ".gz", ".tgz", ".7z", ".rar", ".epub", ".fb2", ".djvu",
    ".docx", ".xlsx", ".pptx", ".csv", ".tsv", ".json", ".xml", ".txt", ".md",
    ".apk", ".exe", ".deb", ".appimage", ".dmg", ".ttf", ".otf", ".woff2",
    ".obj", ".stl", ".glb", ".gltf",
})
_AUDIO_EXTS = frozenset({".mp3", ".ogg", ".opus", ".m4a", ".wav", ".flac", ".aac"})
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mkv", ".mov", ".m4v", ".m3u8"})
_GALLERY_MEDIA_EXTS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".mp4", ".webm", ".mkv", ".mov",
    ".mp3", ".ogg", ".flac", ".wav", ".m4a", ".pdf", ".zip",
})
_MEDIA_HOST_HINTS = (
    "youtube.com", "youtu.be", "music.youtube.com",
    "soundcloud.com", "snd.sc",
    "bandcamp.com",
    "tiktok.com", "vt.tiktok.com", "vm.tiktok.com",
    "instagram.com",
    "x.com", "twitter.com", "fxtwitter.com", "vxtwitter.com",
    "reddit.com", "redd.it", "v.redd.it",
    "vimeo.com", "dailymotion.com", "twitch.tv", "clips.twitch.tv",
    "vk.com", "vkvideo.ru", "rutube.ru", "bilibili.com", "nicovideo.jp",
    "freesound.org", "mixcloud.com", "audiomack.com", "newgrounds.com",
    "streamable.com", "coub.com", "rumble.com", "odysee.com", "kick.com",
    "ok.ru", "dzen.ru", "pinterest.com", "pin.it", "imgur.com", "tumblr.com",
    "archive.org",
)
_GALLERY_HOST_HINTS = (
    "pixiv.net", "danbooru.donmai.us", "gelbooru.com", "safebooru.org",
    "deviantart.com", "artstation.com", "pinterest.com", "pin.it",
    "imgur.com", "tumblr.com", "mangadex.org", "flickr.com",
    "zerochan.net", "konachan.com", "konachan.net", "yande.re",
    "newgrounds.com", "behance.net", "furaffinity.net", "kemono.su",
    "reddit.com", "x.com", "twitter.com", "instagram.com",
)


def is_media_platform_url(url: str) -> bool:
    """True when URL belongs to a known audio/video/social platform best handled by yt-dlp."""
    try:
        host = (urlsplit(url or "").hostname or "").lower().removeprefix("www.").removeprefix("m.")
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in _MEDIA_HOST_HINTS)


def is_gallery_platform_url(url: str) -> bool:
    """True when URL belongs to an art/image/comic/album platform supported by gallery-dl."""
    try:
        host = (urlsplit(url or "").hostname or "").lower().removeprefix("www.").removeprefix("m.")
    except Exception:
        return False
    return any(host == h or host.endswith("." + h) for h in _GALLERY_HOST_HINTS)


def rewrite_direct_download_url(url: str, *, preferred_ext: str = "") -> tuple[str, str]:
    """Deterministically rewrite well-known public file-viewer URLs into direct download URLs.

    Returns `(rewritten_url, rule_name)` where `rule_name == ""` when unchanged.
    """
    raw = str(url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return raw, ""
    sp = urlsplit(raw)
    host = (sp.hostname or "").lower().removeprefix("www.")
    path = sp.path or ""
    pref = preferred_ext.lower().lstrip(".")

    # 1. Wikimedia Commons / Wikipedia File: pages -> Special:FilePath/<filename>
    if host.endswith(("wikimedia.org", "wikipedia.org")):
        m_w = re.match(r"^/wiki/(?:File|Файл|Image|Media):(.+)$", path)
        if m_w:
            return f"https://{sp.netloc}/wiki/Special:FilePath/{m_w.group(1)}", "wikimedia_filepath"
        m_redir = re.match(r"^/wiki/Special:Redirect/file/(.+)$", path)
        if m_redir:
            return f"https://{sp.netloc}/wiki/Special:FilePath/{m_redir.group(1)}", "wikimedia_filepath"

    # 2. GitHub blob view -> raw.githubusercontent.com; repo tree -> archive zip
    if host == "github.com":
        m_gh = re.match(r"^/([^/]+)/([^/]+)/blob/([^/]+/.+)$", path)
        if m_gh:
            owner, repo, rest = m_gh.groups()
            return f"https://raw.githubusercontent.com/{owner}/{repo}/{rest}", "github_raw"
        m_tree = re.match(r"^/([^/]+)/([^/]+)/tree/([^/]+)/?$", path)
        if m_tree:
            owner, repo, branch = m_tree.groups()
            return f"https://github.com/{owner}/{repo}/archive/refs/heads/{branch}.zip", "github_branch_zip"

    # 3. GitHub Gist -> /raw
    if host == "gist.github.com":
        m_gs = re.match(r"^/([^/]+)/([0-9a-f]{8,40})/?$", path)
        if m_gs:
            return f"https://gist.githubusercontent.com/{m_gs.group(1)}/{m_gs.group(2)}/raw", "gist_raw"

    # 4. GitLab blob view -> /-/raw/
    if host == "gitlab.com" and "/-/blob/" in path:
        return urlunsplit((sp.scheme, sp.netloc, path.replace("/-/blob/", "/-/raw/", 1), sp.query, "")), "gitlab_raw"

    # 5. HuggingFace blob -> resolve
    if host == "huggingface.co" and "/blob/" in path:
        return urlunsplit((sp.scheme, sp.netloc, path.replace("/blob/", "/resolve/", 1), sp.query, "")), "huggingface_resolve"

    # 6. Google Docs / Sheets / Slides -> official public export URL
    if host == "docs.google.com":
        m_doc = re.match(r"^/(document|spreadsheets|presentation)/d/([A-Za-z0-9_-]{10,})", path)
        if m_doc:
            kind_g, doc_id = m_doc.groups()
            if kind_g == "document":
                fmt = pref if pref in ("pdf", "docx", "txt", "odt", "rtf", "epub") else "pdf"
            elif kind_g == "spreadsheets":
                fmt = pref if pref in ("xlsx", "csv", "tsv", "pdf", "ods") else "xlsx"
            else:
                fmt = pref if pref in ("pptx", "pdf", "odp", "txt") else "pptx"
            return f"https://docs.google.com/{kind_g}/d/{doc_id}/export?format={fmt}", f"google_{kind_g}_export"

    # 7. Google Drive public file link -> direct usercontent download
    if host == "drive.google.com":
        m_gd = re.match(r"^/file/d/([A-Za-z0-9_-]{10,})", path)
        fid = m_gd.group(1) if m_gd else (parse_qs(sp.query).get("id") or [""])[0]
        if fid and re.fullmatch(r"[A-Za-z0-9_-]{10,}", fid):
            return f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t", "gdrive_direct"

    # 8. Dropbox shared file link -> dl=1
    if host == "dropbox.com" and path.startswith(("/s/", "/scl/fi/")):
        q = parse_qs(sp.query, keep_blank_values=True)
        q["dl"] = ["1"]
        new_q = urlencode([(k, v) for k, vs in q.items() for v in vs])
        return urlunsplit(("https", "www.dropbox.com", path, new_q, "")), "dropbox_dl1"

    # 9. Pixeldrain viewer -> direct API file endpoint
    if host == "pixeldrain.com":
        m_pd = re.match(r"^/u/([A-Za-z0-9_-]{4,})$", path)
        if m_pd:
            return f"https://pixeldrain.com/api/file/{m_pd.group(1)}?download", "pixeldrain_direct"

    # 10. Pastebin -> raw text
    if host == "pastebin.com":
        m_pb = re.match(r"^/([A-Za-z0-9]{6,12})$", path)
        if m_pb and m_pb.group(1).lower() not in ("raw", "dl", "archive", "faq", "pro", "tools"):
            return f"https://pastebin.com/raw/{m_pb.group(1)}", "pastebin_raw"

    # 11. SourceForge file page -> direct /download redirector
    if host == "sourceforge.net" and "/projects/" in path and "/files/" in path and not path.endswith("/download"):
        if "." in Path(path).name:
            return urlunsplit(("https", "sourceforge.net", path.rstrip("/") + "/download", "", "")), "sourceforge_download"

    return raw, ""


async def resolve_cloud_api_url(
    url: str,
    *,
    max_bytes: int = 48 * 1024 * 1024,
    preferred_ext: str = "",
    get_fn: Callable[..., Awaitable[SafeResponse]] = safe_get,
) -> Optional[tuple[str, str, str]]:
    """Resolve official public metadata/download APIs (Yandex Disk, Internet Archive, GitHub Releases,
    Gofile) into `(direct_url, filename, rule)`."""
    raw = str(url or "").strip()
    sp = urlsplit(raw)
    host = (sp.hostname or "").lower().removeprefix("www.")
    path = sp.path or ""
    pref = preferred_ext.lower().lstrip(".")

    # 1. Yandex Disk public link API (official, unauthenticated for public shares)
    if host in ("disk.yandex.ru", "disk.yandex.com", "yadi.sk"):
        api_url = f"https://cloud-api.yandex.net/v1/disk/public/resources/download?public_key={quote(raw, safe='')}"
        try:
            r = await get_fn(api_url, max_bytes=256_000, timeout=12.0)
            if r.is_success:
                data = json.loads(r.text() or "{}")
                href = str(data.get("href") or "").strip()
                if href.startswith(("http://", "https://")) and check_url_static(href)[0]:
                    return href, "", "yandex_disk_api"
        except Exception:
            return None

    # 2. GitHub Releases page (`/owner/repo/releases` or `/releases/latest` or `/releases/tag/<tag>`)
    if host == "github.com":
        m_rel = re.match(r"^/([^/]+)/([^/]+)/releases(?:/(?:latest|tag/([^/]+)))?/?$", path)
        if m_rel:
            owner, repo, tag = m_rel.groups()
            api_rel = (
                f"https://api.github.com/repos/{owner}/{repo}/releases/tags/{quote(tag)}"
                if tag
                else f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
            )
            try:
                r = await get_fn(
                    api_rel,
                    max_bytes=512_000,
                    timeout=12.0,
                    headers={"Accept": "application/vnd.github+json", "User-Agent": POLITE_BOT_UA},
                )
                if r.is_success:
                    data = json.loads(r.text() or "{}")
                    assets = [a for a in (data.get("assets") or []) if isinstance(a, dict)]
                    cands_gh: list[tuple[int, int, str, str]] = []
                    for a in assets:
                        dl_u = str(a.get("browser_download_url") or "").strip()
                        aname = str(a.get("name") or "").strip()
                        sz = int(a.get("size") or 0)
                        if not dl_u or not aname or sz > max_bytes or aname.endswith((".sha256", ".sig", ".asc", ".blockmap")):
                            continue
                        ext = Path(aname).suffix.lower()
                        prio = 0 if (pref and ext == "." + pref) else (1 if ext in (".zip", ".apk", ".tar", ".gz", ".pdf", ".exe", ".deb") else 5)
                        cands_gh.append((prio, sz or 10**9, dl_u, aname))
                    if cands_gh:
                        cands_gh.sort(key=lambda x: (x[0], x[1]))
                        return cands_gh[0][2], cands_gh[0][3], "github_release_asset"
                    zipball = str(data.get("zipball_url") or "").strip()
                    if zipball.startswith("https://"):
                        return zipball, f"{repo}-{data.get('tag_name') or 'latest'}.zip", "github_release_zipball"
            except Exception:
                return None

    # 3. Gofile public share (`gofile.io/d/<id>`) -> official guest account + contents API
    if host == "gofile.io":
        m_gf = re.match(r"^/d/([A-Za-z0-9_-]{4,})$", path)
        if m_gf:
            content_id = m_gf.group(1)
            try:
                import httpx
                async with httpx.AsyncClient(timeout=12.0, headers={"User-Agent": BROWSER_UA}) as hc:
                    acc_r = await hc.post("https://api.gofile.io/accounts")
                    token = str(((acc_r.json() or {}).get("data") or {}).get("token") or "").strip()
                    if token:
                        c_r = await hc.get(
                            f"https://api.gofile.io/contents/{content_id}",
                            headers={"Authorization": f"Bearer {token}"},
                        )
                        children = (((c_r.json() or {}).get("data") or {}).get("children") or {})
                        if isinstance(children, dict):
                            for ch in children.values():
                                if isinstance(ch, dict) and ch.get("type") == "file" and str(ch.get("link") or "").startswith("https://"):
                                    sz = int(ch.get("size") or 0)
                                    if sz <= max_bytes and check_url_static(ch["link"])[0]:
                                        return str(ch["link"]), str(ch.get("name") or ""), "gofile_api"
            except Exception:
                return None

    # 4. Internet Archive item page `/details/<id>` -> official `/metadata/<id>` JSON API
    if host == "archive.org" and path.startswith("/details/"):
        ident = path[len("/details/"):].strip("/").split("/")[0]
        if ident and re.fullmatch(r"[A-Za-z0-9._-]{2,120}", ident):
            meta_url = f"https://archive.org/metadata/{ident}"
            try:
                r = await get_fn(
                    meta_url,
                    max_bytes=2_000_000,
                    timeout=12.0,
                    headers={"User-Agent": POLITE_BOT_UA},
                )
                if not r.is_success:
                    return None
                data = json.loads(r.text() or "{}")
                files = data.get("files") if isinstance(data, dict) else None
                if not isinstance(files, list):
                    return None
                ranked: list[tuple[int, int, str]] = []
                ext_prio = {
                    ".mp3": 1, ".ogg": 2, ".m4a": 3, ".flac": 4, ".wav": 5,
                    ".mp4": 6, ".webm": 7, ".pdf": 8, ".epub": 9, ".zip": 10,
                }
                for f in files:
                    if not isinstance(f, dict):
                        continue
                    fname = str(f.get("name") or "").strip()
                    if not fname or fname.endswith(("_meta.xml", "_files.xml", "_meta.sqlite", ".torrent", ".png", ".jpg", ".afpk")):
                        continue
                    ext = Path(fname).suffix.lower()
                    if ext not in _DIRECT_FILE_EXTS:
                        continue
                    try:
                        sz = int(f.get("size") or 0)
                    except (TypeError, ValueError):
                        sz = 0
                    if sz > max_bytes:
                        continue
                    p_score = 0 if (pref and ext == "." + pref) else ext_prio.get(ext, 20)
                    ranked.append((p_score, sz or 10**9, fname))
                if ranked:
                    ranked.sort(key=lambda x: (x[0], x[1]))
                    best_name = ranked[0][2]
                    direct = f"https://archive.org/download/{ident}/{quote(best_name, safe='/')}"
                    return direct, Path(best_name).name, "archive_org_metadata"
            except Exception:
                return None

    return None


async def curl_cffi_get(
    url: str,
    *,
    max_bytes: int = 48 * 1024 * 1024,
    timeout: float = 35.0,
    max_redirects: int = 6,
    headers: Optional[dict[str, str]] = None,
    impersonate: str = "chrome",
) -> Optional[SafeResponse]:
    """SSRF-safe Chrome TLS/JA3/HTTP2 GET via `curl_cffi` (returns None if curl_cffi is not installed).

    Every redirect hop is validated against `assert_public_url` before following, and body size is
    strictly capped while streaming.
    """
    try:
        from curl_cffi.requests import AsyncSession
    except ImportError:
        return None
    try:
        from curl_cffi import CurlOpt
        _resolve_opt = getattr(CurlOpt, "RESOLVE", None)
    except Exception:
        _resolve_opt = None

    from .netguard import resolve_public_ips

    cur = str(url or "").strip()
    hops: list[str] = []
    cap = max(1, int(max_bytes))
    base_headers = dict(headers or {})
    async with asyncio.timeout(max(2.0, float(timeout))):
        async with AsyncSession(impersonate=impersonate, timeout=timeout, allow_redirects=False) as s:
            for _ in range(max_redirects + 1):
                await assert_public_url(cur)
                req_kw: dict[str, Any] = {"headers": base_headers, "stream": True}
                if _resolve_opt is not None:
                    sp = urlsplit(cur)
                    host = (sp.hostname or "").strip().lower()
                    if host:
                        port = sp.port or (443 if sp.scheme == "https" else 80)
                        ips = await resolve_public_ips(host)
                        if ips:
                            pin_ip = f"[{ips[0]}]" if ":" in ips[0] else ips[0]
                            req_kw["curl_options"] = {_resolve_opt: [f"{host}:{port}:{pin_ip}"]}
                r = await s.get(cur, **req_kw)
                try:
                    hdrs = {str(k).lower(): str(v) for k, v in r.headers.items()}
                    if r.status_code in (301, 302, 303, 307, 308) and hdrs.get("location"):
                        hops.append(cur)
                        cur = urljoin(cur, hdrs["location"])
                        continue
                    buf = bytearray()
                    truncated = False
                    async for chunk in r.aiter_content(chunk_size=16384):
                        if not chunk:
                            continue
                        room = cap - len(buf)
                        if room <= 0:
                            truncated = True
                            break
                        if len(chunk) > room:
                            buf.extend(chunk[:room])
                            truncated = True
                            break
                        buf.extend(chunk)
                    return SafeResponse(
                        url=cur,
                        status_code=int(r.status_code),
                        headers=hdrs,
                        content=bytes(buf),
                        truncated=truncated,
                        redirects=hops,
                    )
                finally:
                    try:
                        await r.aclose()
                    except Exception:
                        pass
    raise SSRFError("Слишком много редиректов (curl_cffi)")


def extract_direct_download_candidates(
    html_text: str,
    base_url: str,
    *,
    preferred_ext: str = "",
) -> list[dict[str, Any]]:
    """Extract high-confidence embedded direct file / media URLs from an HTML landing page.

    Zero LLM calls, pure deterministic structural parsing:
    - MediaFire direct button (`id="downloadButton"`, `download*.mediafire.com`)
    - `<audio src=...>`, `<video src=...>`, `<source src=...>`
    - `<meta property="og:audio|og:video" content=...>`
    - `<a ... download ... href=...>`
    - Direct links to downloadable file extensions & HLS `.m3u8` streams
    """
    text = str(html_text or "")[:350_000]
    if not text:
        return []
    pref = preferred_ext.lower().lstrip(".")
    base_clean = str(base_url or "").strip()
    seen: set[str] = set()
    cands: list[dict[str, Any]] = []

    def _add(raw_u: str, kind: str, score: int) -> None:
        u = _html.unescape(str(raw_u or "").strip()).strip("\"'")
        if not u or u.startswith(("data:", "javascript:", "blob:", "mailto:", "#")):
            return
        full = urljoin(base_clean, u)
        if not full.startswith(("http://", "https://")) or full == base_clean:
            return
        if not check_url_static(full)[0]:
            return
        if full in seen:
            return
        ext = Path(unquote(urlsplit(full).path)).suffix.lower()
        if ext in (".css", ".js", ".ico", ".woff", ".woff2", ".eot", ".map"):
            return
        low_full = full.lower()
        if any(noise in low_full for noise in ("/favicon", "sprite", "doubleclick", "google-analytics", "googletagmanager")):
            return
        bonus = 30 if (pref and ext == "." + pref) else 0
        if ext in _AUDIO_EXTS:
            bonus += 12
        elif ext in _VIDEO_EXTS:
            bonus += 10
        elif ext in (".pdf", ".zip", ".apk", ".epub", ".docx", ".xlsx"):
            bonus += 8
        seen.add(full)
        cands.append({"url": full, "kind": kind, "ext": ext, "score": score + bonus})

    # 0. MediaFire direct download button
    for m in re.finditer(r"https?://download\d*\.mediafire\.com/[^\s'\"<>]+", text, flags=re.I):
        _add(m.group(0), "mediafire_direct", 110)

    # 1. Explicit HTML5 media tags (<audio>, <video>, <source>)
    for m in re.finditer(r"<(?:audio|video|source)\b[^>]*\bsrc\s*=\s*['\"]([^'\"]+)['\"]", text, flags=re.I):
        _add(m.group(1), "html5_media", 100)

    # 2. OpenGraph audio/video direct URLs
    for m in re.finditer(
        r"<meta\b[^>]*(?:property|name)\s*=\s*['\"](?:og:audio(?::secure_url|:url)?|og:video(?::secure_url|:url)?)['\"][^>]*content\s*=\s*['\"]([^'\"]+)['\"]",
        text,
        flags=re.I,
    ):
        _add(m.group(1), "og_media", 90)
    for m in re.finditer(
        r"<meta\b[^>]*content\s*=\s*['\"]([^'\"]+)['\"][^>]*(?:property|name)\s*=\s*['\"](?:og:audio(?::secure_url|:url)?|og:video(?::secure_url|:url)?)['\"]",
        text,
        flags=re.I,
    ):
        _add(m.group(1), "og_media", 90)

    # 3. Anchor tags with explicit `download` attribute
    for m in re.finditer(r"<a\b[^>]*\bdownload\b[^>]*\bhref\s*=\s*['\"]([^'\"]+)['\"]", text, flags=re.I):
        _add(m.group(1), "download_attr", 85)
    for m in re.finditer(r"<a\b[^>]*\bhref\s*=\s*['\"]([^'\"]+)['\"][^>]*\bdownload\b", text, flags=re.I):
        _add(m.group(1), "download_attr", 85)

    # 4. Wikimedia original file link (`upload.wikimedia.org/wikipedia/commons/...`)
    for m in re.finditer(
        r"href\s*=\s*['\"]((?:https?:)?//upload\.wikimedia\.org/[^'\"]+\.(?:ogg|oga|mp3|wav|flac|mp4|webm|pdf|svg|png|jpg|jpeg))['\"]",
        text,
        flags=re.I,
    ):
        u_wm = m.group(1)
        if u_wm.startswith("//"):
            u_wm = "https:" + u_wm
        _add(u_wm, "wikimedia_direct", 95)

    # 5. Direct downloadable file links inside `<a href="...">`
    for m in re.finditer(r"<a\b[^>]*\bhref\s*=\s*['\"]([^'\"]+)['\"]", text, flags=re.I):
        raw_h = m.group(1)
        ext = Path(unquote(urlsplit(urljoin(base_clean, _html.unescape(raw_h))).path)).suffix.lower()
        if ext in _DIRECT_FILE_EXTS and ext not in (".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif"):
            _add(raw_h, "direct_link", 70)

    # 6. HLS stream URLs (`.m3u8`) in HTML / inline JSON
    for m in re.finditer(r"https?://[^\s'\"<>\\]+?\.m3u8(?:\?[^\s'\"<>\\]*)?", text, flags=re.I):
        _add(m.group(0), "hls_stream", 65)

    cands.sort(key=lambda x: -int(x["score"]))
    return cands[:8]


async def download_gallery_items(
    url: str,
    *,
    max_items: int = 10,
    max_bytes_per_file: int = 48 * 1024 * 1024,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Download up to `max_items` original images/media from 350+ gallery & art platforms via `gallery-dl`
    (Pixiv, Danbooru, Gelbooru, Safebooru, DeviantArt, ArtStation, Pinterest, Imgur, Tumblr, Reddit,
    MangaDex, X/Twitter, Instagram, Flickr, Wikimedia, etc.) into a staging directory.

    Strictly SSRF-checked before invocation; never reads host user configs (`--ignore-config`).
    Returns `{"ok": True, "files": [Path, ...], "temp_dir": Path, "backend": "gallery-dl"}` (caller
    must clean up `temp_dir` after moving desired files to `/workspace`).
    """
    raw = str(url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return {"ok": False, "error": "Нужен корректный http/https URL галереи"}
    try:
        await assert_public_url(raw)
    except SSRFError as se:
        return {"ok": False, "error": f"URL заблокирован: {se}"}

    lim = max(1, min(20, int(max_items or 10)))
    # Fast-path JSON/oEmbed art resolver (DeviantArt oEmbed, ArtStation JSON, Pixiv AJAX, Zerochan JSON)
    # Completes in <1s without spawning 60s gallery-dl subprocesses!
    try:
        from .art_platforms import host_download_semaphore, resolve_art_platform_url
        from .social_media import social_download_headers
        resolved = await resolve_art_platform_url(raw, timeout=min(15.0, float(timeout)))
        if resolved and resolved.get("images"):
            td_fast = Path(tempfile.mkdtemp(prefix="slavik_artfast_"))
            fast_files: list[Path] = []
            for idx_r, img_u in enumerate(list(resolved["images"])[:lim], 1):
                try:
                    hdrs = dict(social_download_headers(img_u))
                    if resolved.get("referer") and "Referer" not in hdrs:
                        hdrs["Referer"] = str(resolved["referer"])
                    hsem = host_download_semaphore(img_u)
                    if hsem is not None:
                        async with hsem:
                            ir = await safe_get(img_u, max_bytes=max_bytes_per_file, timeout=20.0, headers=hdrs or None)
                    else:
                        ir = await safe_get(img_u, max_bytes=max_bytes_per_file, timeout=20.0, headers=hdrs or None)
                    if ir.is_success and not ir.truncated and 128 <= len(ir.content) <= max_bytes_per_file:
                        ext_r = Path(urlsplit(ir.url or img_u).path).suffix.lower()
                        if ext_r not in _GALLERY_MEDIA_EXTS:
                            ct_r = (ir.content_type or "").lower()
                            ext_r = ".png" if "png" in ct_r else (".webp" if "webp" in ct_r else (".gif" if "gif" in ct_r else ".jpg"))
                        site_s = re.sub(r"[^a-z0-9]+", "_", str(resolved.get("site") or "art").lower()).strip("_")
                        auth_s = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(resolved.get("author") or "artist"))[:36].strip("_") or "artist"
                        out_p = td_fast / f"{idx_r:02d}_{site_s}_{auth_s}{ext_r}"
                        out_p.write_bytes(ir.content)
                        fast_files.append(out_p)
                except Exception:
                    continue
            if fast_files:
                return {
                    "ok": True,
                    "files": fast_files,
                    "temp_dir": td_fast,
                    "backend": f"art_api({resolved.get('site', 'fast')})",
                    "author": str(resolved.get("author") or ""),
                    "author_url": str(resolved.get("author_url") or ""),
                    "work_url": str(resolved.get("work_url") or raw),
                    "title": str(resolved.get("title") or ""),
                }
            shutil.rmtree(td_fast, ignore_errors=True)
    except Exception:
        pass

    gdl_bin = shutil.which("gallery-dl") or str(Path(sys.executable).parent / "gallery-dl")
    use_module = not Path(gdl_bin).is_file()
    if use_module:
        try:
            import gallery_dl  # noqa: F401
        except ImportError:
            return {"ok": False, "error": "gallery-dl не установлен на хосте"}

    from .netguard import default_ua_for_url

    td = Path(tempfile.mkdtemp(prefix="slavik_gdl_"))
    cmd = (
        [sys.executable, "-m", "gallery_dl"] if use_module else [gdl_bin]
    ) + [
        "--ignore-config",
        "--no-part",
        "--range", f"1-{lim}",
        "--filesize-max", f"{max(1, max_bytes_per_file // 1_048_576)}M",
        "-o", f"user-agent={default_ua_for_url(raw)}",
        "-D", str(td),
        raw,
    ]
    _safe_env_keys = ("PATH", "LANG", "LC_ALL", "HOME", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR")
    sub_env = {k: v for k, v in os.environ.items() if k in _safe_env_keys and v}
    sub_env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
            env=sub_env,
        )
        try:
            _out, err_b = await asyncio.wait_for(proc.communicate(), timeout=max(10.0, float(timeout)))
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            shutil.rmtree(td, ignore_errors=True)
            return {"ok": False, "error": f"таймаут gallery-dl ({int(timeout)}с)"}

        files = [
            p for p in sorted(td.rglob("*"))
            if p.is_file()
            and not p.name.endswith((".part", ".json"))
            and p.suffix.lower() in _GALLERY_MEDIA_EXTS
            and 128 <= p.stat().st_size <= max_bytes_per_file
        ][:lim]
        if not files:
            err_tail = (err_b or b"").decode("utf-8", "ignore").strip()[-220:]
            shutil.rmtree(td, ignore_errors=True)
            return {"ok": False, "error": err_tail or "gallery-dl не нашёл файлов по этой ссылке"}
        return {"ok": True, "files": files, "temp_dir": td, "backend": "gallery-dl"}
    except Exception as exc:
        shutil.rmtree(td, ignore_errors=True)
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:180]}"}
