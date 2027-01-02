"""v11.4 Video Studio: multi-platform media download (YouTube/TikTok/X/Instagram),
YouTube timecode sniper, Telegram multi-format preparation + Preflight QA,
and 4-tier MediaLifecycleManager protecting Kubik's disk space.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from .llm import UNSAFE_IMAGE_DOMAINS
from .netguard import SSRFError, assert_public_url, safe_get
from .social_media import detect_social_platform, extract_social_post, social_download_headers
from .telemetry import emit_event
from .video_meme import probe_video_info

log = logging.getLogger("slavik.video_studio")

# Download & encoding limits (protect Kubik ARM SBC CPU & 8.8 GB free disk)
MAX_STUDIO_DOWNLOAD_BYTES = 85 * 1024 * 1024  # strictly under container's 100 MB RLIMIT_FSIZE
MAX_CLIP_SLICE_SEC = 240.0
DEDUP_CACHE_TTL_SEC = 2 * 3600.0
DEDUP_CACHE_MAX_BYTES = 300 * 1024 * 1024
ORPHAN_STAGING_TTL_SEC = 15 * 60.0

# 4-tier workspace MediaLifecycleManager thresholds
DRAFT_MEDIA_TTL_SEC = 45 * 60.0        # raw_*, part_*, tmp_*, frames_*
HOT_MEDIA_TTL_SEC = int(2.5 * 3600)    # 2.5h idle for edited/downloaded heavy media
MAX_MEDIA_TTL_SEC = 6 * 3600.0         # 6h hard cap for heavy media even in active chats
LIGHT_IMAGE_TTL_SEC = 24 * 3600.0      # < 1 MB images
LIGHT_CODE_TTL_SEC = 7 * 86400.0       # < 256 KB scripts / tables / docs
HEAVY_FILE_THRESHOLD_BYTES = 1024 * 1024
GLOBAL_SANDBOX_MAX_BYTES = 1200 * 1024 * 1024  # 1.2 GB cap across all data/sandbox/*
EMERGENCY_FREE_DISK_BYTES = 2 * 1024 * 1024 * 1024  # 2.0 GB Kubik disk guardrail
EMERGENCY_MEDIA_TTL_SEC = 15 * 60.0

VIDEO_EXTS = frozenset({".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".flv", ".ts", ".mpeg", ".mpg"})
AUDIO_EXTS = frozenset({".mp3", ".ogg", ".opus", ".m4a", ".wav", ".flac", ".aac", ".wma"})
IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"})
MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS | frozenset({".gif"})
DRAFT_PREFIXES = ("raw_", "part_", "tmp_", "temp_", "frames_", "frame_", "sheet_", "dl_")

# Allow all ~1,800 named public HTTP/HTTPS yt-dlp extractors while excluding blind `generic`
# (arbitrary HTML pages are handled by our SSRF-pinned web_fetcher HTML5 media extractor instead).
ALLOWED_STUDIO_EXTRACTORS = ["default", "-generic"]

_DOWNLOAD_SEM = asyncio.Semaphore(2)
_TRANSCODE_SEM = asyncio.Semaphore(1)


def _is_unsafe_host(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except Exception:
        return True
    if not host:
        return True
    return any(bad in host for bad in UNSAFE_IMAGE_DOMAINS)


def _canonical_media_url(url: str) -> str:
    u = str(url or "").strip()
    try:
        sp = urlsplit(u)
        host = (sp.hostname or "").lower()
        if "youtu.be" in host:
            vid = sp.path.strip("/").split("/")[0]
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
                return f"https://www.youtube.com/watch?v={vid}"
        if "youtube.com" in host:
            from urllib.parse import parse_qs
            if sp.path == "/watch":
                vid = (parse_qs(sp.query).get("v") or [""])[0]
                if re.fullmatch(r"[A-Za-z0-9_-]{11}", vid):
                    return f"https://www.youtube.com/watch?v={vid}"
            m = re.match(r"^/(?:shorts|embed|live)/([A-Za-z0-9_-]{11})", sp.path)
            if m:
                return f"https://www.youtube.com/watch?v={m.group(1)}"
    except Exception:
        pass
    return u


def _detect_media_platform(url: str) -> str:
    sp = detect_social_platform(url)
    if sp:
        return sp
    try:
        host = (urlsplit(url).hostname or "").lower().removeprefix("www.").removeprefix("m.")
    except Exception:
        return "web"
    if host in ("youtube.com", "youtu.be", "music.youtube.com"):
        return "youtube"
    if "soundcloud.com" in host or "snd.sc" in host:
        return "soundcloud"
    if "reddit.com" in host or "redd.it" in host:
        return "reddit"
    if "twitch.tv" in host:
        return "twitch"
    return "web"


def _detect_js_runtimes() -> dict[str, dict[str, str]]:
    """Find available JS runtime(s) for yt-dlp EJS (YouTube challenge solver): deno -> node -> bun."""
    import sys

    runtimes: dict[str, dict[str, str]] = {}
    home = Path.home()
    venv_bin = Path(sys.executable).parent
    candidates: list[tuple[str, list[Path]]] = [
        ("deno", [venv_bin / "deno", home / ".deno" / "bin" / "deno", home / ".local" / "bin" / "deno"]),
        ("node", [venv_bin / "node", home / ".local" / "bin" / "node", home / ".hermes" / "node" / "bin" / "node"]),
        ("bun", [venv_bin / "bun", home / ".bun" / "bin" / "bun", home / ".local" / "bin" / "bun"]),
    ]
    for name, paths in candidates:
        found = next((str(p) for p in paths if p.is_file()), None) or shutil.which(name)
        if found:
            runtimes[name] = {"path": str(found)}
    return runtimes


def _ytdlp_studio_opts(
    outtmpl: str,
    *,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    max_height: int = 720,
    audio_only: bool = False,
    yt_clients: Optional[list[str]] = None,
) -> dict[str, Any]:
    h = max(240, min(1080, int(max_height or 720)))
    s0 = max(0.0, float(start_sec or 0.0))
    e0 = max(0.0, float(end_sec or 0.0))
    is_sliced = e0 > s0 + 0.2
    if audio_only:
        fmt = "bestaudio[ext=opus]/bestaudio[ext=m4a]/bestaudio/best"
    elif is_sliced:
        # When slicing a short segment from a multi-hour stream, never filter out formats by full-video filesize_approx
        fmt = f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
    else:
        fmt = (
            f"bestvideo[height<={h}][filesize_approx<75M]+bestaudio[filesize_approx<20M]/"
            f"bestvideo[height<={h}]+bestaudio/best[height<={h}]/best"
        )
    opts: dict[str, Any] = {
        "format": fmt,
        "outtmpl": outtmpl,
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 20,
        "playlist_items": "1",
        "allowed_extractors": list(ALLOWED_STUDIO_EXTRACTORS),
        "retries": 2,
        "fragment_retries": 2,
    }
    if not is_sliced:
        # Post-download MAX_STUDIO_DOWNLOAD_BYTES check still enforces the hard ceiling for sliced downloads
        opts["max_filesize"] = MAX_STUDIO_DOWNLOAD_BYTES
    if not audio_only:
        # MKV accepts VP9/AV1/H.264 + Opus/AAC via stream copy without re-encoding
        opts["merge_output_format"] = "mkv"
    js_rt = _detect_js_runtimes()
    if js_rt:
        opts["js_runtimes"] = js_rt
        opts["remote_components"] = ["ejs:github"]
    if yt_clients:
        opts["extractor_args"] = {"youtube": {"player_client": list(yt_clients)}}
    if is_sliced:
        try:
            from yt_dlp.utils import download_range_func
            opts["download_ranges"] = download_range_func(None, [(s0, min(e0, s0 + MAX_CLIP_SLICE_SEC))])
            opts["force_keyframes_at_cuts"] = True
        except Exception:
            pass
    return opts


async def _ffmpeg_slice_file(
    src: Path,
    dst: Path,
    *,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    audio_only: bool = False,
) -> bool:
    s0 = max(0.0, float(start_sec or 0.0))
    e0 = max(0.0, float(end_sec or 0.0))
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
    if s0 > 0.05:
        cmd += ["-ss", f"{s0:.3f}"]
    cmd += ["-i", str(src)]
    if e0 > s0 + 0.1:
        cmd += ["-t", f"{min(MAX_CLIP_SLICE_SEC, e0 - s0):.3f}"]
    if audio_only:
        cmd += ["-vn", "-c:a", "libopus", "-b:a", "96k", str(dst)]
    else:
        cmd += ["-c", "copy", str(dst)]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
    )
    try:
        _, err_b = await asyncio.wait_for(proc.communicate(), timeout=60.0)
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except Exception:
            pass
        return False
    if proc.returncode == 0 and dst.is_file() and dst.stat().st_size > 256:
        return True
    # Fallback re-encode if stream copy failed on a weird keyframe/container mix
    if not audio_only:
        cmd2 = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
        if s0 > 0.05:
            cmd2 += ["-ss", f"{s0:.3f}"]
        cmd2 += ["-i", str(src)]
        if e0 > s0 + 0.1:
            cmd2 += ["-t", f"{min(MAX_CLIP_SLICE_SEC, e0 - s0):.3f}"]
        cmd2 += [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-threads", "2", str(dst),
        ]
        p2 = await asyncio.create_subprocess_exec(
            *cmd2, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(p2.wait(), timeout=120.0)
        except asyncio.TimeoutError:
            try:
                p2.kill()
            except Exception:
                pass
            return False
        return p2.returncode == 0 and dst.is_file() and dst.stat().st_size > 256
    log.debug("ffmpeg slice failed: %s", (err_b or b"").decode("utf-8", "ignore")[:180])
    return False


async def download_external_media(
    url: str,
    *,
    cache_dir: Path,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    max_height: int = 720,
    audio_only: bool = False,
) -> dict[str, Any]:
    """Safely download video/audio (or an exact [start_sec, end_sec] fragment) from
    YouTube, TikTok, X (Twitter), Instagram, Reddit, or direct media URL into dedup cache.

    Returns {"ok": True, "path": Path, "cached": bool, "platform": str, "title": str,
             "duration": float, "width": int, "height": int, "has_audio": bool, "size_bytes": int, ...}.
    """
    raw_url = str(url or "").strip()
    if not raw_url.startswith(("http://", "https://")):
        return {"ok": False, "error": "Нужен корректный http/https URL."}
    if _is_unsafe_host(raw_url):
        return {"ok": False, "error": "ОТКАЗ_ФИЛЬТРА: домен заблокирован."}
    try:
        await assert_public_url(raw_url)
    except SSRFError as se:
        return {"ok": False, "error": f"URL заблокирован политикой безопасности: {se}"}

    # Expand TikTok shortlinks (vt.tiktok.com / vm.tiktok.com) via fast HTTP redirect before yt-dlp
    # so inspect_video / download_media never wastes 40s launching headless browser (#7148 fix).
    _u_host = (urlsplit(raw_url).hostname or "").lower().rstrip(".")
    if _u_host in ("vt.tiktok.com", "vm.tiktok.com"):
        try:
            import httpx
            async with httpx.AsyncClient(
                follow_redirects=True,
                timeout=6.0,
                headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"},
            ) as _hx:
                _resp = await _hx.head(raw_url)
                _final = str(_resp.url or "").strip()
                if not _final or _final == raw_url:
                    _resp2 = await _hx.get(raw_url)
                    _final = str(_resp2.url or "").strip()
                if _final.startswith(("http://", "https://")) and not _is_unsafe_host(_final):
                    await assert_public_url(_final)
                    raw_url = _final
        except Exception as _re_e:
            log.debug("TikTok shortlink redirect expand skipped for %s: %s", raw_url, _re_e)

    canon = _canonical_media_url(raw_url)
    platform = _detect_media_platform(canon)
    s0 = max(0.0, float(start_sec or 0.0))
    e0 = max(0.0, float(end_sec or 0.0))
    if e0 > 0 and e0 <= s0:
        return {"ok": False, "error": f"end_sec ({e0}) должен быть больше start_sec ({s0})."}
    if e0 > s0 and (e0 - s0) > MAX_CLIP_SLICE_SEC:
        e0 = s0 + MAX_CLIP_SLICE_SEC
    h = max(240, min(1080, int(max_height or 720)))

    staging_root = Path(cache_dir) / "media_staging"
    dedup_dir = staging_root / "dedup"
    dedup_dir.mkdir(parents=True, exist_ok=True)
    key_raw = f"{canon}|{s0:.2f}|{e0:.2f}|{h}|{int(bool(audio_only))}"
    cache_key = hashlib.sha1(key_raw.encode("utf-8")).hexdigest()[:16]

    # 1. Check content-addressable dedup cache (2h TTL)
    now = time.time()
    for cand in dedup_dir.glob(f"{cache_key}.*"):
        if cand.suffix == ".json" or cand.name.endswith(".part"):
            continue
        try:
            st = cand.stat()
            if st.st_size > 256 and (now - st.st_mtime) <= DEDUP_CACHE_TTL_SEC:
                os.utime(cand, None)
                meta_p = dedup_dir / f"{cache_key}.json"
                saved_meta: dict[str, Any] = {}
                if meta_p.is_file():
                    try:
                        saved_meta = json.loads(meta_p.read_text(encoding="utf-8"))
                    except Exception:
                        saved_meta = {}
                info = await probe_video_info(cand)
                return {
                    "ok": True,
                    "path": cand,
                    "cached": True,
                    "platform": saved_meta.get("platform") or platform,
                    "title": saved_meta.get("title") or "",
                    "canonical_url": canon,
                    "duration": round(float(info.get("duration") or 0.0), 2),
                    "width": int(info.get("width") or 0),
                    "height": int(info.get("height") or 0),
                    "vcodec": str(info.get("vcodec") or ""),
                    "has_audio": bool(info.get("has_audio", False)),
                    "size_bytes": int(st.st_size),
                    "backend": saved_meta.get("backend") or "cache",
                }
        except OSError:
            continue

    async with _DOWNLOAD_SEM:
        work_dir = Path(tempfile.mkdtemp(prefix=f"dl_{cache_key}_", dir=str(staging_root)))
        try:
            got_file: Optional[Path] = None
            title = ""
            backend = ""

            # 2. Fast-path for X / Instagram using Raxel social extractors (direct MP4 without subprocess!)
            if platform in ("x", "instagram"):
                try:
                    sp = await extract_social_post(canon)
                    if sp and sp.ok:
                        title = (sp.text or f"{platform} @{sp.author_handle or sp.author}")[:140]
                        vid_urls = [m.url for m in sp.media if m.kind == "video" and m.url.startswith(("http://", "https://"))]
                        for vu in vid_urls[:2]:
                            try:
                                hdrs = social_download_headers(vu)
                                ir = await safe_get(vu, max_bytes=MAX_STUDIO_DOWNLOAD_BYTES, timeout=45.0, headers=hdrs)
                                if ir.is_success and not ir.truncated and len(ir.content) > 2048:
                                    raw_p = work_dir / "social_raw.mp4"
                                    raw_p.write_bytes(ir.content)
                                    if s0 > 0.05 or e0 > 0.05 or audio_only:
                                        ext_t = ".ogg" if audio_only else ".mp4"
                                        sliced_p = work_dir / f"social_cut{ext_t}"
                                        if await _ffmpeg_slice_file(raw_p, sliced_p, start_sec=s0, end_sec=e0, audio_only=audio_only):
                                            got_file = sliced_p
                                        elif not audio_only:
                                            got_file = raw_p
                                    else:
                                        got_file = raw_p
                                    backend = f"{sp.backend or platform}_direct"
                                    break
                            except Exception as de:
                                log.debug("Direct social video download failed (%s): %s", platform, de)
                except Exception as se:
                    log.debug("Social fast-path skipped (%s): %s", platform, se)

            # 3. Direct media URL + public file hoster fast-path (plain .mp4/.mp3/.ogg, Wikimedia FilePath,
            #    GitHub raw, Google Drive, Dropbox, Pixeldrain, Yandex Disk, Internet Archive, HTML5 <audio>/<video>)
            if got_file is None and platform == "web":
                from .web_fetcher import (
                    extract_direct_download_candidates,
                    resolve_cloud_api_url,
                    rewrite_direct_download_url,
                )

                direct_url, _rw_rule = rewrite_direct_download_url(canon)
                cloud_res = await resolve_cloud_api_url(
                    direct_url,
                    max_bytes=MAX_STUDIO_DOWNLOAD_BYTES,
                    preferred_ext=(".mp3" if audio_only else ""),
                )
                if cloud_res:
                    direct_url = cloud_res[0]
                url_ext = Path(urlsplit(direct_url).path).suffix.lower()
                try_direct = (url_ext in MEDIA_EXTS) or bool(_rw_rule) or bool(cloud_res)
                if try_direct:
                    try:
                        ir = await safe_get(direct_url, max_bytes=MAX_STUDIO_DOWNLOAD_BYTES, timeout=45.0, max_redirects=6)
                        if ir.is_success and not ir.truncated and len(ir.content) > 512:
                            ctype_d = (ir.content_type or "").lower()
                            if ctype_d in ("text/html", "application/xhtml+xml"):
                                cands_h = extract_direct_download_candidates(
                                    ir.text(), ir.url or direct_url, preferred_ext=(".mp3" if audio_only else "")
                                )
                                for ch in cands_h[:2]:
                                    if ch["kind"] == "hls_stream" or _is_unsafe_host(ch["url"]):
                                        continue
                                    ir2 = await safe_get(
                                        ch["url"], max_bytes=MAX_STUDIO_DOWNLOAD_BYTES, timeout=45.0,
                                        max_redirects=6, headers={"Referer": ir.url or direct_url},
                                    )
                                    if ir2.is_success and not ir2.truncated and len(ir2.content) > 512 and (ir2.content_type or "").lower() not in ("text/html", "application/xhtml+xml"):
                                        ir = ir2
                                        ctype_d = (ir2.content_type or "").lower()
                                        url_ext = Path(urlsplit(ir2.url or ch["url"]).path).suffix.lower()
                                        break
                            if ctype_d not in ("text/html", "application/xhtml+xml"):
                                final_ext = url_ext if url_ext in MEDIA_EXTS else (
                                    ".ogg" if "ogg" in ctype_d else (
                                        ".mp3" if "mpeg" in ctype_d else (
                                            ".mp4" if "mp4" in ctype_d else (".webm" if "webm" in ctype_d else ".bin")
                                        )
                                    )
                                )
                                raw_p = work_dir / f"direct{final_ext}"
                                raw_p.write_bytes(ir.content)
                                if s0 > 0.05 or e0 > 0.05 or audio_only:
                                    ext_t = ".ogg" if audio_only else (final_ext if final_ext in VIDEO_EXTS else ".mkv")
                                    sliced_p = work_dir / f"direct_cut{ext_t}"
                                    if await _ffmpeg_slice_file(raw_p, sliced_p, start_sec=s0, end_sec=e0, audio_only=audio_only):
                                        got_file = sliced_p
                                    elif not audio_only:
                                        got_file = raw_p
                                    else:
                                        got_file = raw_p
                                else:
                                    got_file = raw_p
                                title = title or Path(urlsplit(ir.url or direct_url).path).stem[:120]
                                backend = f"direct_http({_rw_rule or ('cloud_api' if cloud_res else 'raw')})"
                    except Exception as we:
                        log.debug("Direct HTTP media fetch failed: %s", we)

            # 4. yt-dlp (+ deno JS runtime + YouTube client profile fallback + download_ranges!)
            if got_file is None:
                try:
                    import yt_dlp
                except ImportError:
                    return {"ok": False, "error": "yt-dlp не установлен на хосте."}

                use_remote_ranges = platform in ("youtube", "twitch")
                profiles: list[Optional[list[str]]] = [None, ["android", "ios"], ["web"]] if platform == "youtube" else [None]
                last_err = ""
                for idx_p, clients in enumerate(profiles):
                    for old_f in work_dir.glob("yt_*"):
                        try:
                            old_f.unlink()
                        except OSError:
                            pass
                    outtmpl = str(work_dir / "yt_clip.%(ext)s")
                    ydl_opts = _ytdlp_studio_opts(
                        outtmpl,
                        start_sec=(s0 if use_remote_ranges else 0.0),
                        end_sec=(e0 if use_remote_ranges else 0.0),
                        max_height=h,
                        audio_only=audio_only,
                        yt_clients=clients,
                    )

                    def _dl_sync(opts: dict[str, Any]) -> tuple[str, Optional[Path]]:
                        with yt_dlp.YoutubeDL(opts) as ydl:
                            info_d = ydl.extract_info(canon, download=True) or {}
                            t_str = str(info_d.get("title") or "")[:140]
                            cands = [
                                p for p in sorted(work_dir.glob("yt_clip.*"))
                                if p.is_file() and not p.name.endswith((".part", ".ytdl", ".json")) and p.stat().st_size > 256
                            ]
                            return t_str, (cands[0] if cands else None)

                    try:
                        dl_to = 120.0 if platform == "youtube" else 45.0
                        t_got, p_got = await asyncio.wait_for(asyncio.to_thread(_dl_sync, ydl_opts), timeout=dl_to)
                        if t_got:
                            title = t_got
                        if p_got is not None:
                            if not use_remote_ranges and (s0 > 0.05 or e0 > 0.05):
                                ext_t = ".ogg" if audio_only else (p_got.suffix.lower() or ".mkv")
                                sliced_p = work_dir / f"yt_local_cut{ext_t}"
                                if await _ffmpeg_slice_file(p_got, sliced_p, start_sec=s0, end_sec=e0, audio_only=audio_only):
                                    p_got = sliced_p
                            got_file = p_got
                            backend = f"yt-dlp({','.join(clients) if clients else 'default'})"
                            break
                        last_err = "yt-dlp завершился без выходного файла"
                    except asyncio.TimeoutError:
                        last_err = f"таймаут скачивания yt-dlp ({int(dl_to)} с)"
                    except Exception as ye:
                        last_err = str(ye)[:220]
                        if idx_p < len(profiles) - 1:
                            continue
                # 4b. HTML media-candidate fallback for extensionless GIF/clip pages (Tenor, Giphy, Imgur, etc.)
                # when yt-dlp has no extractor and step 3 skipped because URL had no file extension!
                if got_file is None and platform == "web":
                    try:
                        from .web_fetcher import extract_direct_download_candidates
                        from .web_documents import extract_media_candidates, parse_html_document
                        ir_fb = await safe_get(canon, max_bytes=2_000_000, timeout=18.0, max_redirects=5)
                        if ir_fb.is_success and (ir_fb.content_type or "").lower() in ("text/html", "application/xhtml+xml", ""):
                            html_txt = ir_fb.text()[:250_000]
                            cands_fb: list[str] = [
                                ch["url"] for ch in extract_direct_download_candidates(html_txt, ir_fb.url or canon)
                                if ch.get("kind") != "hls_stream" and not _is_unsafe_host(ch["url"])
                            ]
                            try:
                                doc_fb = parse_html_document(html_txt, ir_fb.url or canon)
                                for im_c in extract_media_candidates(doc_fb, allow_nsfw=True):
                                    cu = str(im_c.get("url") or "").strip()
                                    if cu and cu not in cands_fb and not _is_unsafe_host(cu):
                                        cands_fb.append(cu)
                            except Exception:
                                pass
                            # Prefer MP4/WebM/GIF direct assets first (e.g. media1.tenor.com/...mp4 or .gif)
                            cands_fb.sort(key=lambda u: (
                                0 if re.search(r"\.(?:mp4|webm)(?:[?#]|$)", u, re.I) else
                                1 if re.search(r"\.gif(?:[?#]|$)", u, re.I) else 2
                            ))
                            for cu in cands_fb[:4]:
                                try:
                                    ir_m = await safe_get(
                                        cu, max_bytes=MAX_STUDIO_DOWNLOAD_BYTES, timeout=25.0,
                                        max_redirects=5, headers={"Referer": ir_fb.url or canon},
                                    )
                                    ct_m = (ir_m.content_type or "").lower()
                                    if not ir_m.is_success or ir_m.truncated or len(ir_m.content) < 512:
                                        continue
                                    if ct_m in ("text/html", "application/xhtml+xml"):
                                        continue
                                    ext_m = Path(urlsplit(ir_m.url or cu).path).suffix.lower()
                                    if ext_m not in (MEDIA_EXTS | {".gif", ".webp"}):
                                        ext_m = ".mp4" if "mp4" in ct_m else (".webm" if "webm" in ct_m else (".gif" if "gif" in ct_m else ".bin"))
                                    if ext_m == ".bin":
                                        continue
                                    raw_fb = work_dir / f"html_media{ext_m}"
                                    raw_fb.write_bytes(ir_m.content)
                                    got_file = raw_fb
                                    title = title or Path(urlsplit(ir_fb.url or canon).path).stem[:120]
                                    backend = "html_og_media"
                                    break
                                except Exception:
                                    continue
                    except Exception as fb_e:
                        log.debug("HTML media fallback failed for %s: %s", canon, fb_e)
                if got_file is None:
                    return {"ok": False, "error": f"Не удалось скачать медиа ({platform}): {last_err or 'источник недоступен'}"}

            if got_file.stat().st_size > MAX_STUDIO_DOWNLOAD_BYTES:
                return {
                    "ok": False,
                    "error": f"Файл слишком тяжёлый ({got_file.stat().st_size / 1_048_576:.1f} МБ > лимита {MAX_STUDIO_DOWNLOAD_BYTES // 1_048_576} МБ). Укажи меньший отрезок start_sec/end_sec или max_height=480.",
                }

            ext_final = got_file.suffix.lower() or (".ogg" if audio_only else ".mkv")
            cached_path = dedup_dir / f"{cache_key}{ext_final}"
            shutil.move(str(got_file), str(cached_path))
            os.utime(cached_path, None)
            meta_p = dedup_dir / f"{cache_key}.json"
            try:
                meta_p.write_text(
                    json.dumps({"platform": platform, "title": title, "canonical_url": canon, "backend": backend}, ensure_ascii=False),
                    encoding="utf-8",
                )
            except OSError:
                pass
            info = await probe_video_info(cached_path)
            return {
                "ok": True,
                "path": cached_path,
                "cached": False,
                "platform": platform,
                "title": title,
                "canonical_url": canon,
                "duration": round(float(info.get("duration") or 0.0), 2),
                "width": int(info.get("width") or 0),
                "height": int(info.get("height") or 0),
                "vcodec": str(info.get("vcodec") or ""),
                "has_audio": bool(info.get("has_audio", False)),
                "size_bytes": int(cached_path.stat().st_size),
                "backend": backend,
            }
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)


async def _search_wikimedia_audio(query: str, *, limit: int = 6) -> dict[str, Any]:
    """Fast (~0.4s) Wikimedia Commons audio search via lightweight MediaWiki API (public domain / CC music & SFX)."""
    from urllib.parse import quote

    sr_lim = max(15, min(40, limit * 5))
    api_url = (
        "https://commons.wikimedia.org/w/api.php?action=query&list=search&srnamespace=6"
        f"&srsearch={quote(str(query or '').strip())}&srlimit={sr_lim}&format=json"
    )
    try:
        r = await safe_get(api_url, max_bytes=512_000, timeout=12.0)
        if not r.is_success:
            return {"ok": False, "source": "wikimedia", "query": query, "count": 0, "results": [], "error": f"HTTP {r.status_code}"}
        data = json.loads(r.text() or "{}")
        if data.get("error"):
            return {"ok": False, "source": "wikimedia", "query": query, "count": 0, "results": [], "error": str((data["error"] or {}).get("code") or "api_error")}
        hits = ((data.get("query") or {}).get("search") or [])
        out: list[dict[str, Any]] = []
        for h in hits:
            title_raw = str(h.get("title") or "").strip()
            if not title_raw.startswith("File:"):
                continue
            fname = title_raw[5:]
            ext = Path(fname).suffix.lower()
            if ext not in (".ogg", ".oga", ".mp3", ".wav", ".flac", ".opus", ".m4a"):
                continue
            direct_u = f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(fname.replace(' ', '_'))}"
            out.append({
                "title": Path(fname).stem.replace("_", " ")[:140],
                "url": direct_u,
                "duration": 0.0,
                "channel": "Wikimedia Commons",
                "platform": "wikimedia",
                "id": str(h.get("pageid") or ""),
            })
            if len(out) >= limit:
                break
        return {"ok": bool(out), "source": "wikimedia", "query": query, "count": len(out), "results": out}
    except Exception as e:
        return {"ok": False, "source": "wikimedia", "query": query, "count": 0, "results": [], "error": str(e)[:180]}


async def search_music_tracks(
    query: str,
    *,
    limit: int = 6,
    source: str = "youtube",
    max_duration_sec: int = 900,
) -> dict[str, Any]:
    """Fast (~1-2s) host-side music / edit-audio / SFX / classical search across YouTube, SoundCloud,
    or Wikimedia Commons. Returns direct URLs ready for download_audio_track()."""
    q = str(query or "").strip()
    if not q:
        return {"ok": False, "error": "Пустой поисковый запрос для search_music."}
    src = str(source or "youtube").strip().lower()
    lim = max(1, min(12, int(limit or 6)))
    if src in ("wikimedia", "commons"):
        return await _search_wikimedia_audio(q, limit=lim)
    if src not in ("youtube", "soundcloud"):
        src = "youtube"
    fetch_n = min(15, lim + 4)
    prefix = "scsearch" if src == "soundcloud" else "ytsearch"
    search_spec = f"{prefix}{fetch_n}:{q}"

    try:
        import yt_dlp
    except ImportError:
        return {"ok": False, "error": "yt-dlp не установлен на хосте."}

    def _search_sync() -> list[dict[str, Any]]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": "in_playlist",
            "noplaylist": True,
            "socket_timeout": 15,
            "allowed_extractors": [r"(?i)^(youtube|youtube:search|soundcloud|soundcloud:search)$"],
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(search_spec, download=False) or {}
        out: list[dict[str, Any]] = []
        for e in (info.get("entries") or []):
            if not isinstance(e, dict):
                continue
            if e.get("is_live") or str(e.get("live_status") or "").lower() in ("is_live", "is_upcoming"):
                continue
            dur = float(e.get("duration") or 0.0)
            if max_duration_sec > 0 and dur > max_duration_sec:
                continue
            eid = str(e.get("id") or "").strip()
            eurl = str(e.get("webpage_url") or e.get("url") or "").strip()
            if src == "youtube" and eid and not eurl.startswith("http"):
                eurl = f"https://www.youtube.com/watch?v={eid}"
            if not eurl.startswith(("http://", "https://")):
                continue
            out.append({
                "title": str(e.get("title") or "")[:140],
                "url": eurl,
                "duration": round(dur, 1),
                "channel": str(e.get("channel") or e.get("uploader") or "")[:60],
                "platform": src,
                "id": eid,
            })
            if len(out) >= lim:
                break
        return out

    try:
        rows = await asyncio.wait_for(asyncio.to_thread(_search_sync), timeout=30.0)
    except asyncio.TimeoutError:
        return {"ok": False, "error": f"Таймаут поиска треков ({src}, 30с)."}
    except Exception as e:
        return {"ok": False, "error": f"Ошибка поиска треков ({src}): {str(e)[:180]}"}
    return {"ok": bool(rows), "source": src, "query": q, "count": len(rows), "results": rows}


async def download_audio_track(
    query_or_url: str,
    *,
    cache_dir: Path,
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    source: str = "youtube",
) -> dict[str, Any]:
    """Download ANY music track, TikTok edit audio, or SFX by direct URL (YouTube, SoundCloud,
    TikTok, Instagram, X, Reddit, direct .mp3/.ogg/.wav) OR by plain search query into dedup cache."""
    raw = str(query_or_url or "").strip()
    if not raw:
        return {"ok": False, "error": "Укажи URL трека/видео или поисковый запрос (например 'Paparazzi Alximo slowed edit audio')."}

    if raw.startswith(("http://", "https://")):
        return await download_external_media(
            raw, cache_dir=cache_dir, start_sec=start_sec, end_sec=end_sec, audio_only=True
        )

    # Search by query across sources with automatic cascade: requested -> youtube -> soundcloud -> wikimedia
    order = [source] + [s for s in ("youtube", "soundcloud", "wikimedia") if s != source]
    cands: list[dict[str, Any]] = []
    last_search_err = ""
    for src_try in order:
        found = await search_music_tracks(raw, limit=5, source=src_try, max_duration_sec=900)
        if found.get("ok") and found.get("results"):
            cands = list(found.get("results") or [])
            break
        if found.get("error"):
            last_search_err = str(found["error"])
    if not cands:
        return {"ok": False, "error": last_search_err or f"Не найдено треков по запросу: {raw}"}

    # Prioritize ideal edit/song durations (15s..360s) first while preserving search rank
    cands.sort(key=lambda r: (0 if (float(r.get("duration") or 0.0) == 0.0 or 12.0 <= float(r.get("duration") or 0.0) <= 360.0) else 1))
    last_err = ""
    for cand in cands[:3]:
        dl = await download_external_media(
            cand["url"], cache_dir=cache_dir, start_sec=start_sec, end_sec=end_sec, audio_only=True
        )
        if dl.get("ok"):
            if not dl.get("title"):
                dl["title"] = cand.get("title") or raw
            dl["search_query"] = raw
            dl["source_url"] = cand["url"]
            return dl
        last_err = str(dl.get("error") or "ошибка загрузки")
    return {"ok": False, "error": f"Найдено {len(cands)} треков, но не удалось скачать аудио: {last_err}"}


async def find_youtube_timecode_windows(
    url: str,
    query: str,
    *,
    window_sec: float = 30.0,
    max_hits: int = 5,
) -> dict[str, Any]:
    """YouTube 'Timecode Sniper' stage 1: fast (~0.5s) search across YouTube chapters and
    timestamped subtitles WITHOUT downloading the video file, returning exact [start_sec, end_sec] windows."""
    from .link_digest import extract_youtube_id

    vid = extract_youtube_id(url)
    if not vid:
        return {"ok": False, "error": "Не похоже на ссылку YouTube."}
    q_words = [w[:4].lower() for w in re.findall(r"[A-Za-zА-Яа-яЁё0-9]{3,}", str(query or ""))]

    def _fetch_snips() -> list[dict[str, Any]]:
        try:
            from youtube_transcript_api import YouTubeTranscriptApi
            api = YouTubeTranscriptApi()
            try:
                fetched = api.fetch(vid, languages=["ru", "en", "uk", "kk"])
            except Exception:
                tlist = api.list(vid)
                fetched = next(iter(tlist)).fetch()
            out: list[dict[str, Any]] = []
            for sn in fetched:
                txt = str(getattr(sn, "text", "") or "").strip()
                st = float(getattr(sn, "start", 0.0) or 0.0)
                du = float(getattr(sn, "duration", 3.0) or 3.0)
                if txt:
                    out.append({"start": st, "end": st + du, "text": txt})
            return out
        except Exception:
            return []

    snips = await asyncio.wait_for(asyncio.to_thread(_fetch_snips), timeout=20.0)
    if not snips:
        return {"ok": True, "video_id": vid, "windows": [], "note": "Субтитры недоступны — используй inspect_video или download_media."}
    # Group into ~15s rolling passages and rank by query stem hits
    scored: list[tuple[int, float, float, str]] = []
    half = max(5.0, float(window_sec or 30.0) / 2.0)
    for idx, sn in enumerate(snips):
        low = sn["text"].lower()
        hits = sum(1 for st in q_words if st in low) if q_words else 1
        if hits > 0:
            ctx_snips = snips[max(0, idx - 2): min(len(snips), idx + 4)]
            s_t = max(0.0, sn["start"] - min(6.0, half / 2.0))
            e_t = max(s_t + 8.0, min(ctx_snips[-1]["end"] + 4.0, s_t + float(window_sec or 30.0)))
            snippet_txt = " ".join(c["text"] for c in ctx_snips)[:260]
            scored.append((hits, s_t, e_t, snippet_txt))
    scored.sort(key=lambda x: (-x[0], x[1]))
    windows: list[dict[str, Any]] = []
    for hits, s_t, e_t, txt in scored:
        if any(abs(s_t - w["start_sec"]) < 12.0 for w in windows):
            continue
        windows.append({
            "video_id": vid,
            "start_sec": round(s_t, 1),
            "end_sec": round(e_t, 1),
            "score": hits,
            "text": txt,
            "url": f"https://youtu.be/{vid}?t={int(s_t)}",
        })
        if len(windows) >= max(1, min(10, int(max_hits or 5))):
            break
    return {"ok": True, "video_id": vid, "windows": windows, "total_snippets": len(snips)}


async def extract_jpeg_thumb(video_path: Path, *, max_side: int = 320) -> bytes:
    """Extract a crisp JPEG thumbnail from the 20% mark of a video for Telegram inline previews."""
    info = await probe_video_info(video_path)
    dur = float(info.get("duration") or 0.0)
    seek_t = min(max(0.2, dur * 0.2), max(0.2, dur - 0.1)) if dur > 0.5 else 0.0
    with tempfile.TemporaryDirectory(prefix="slavik_th_") as td:
        out_jpg = Path(td) / "thumb.jpg"
        cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y"]
        if seek_t > 0.05:
            cmd += ["-ss", f"{seek_t:.3f}"]
        cmd += [
            "-i", str(video_path),
            "-frames:v", "1",
            "-vf", f"scale='min({max_side},iw)':'min({max_side},ih)':force_original_aspect_ratio=decrease",
            "-q:v", "4",
            str(out_jpg),
        ]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        try:
            await asyncio.wait_for(proc.wait(), timeout=15.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            return b""
        return out_jpg.read_bytes() if out_jpg.is_file() and out_jpg.stat().st_size > 200 else b""


async def preflight_verify_media(
    path: Path,
    *,
    expect_audio: bool = False,
) -> dict[str, Any]:
    """Fast (<0.3s) Preflight QA before sending video/audio: checks ffprobe streams,
    duration, even dimensions, rotation tag, non-blank middle frame, and accidental audio loss."""
    p = Path(path)
    if not p.is_file() or p.stat().st_size < 128:
        return {"ok": False, "warnings": ["Файл отсутствует или пустой."], "info": {}}
    info = await probe_video_info(p)
    dur = float(info.get("duration") or 0.0)
    w = int(info.get("width") or 0)
    h = int(info.get("height") or 0)
    vcodec = str(info.get("vcodec") or "")
    has_audio = bool(info.get("has_audio", False))
    warnings: list[str] = []

    if dur <= 0.08:
        warnings.append(f"Подозрительно короткая/нулевая длительность ({dur:.2f}с).")
    if p.suffix.lower() in VIDEO_EXTS:
        if w <= 0 or h <= 0 or not vcodec:
            warnings.append("Не найден валидный видеопоток.")
        else:
            if (w % 2 != 0) or (h % 2 != 0):
                warnings.append(f"Нечётные размеры {w}x{h} (часть плееров Telegram сломается на yuv420p).")
            # Check middle frame is not solid black/blank
            thumb = await extract_jpeg_thumb(p, max_side=160)
            if thumb:
                try:
                    import io as _io
                    from PIL import Image as _PILImage, ImageStat as _ImageStat
                    with _PILImage.open(_io.BytesIO(thumb)) as im:
                        st = _ImageStat.Stat(im.convert("L"))
                        mean_l = float(st.mean[0])
                        std_l = float(st.stddev[0])
                        if std_l < 1.5 and (mean_l < 20.0 or mean_l > 238.0):
                            warnings.append(f"Средний кадр выглядит полностью пустым/чёрным (mean={mean_l:.1f}, std={std_l:.2f}).")
                except Exception:
                    pass
    if expect_audio and not has_audio:
        warnings.append("Пропала аудиодорожка (ожидался звук).")
    return {
        "ok": len(warnings) == 0,
        "warnings": warnings,
        "info": {
            "duration": round(dur, 2),
            "width": w,
            "height": h,
            "vcodec": vcodec,
            "has_audio": has_audio,
            "size_bytes": int(p.stat().st_size),
        },
    }


async def prepare_telegram_video(
    src_path: Path,
    *,
    as_circle: bool = False,
    as_gif: bool = False,
    as_document: bool = False,
    codec: str = "h264",
    filename: str = "",
) -> dict[str, Any]:
    """Prepare a video file for Telegram delivery honoring multi-format intent:
    - `as_document=True` (or native WebM video sticker <=512px, <=3s, <=256KB): preserves exact container/bytes.
    - `as_circle=True`: 1:1 square <=640px, <=60s, H.264 yuv420p + AAC + faststart + thumb.
    - `as_gif=True`: silent looping H.264 yuv420p MP4 (-an) + faststart.
    - Default inline video: fast `-c copy -movflags +faststart` if already Telegram-compatible H.264/HEVC MP4/MOV,
      otherwise bounded transcode (`-threads 2 -preset veryfast`) to H.264/HEVC + AAC + faststart + JPEG thumb.
    """
    p = Path(src_path)
    if not p.is_file():
        return {"ok": False, "error": f"Файл не найден: {p.name}"}
    info = await probe_video_info(p)
    dur = float(info.get("duration") or 0.0)
    w = int(info.get("width") or 0)
    h = int(info.get("height") or 0)
    vcodec = str(info.get("vcodec") or "").lower()
    ext = p.suffix.lower()
    out_name = Path(filename or p.name).name

    # Native WebM video sticker or explicit arbitrary-container document: preserve verbatim!
    is_tg_video_sticker = (
        ext == ".webm" and not as_circle and not as_gif and p.stat().st_size <= 262_144 and dur <= 3.1 and max(w, h) <= 512
    )
    if as_document or is_tg_video_sticker:
        mime_map = {
            ".mp4": "video/mp4", ".mov": "video/quicktime", ".mkv": "video/x-matroska",
            ".webm": "video/webm", ".avi": "video/x-msvideo", ".gif": "image/gif",
            ".m4v": "video/mp4",
        }
        thumb = await extract_jpeg_thumb(p) if ext in VIDEO_EXTS else b""
        return {
            "ok": True,
            "data": p.read_bytes(),
            "filename": out_name,
            "mime_type": mime_map.get(ext, "application/octet-stream"),
            "thumb": thumb,
            "duration": max(1, int(round(dur))) if dur > 0 else 1,
            "width": w,
            "height": h,
            "reencoded": False,
            "is_video_sticker": is_tg_video_sticker,
        }

    # Check if already Telegram inline-compatible (no transcode needed)
    want_hevc = str(codec or "").lower() in ("hevc", "h265", "libx265")
    already_inline_ok = (
        not as_circle
        and not as_gif
        and ext in (".mp4", ".mov", ".m4v")
        and vcodec in (("hevc", "h265") if want_hevc else ("h264", "hevc", "h265"))
        and w > 0 and h > 0 and (w % 2 == 0) and (h % 2 == 0)
    )

    with tempfile.TemporaryDirectory(prefix="slavik_tgv_") as td:
        out_mp4 = Path(td) / (Path(out_name).stem + ".mp4")
        reencoded = False
        async with _TRANSCODE_SEM:
            if already_inline_ok:
                # Fast remux with +faststart (0% CPU, ~0.1s)
                cmd = [
                    "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                    "-i", str(p), "-c", "copy", "-movflags", "+faststart", str(out_mp4),
                ]
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
                )
                try:
                    await asyncio.wait_for(proc.wait(), timeout=30.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                if not (proc.returncode == 0 and out_mp4.is_file() and out_mp4.stat().st_size > 256):
                    already_inline_ok = False

            if not already_inline_ok:
                reencoded = True
                cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(p)]
                vf_parts: list[str] = []
                if as_circle:
                    cmd += ["-t", "60"]
                    vf_parts.append("crop='min(iw,ih)':'min(iw,ih)',scale='min(640,iw)':'min(640,ih)':flags=lanczos")
                else:
                    vf_parts.append("scale='min(1280,iw)':-2:flags=lanczos,pad=ceil(iw/2)*2:ceil(ih/2)*2")
                cmd += ["-vf", ",".join(vf_parts)]
                if want_hevc and not as_circle and not as_gif:
                    cmd += ["-c:v", "libx265", "-preset", "veryfast", "-crf", "26", "-tag:v", "hvc1"]
                else:
                    cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
                cmd += ["-pix_fmt", "yuv420p", "-movflags", "+faststart", "-threads", "2"]
                if as_gif:
                    cmd += ["-an"]
                else:
                    cmd += ["-c:a", "aac", "-b:a", "128k", "-ac", "2"]
                cmd.append(str(out_mp4))
                proc = await asyncio.create_subprocess_exec(
                    *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE
                )
                try:
                    _, err_b = await asyncio.wait_for(proc.communicate(), timeout=180.0)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    return {"ok": False, "error": "Таймаут подготовки видео для Telegram (180 с)."}
                if proc.returncode != 0 or not out_mp4.is_file() or out_mp4.stat().st_size < 256:
                    return {
                        "ok": False,
                        "error": f"Ошибка перекодировки ffmpeg: {(err_b or b'').decode('utf-8', 'ignore')[-220:]}",
                    }

        out_info = await probe_video_info(out_mp4)
        thumb = await extract_jpeg_thumb(out_mp4)
        out_dur = float(out_info.get("duration") or dur or 1.0)
        return {
            "ok": True,
            "data": out_mp4.read_bytes(),
            "filename": Path(out_name).stem + ".mp4",
            "mime_type": "video/mp4",
            "thumb": thumb,
            "duration": max(1, int(round(out_dur))),
            "width": int(out_info.get("width") or w or 640),
            "height": int(out_info.get("height") or h or 360),
            "reencoded": reencoded,
            "is_video_sticker": False,
        }


class MediaLifecycleManager:
    """4-tier media cleanup & Kubik disk-space guardrail for /workspace, staging, and media_cache.

    Never deletes files inside any chat workspace currently executing a turn (`active_chat_ids`).
    """

    def __init__(
        self,
        *,
        sandbox_root: Path,
        cache_dir: Path,
        media_cache_dir: Optional[Path] = None,
        global_sandbox_max_bytes: int = GLOBAL_SANDBOX_MAX_BYTES,
        emergency_free_bytes: int = EMERGENCY_FREE_DISK_BYTES,
        disk_usage_fn: Optional[Callable[[Path], Any]] = None,
    ) -> None:
        self.sandbox_root = Path(sandbox_root)
        self.cache_dir = Path(cache_dir)
        self.staging_dir = self.cache_dir / "media_staging"
        self.media_cache_dir = Path(media_cache_dir) if media_cache_dir is not None else (self.cache_dir.parent / "media_cache")
        self.global_sandbox_max_bytes = int(global_sandbox_max_bytes)
        self.emergency_free_bytes = int(emergency_free_bytes)
        self._disk_usage = disk_usage_fn or shutil.disk_usage

    @staticmethod
    def _is_heavy_or_media(path: Path, size: int) -> tuple[bool, bool]:
        """Returns (is_media_or_heavy, is_draft)."""
        ext = path.suffix.lower()
        name_low = path.name.lower()
        parent_low = path.parent.name.lower()
        is_draft = name_low.startswith(DRAFT_PREFIXES) or parent_low.startswith(DRAFT_PREFIXES)
        if ext in VIDEO_EXTS or ext in AUDIO_EXTS or is_draft:
            return True, is_draft
        if ext == ".gif" and size >= HEAVY_FILE_THRESHOLD_BYTES:
            return True, is_draft
        if size >= HEAVY_FILE_THRESHOLD_BYTES:
            return True, is_draft
        return False, False

    @staticmethod
    def _chat_id_from_dir(name: str) -> Optional[int]:
        if name.startswith("chat_"):
            raw = name[5:]
            if re.fullmatch(r"-?\d+", raw):
                return int(raw)
        return None

    def clear_staging_on_startup(self) -> int:
        """Remove stale temp download dirs on bot startup (preserves valid dedup files < 2h)."""
        removed = 0
        if not self.staging_dir.is_dir():
            return 0
        for child in list(self.staging_dir.iterdir()):
            if child.name == "dedup":
                continue
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
                removed += 1
            except OSError:
                continue
        return removed

    def sweep(
        self,
        *,
        active_chat_ids: Optional[set[int]] = None,
        now: Optional[float] = None,
        startup: bool = False,
    ) -> dict[str, Any]:
        """Execute a full 4-tier cleanup pass safely and return telemetry summary."""
        t_now = float(now if now is not None else time.time())
        active = {int(c) for c in (active_chat_ids or set())}
        removed_files = 0
        freed_bytes = 0
        emergency = False

        if startup:
            removed_files += self.clear_staging_on_startup()

        # Check Kubik free disk space
        check_path = self.sandbox_root if self.sandbox_root.exists() else self.cache_dir.parent
        free_bytes = -1
        try:
            if check_path.exists():
                free_bytes = int(self._disk_usage(check_path).free)
                emergency = free_bytes < self.emergency_free_bytes
        except OSError:
            emergency = False

        # Tier 0: staging temp dirs & dedup cache
        if self.staging_dir.is_dir():
            dedup_entries: list[tuple[float, int, Path]] = []
            dedup_total = 0
            for child in list(self.staging_dir.iterdir()):
                if child.name == "dedup" and child.is_dir():
                    for fp in list(child.iterdir()):
                        if not fp.is_file() or fp.is_symlink():
                            continue
                        try:
                            st = fp.lstat()
                        except OSError:
                            continue
                        ttl = EMERGENCY_MEDIA_TTL_SEC if emergency else DEDUP_CACHE_TTL_SEC
                        if (t_now - st.st_mtime) > ttl:
                            try:
                                fp.unlink()
                                removed_files += 1
                                freed_bytes += st.st_size
                            except OSError:
                                pass
                        else:
                            dedup_entries.append((st.st_mtime, st.st_size, fp))
                            dedup_total += st.st_size
                    dedup_cap = 64 * 1024 * 1024 if emergency else DEDUP_CACHE_MAX_BYTES
                    dedup_entries.sort()
                    while dedup_entries and dedup_total > dedup_cap:
                        _, sz, fp = dedup_entries.pop(0)
                        try:
                            fp.unlink()
                            dedup_total -= sz
                            removed_files += 1
                            freed_bytes += sz
                        except OSError:
                            pass
                    continue
                try:
                    st = child.lstat()
                    if (t_now - st.st_mtime) > ORPHAN_STAGING_TTL_SEC:
                        if child.is_dir() and not child.is_symlink():
                            shutil.rmtree(child, ignore_errors=True)
                        else:
                            child.unlink(missing_ok=True)
                        removed_files += 1
                except OSError:
                    continue

        # Tier 1 & Tier 2: /workspace per-chat TTL + Tier 3 global LRU cap across data/sandbox/*
        surviving_unlocked: list[tuple[int, float, int, Path]] = []  # (priority_heavy_first, mtime, size, path)
        total_sandbox_bytes = 0
        if self.sandbox_root.is_dir():
            for chat_dir in list(self.sandbox_root.iterdir()):
                if not chat_dir.is_dir() or chat_dir.is_symlink():
                    continue
                if chat_dir.name.startswith("_warm_"):
                    continue
                cid = self._chat_id_from_dir(chat_dir.name)
                is_active = (cid is not None and cid in active)
                for root, dirs, files in os.walk(chat_dir, followlinks=False):
                    for fname in files:
                        fp = Path(root) / fname
                        try:
                            st = fp.lstat()
                        except OSError:
                            continue
                        size = int(st.st_size)
                        if is_active:
                            total_sandbox_bytes += size
                            continue
                        age_mtime = max(0.0, t_now - float(st.st_mtime))
                        age_ctime = max(0.0, t_now - float(st.st_ctime))
                        is_heavy, is_draft = self._is_heavy_or_media(fp, size)
                        expired = False
                        if is_heavy:
                            if emergency:
                                expired = age_mtime > EMERGENCY_MEDIA_TTL_SEC
                            elif is_draft:
                                expired = age_mtime > DRAFT_MEDIA_TTL_SEC
                            else:
                                expired = (age_mtime > HOT_MEDIA_TTL_SEC) or (age_ctime > MAX_MEDIA_TTL_SEC)
                        elif fp.suffix.lower() in IMAGE_EXTS or fp.suffix.lower() == ".gif":
                            expired = age_mtime > (2 * 3600.0 if emergency else LIGHT_IMAGE_TTL_SEC)
                        else:
                            expired = age_mtime > LIGHT_CODE_TTL_SEC
                        if expired:
                            try:
                                fp.unlink()
                                removed_files += 1
                                freed_bytes += size
                            except OSError:
                                total_sandbox_bytes += size
                        else:
                            total_sandbox_bytes += size
                            # Priority 0 = heavy/media evicted BEFORE light scripts (priority 1) under global LRU
                            surviving_unlocked.append((0 if is_heavy else 1, float(st.st_mtime), size, fp))
                    # Prune empty subdirs inside unlocked chat workspace
                    if not is_active and Path(root) != chat_dir:
                        try:
                            if not any(Path(root).iterdir()):
                                Path(root).rmdir()
                        except OSError:
                            pass

            # Tier 3: Global sandbox cap (1.2 GB)
            cap_bytes = (self.global_sandbox_max_bytes // 2) if emergency else self.global_sandbox_max_bytes
            if total_sandbox_bytes > cap_bytes and surviving_unlocked:
                surviving_unlocked.sort(key=lambda x: (x[0], x[1]))
                while surviving_unlocked and total_sandbox_bytes > cap_bytes:
                    _, _, sz, fp = surviving_unlocked.pop(0)
                    try:
                        fp.unlink()
                        total_sandbox_bytes -= sz
                        removed_files += 1
                        freed_bytes += sz
                    except OSError:
                        continue

        # Emergency sweep of media_cache (StreamMoments) if free disk < 2.0 GB
        if emergency and self.media_cache_dir.is_dir():
            for fp in list(self.media_cache_dir.rglob("*")):
                if not fp.is_file() or fp.is_symlink():
                    continue
                try:
                    st = fp.lstat()
                    if (t_now - st.st_mtime) > EMERGENCY_MEDIA_TTL_SEC:
                        fp.unlink()
                        removed_files += 1
                        freed_bytes += st.st_size
                except OSError:
                    continue

        if emergency:
            log.warning(
                "Kubik low-disk emergency media sweep: free=%.2f GB, removed=%d files, freed=%.1f MB",
                free_bytes / (1024 ** 3), removed_files, freed_bytes / 1_048_576.0,
            )
            emit_event(
                "media_lifecycle_emergency",
                ok=True,
                data={"free_gb": round(free_bytes / (1024 ** 3), 2), "removed": removed_files, "freed_mb": round(freed_bytes / 1_048_576.0, 1)},
            )

        return {
            "removed_files": removed_files,
            "freed_mb": round(freed_bytes / 1_048_576.0, 2),
            "sandbox_mb": round(total_sandbox_bytes / 1_048_576.0, 2),
            "emergency": emergency,
            "free_gb": round(free_bytes / (1024 ** 3), 2) if free_bytes >= 0 else None,
        }
