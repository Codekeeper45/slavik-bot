"""Smart Link / YouTube / GitHub / PDF Digest Engine (Our #6):
Extracts transcripts from YouTube, repo metadata + README from GitHub, text from PDFs via pypdf,
or full article text via SSRF-safe safe_get / Tavily, and produces 5 crisp bullet takeaways + verdict.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import re
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from pypdf import PdfReader

from .llm import LLMClient
from .netguard import SSRFError, html_to_text, safe_get
from .pinterest import get_pinterest_client, is_pinterest_url, parse_board_ref
from .social_media import detect_social_platform, extract_social_post

log = logging.getLogger("slavik.link_digest")

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def extract_youtube_id(url: str) -> str:
    try:
        u = urlparse(url.strip())
        host = (u.hostname or "").lower().removeprefix("www.")
        if host == "youtu.be":
            vid = u.path.strip("/").split("/")[0]
            return vid if _YT_ID_RE.match(vid) else ""
        if host in ("youtube.com", "m.youtube.com", "music.youtube.com"):
            if u.path == "/watch":
                vid = (parse_qs(u.query).get("v") or [""])[0]
                return vid if _YT_ID_RE.match(vid) else ""
            parts = [p for p in u.path.strip("/").split("/") if p]
            if len(parts) >= 2 and parts[0] in ("shorts", "embed", "live"):
                return parts[1] if _YT_ID_RE.match(parts[1]) else ""
    except Exception:
        pass
    return ""


def _fetch_yt_transcript_sync(video_id: str) -> tuple[str, str]:
    """Fetch YouTube transcript synchronously (called via asyncio.to_thread)."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        api = YouTubeTranscriptApi()
        langs = ["ru", "en", "uk", "kk"]
        try:
            fetched = api.fetch(video_id, languages=langs)
            txt = " ".join(getattr(sn, "text", "") or "" for sn in fetched)
            lang = getattr(fetched, "language_code", "auto")
            return txt.strip(), str(lang)
        except Exception:
            tlist = api.list(video_id)
            for tr in tlist:
                fetched = tr.fetch()
                txt = " ".join(getattr(sn, "text", "") or "" for sn in fetched)
                if txt.strip():
                    return txt.strip(), str(getattr(tr, "language_code", "auto"))
    except Exception as e:
        log.debug("YouTube transcript fetch failed for %s: %s", video_id, e)
    return "", ""


def _extract_pdf_text_sync(raw: bytes, max_pages: int = 35, max_chars: int = 28000) -> tuple[str, int]:
    reader = PdfReader(io.BytesIO(raw))
    total_pages = len(reader.pages)
    chunks: list[str] = []
    cur = 0
    for idx in range(min(total_pages, max_pages)):
        try:
            ptxt = (reader.pages[idx].extract_text() or "").strip()
        except Exception:
            ptxt = ""
        if ptxt:
            chunks.append(f"--- Стр. {idx + 1} ---\n{ptxt}")
            cur += len(ptxt)
            if cur >= max_chars:
                break
    return "\n\n".join(chunks)[:max_chars], total_pages


async def fetch_link_content(url: str, *, tavily_api_key: str = "") -> dict[str, Any]:
    """Identify link type (youtube | github | pdf | article) and extract structured source text safely."""
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        raise ValueError("Нужен корректный http/https URL")

    # 1. Social posts (Instagram / X / TikTok — ported from Raxel_bot)
    if detect_social_platform(u) is not None:
        sp = await extract_social_post(u)
        if sp and sp.ok:
            who = f"@{sp.author_handle.lstrip('@')}" if sp.author_handle else (sp.author or sp.platform)
            st_meta = ", ".join(f"{k}={v}" for k, v in sp.stats.items() if v is not None)
            meta_s = f"{sp.platform.upper()} · {who}" + (f" · {st_meta}" if st_meta else "") + f" · медиа: {len(sp.media)}"
            body_s = sp.format_text(max_text_chars=22000)
            return {
                "kind": sp.platform,
                "url": sp.canonical_url,
                "title": f"{sp.platform.upper()} пост {who}",
                "meta": meta_s,
                "text": body_s,
                "image_urls": sp.image_urls,
                "has_source_text": bool(sp.text or sp.quoted_text or sp.image_urls),
            }

    # 2. YouTube (enrich with yt_dlp description + top/pinned comments so artist/source credits are never missed!)
    yt_id = extract_youtube_id(u)
    if yt_id:
        title = ""
        author = ""
        yt_desc = ""
        yt_comments_txt = ""
        yt_dur = 0
        try:
            from .media_identify import extract_youtube_full_meta
            ym = await extract_youtube_full_meta(u, include_comments=True, max_comments=5, timeout=16.0)
            if ym.get("ok"):
                title = str(ym.get("title") or "")
                author = str(ym.get("uploader") or "")
                yt_desc = str(ym.get("description") or "").strip()
                yt_dur = int(ym.get("duration_sec") or 0)
                c_lines = []
                for cm in (ym.get("comments") or [])[:5]:
                    pin_tag = "[PIN] " if cm.get("is_pinned") else ""
                    c_lines.append(f"- {pin_tag}{cm.get('author') or '?'}: {cm.get('text') or ''}")
                if c_lines:
                    yt_comments_txt = "Топ/закреплённые комментарии:\n" + "\n".join(c_lines)
        except Exception:
            pass
        if not title:
            try:
                oe = await safe_get(
                    f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={yt_id}&format=json",
                    max_bytes=200_000,
                    timeout=10.0,
                )
                if oe.is_success:
                    meta = oe.json()
                    title = str(meta.get("title") or "")
                    author = str(meta.get("author_name") or author or "")
            except Exception:
                pass
        try:
            transcript, lang = await asyncio.wait_for(asyncio.to_thread(_fetch_yt_transcript_sync, yt_id), timeout=20.0)
        except asyncio.TimeoutError:
            transcript, lang = "", ""
        body_parts = []
        if yt_desc:
            body_parts.append(f"Описание видео:\n{yt_desc[:4000]}")
        if yt_comments_txt:
            body_parts.append(yt_comments_txt)
        if transcript:
            body_parts.append(f"Субтитры ({lang}):\n{transcript[:20000]}")
        body = "\n\n".join(body_parts)[:26000]
        dur_s = f" | Длительность: {yt_dur}с" if yt_dur > 0 else ""
        return {
            "kind": "youtube",
            "url": u,
            "title": title or f"YouTube {yt_id}",
            "meta": f"Канал: {author or '?'}{dur_s} | Субтитры: {lang or 'нет'}",
            "text": body,
            "has_transcript": bool(transcript),
            "has_source_text": bool(body.strip()),
        }

    # 1b. Pinterest (public pins, pin.it short links, public boards)
    if is_pinterest_url(u):
        pcli = get_pinterest_client()
        if parse_board_ref(u):
            bdata = await pcli.fetch_board(u, max_results=10)
            if bdata.get("error"):
                raise ValueError(bdata["error"])
            pins = bdata.get("pins") or []
            lines = [f"Доска Pinterest: {bdata.get('board_title') or bdata.get('board')} ({len(pins)} пинов)"]
            for idx, p in enumerate(pins, 1):
                lines.append(f"{idx}. {p.get('title') or 'Пин'} | image_url={p.get('image_url')}")
            return {
                "kind": "pinterest_board",
                "url": bdata.get("board_url") or u,
                "title": str(bdata.get("board_title") or "Pinterest Board"),
                "meta": f"Pinterest доска · {len(pins)} пинов",
                "text": "\n".join(lines),
            }
        pdata = await pcli.fetch_pin(u)
        if pdata.get("error"):
            raise ValueError(pdata["error"])
        body = (
            f"Пин Pinterest: {pdata.get('title') or 'Без названия'}\n"
            f"Описание: {pdata.get('description') or '—'}\n"
            f"Прямая картинка (image_url): {pdata.get('image_url') or ''}\n"
            f"URL: {pdata.get('url') or u}"
        )
        return {
            "kind": "pinterest_pin",
            "url": pdata.get("url") or u,
            "title": str(pdata.get("title") or "Pinterest Pin"),
            "meta": f"Pinterest пин | image_url={pdata.get('image_url') or ''}",
            "text": body,
        }

    # 2. GitHub repo root (github.com/owner/repo — don't hijack issues/PR/blob URLs!)
    parsed = urlparse(u)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if host == "github.com" and len(parts) == 2 and parts[0] not in ("topics", "search", "explore", "settings"):
        owner, repo = parts[0], parts[1].removesuffix(".git")
        meta_txt = ""
        title = f"{owner}/{repo}"
        default_branch = ""
        try:
            api_r = await safe_get(
                f"https://api.github.com/repos/{owner}/{repo}",
                headers={"Accept": "application/vnd.github+json", "User-Agent": "SlavikBot/3.0"},
                max_bytes=500_000,
                timeout=12.0,
            )
            if api_r.is_success:
                j = api_r.json()
                default_branch = str(j.get("default_branch") or "")
                meta_txt = (
                    f"Описание: {j.get('description') or '—'} | Язык: {j.get('language') or '—'} | "
                    f"Звёзды: {j.get('stargazers_count', 0)} | Форки: {j.get('forks_count', 0)} | "
                    f"Темы: {', '.join((j.get('topics') or [])[:8]) or '—'}"
                )
        except Exception:
            pass
        readme = ""
        # Try GitHub API /readme first (works on ANY default branch name and any README filename!)
        try:
            rm_api = await safe_get(
                f"https://api.github.com/repos/{owner}/{repo}/readme",
                headers={"Accept": "application/vnd.github.raw+json", "User-Agent": "SlavikBot/3.0"},
                max_bytes=500_000,
                timeout=10.0,
            )
            if rm_api.is_success and len(rm_api.content) > 40:
                readme = rm_api.text()[:24000]
        except Exception:
            pass
        if not readme:
            branches = tuple(dict.fromkeys([b for b in (default_branch, "main", "master") if b]))
            for branch in branches:
                for fname in ("README.md", "readme.md", "README.rst"):
                    try:
                        rr = await safe_get(
                            f"https://raw.githubusercontent.com/{owner}/{repo}/{branch}/{fname}",
                            max_bytes=500_000,
                            timeout=10.0,
                        )
                        if rr.is_success and len(rr.content) > 40:
                            readme = rr.text()[:24000]
                            break
                    except Exception:
                        continue
                if readme:
                    break
        return {
            "kind": "github",
            "url": u,
            "title": title,
            "meta": meta_txt,
            "text": f"{meta_txt}\n\n{readme}".strip()[:26000],
            "has_source_text": bool((meta_txt + readme).strip()),
        }

    # 3. Direct SSRF-safe fetch (detects PDF vs HTML article!)
    try:
        r = await safe_get(u, max_bytes=15_000_000, timeout=22.0)
    except SSRFError as e:
        raise ValueError(f"URL заблокирован защитой SSRF: {e}") from None
    r.raise_for_status()
    ct = (r.content_type or "").lower()
    if "pdf" in ct or u.lower().split("?")[0].endswith(".pdf") or r.content[:4] == b"%PDF":
        try:
            pdf_txt, n_pages = await asyncio.wait_for(asyncio.to_thread(_extract_pdf_text_sync, r.content), timeout=20.0)
        except asyncio.TimeoutError:
            pdf_txt, n_pages = "", 0
        return {
            "kind": "pdf",
            "url": u,
            "title": parts[-1] if parts else "PDF документ",
            "meta": f"PDF, {n_pages} стр., {len(r.content) // 1024} КБ",
            "text": pdf_txt,
            "has_source_text": bool(pdf_txt.strip()),
            "raw_bytes": (r.content if (not pdf_txt.strip() and len(r.content) <= 15_000_000) else b""),
        }

    # 4. Article HTML (with optional Tavily extract for JS-heavy pages if plain HTML is sparse)
    raw_html = r.text()
    m_title = re.search(r"<title[^>]*>(.*?)</title>", raw_html, flags=re.S | re.I)
    title = re.sub(r"\s+", " ", m_title.group(1)).strip()[:160] if m_title else host
    clean_txt = html_to_text(raw_html)[:26000]

    if len(clean_txt) < 400:
        try:
            from .free_web_search import free_web_extract

            ext = await free_web_extract([u], max_chars=26000, timeout=18.0)
            pages = ext.get("pages") or []
            if pages:
                t_body = str(pages[0].get("content") or "").strip()
                if len(t_body) > len(clean_txt):
                    clean_txt = t_body[:26000]
        except Exception:
            pass

    return {
        "kind": "article",
        "url": u,
        "title": title,
        "meta": f"Сайт: {host} ({len(clean_txt)} симв.)",
        "text": clean_txt,
    }


async def digest_link(
    llm: LLMClient,
    url: str,
    *,
    focus: str = "",
    aux_model: str = "",
    tavily_api_key: str = "",
    allow_nsfw: bool = False,
) -> str:
    """Fetch YouTube/TikTok/X/Instagram/GitHub/PDF/Article and generate 5 crisp bullet points + verdict.
    For YouTube URLs, watches the video natively by URL via Gemini (`fileData.fileUri` — full audio+visual,
    works even without subtitles, zero download), with fallback to transcripts + Muse Ember; for scanned
    PDFs without a text layer, falls back to native PDF file analysis via Meta Muse Ember."""
    yt_id = extract_youtube_id(url or "")
    if yt_id:
        from .gemini_web import gemini_watch_youtube, is_available as gemini_yt_available

        llm_settings = getattr(llm, "settings", None)
        if gemini_yt_available(llm_settings):
            try:
                focus_q = (
                    f"Сделай сжатый, живой и предельно фактический разбор видео на русском: "
                    f"5 чётких тезисов (главная суть, визуал, ключевые эпизоды с таймкодами) и короткий честный вердикт в 1 предложении."
                    + (f" Особый фокус: {focus.strip()}" if (focus or "").strip() else "")
                )
                gw = await gemini_watch_youtube(url, settings=llm_settings, question=focus_q, timeout=65.0)
                if gw.get("ok") and gw.get("text"):
                    win_s = f" | окно: {gw['window']}" if gw.get("window") else ""
                    meta_line = f"Канал: {gw.get('author') or '?'} | Нативный просмотр ({gw.get('engine')}){win_s}"
                    return f"[YOUTUBE] {gw.get('title') or f'YouTube {yt_id}'}\n{meta_line}\n\n{gw['text']}"
            except Exception as ge:
                log.debug("link_digest native Gemini YouTube fallback for %s: %s", yt_id, ge)

    info = await fetch_link_content(url, tavily_api_key=tavily_api_key)
    body = (info.get("text") or "").strip()
    kind = str(info.get("kind") or "")
    if kind == "pdf" and (not body or info.get("has_source_text") is False) and info.get("raw_bytes") and hasattr(llm, "describe_file"):
        try:
            pdf_prompt = (
                f"Подробно извлеки содержимое этого PDF-документа ({info.get('title') or 'document.pdf'}): "
                "ключевые тезисы, текст со сканов, таблицы, графики, точные цифры и выводы."
                + (f" Особый фокус: {focus.strip()}" if focus.strip() else "")
            )
            df = await llm.describe_file(
                info["raw_bytes"],
                filename=str(info.get("title") or "document.pdf"),
                mime_type="application/pdf",
                prompt=pdf_prompt,
            )
            if df.get("ok") and df.get("text"):
                body = f"Нативный разбор PDF ({df.get('engine')}):\n{df['text']}"
                info["has_source_text"] = True
        except Exception as pe:
            log.debug("link_digest native PDF fallback skipped for %s: %s", url[:80], pe)
    has_video_candidate = (
        kind in ("tiktok", "instagram", "x")
        and ("🎬 Видео" in body or "/reel/" in url or "tiktok.com" in url or not body)
    )
    need_video_fallback = (
        (kind == "youtube" and (not body or info.get("has_source_text") is False))
        or (has_video_candidate and len(body) < 320)
    )
    if need_video_fallback and hasattr(llm, "video_describe"):
        try:
            from .video_studio import download_external_media
            cache_dir = getattr(getattr(llm, "settings", None), "cache_dir", None)
            if cache_dir is not None:
                dl = await download_external_media(
                    url, cache_dir=cache_dir, start_sec=0.0, end_sec=75.0, max_height=480, audio_only=False
                )
                if dl.get("ok") and dl.get("path"):
                    v_raw = await asyncio.to_thread(dl["path"].read_bytes)
                    vd = await llm.video_describe(
                        v_raw,
                        prompt=(
                            f"Подробно разбери видео ({info.get('title') or kind}): сюжет, действия, текст в кадре, суть."
                            + (f" Фокус: {focus.strip()}" if focus.strip() else "")
                        ),
                        allow_nsfw=allow_nsfw,
                    )
                    if vd.get("ok") and vd.get("text"):
                        v_block = f"Видео-анализ ({vd.get('engine')}):\n{vd['text']}"
                        body = f"{body}\n\n{v_block}".strip() if body else v_block
                        info["has_source_text"] = True
        except Exception as ve:
            log.debug("link_digest video fallback skipped for %s: %s", url[:80], ve)

    if not body or info.get("has_source_text") is False:
        if kind == "youtube":
            return f"[YOUTUBE] {info['title']}\n{info['meta']}\n\nСубтитры для этого видео недоступны, а видео-превью не удалось прочитать."
        if kind == "pdf":
            return f"[PDF] {info['title']}\n{info['meta']}\n\nВ этом PDF нет текстового слоя (похоже на скан)."
        return f"Не удалось вытащить текст со страницы ({info['title']})."

    focus_line = f"\nОсобый фокус пользователя: {focus.strip()}" if focus.strip() else ""
    prompt = (
        f"Разбери материал типа [{info['kind'].upper()}]: {info['title']} ({info['meta']}).{focus_line}\n"
        "Сделай сжатый, живой и предельно фактический разбор на русском:\n"
        "1) 5 чётких тезисов (главная суть, цифры, выводы, без воды);\n"
        "2) Короткий честный вердикт в 1 предложении: «Стоит читать/смотреть или вода» (и для кого).\n"
        "Опирайся строго на текст ниже, ничего не выдумывай.\n\n"
        + body[:22000]
    )
    res = await llm.chat_complete(
        [{"role": "user", "content": prompt}],
        model=aux_model or llm.settings.default_aux_model,
        temperature=0.2,
        reasoning_effort="low",
        max_tokens=1400,
        session_key="link_digest",
    )
    summary = (res.get("content") or "").strip()
    return f"[{info['kind'].upper()}] {info['title']}\n{info['meta']}\n\n{summary}"
