"""Universal media discovery & identification helpers (v38.0).

Pure environment capabilities — zero intent heuristics or hardcoded chat logic:
- `extract_video_keyframes`: extract crisp JPEG frames from MP4/WebM/GIF at explicit timestamps or 15%/50%/80%.
- `identify_audio_track`: recognize music/song in any video/audio/voice via `shazamio` + `ffmpeg`.
- `search_videos_ytdlp` / `extract_youtube_full_meta`: YouTube search (with durations/thumbnails) and full
  video descriptions + top/pinned comments via `yt_dlp`.
- `danbooru_tag_search` / `safebooru_tag_search`: structured art/comic lookup with Danbooru autocomplete tag
  resolution, anonymous 2-tag API compliance, client-side SFW rating filtering, and original X/Pixiv sources.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional, Sequence
from urllib.parse import quote_plus

import httpx

from .llm import is_hard_banned_web_query_or_url, is_unsafe_web_query_or_url
from .netguard import check_url_static

log = logging.getLogger("slavik.media_identify")

_BOORU_HEADERS = {
    "User-Agent": "SlavikBot/3.8 (structured art lookup; contact: slavik-bot)",
    "Accept": "application/json",
}


def _probe_video_duration_sync(path: str) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        r = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if r.returncode == 0 and r.stdout.strip():
            v = float(r.stdout.strip())
            return v if v > 0 else 0.0
    except Exception:
        pass
    return 0.0


def _extract_video_keyframes_sync(
    raw_video: bytes,
    frame_secs: Optional[Sequence[float]] = None,
    count: int = 3,
) -> list[tuple[float, bytes]]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not raw_video:
        return []
    out: list[tuple[float, bytes]] = []
    with tempfile.TemporaryDirectory(prefix="slavik_vframes_") as td:
        in_p = Path(td) / "input.bin"
        in_p.write_bytes(raw_video)
        dur = _probe_video_duration_sync(str(in_p))
        targets: list[float] = []
        if frame_secs:
            for fs in list(frame_secs)[:4]:
                try:
                    fv = max(0.0, float(fs))
                    if dur > 0.5:
                        fv = min(max(0.0, dur - 0.15), fv)
                    targets.append(round(fv, 2))
                except (TypeError, ValueError):
                    continue
        if not targets:
            n_f = max(1, min(4, int(count or 3)))
            if dur >= 2.0:
                fracs = [0.15, 0.50, 0.80] if n_f == 3 else [(i + 1) / (n_f + 1) for i in range(n_f)]
                targets = [round(dur * f, 2) for f in fracs]
            else:
                targets = [0.0]
        seen_t: set[float] = set()
        for idx, ts in enumerate(targets):
            if ts in seen_t:
                continue
            seen_t.add(ts)
            out_p = Path(td) / f"frame_{idx}.jpg"
            cmd = [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{ts:.2f}",
                "-i", str(in_p),
                "-frames:v", "1",
                "-q:v", "2",
                str(out_p),
            ]
            try:
                r = subprocess.run(cmd, capture_output=True, timeout=12)
                if r.returncode == 0 and out_p.is_file() and out_p.stat().st_size > 256:
                    out.append((ts, out_p.read_bytes()))
            except Exception:
                continue
    return out


async def extract_video_keyframes(
    raw_video: bytes,
    *,
    frame_secs: Optional[Sequence[float]] = None,
    count: int = 3,
) -> list[tuple[float, bytes]]:
    return await asyncio.to_thread(_extract_video_keyframes_sync, raw_video, frame_secs, count)


def _extract_audio_clip_sync(raw_media: bytes, start_sec: float = 0.0, duration_sec: float = 18.0) -> Optional[bytes]:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not raw_media:
        return None
    with tempfile.TemporaryDirectory(prefix="slavik_audid_") as td:
        in_p = Path(td) / "media.bin"
        out_p = Path(td) / "clip.mp3"
        in_p.write_bytes(raw_media)
        dur = _probe_video_duration_sync(str(in_p))
        ss = max(0.0, float(start_sec or 0.0))
        if ss == 0.0 and dur > 12.0:
            ss = round(min(4.0, dur * 0.15), 2)
        cmd = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{ss:.2f}",
            "-t", f"{max(4.0, min(25.0, float(duration_sec or 18.0))):.1f}",
            "-i", str(in_p),
            "-vn", "-ac", "2", "-ar", "44100", "-b:a", "128k",
            str(out_p),
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=15)
            if r.returncode == 0 and out_p.is_file() and out_p.stat().st_size > 2048:
                return out_p.read_bytes()
        except Exception:
            pass
    return None


async def identify_audio_track(
    raw_media: bytes,
    *,
    start_sec: float = 0.0,
    duration_sec: float = 18.0,
    timeout: float = 18.0,
) -> dict[str, Any]:
    """Identify background music/song in a video or audio clip via `shazamio`."""
    try:
        from shazamio import Shazam  # type: ignore[import-not-found]
    except ImportError:
        return {"ok": False, "status": "shazamio_not_installed"}
    clip = await asyncio.to_thread(_extract_audio_clip_sync, raw_media, start_sec, duration_sec)
    if not clip:
        return {"ok": False, "status": "no_audio_track"}
    shazam = None
    try:
        shazam = Shazam()
        if hasattr(shazam, "recognize"):
            res = await asyncio.wait_for(shazam.recognize(clip), timeout=timeout)
        else:
            res = await asyncio.wait_for(shazam.recognize_song(clip), timeout=timeout)
    except asyncio.TimeoutError:
        return {"ok": False, "status": "timeout"}
    except Exception as exc:
        log.debug("shazamio recognize failed: %s", exc)
        return {"ok": False, "status": f"error:{type(exc).__name__}"}
    finally:
        if shazam is not None:
            _seen_close: set[int] = set()
            for _obj in (
                getattr(shazam, "http_client", None),
                getattr(getattr(shazam, "http_client", None), "_client", None),
                getattr(getattr(shazam, "http_client", None), "client", None),
                getattr(getattr(shazam, "http_client", None), "_session", None),
                getattr(shazam, "_client", None),
                getattr(shazam, "_session", None),
            ):
                if _obj is None or id(_obj) in _seen_close:
                    continue
                _seen_close.add(id(_obj))
                _close_fn = getattr(_obj, "close", None)
                if callable(_close_fn):
                    try:
                        _maybe = _close_fn()
                        if asyncio.iscoroutine(_maybe):
                            await _maybe
                    except Exception:
                        pass
    track = res.get("track") if isinstance(res, dict) else None
    if not isinstance(track, dict) or not track.get("title"):
        return {"ok": False, "status": "no_match"}
    title = str(track.get("title") or "").strip()[:140]
    artist = str(track.get("subtitle") or "").strip()[:120]
    shazam_url = str(track.get("url") or "").strip()
    album = ""
    year = ""
    for sec in (track.get("sections") or ()):
        if isinstance(sec, dict) and sec.get("type") == "SONG":
            for md in (sec.get("metadata") or ()):
                if not isinstance(md, dict):
                    continue
                mt = str(md.get("title") or "").lower()
                mv = str(md.get("text") or "").strip()
                if mt == "album" and not album:
                    album = mv[:120]
                elif mt == "released" and not year:
                    year = mv[:16]
    genre = str(((track.get("genres") or {}).get("primary") or "")).strip()[:60]
    return {
        "ok": True,
        "status": "matched",
        "title": title,
        "artist": artist,
        "album": album,
        "year": year,
        "genre": genre,
        "shazam_url": shazam_url,
        "query": f"{artist} - {title}".strip(" -"),
    }


def _extract_youtube_full_meta_sync(
    url: str,
    *,
    include_comments: bool = True,
    max_comments: int = 6,
) -> dict[str, Any]:
    try:
        import yt_dlp  # type: ignore[import-not-found]
    except ImportError:
        return {"ok": False, "error": "yt_dlp_not_installed"}
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "socket_timeout": 12,
    }
    if include_comments and max_comments > 0:
        opts["getcomments"] = True
        opts["extractor_args"] = {
            "youtube": {
                "max_comments": [str(max(1, min(12, int(max_comments)))), "all", "0", "0"],
                "comment_sort": ["top"],
            }
        }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:
        if include_comments:
            # Retry without comments if comment extraction fails
            return _extract_youtube_full_meta_sync(url, include_comments=False, max_comments=0)
        return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:160]}"}
    if not isinstance(info, dict):
        return {"ok": False, "error": "empty_info"}
    raw_comments = info.get("comments") or []
    comments_out: list[dict[str, Any]] = []
    for cm in raw_comments[: max_comments]:
        if not isinstance(cm, dict):
            continue
        txt_c = re.sub(r"\s+", " ", str(cm.get("text") or "")).strip()[:420]
        if not txt_c:
            continue
        comments_out.append({
            "author": str(cm.get("author") or "")[:64],
            "is_pinned": bool(cm.get("is_pinned")),
            "likes": int(cm.get("like_count") or 0),
            "text": txt_c,
        })
    # Put pinned comments first
    comments_out.sort(key=lambda x: (not x["is_pinned"], -x["likes"]))
    return {
        "ok": True,
        "url": str(info.get("webpage_url") or url),
        "title": str(info.get("title") or "")[:200],
        "uploader": str(info.get("uploader") or info.get("channel") or "")[:100],
        "channel_url": str(info.get("channel_url") or info.get("uploader_url") or ""),
        "upload_date": str(info.get("upload_date") or ""),
        "duration_sec": int(info.get("duration") or 0),
        "view_count": int(info.get("view_count") or 0),
        "description": str(info.get("description") or "").strip()[:5000],
        "tags": [str(t)[:60] for t in (info.get("tags") or ())[:20]],
        "thumbnail": str(info.get("thumbnail") or ""),
        "comments": comments_out,
    }


async def extract_youtube_full_meta(
    url: str,
    *,
    include_comments: bool = True,
    max_comments: int = 6,
    timeout: float = 20.0,
) -> dict[str, Any]:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(_extract_youtube_full_meta_sync, url, include_comments=include_comments, max_comments=max_comments),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        return {"ok": False, "error": "timeout"}


def _search_videos_ytdlp_sync(query: str, max_results: int = 6) -> list[dict[str, Any]]:
    try:
        import yt_dlp  # type: ignore[import-not-found]
    except ImportError:
        return []
    q = str(query or "").strip()
    if not q:
        return []
    lim = max(1, min(12, int(max_results or 6)))
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "extract_flat": True,
        "socket_timeout": 12,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"ytsearch{lim}:{q}", download=False)
    except Exception as exc:
        log.debug("yt_dlp ytsearch failed: %s", exc)
        return []
    entries = (info or {}).get("entries") or []
    out: list[dict[str, Any]] = []
    for e in entries[:lim]:
        if not isinstance(e, dict):
            continue
        vid = str(e.get("id") or "").strip()
        u = str(e.get("url") or "").strip()
        if u and not u.startswith("http") and vid:
            u = f"https://www.youtube.com/watch?v={vid}"
        elif not u and vid:
            u = f"https://www.youtube.com/watch?v={vid}"
        if not u or not check_url_static(u)[0]:
            continue
        thumbs = e.get("thumbnails") or []
        thumb = str(e.get("thumbnail") or (thumbs[-1].get("url") if thumbs and isinstance(thumbs[-1], dict) else "") or "")
        dur = int(e.get("duration") or 0)
        views = int(e.get("view_count") or 0)
        out.append({
            "url": u,
            "title": str(e.get("title") or vid)[:180],
            "uploader": str(e.get("channel") or e.get("uploader") or "")[:100],
            "duration_sec": dur,
            "view_count": views,
            "thumbnail": thumb,
        })
    return out


async def search_videos_ytdlp(query: str, *, max_results: int = 6, timeout: float = 16.0) -> list[dict[str, Any]]:
    try:
        return await asyncio.wait_for(asyncio.to_thread(_search_videos_ytdlp_sync, query, max_results), timeout=timeout)
    except asyncio.TimeoutError:
        return []


def _booru_safe(url: str, extra: str, allow_nsfw: bool) -> bool:
    if not url or not check_url_static(url)[0]:
        return False
    # Always enforce hard-banned content (CSAM/gore/extremism) on both URL and metadata/tags
    if is_hard_banned_web_query_or_url(f"{url} {extra}")[0]:
        return False
    if allow_nsfw:
        return True
    # For already rating-verified SFW booru posts (rating in g/s), scan the tags/artist/caption
    # without letting the booru host name itself falsely trip the generic site blocklist.
    if is_unsafe_web_query_or_url(extra)[0]:
        return False
    return True


async def _resolve_danbooru_tag(client: httpx.AsyncClient, phrase: str) -> str:
    """Resolve a free-text phrase (e.g. 'nice nature' or 'ha-go') to its canonical Danbooru tag via autocomplete."""
    clean = re.sub(r"\s+", " ", str(phrase or "").strip()).lower()
    if not clean:
        return ""
    if re.fullmatch(r"[a-z0-9_()-]+", clean) and "_" in clean:
        return clean
    try:
        r = await client.get(
            "https://danbooru.donmai.us/autocomplete.json",
            params={"search[query]": clean.replace(" ", "_"), "search[type]": "tag_query", "limit": 5},
        )
        if r.status_code == 200:
            arr = r.json()
            if isinstance(arr, list) and arr:
                first = arr[0]
                if isinstance(first, dict) and first.get("value"):
                    return str(first["value"]).strip()
    except Exception:
        pass
    return re.sub(r"[^a-z0-9_()-]+", "_", clean).strip("_")


async def danbooru_tag_search(
    query: str,
    *,
    max_results: int = 12,
    allow_nsfw: bool = False,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Search Danbooru JSON API with automatic tag normalization and anonymous 2-tag limit compliance.
    Filters SFW ratings (`g`/`s`) and extra query tokens client-side to avoid Danbooru HTTP 422."""
    raw_q = re.sub(r"\bsite:\S+", " ", str(query or ""), flags=re.I).strip()
    if not raw_q:
        return {"images": [], "status": "empty", "errors": []}
    # Preserve explicit snake_case booru tags if given; otherwise resolve phrases/tokens cleanly
    raw_toks = [t.strip() for t in re.split(r"[\s,]+", raw_q) if t.strip() and len(t.strip()) >= 2]
    # Drop pure filler/language words that aren't booru tags
    stop = frozenset({"art", "fanart", "illustration", "image", "picture", "meme", "pixiv", "twitter", "danbooru", "safebooru", "арт", "картинка", "оригинал", "мем"})
    toks = [t for t in raw_toks if t.lower() not in stop and re.search(r"[a-zA-Z0-9]", t)]
    if not toks:
        return {"images": [], "status": "empty", "errors": []}

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=_BOORU_HEADERS) as client:
        resolved_tags: list[str] = []
        extra_filter_toks: list[str] = []
        # Try bigrams first for 2-word character/vehicle names (e.g. "nice nature", "agnes tachyon", "type 95")
        i = 0
        while i < len(toks):
            t_cur = toks[i]
            if "_" in t_cur:
                resolved_tags.append(t_cur.lower())
                i += 1
                continue
            if i + 1 < len(toks) and "_" not in toks[i + 1]:
                pair_tag = await _resolve_danbooru_tag(client, f"{t_cur} {toks[i + 1]}")
                if pair_tag and ("_" in pair_tag or "(" in pair_tag) and pair_tag != f"{t_cur.lower()}_{toks[i + 1].lower()}":
                    resolved_tags.append(pair_tag)
                    i += 2
                    continue
            one_tag = await _resolve_danbooru_tag(client, t_cur)
            if one_tag:
                resolved_tags.append(one_tag)
            i += 1

        # Deduplicate while preserving order; Danbooru anonymous API caps at 2 tags!
        uniq_tags = list(dict.fromkeys(t for t in resolved_tags if t))
        if not uniq_tags:
            return {"images": [], "status": "empty", "errors": []}
        api_tags = uniq_tags[:2]
        extra_filter_toks = [t.lower().split("(")[0].strip("_") for t in uniq_tags[2:]]

        try:
            r = await client.get(
                "https://danbooru.donmai.us/posts.json",
                params={"tags": " ".join(api_tags), "limit": 40},
            )
            if r.status_code != 200:
                return {"images": [], "status": f"http_{r.status_code}", "errors": [f"danbooru http_{r.status_code}"]}
            posts = r.json()
            if not isinstance(posts, list):
                return {"images": [], "status": "empty", "errors": []}
        except Exception as exc:
            return {"images": [], "status": f"error:{type(exc).__name__}", "errors": [str(exc)[:140]]}

    images: list[dict[str, Any]] = []
    # Sort posts that match extra client-side tokens first
    scored_posts: list[tuple[int, dict[str, Any]]] = []
    for p in posts:
        if not isinstance(p, dict):
            continue
        rating = str(p.get("rating") or "g").lower()
        if not allow_nsfw and rating not in ("g", "s"):
            continue
        file_u = str(p.get("file_url") or p.get("large_file_url") or "").strip()
        if not file_u:
            continue
        tag_str = str(p.get("tag_string") or "").lower()
        extra_hits = sum(1 for ft in extra_filter_toks if ft and ft in tag_str)
        scored_posts.append((extra_hits, p))
    scored_posts.sort(key=lambda x: (-x[0], -int(x[1].get("score") or 0)))

    for _hits, p in scored_posts:
        file_u = str(p.get("file_url") or p.get("large_file_url") or "").strip()
        post_id = int(p.get("id") or 0)
        post_u = f"https://danbooru.donmai.us/posts/{post_id}" if post_id else file_u
        orig_src = str(p.get("source") or "").strip()
        artist = str(p.get("tag_string_artist") or "").strip()[:80]
        chars = str(p.get("tag_string_character") or "").strip()[:120]
        title = f"Danbooru #{post_id}" + (f" by {artist}" if artist else "")
        desc_bits = [b for b in (f"перс: {chars}" if chars else "", f"автор: {artist}" if artist else "", f"источник: {orig_src}" if orig_src.startswith("http") else "") if b]
        desc = " | ".join(desc_bits)
        if not _booru_safe(file_u, f"{artist} {chars} {p.get('tag_string_general') or ''}", allow_nsfw):
            continue
        images.append({
            "url": file_u,
            "thumbnail_url": str(p.get("preview_file_url") or ""),
            "source_url": orig_src if orig_src.startswith(("http://", "https://")) else post_u,
            "post_url": post_u,
            "title": title,
            "description": desc,
            "author": artist,
            "width": int(p.get("image_width") or 0),
            "height": int(p.get("image_height") or 0),
            "detected_via": "booru_api",
        })
        if len(images) >= max_results:
            break
    return {"images": images, "status": "ok" if images else "empty", "errors": [], "queries": [" ".join(api_tags)]}


async def safebooru_tag_search(
    query: str,
    *,
    max_results: int = 10,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """Search Safebooru SFW JSON API (no 2-tag limit)."""
    raw_q = re.sub(r"\bsite:\S+", " ", str(query or ""), flags=re.I).strip()
    stop = frozenset({"art", "fanart", "illustration", "image", "picture", "meme", "pixiv", "twitter", "danbooru", "safebooru"})
    toks = [
        re.sub(r"[^a-z0-9_()-]+", "_", t.lower()).strip("_")
        for t in re.split(r"[\s,]+", raw_q)
        if t.strip() and t.lower() not in stop and re.search(r"[a-zA-Z0-9]", t)
    ]
    toks = [t for t in toks if len(t) >= 2][:4]
    if not toks:
        return {"images": [], "status": "empty", "errors": []}
    tag_q = " ".join(toks)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=_BOORU_HEADERS) as client:
        try:
            r = await client.get(
                f"https://safebooru.org/index.php?page=dapi&s=post&q=index&json=1&tags={quote_plus(tag_q)}&limit={min(25, max_results * 2)}"
            )
            if r.status_code != 200 or not r.text.strip():
                return {"images": [], "status": "empty", "errors": []}
            posts = r.json()
            if not isinstance(posts, list):
                return {"images": [], "status": "empty", "errors": []}
        except Exception as exc:
            return {"images": [], "status": f"error:{type(exc).__name__}", "errors": [str(exc)[:140]]}

    images: list[dict[str, Any]] = []
    for p in posts:
        if not isinstance(p, dict):
            continue
        directory = str(p.get("directory") or "").strip()
        image_name = str(p.get("image") or "").strip()
        if not directory or not image_name:
            continue
        file_u = f"https://safebooru.org/images/{directory}/{image_name}"
        post_id = int(p.get("id") or 0)
        post_u = f"https://safebooru.org/index.php?page=post&s=view&id={post_id}" if post_id else file_u
        tags_s = str(p.get("tags") or "")[:160]
        if not _booru_safe(file_u, tags_s, allow_nsfw=False):
            continue
        images.append({
            "url": file_u,
            "source_url": post_u,
            "post_url": post_u,
            "title": f"Safebooru #{post_id}",
            "description": tags_s,
            "width": int(p.get("width") or 0),
            "height": int(p.get("height") or 0),
            "detected_via": "booru_api",
        })
        if len(images) >= max_results:
            break
    return {"images": images, "status": "ok" if images else "empty", "errors": [], "queries": [tag_q]}
