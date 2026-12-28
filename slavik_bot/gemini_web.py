"""Native Gemini Google Search Grounding & YouTube Video Watching (`slavik_bot/gemini_web.py`).

Only the official `GOOGLE_GENAI_API_KEYS` (Google AI Studio). Never the CLIProxy gateway: its Gemini runs on Antigravity
accounts and Google suspended three of them for it (Embro, 22.12.2026).

Capabilities:
1. `gemini_web_search(...)` — real live Google Search index via Gemini `tools: [{"google_search": {}}]`,
   resolving `groundingMetadata.groundingChunks` 302 redirects in parallel to verified real URLs.
2. `gemini_watch_youtube(...)` — native multimodal YouTube watching directly by URL via
   `fileData: {"mimeType": "video/mp4", "fileUri": "https://www.youtube.com/watch?v=..."}` with optional
   `videoMetadata` (`startOffset`/`endOffset`) for targeted slices or multi-hour VOD streams.
   Zero `yt-dlp`, zero download, zero FFmpeg/CPU load on Kubik.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

log = logging.getLogger("slavik.gemini_web")

# Strict <= flash-lite ceiling on free GOOGLE_GENAI_API_KEYS (v37.20): preserve free quota for core lite/decision/embedding paths.
SEARCH_MODELS: tuple[str, ...] = ("gemini-2.5-flash-lite",)
VIDEO_MODELS: tuple[str, ...] = ("gemini-3.5-flash-lite", "gemini-2.5-flash-lite")

_URL_RE = re.compile(r"https?://[^\s<>\"'`\)\]]+", re.I)
_MD_LINK_RE = re.compile(r"\[([^\[\]\n]{1,120})\]\((https?://[^\s\)\"<>]+)\)")
_SITE_TOKEN_RE = re.compile(r"(?:^|\s)site:([A-Za-z0-9._-]+(?:/[^\s]*)?)", re.I)
_REDIRECT_HOST = "vertexaisearch.cloud.google.com"

# Short per-endpoint cooldowns on 429/5xx so failing endpoints don't add latency
_COOLDOWN_UNTIL: dict[str, float] = {}
_KEY_TURN = 0


def _is_cooled(key: str) -> bool:
    until = _COOLDOWN_UNTIL.get(key, 0.0)
    if until > time.monotonic():
        return True
    _COOLDOWN_UNTIL.pop(key, None)
    return False


def _set_cooldown(key: str, sec: float) -> None:
    _COOLDOWN_UNTIL[key] = time.monotonic() + max(5.0, float(sec))


def _direct_keys(settings: Any) -> list[str]:
    raw = getattr(settings, "google_genai_api_keys", ()) or ()
    return [str(k).strip() for k in raw if str(k).strip()]


def is_available(settings: Any) -> bool:
    return settings is not None and bool(_direct_keys(settings))


def _extract_site_domains(query: str) -> tuple[list[str], list[str]]:
    """Extract (domains, path_prefixes) from `site:host[/path]` operators inside query."""
    domains: list[str] = []
    prefixes: list[str] = []
    for m in _SITE_TOKEN_RE.finditer(query or ""):
        token = m.group(1).strip().rstrip(".,;:")
        if "/" in token:
            host, rest = token.split("/", 1)
            host = host.lower().removeprefix("www.")
            if host and host not in domains:
                domains.append(host)
            p = "/" + rest.lstrip("/")
            if p != "/" and p not in prefixes:
                prefixes.append(p.lower())
        else:
            host = token.lower().removeprefix("www.")
            if host and host not in domains:
                domains.append(host)
    return domains, prefixes


def _host_matches(url: str, domains: list[str]) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    except Exception:
        return False
    if not host:
        return False
    for d in domains:
        dl = d.lower().strip().lstrip(".").removeprefix("www.")
        if host == dl or host.endswith("." + dl):
            return True
    return False


def _path_matches(url: str, prefixes: list[str]) -> bool:
    if not prefixes:
        return True
    try:
        path = (urlparse(url).path or "").lower()
    except Exception:
        return False
    return any(path.startswith(p) for p in prefixes)


def _clean_url(url: str) -> str:
    return (url or "").strip().rstrip(".,;:!?)>]»\"'")


async def _resolve_grounding_redirect(client: httpx.AsyncClient, uri: str) -> str:
    u = _clean_url(uri)
    if not u.startswith(("http://", "https://")):
        return ""
    try:
        host = (urlparse(u).hostname or "").lower()
    except Exception:
        return ""
    if _REDIRECT_HOST not in host:
        return u
    try:
        resp = await client.head(u, follow_redirects=False, timeout=3.5)
        loc = str(resp.headers.get("location") or "").strip()
        if loc.startswith(("http://", "https://")):
            return _clean_url(loc)
    except Exception:
        pass
    try:
        async with client.stream("GET", u, follow_redirects=False, timeout=3.5) as resp:
            loc = str(resp.headers.get("location") or "").strip()
            if loc.startswith(("http://", "https://")):
                return _clean_url(loc)
    except Exception:
        pass
    return ""


def _extract_parts_text(data: dict[str, Any]) -> str:
    cands = data.get("candidates") or []
    if not cands:
        return ""
    parts = ((cands[0].get("content") or {}).get("parts")) or []
    texts = [str(p.get("text") or "") for p in parts if isinstance(p, dict) and not p.get("thought")]
    return "".join(texts).strip()


def _extract_urls_from_text(text: str) -> list[tuple[str, str]]:
    """Extract (title, url) pairs from markdown links and bare URLs in grounded text."""
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for m in _MD_LINK_RE.finditer(text or ""):
        lbl = m.group(1).strip()
        u = _clean_url(m.group(2))
        if u and _REDIRECT_HOST not in u and u not in seen:
            seen.add(u)
            out.append((lbl[:140], u))
    for m in _URL_RE.finditer(text or ""):
        u = _clean_url(m.group(0))
        if u and _REDIRECT_HOST not in u and u not in seen:
            seen.add(u)
            host = (urlparse(u).hostname or "").removeprefix("www.")
            out.append((host or u[:80], u))
    return out


async def _call_gemini_v1beta(
    settings: Any,
    *,
    payload: dict[str, Any],
    models: tuple[str, ...],
    timeout: float = 22.0,
    http_client: Optional[httpx.AsyncClient] = None,
) -> tuple[dict[str, Any], str]:
    """Call Gemini v1beta `:generateContent` on the official Google keys: every key for a model, then the next model."""
    global _KEY_TURN
    keys = _direct_keys(settings)
    if not keys:
        raise RuntimeError("GOOGLE_GENAI_API_KEYS не настроены")
    _KEY_TURN += 1
    order = [(_KEY_TURN + n) % len(keys) for n in range(len(keys))]
    attempts = [
        (f"genai{i}:{mdl}", mdl, f"https://generativelanguage.googleapis.com/v1beta/models/{mdl}:generateContent", {"x-goog-api-key": keys[i]})
        for mdl in models for i in order
    ]

    own_client = False
    cl = http_client or _get_shared_http_client()
    errors: list[str] = []
    try:
        for tag, mdl, ep, hdrs in attempts:
            if _is_cooled(tag):
                continue
            body = dict(payload)
            # gemini-2.5-flash-lite rejects thinkingConfig; keep thinkingBudget=0 on 3.x for fast YouTube analysis
            if mdl.startswith("gemini-2.5-") and isinstance(body.get("generationConfig"), dict) and "thinkingConfig" in body["generationConfig"]:
                gc = dict(body["generationConfig"])
                gc.pop("thinkingConfig", None)
                body["generationConfig"] = gc
            try:
                resp = await cl.post(ep, headers=hdrs, json=body, timeout=timeout)
                if resp.status_code == 200:
                    data = resp.json()
                    txt = _extract_parts_text(data)
                    gm = ((data.get("candidates") or [{}])[0]).get("groundingMetadata") or {}
                    if txt or gm.get("groundingChunks"):
                        return data, mdl
                    errors.append(f"{tag}: empty")
                    continue
                if resp.status_code in (429, 502, 503, 504):
                    _set_cooldown(tag, 90.0 if resp.status_code == 429 else 30.0)
                elif resp.status_code == 404:  # "no longer available to new users": this key will not get the model tomorrow either
                    _set_cooldown(tag, 86400.0)
                errors.append(f"{tag}: HTTP {resp.status_code} {resp.text[:140]}")
            except Exception as exc:
                errors.append(f"{tag}: {type(exc).__name__}: {str(exc)[:120]}")
        raise RuntimeError("; ".join(errors[:4]) or "Gemini v1beta unavailable")
    finally:
        if own_client:
            await cl.aclose()


_SHARED_HTTP: Optional[httpx.AsyncClient] = None


def _get_shared_http_client() -> httpx.AsyncClient:
    """Reuse a keepalive httpx.AsyncClient pool across Gemini grounding calls (cuts TLS handshakes)."""
    global _SHARED_HTTP
    if _SHARED_HTTP is None or _SHARED_HTTP.is_closed:
        _SHARED_HTTP = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=8.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _SHARED_HTTP


async def gemini_web_search(
    query: str,
    *,
    settings: Any,
    topic: str = "general",
    time_range: str = "",
    max_results: int = 5,
    include_images: bool = False,
    include_domains: Optional[list[str]] = None,
    exclude_domains: Optional[list[str]] = None,
    allow_nsfw: bool = False,
    timeout: float = 22.0,
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Search the live Google index via Gemini `google_search` grounding and resolve verified URLs."""
    q_raw = (query or "").strip()
    if not q_raw:
        return {"query": "", "answer": "", "results": [], "images": [], "backend": "none"}

    t0 = time.monotonic()
    n_res = max(1, min(12, int(max_results or 5)))

    site_doms, site_prefixes = _extract_site_domains(q_raw)
    eff_inc: list[str] = []
    for d in [*(include_domains or []), *site_doms]:
        dc = str(d or "").strip().lower().removeprefix("www.")
        if dc and dc not in eff_inc:
            eff_inc.append(dc)
    eff_exc = [str(d or "").strip().lower().removeprefix("www.") for d in (exclude_domains or []) if str(d or "").strip()]

    # Optionally run free image search concurrently when images are requested
    img_task: Optional[asyncio.Task[list[dict[str, Any]]]] = None
    if include_images:
        from .free_web_search import free_image_search

        img_task = asyncio.create_task(
            free_image_search(q_raw, max_results=max(8, n_res), allow_nsfw=allow_nsfw, time_range=time_range, timeout=min(timeout, 16.0))
        )

    constraints: list[str] = []
    if eff_inc:
        constraints.append("Ищи приоритетно на доменах: " + ", ".join(eff_inc[:5]))
    if site_prefixes:
        constraints.append("Целевой префикс URL: " + ", ".join(site_prefixes[:3]))
    if eff_exc:
        constraints.append("Исключи домены: " + ", ".join(eff_exc[:5]))
    if topic == "news":
        constraints.append("Фокус на свежих новостях и датах событий.")
    elif topic == "finance":
        constraints.append("Фокус на точных финансовых цифрах, котировках и датах.")
    if time_range in ("day", "week", "month", "year"):
        tr_ru = {"day": "за последние 24 часа", "week": "за последнюю неделю", "month": "за последний месяц", "year": "за последний год"}[time_range]
        constraints.append(f"Период: {tr_ru}.")

    prompt = (
        "Выполни поиск в Google и верни короткую, максимально точную фактическую сводку на русском.\n"
        "Правила:\n"
        "- Опирайся только на найденное в Google Search; ничего не выдумывай.\n"
        "- Всегда указывай точные кликабельные URL найденных страниц, каналов, профилей и первоисточников.\n"
        "- Если ищут человека/автора/канал — перечисли все найденные официальные профили и ссылки.\n"
        + ("\n".join(f"- {c}" for c in constraints) + "\n" if constraints else "")
        + f"\nЗапрос: {q_raw}"
    )

    payload: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "tools": [{"google_search": {}}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 1200,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }

    own_client = False
    cl = http_client or _get_shared_http_client()
    try:
        data, used_mdl = await _call_gemini_v1beta(
            settings,
            payload=payload,
            models=SEARCH_MODELS,
            timeout=timeout,
            http_client=cl,
        )

        answer_txt = _extract_parts_text(data)
        c0 = (data.get("candidates") or [{}])[0]
        gm = c0.get("groundingMetadata") or {}
        raw_chunks = [ch for ch in (gm.get("groundingChunks") or []) if isinstance(ch, dict) and isinstance(ch.get("web"), dict)]
        supports = [s for s in (gm.get("groundingSupports") or []) if isinstance(s, dict)]

        # Map grounding chunk index -> supporting text excerpts from the grounded answer
        chunk_snippets: dict[int, list[str]] = {}
        for sup in supports:
            seg = str((sup.get("segment") or {}).get("text") or "").strip()
            if not seg:
                continue
            for idx_c in (sup.get("groundingChunkIndices") or []):
                if isinstance(idx_c, int):
                    chunk_snippets.setdefault(idx_c, []).append(seg)

        # Resolve grounding redirect URLs concurrently so Slavik gets clean canonical URLs
        resolve_cap = min(len(raw_chunks), n_res + 4)
        resolved_urls = await asyncio.gather(
            *(_resolve_grounding_redirect(cl, str((ch.get("web") or {}).get("uri") or "")) for ch in raw_chunks[:resolve_cap]),
            return_exceptions=True,
        )

        rows: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        provider_id = f"gemini_google_search:{used_mdl}"
        for idx_c, (ch, res_u) in enumerate(zip(raw_chunks[:resolve_cap], resolved_urls)):
            if isinstance(res_u, BaseException) or not res_u:
                continue
            u_clean = str(res_u)
            if u_clean in seen_urls:
                continue
            seen_urls.add(u_clean)
            title = str((ch.get("web") or {}).get("title") or "").strip()
            if not title:
                title = (urlparse(u_clean).hostname or "").removeprefix("www.") or u_clean[:80]
            snips = chunk_snippets.get(idx_c) or []
            raw_snip = " ".join(dict.fromkeys(snips))[:760] if snips else ""
            snippet = f"[сводка Google/Gemini] {raw_snip}" if raw_snip else ""
            snip_kind = "generative_summary" if raw_snip else "url_only"
            rows.append({
                "title": title[:160],
                "url": u_clean,
                "provider": provider_id,
                "providers": [provider_id],
                "provider_rank": len(rows) + 1,
                "discovery": "grounding_chunk",
                "published_date": "",
                "published_at": None,
                "date_source": None,
                "score": round(max(0.3, 1.0 - idx_c * 0.05), 4),
                "content": snippet,
                "content_kind": snip_kind,
                "snippet_kind": snip_kind,
            })

        # Add any URLs cited in the generated answer text, explicitly tagged as generated_text
        for lbl, u_txt in _extract_urls_from_text(answer_txt):
            if u_txt in seen_urls:
                continue
            seen_urls.add(u_txt)
            rows.append({
                "title": lbl[:160],
                "url": u_txt,
                "provider": provider_id,
                "providers": [provider_id],
                "provider_rank": len(rows) + 1,
                "discovery": "generated_text",
                "published_date": "",
                "published_at": None,
                "date_source": None,
                "score": 0.72,
                "content": "",
                "content_kind": "url_only",
                "snippet_kind": "url_only",
            })

        # Apply strict domain & path-prefix filters
        filtered: list[dict[str, Any]] = []
        for r in rows:
            u = r["url"]
            if eff_exc and _host_matches(u, eff_exc):
                continue
            if eff_inc and not _host_matches(u, eff_inc):
                continue
            if site_prefixes and not _path_matches(u, site_prefixes):
                continue
            filtered.append(r)

        images: list[dict[str, Any]] = []
        if img_task is not None:
            try:
                images = await img_task
            except Exception:
                images = []

        req_tr = time_range if time_range in ("day", "week", "month", "year") else ""
        return {
            "query": q_raw,
            "answer": answer_txt[:2200],
            "results": filtered[:n_res],
            "images": images,
            "backend": provider_id,
            "search_queries": list(gm.get("webSearchQueries") or [])[:5],
            "requested_time_range": req_tr,
            "time_filter": ("prompt_only" if req_tr else "none"),
            "response_time": round(time.monotonic() - t0, 2),
        }
    finally:
        if img_task is not None and not img_task.done():
            img_task.cancel()
        if own_client:
            await cl.aclose()


async def _fetch_youtube_oembed(yt_id: str, client: httpx.AsyncClient) -> tuple[str, str]:
    try:
        r = await client.get(
            f"https://www.youtube.com/oembed?url=https://www.youtube.com/watch?v={yt_id}&format=json",
            timeout=6.0,
        )
        if r.status_code == 200:
            j = r.json()
            return str(j.get("title") or "").strip(), str(j.get("author_name") or "").strip()
    except Exception:
        pass
    return "", ""


async def gemini_watch_youtube(
    url: str,
    *,
    settings: Any,
    question: str = "",
    start_sec: float = 0.0,
    end_sec: float = 0.0,
    timeout: float = 65.0,
    http_client: Optional[httpx.AsyncClient] = None,
) -> dict[str, Any]:
    """Watch a YouTube video natively via Gemini `fileData.fileUri` (full video+audio, zero download).

    Supports `youtube.com/watch`, `youtu.be`, `youtube.com/shorts`, `youtube.com/live`, and optional
    `start_sec` / `end_sec` windows via `videoMetadata`. On multi-hour streams that exceed context,
    automatically falls back to watching the first 15 minutes (`0s..900s`) and notes the window.
    """
    from .link_digest import extract_youtube_id

    yt_id = extract_youtube_id(url or "")
    if not yt_id:
        return {"ok": False, "error": "not_youtube_url"}
    if not is_available(settings):
        return {"ok": False, "error": "gemini_unavailable"}

    canonical = f"https://www.youtube.com/watch?v={yt_id}"
    s0 = max(0.0, float(start_sec or 0.0))
    e0 = max(0.0, float(end_sec or 0.0))
    q = (question or "").strip()

    prompt = (
        f"Посмотри и прослушай это YouTube-видео целиком (картинка, текст в кадре, речь и звук) "
        f"и ответь сжато и точно по фактам на русском с таймкодами ключевых моментов: {q}"
        if q
        else (
            "Посмотри и прослушай это YouTube-видео (картинка, персонажи/люди в кадре, видимый текст, речь и звук) "
            "и сделай точный фактический разбор на русском:\n"
            "1) Главная суть и формат ролика;\n"
            "2) Кто в кадре / кто говорит и что происходит визуально;\n"
            "3) Ключевые эпизоды и цитаты с таймкодами (MM:SS);\n"
            "4) Короткий вывод. Без воды и выдумок."
        )
    )

    def _build_payload(win_s: float, win_e: float) -> dict[str, Any]:
        vid_part: dict[str, Any] = {
            "fileData": {"mimeType": "video/mp4", "fileUri": canonical},
        }
        vm: dict[str, str] = {}
        if win_s > 0 or win_e > win_s + 0.5:
            vm["startOffset"] = f"{int(win_s)}s"
        if win_e > win_s + 0.5:
            vm["endOffset"] = f"{int(win_e)}s"
        if vm:
            vid_part["videoMetadata"] = vm
        return {
            "contents": [{"role": "user", "parts": [vid_part, {"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": 2048,
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }

    own_client = False
    cl = http_client or _get_shared_http_client()
    t0 = time.monotonic()
    try:
        oembed_task = asyncio.create_task(_fetch_youtube_oembed(yt_id, cl))
        sliced_note = ""
        try:
            data, used_mdl = await _call_gemini_v1beta(
                settings,
                payload=_build_payload(s0, e0),
                models=VIDEO_MODELS,
                timeout=timeout,
                http_client=cl,
            )
            txt = _extract_parts_text(data)
        except Exception as first_err:
            # Multi-hour VODs can exceed full-video token budget: retry cleanly on first 15 min window
            if s0 == 0.0 and e0 == 0.0:
                try:
                    data, used_mdl = await _call_gemini_v1beta(
                        settings,
                        payload=_build_payload(0.0, 900.0),
                        models=VIDEO_MODELS,
                        timeout=timeout,
                        http_client=cl,
                    )
                    txt = _extract_parts_text(data)
                    sliced_note = "первые 15 мин (0:00–15:00; для другого отрезка укажи start_sec/end_sec)"
                except Exception as retry_err:
                    oembed_task.cancel()
                    return {"ok": False, "error": f"{first_err} | slice retry: {retry_err}"}
            else:
                oembed_task.cancel()
                return {"ok": False, "error": str(first_err)}

        title, author = "", ""
        try:
            title, author = await oembed_task
        except Exception:
            pass

        if not txt:
            return {"ok": False, "error": "empty_gemini_video_response"}

        window_lbl = sliced_note
        if not window_lbl and (s0 > 0 or e0 > 0):
            window_lbl = f"{int(s0)}с–{int(e0) if e0 > s0 else 'конец'}с"

        return {
            "ok": True,
            "video_id": yt_id,
            "url": canonical,
            "title": title or f"YouTube {yt_id}",
            "author": author,
            "engine": f"gemini_youtube:{used_mdl}",
            "window": window_lbl,
            "text": txt,
            "latency_sec": round(time.monotonic() - t0, 2),
        }
    finally:
        if own_client:
            await cl.aclose()
