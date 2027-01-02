from __future__ import annotations

import asyncio
import io
import json
import os
import re
import time
import uuid
from itertools import zip_longest
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

import httpx

from . import _shared
from ._shared import (
    TAVILY_BASE_URL, WEB_CRAWL_MAX_PAGES, WEB_CRAWL_PAGE_CHARS, WEB_EXTRACT_MAX_CHARS,
    WEB_EXTRACT_MAX_URLS, WEB_MAP_MAX_URLS, WEB_READ_TOP_MAX, WEB_SEARCH_MAX_RESULTS,
    WEB_SEARCH_SNIPPET_CHARS, _ADULT_EXCLUDE_DOMAINS, _NON_IMAGE_PROXY_URL_PARTS, log,
)
from .. import blood_browser, web_documents, web_evidence
from ..llm import is_hard_banned_web_query_or_url, is_unsafe_web_query_or_url
from ..netguard import SSRFError, assert_public_url, html_to_text
from ..web_evidence import DomainScope, canonicalize_url, clean_domains
from ..free_web_search import (
    NoSearchResults, bing_image_search, commons_image_search, error_status, fetch_free_search_batches,
    free_image_search_ex, free_web_extract, free_web_search,
)
from ..gemini_web import gemini_web_search, is_available as gemini_web_available
from ..media_utils import album_photo_bytes, download_best_visual, msg_mime_and_size
from ..multimodal_turn import inspect_pixels, native, observe

from ..social_media import (
    detect_social_platform,
    enrich_social_urls,
    extract_social_post,
    is_private_telegram_url,
    resolve_platform_domains,
    social_download_headers,
)

MAX_TOOL_OUTPUT_CHARS = _shared.MAX_TOOL_OUTPUT_CHARS
_ORIG_FREE_WEB_SEARCH = free_web_search
_ORIG_BING_IMAGE_SEARCH = bing_image_search
_ORIG_FREE_IMAGE_SEARCH_EX = free_image_search_ex
_DIRECT_IMG_EXT_RE = web_documents.DIRECT_IMAGE
_FREE_NAMES = ("parallel", "keenable", "exa", "ddgs")


def _looks_like_js_shell(text: str) -> bool:
    body = (text or "").strip().lower()
    if not body:
        return True
    if len(body) >= 300:
        return False
    markers = ("enable javascript", "please enable js", "loading...", "loading…", "__next_data__",
               "just a moment", "checking your browser")
    return any(marker in body for marker in markers) or bool(
        re.search(r"""<div\s+id\s*=\s*["']?root["']?\s*>\s*(?:</div>|$)""", body)
    )


def _platform_domains(platform):
    return ["t.me", "telegram.me"] if platform == "telegram" else resolve_platform_domains(platform)


def extract_html_dates(raw_html: str) -> dict[str, Optional[str]]:
    doc = web_documents.parse_html_document(raw_html)
    return {name: doc[name] for name in ("published_at", "modified_at", "author", "date_source")}


def extract_html_page_images(raw_html: str, base_url: str, *, allow_nsfw=False, limit=12):
    doc = web_documents.parse_html_document(raw_html, base_url)
    return web_documents.extract_media_candidates(doc, allow_nsfw=allow_nsfw, limit=limit)


async def _call_safe_get(*a, **kw):
    import slavik_bot.tools as _tmod
    return await _tmod.safe_get(*a, **kw)


class WebSuiteMixin:
    _recent_searches = {}
    _tavily_until: dict[tuple[str, int], float] = {}

    async def _tavily_post(
        self, endpoint: str, payload: dict[str, Any], *, timeout: float = 45.0
    ) -> dict[str, Any]:
        """POST to api.tavily.com/{endpoint} with Bearer auth (Pocket_bitik-style)."""
        ep = str(endpoint or "").strip().lstrip("/").lower()
        if ep not in ("search", "extract", "crawl", "map"):
            raise ValueError(f"Неподдерживаемый эндпоинт Tavily: {ep!r} (допустимы: search, extract, crawl, map)")
        key = (self.ctx.settings.tavily_api_key or "").strip()
        if not key:
            raise RuntimeError("TAVILY_API_KEY не настроен")
        import time
        import hashlib
        scope = ep, hash(key)
        db = getattr(self.ctx,"db",None)
        slot = "web_unavailable_"+ep+"_"+hashlib.sha256(key.encode()).hexdigest()[:12]
        if scope not in self._tavily_until and hasattr(db,"get_setting"):
            saved=float(await db.get_setting(slot,"0") or 0)
            if saved>time.time():
                self._tavily_until[scope]=time.monotonic()+saved-time.time()
        left = self._tavily_until.get(scope, 0) - time.monotonic()
        if left > 0:
            raise RuntimeError(f"Tavily {ep} недоступен ещё {int(left)+1} с. Другие методы независимы.")
        clean_payload = {k: v for k, v in (payload or {}).items() if k != "api_key" and v is not None}
        async with httpx.AsyncClient(timeout=float(timeout)) as hc:
            r = await hc.post(
                f"{TAVILY_BASE_URL}/{ep}",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                json=clean_payload,
            )
        if r.status_code != 200:
            if r.status_code in (429, 432):
                retry = r.headers.get("retry-after", "")
                wait=int(retry) if retry.isdigit() else (3600 if r.status_code==432 else 60)
                self._tavily_until[scope] = time.monotonic() + wait
                if hasattr(db,"set_setting"):
                    await db.set_setting(slot,str(time.time()+wait))
            detail = (r.text or "")[:240]
            try:
                j = r.json()
                d = j.get("detail")
                if isinstance(d, dict):
                    detail = str(d.get("error") or d)[:240]
                elif d:
                    detail = str(d)[:240]
            except Exception:
                pass
            raise RuntimeError(f"Tavily {ep} HTTP {r.status_code}: {detail}")
        data = r.json()
        return data if isinstance(data, dict) else {"results": data}

    @staticmethod
    def _clean_domains(domains: Any, *, limit: int = 12) -> list[str]:
        return clean_domains(domains)[:limit]

    async def _search_sources(self, payload, mode, providers, allow_nsfw, scope):
        """Schedule allowed indexes once. Only the multi route consumes unfused batches."""
        query = payload["query"]
        n = payload["max_results"]
        tr = payload.get("time_range", "")
        fresh = payload["topic"] == "news" or tr in ("day", "week")
        multi = mode == "multi"
        explicit = providers is not None
        names = providers or []
        settings = getattr(self.ctx, "settings", None)
        env = os.getenv("SLAVIK_WEB_BACKEND", "").strip().lower()
        # A supplied transport or configured legacy backend remains usable for unscoped searches.
        legacy = not explicit and (env == "tavily" or "_tavily_post" in vars(self))
        cache_key = (getattr(self.ctx, "chat_id", 0), json.dumps([payload, mode, names, env, explicit, scope.platform, allow_nsfw], sort_keys=True))
        statuses = {}
        errors = []
        if legacy:
            try:
                result = await self._tavily_post("search", payload, timeout=40.0)
                return dict(result, backend="tavily", time_filter="native" if tr else "none")
            except Exception as exc:
                errors.append(f"tavily: {exc}")
        wants_gemini = any(p in ("google", "gemini") for p in names) if explicit else env not in ("free", "tavily")
        gemini = wants_gemini and gemini_web_available(settings)
        if wants_gemini and explicit and not gemini:
            statuses["gemini"] = "unavailable"
            errors.append("gemini: unavailable")
        free = [p for p in names if p in _FREE_NAMES] if explicit else list(_FREE_NAMES)
        common = dict(topic=payload["topic"], time_range=tr, max_results=n, include_images=False,
                      include_domains=payload.get("include_domains"), exclude_domains=payload.get("exclude_domains"),
                      allow_nsfw=allow_nsfw, timeout=22.0)

        async def google_search():
            if not gemini:
                return {}
            try:
                g_kw = dict(common, timeout=min(12.0, float(common.get("timeout") or 12.0)))
                data = await gemini_web_search(query, settings=settings, **g_kw)
                rows = [r for r in data.get("results", []) if scope.allows(r.get("url"))]
                if data.get("grounding_count") == 0:
                    rows = [dict(r, discovery="generated_text", score=0, providers=[], provider_ranks={}) for r in rows]
                grounded = [r for r in rows if r.get("discovery") == "grounding_chunk"]
                statuses["gemini"] = "ok" if grounded else ("filtered" if data.get("results") and not rows else "empty")
                return dict(data, results=rows, grounding_count=len(grounded))
            except Exception as exc:
                statuses["gemini"] = error_status(exc)
                errors.append(f"gemini: {exc}")
                return {}

        async def indexes():
            if not free:
                return {}
            try:
                if multi:
                    return await fetch_free_search_batches(query, mode=mode, providers=free, **common)
                return await free_web_search(query, providers=free if explicit else None, **common)
            except NoSearchResults as exc:
                return exc.data
            except Exception as exc:
                statuses["free"] = error_status(exc)
                errors.append(f"free: {exc}")
                return {}

        if multi or fresh:
            g, f = await asyncio.gather(google_search(), indexes())
        else:
            g = await google_search()
            f = {} if g.get("grounding_count") else await indexes()
        statuses.update(f.get("provider_status") or {})
        errors.extend(f.get("provider_errors") or [])
        g_rows = g.get("results") or []
        generated = [r for r in g_rows if r.get("discovery") == "generated_text"]
        backend = f.get("backend") or "none"
        tf = f.get("time_filter") or g.get("time_filter") or ("unsupported" if tr else "none")
        if multi:
            batches = list(f.get("batches") or [])
            if g_rows:
                batches.append((g.get("backend") or "gemini", g_rows))
            batches = [(p, [r for r in rows if scope.allows(r.get("url"))]) for p, rows in batches]
            results = web_evidence.rrf_fuse_batches(batches, limit=n)
            actual = [p for p, rows in batches if any(r.get("discovery") != "generated_text" for r in rows)]
            backend = "multi:" + "+".join(actual) if actual else g.get("backend", "none")
        else:
            # Fresh or fallback index results take precedence over prompt-only observations.
            results = list(f.get("results") or [])
            if not results:
                backend = g.get("backend") or backend
                tf = g.get("time_filter") or tf
            seen = {canonicalize_url(r.get("url")) for r in results}
            results.extend(r for r in g_rows if canonicalize_url(r["url"]) not in seen
                           and (not f.get("results") or r.get("discovery") != "generated_text"))
            results = results[:n]
        if tr and g_rows:
            if tf == "native" and any(r.get("discovery") == "grounding_chunk" for r in results):
                tf = "partial_native"
            elif not f.get("results") and not f.get("batches"):
                tf = "prompt_only"
        data = dict(results=results, answer=g.get("answer") or f.get("answer", ""),
                    backend=backend, time_filter=tf, requested_time_range=tr,
                    images=f.get("images", []), search_queries=g.get("search_queries") or f.get("search_queries", []),
                    provider_status=statuses, provider_errors=errors, generated_urls=generated,
                    provider_details=f.get("provider_details", []),
                    grounding_count=g.get("grounding_count", 0), generated_url_count=len(generated),
                    response_time=f.get("response_time") or g.get("response_time"))
        if not results and errors and not data["answer"]:
            if not explicit and not legacy and getattr(settings, "tavily_api_key", ""):
                try:
                    return dict(await self._tavily_post("search", payload, timeout=30.0), backend="tavily",
                                time_filter="native" if tr else "none", provider_errors=errors)
                except Exception as exc:
                    errors.append(f"tavily: {exc}")
            cached = self._recent_searches.get(cache_key)
            if cached and time.time() - cached[0] <= 3600:
                age = int(time.time() - cached[0])
                return dict(cached[1], answer=f"Кэш, возраст {age} с. " + cached[1]["answer"], provider_errors=errors)
            data["error"] = "; ".join(errors)
        elif results:
            if len(self._recent_searches) >= 64:
                self._recent_searches.pop(next(iter(self._recent_searches)))
            self._recent_searches[cache_key] = (time.time(), data)
        return data

    async def _read_search_documents(self, datasets, read_top):
        urls = {}
        # Consume rank 1 of each query before rank 2, with a single budget for the batch.
        for group in zip_longest(*(data.get("results") or [] for data in datasets)):
            for row in group:
                if not row:
                    continue
                key = canonicalize_url(row.get("url"))
                if key and row.get("discovery") != "generated_text":
                    urls.setdefault(key, row["url"])

        async def read(url):
            try:
                doc = await web_documents.fetch_document(url, ctx=self.ctx, getter=_call_safe_get)
                ev = web_documents.evidence(doc, WEB_EXTRACT_MAX_CHARS)
                if not _looks_like_js_shell(ev.get("text")):
                    return ev
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                ev = {"url": url, "error": str(exc) or type(exc).__name__}
            if blood_browser.available():
                try:
                    await assert_public_url(url)
                    bb = await blood_browser.render_markdown(url, max_chars=WEB_EXTRACT_MAX_CHARS, timeout_ms=12000)
                    if bb.get("ok") and (bb.get("content") or "").strip():
                        return {
                            "url": bb.get("url") or url,
                            "title": bb.get("title") or "",
                            "text": bb["content"],
                            "provider": "blood_browser",
                        }
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
            return ev

        limit = max(0, min(int(read_top), WEB_READ_TOP_MAX))
        return await asyncio.gather(*(read(u) for u in list(urls.values())[:limit]))

    async def _do_web_search(
        self,
        query: str,
        topic: str = "general",
        time_range: str = "",
        max_results: int = 5,
        search_depth: str = "basic",
        include_images: bool = False,
        include_domains: Optional[list[str]] = None,
        exclude_domains: Optional[list[str]] = None,
        include_raw_content: bool = False,
        platform: str = "",
        mode: str = "fast",
        providers: Optional[list[str]] = None,
        read_top: int = 0,
    ) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"error": "Пустой поисковый запрос"}
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        if include_images:
            bad, reason = is_hard_banned_web_query_or_url(q) if allow_nsfw else is_unsafe_web_query_or_url(q)
            if bad:
                return {"error": f"ОТКАЗ_ФИЛЬТРА: поиск картинок по этому запросу заблокирован ({reason})."}
        n_res = max(1, min(WEB_SEARCH_MAX_RESULTS, int(max_results or 5)))
        mode_norm = "multi" if str(mode or "").strip().lower() == "multi" else "fast"
        if providers is not None and not isinstance(providers, (list, tuple)):
            return {"error": "unsupported_provider", "results": []}
        names = list(dict.fromkeys(str(p).lower().strip() for p in providers or []))
        unknown = [p for p in names if p not in (*_FREE_NAMES, "gemini", "google")]
        if unknown or (providers is not None and not names):
            return {"error": "unsupported_provider: " + ", ".join(unknown or ["[]"]),
                    "provider_status": {p: "unsupported_provider" for p in unknown}, "results": []}
        plat_norm = str(platform or "").strip().lower()
        plat_domains = _platform_domains(plat_norm)
        payload: dict[str, Any] = {
            "query": q,
            "topic": topic if topic in ("general", "news", "finance") else "general",
            "search_depth": search_depth if search_depth in ("basic", "advanced") else "basic",
            "max_results": n_res,
            "include_answer": True,
        }
        inc_d = clean_domains(include_domains) or plat_domains
        exc_d = clean_domains(exclude_domains)
        if inc_d:
            payload["include_domains"] = inc_d
        if include_images:
            payload["include_images"] = True
            payload["include_image_descriptions"] = True
            if not allow_nsfw:
                for ad in _ADULT_EXCLUDE_DOMAINS:
                    if ad not in exc_d:
                        exc_d.append(ad)
        if exc_d:
            payload["exclude_domains"] = exc_d
        if include_raw_content:
            payload["include_raw_content"] = "markdown"
        if time_range in ("day", "week", "month", "year"):
            payload["time_range"] = time_range
        scope = DomainScope.build(q, include_domains, exc_d, plat_domains)
        search = self._search_sources(payload, mode_norm, names if providers is not None else None, allow_nsfw, scope)
        if include_images and (providers is None or "ddgs" in names):
            data, media = await asyncio.gather(search, free_image_search_ex(
                q, max_results=max(8, n_res), allow_nsfw=allow_nsfw,
                include_domains=inc_d, exclude_domains=exc_d, time_range=time_range,
            ))
            data = dict(data, images=list(data.get("images") or []) + media["images"],
                        provider_status={**data.get("provider_status", {}), "ddgs_images": media["status"]})
        else:
            data = await search
        if data.get("error") and not data.get("images"):
            return data
        images_clean: list[dict[str, Any]] = []
        if include_images:
            for item in (data.get("images") or []):
                src_u = ""
                w_im = 0
                h_im = 0
                if isinstance(item, str):
                    u, t, desc = item, "", ""
                elif isinstance(item, dict):
                    u = str(item.get("url") or "").strip()
                    t = str(item.get("title") or "").strip()
                    desc = str(item.get("description") or "").strip()
                    src_u = str(item.get("source_url") or item.get("page_url") or "").strip()
                    try:
                        w_im = int(item.get("width") or 0)
                        h_im = int(item.get("height") or 0)
                    except (TypeError, ValueError):
                        w_im, h_im = 0, 0
                else:
                    continue
                if not scope.allows(u, src_u):
                    continue
                u_low = u.lower()
                if any(bad_part in u_low for bad_part in _NON_IMAGE_PROXY_URL_PARTS):
                    continue
                bad_i, _ = is_hard_banned_web_query_or_url(f"{u} {t} {desc} {src_u}") if allow_nsfw else is_unsafe_web_query_or_url(f"{u} {t} {desc} {src_u}")
                if bad_i:
                    continue
                im_row: dict[str, Any] = {"url": u, "title": t[:140], "description": desc[:260]}
                if src_u:
                    im_row["source_url"] = src_u
                if isinstance(item, dict) and item.get("thumbnail_url"):
                    im_row["thumbnail_url"] = str(item["thumbnail_url"])
                if isinstance(item, dict) and item.get("provider"):
                    im_row["provider"] = str(item["provider"])
                if w_im > 0 and h_im > 0:
                    im_row["width"] = w_im
                    im_row["height"] = h_im
                images_clean.append(im_row)

        backend_top = str(data.get("backend") or "unknown")
        results_clean: list[dict[str, Any]] = []
        social_cand_urls: list[str] = []
        for idx_r, item in enumerate((data.get("results") or [])[:WEB_SEARCH_MAX_RESULTS], 1):
            u_item = str(item.get("url") or "")
            if not scope.allows(u_item):
                continue
            snip = (item.get("content") or item.get("snippet") or "")[:WEB_SEARCH_SNIPPET_CHARS]
            prov_i = str(item.get("provider") or backend_top)
            generated = item.get("discovery") == "generated_text"
            provs_i = [] if generated else list(item.get("providers") or [prov_i])
            snip_kind = str(item.get("snippet_kind") or item.get("content_kind") or ("search_snippet" if snip else "url_only"))
            pub_d = str(item.get("published_date") or "").strip()
            row: dict[str, Any] = {
                "title": item.get("title", ""),
                "url": u_item,
                "provider": prov_i,
                "providers": provs_i,
                "provider_ranks": {} if generated else item.get("provider_ranks", {prov_i: item.get("provider_rank") or idx_r}),
                "observations": item.get("observations", []),
                "snippet_provider": item.get("snippet_provider", prov_i),
                "provider_rank": int(item.get("provider_rank") or idx_r),
                "discovery": str(item.get("discovery") or "search_index"),
                "snippet_kind": snip_kind,
                "content_kind": snip_kind,
                "published_date": pub_d,
                "published_at": item.get("published_at") or (pub_d or None),
                "date_source": item.get("date_source") or ("provider_metadata" if pub_d else None),
                "score": 0.0 if generated else float(item.get("score") or 0.0),
                "snippet": snip,
            }
            if "chunk_index" in item:
                row["chunk_index"] = item["chunk_index"]
            if include_raw_content and item.get("raw_content"):
                row["raw_content"] = str(item.get("raw_content") or "")[:5000]
            results_clean.append(row)
            if row["discovery"] != "generated_text" and detect_social_platform(u_item) is not None:
                social_cand_urls.append(u_item)

        # Auto-enrich discovered Instagram / X / TikTok / Telegram public URLs
        social_posts_out: list[dict[str, Any]] = []
        if social_cand_urls:
            max_enr = 3 if plat_norm in ("x", "twitter", "instagram", "ig", "tiktok", "telegram", "tg") else 2
            try:
                enriched = await enrich_social_urls(social_cand_urls, max_urls=max_enr)
            except Exception:
                enriched = []
            seen_img_u = {im["url"] for im in images_clean}
            for sp in enriched:
                safe_sp_imgs: list[str] = []
                for iu in sp.image_urls[:6]:
                    bad_si, _ = (
                        is_hard_banned_web_query_or_url(f"{iu} {sp.text[:160]}")
                        if allow_nsfw
                        else is_unsafe_web_query_or_url(f"{iu} {sp.text[:160]}")
                    )
                    if bad_si or not scope.allows(iu, sp.canonical_url):
                        continue
                    safe_sp_imgs.append(iu)
                    if include_images and iu not in seen_img_u:
                        seen_img_u.add(iu)
                        images_clean.append({
                            "url": iu,
                            "title": f"[{sp.platform.upper()}] @{sp.author_handle or sp.author}",
                            "description": (sp.text or "")[:220],
                        })
                social_posts_out.append({
                    "platform": sp.platform,
                    "url": sp.canonical_url,
                    "author": sp.author,
                    "author_handle": sp.author_handle,
                    "published_at": sp.published_at,
                    "text": (sp.text or "")[:900],
                    "quoted_text": (sp.quoted_text or "")[:360],
                    "stats": sp.stats,
                    "image_urls": safe_sp_imgs,
                    "backend": sp.backend,
                })

        req_tr_out = str(data.get("requested_time_range") or payload.get("time_range") or "")
        tf_out = str(data.get("time_filter") or ("none" if not req_tr_out else "unknown"))
        output = {
            "query": q,
            "platform": plat_norm or "web",
            "mode": mode_norm,
            "backend": backend_top,
            "search_queries": list(data.get("search_queries") or [])[:5],
            "requested_time_range": req_tr_out,
            "time_filter": tf_out,
            "provider_errors": list(data.get("provider_errors") or []),
            "provider_status": data.get("provider_status", {}),
            "provider_details": data.get("provider_details", []),
            "grounding_count": data.get("grounding_count", 0),
            "generated_url_count": data.get("generated_url_count", 0),
            "generated_urls": data.get("generated_urls", []),
            "answer": data.get("answer") or "",
            "results": results_clean,
            "social_posts": social_posts_out,
            "images": images_clean[:12],
            "response_time": data.get("response_time"),
        }

        if read_top:
            output["documents"] = await self._read_search_documents([output], read_top)
        return output

    async def _page_media(self, page, allow_nsfw, prefer_canon):
        url = page["url"]
        media, errors = [], []
        wiki = {}
        known_wiki = self._parse_mediawiki_url(url)

        async def read_wiki():
            try:
                result = await self._fetch_mediawiki_canon_images(
                    url, max_images=8 if prefer_canon else 6, include_extract=True,
                )
                if result:
                    wiki.update(result)
            except Exception as exc:
                errors.append(error_status(exc))

        async def read_doc():
            try:
                doc = await web_documents.fetch_document(url, ctx=self.ctx, timeout=5.0, getter=_call_safe_get)
                media.extend(web_documents.extract_media_candidates(doc, allow_nsfw=allow_nsfw))
                if not known_wiki and doc.get("wiki_api"):
                    await read_wiki()
            except Exception as exc:
                errors.append(error_status(exc))

        # Keep whichever branch completed before the deadline, in document order.
        try:
            async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
                tasks.create_task(read_doc())
                if known_wiki:
                    tasks.create_task(read_wiki())
        except TimeoutError:
            errors.append("timeout")
        for image in [wiki.get("main_image"), *wiki.get("gallery_images", [])]:
            if image and image.get("url"):
                media.append(dict(image, source_url=url, detected_via="mediawiki", provider="pages"))
        return media, wiki, errors

    async def _image_pages(self, query, source, prefer_canon, scope, allow_nsfw, time_range):
        options = dict(max_results=WEB_SEARCH_MAX_RESULTS, include_images=False, platform=source,
                       time_range=time_range, include_domains=list(scope.include), exclude_domains=list(scope.exclude),
                       **({"mode": "multi"} if prefer_canon else {}))
        data = await self._do_web_search(query, **options)
        rows = list(data.get("results") or [])
        errors = list(data.get("provider_errors") or [])
        if data.get("error"):
            errors.append(data["error"])
        # Explicit legacy Wiki mode can request an additional Wiki lookup on an empty search.
        queries = [query]
        if prefer_canon and not rows and not (scope.sites or scope.platform or scope.include or data.get("error")):
            queries.append(f"{query} fandom wiki")
            extra = await self._do_web_search(queries[-1], **options)
            rows.extend(extra.get("results") or [])
            errors.extend(extra.get("provider_errors") or [])
        pages, images, wiki_pages = [], list(data.get("images") or []), []
        seen = set()
        for row in rows:
            url = row.get("url", "")
            key = canonicalize_url(url)
            if key in seen or row.get("discovery") == "generated_text" or not scope.allows(url):
                continue
            seen.add(key)
            if _DIRECT_IMG_EXT_RE.search(urlsplit(url).path):
                images.append(dict(row, source_url=url, detected_via="direct_search_result",
                                   description=row.get("snippet", "")))
            else:
                pages.append(row)
        for post in data.get("social_posts") or []:
            for url in post.get("image_urls", []):
                images.append(dict(url=url, source_url=post["url"], post_url=post["url"],
                                   author=post.get("author_handle") or post.get("author"),
                                   description=post.get("text", "")[:200], detected_via="social_post"))
        page_data = await asyncio.gather(*(self._page_media(page, allow_nsfw, prefer_canon) for page in pages[: (4 if prefer_canon else 3)]))
        for page, (media, wiki, failures) in zip(pages, page_data):
            images.extend(media)
            errors.extend(f"{page['url']}: {reason}" for reason in failures)
            if wiki:
                wiki_pages.append(wiki)
        if images:
            status = "ok"
        elif errors:
            status = "timeout" if all(e.endswith("timeout") for e in errors) else "provider_error"
        else:
            status = "filtered" if rows and not pages else "empty"
        return dict(images=images, pages=pages, canon_wiki_pages=wiki_pages, status=status, errors=errors, queries=queries)

    async def _image_snapshot(self, query, names, scope, source, prefer_canon, allow_nsfw, filters):
        from ..media_identify import danbooru_tag_search, safebooru_tag_search
        from ..art_platforms import artstation_image_search, konachan_image_search, zerochan_image_search
        kwargs = dict(max_results=20, include_domains=list(scope.include or scope.platform),
                      exclude_domains=list(scope.exclude))
        branches = {
            "pages": lambda: self._image_pages(query, source, prefer_canon, scope, allow_nsfw, filters["time_range"]),
            "bing_images": lambda: bing_image_search(query, allow_nsfw=allow_nsfw, **kwargs),
            "ddgs_images": lambda: free_image_search_ex(query, allow_nsfw=allow_nsfw, **kwargs, **filters),
            "commons": lambda: commons_image_search(query, **kwargs),
            "danbooru": lambda: danbooru_tag_search(query, max_results=12, allow_nsfw=allow_nsfw),
            "safebooru": lambda: safebooru_tag_search(query, max_results=10),
            "artstation": lambda: artstation_image_search(query, max_results=12, allow_nsfw=allow_nsfw),
            "konachan": lambda: konachan_image_search(query, max_results=10, allow_nsfw=allow_nsfw),
            "zerochan": lambda: zerochan_image_search(query, max_results=10, allow_nsfw=allow_nsfw),
        }
        batches = await asyncio.gather(*(branches[name]() for name in names), return_exceptions=True)
        statuses, errors, groups = {}, [], []
        pages, wiki_pages, queries = [], [], []
        blocked = is_hard_banned_web_query_or_url if allow_nsfw else is_unsafe_web_query_or_url
        for name, batch in zip(names, batches):
            if isinstance(batch, asyncio.CancelledError):
                raise batch
            if isinstance(batch, BaseException):
                statuses[name] = error_status(batch)
                errors.append(f"{name}: {statuses[name]}")
                continue
            queries.extend(batch.get("queries") or [])
            pages.extend(batch.get("pages") or [])
            wiki_pages.extend(batch.get("canon_wiki_pages") or [])
            errors.extend(f"{name}: {err}" for err in batch.get("errors") or [])
            if batch.get("error"):
                errors.append(f"{name}: {batch['error']}")
            group = []
            for item in batch.get("images") or []:
                url, src = item.get("url", ""), item.get("source_url", "")
                if not scope.allows(url, src) or any(p in url.lower() for p in _NON_IMAGE_PROXY_URL_PARTS):
                    continue
                title = item.get("title") or item.get("name") or ""
                desc = item.get("description") or item.get("alt") or ""
                if blocked(f"{url} {src} {title} {desc}")[0]:
                    continue
                candidate = dict(item, title=title, description=desc, provider=name)
                if candidate.get("variants"):
                    candidate["variants"] = [v for v in candidate["variants"] if scope.allows(v["url"], src)]
                if candidate.get("thumbnail_url") and not scope.allows(candidate["thumbnail_url"], src):
                    candidate.pop("thumbnail_url")
                group.append(candidate)
            groups.append(group)
            statuses[name] = ("ok" if group else "filtered" if batch.get("images") else batch.get("status", "empty"))

        # Round-robin between indexes, preserving each provider's order and duplicate observations.
        unique = {}
        for chunk in zip_longest(*groups):
            for item in chunk:
                if not item:
                    continue
                key = canonicalize_url(item["url"])
                stored = unique.setdefault(key, dict(item, providers=[], observations=[]))
                if item["provider"] not in stored["providers"]:
                    stored["providers"].append(item["provider"])
                stored["observations"].append({k: item[k] for k in ("provider", "source_url", "detected_via") if k in item})
        images = list(unique.values())
        status = "ok" if images else next((s for s in statuses.values() if s != "empty"), "empty")
        return dict(query=query, source=source, pages=pages, images=images, canon_wiki_pages=wiki_pages,
                    page_queries=queries,
                    applied_filters={name: batch.get("applied_filters", {}) for name, batch in zip(names, batches)
                                     if isinstance(batch, dict)},
                    provider_status=status, provider_statuses=statuses, provider_errors=errors,
                    provider_error="; ".join(errors), total_candidates=len(images))

    async def _do_web_image_search(
        self,
        query: str,
        max_results: int = 6,
        *,
        prefer_canon: bool = False,
        source: str = "all",
        time_range: str = "",
        region: str = "",
        size: str = "",
        image_type: str = "",
        include_domains: Optional[list[str]] = None,
        exclude_domains: Optional[list[str]] = None,
        cursor: int = 0,
        image_providers: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"error": "Пустой запрос для поиска картинок."}
        _q_no_ops = web_evidence.without_sites(q)
        if not _q_no_ops:
            return {"error": "В запросе указан только оператор site: без ключевых слов."}
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        bad, reason = is_hard_banned_web_query_or_url(q) if allow_nsfw else is_unsafe_web_query_or_url(q)
        if bad:
            try:
                await self.ctx.db.log_audit(
                    chat_id=self.ctx.chat_id, user_id=self.ctx.sender_id,
                    kind="image_safety", model="layer1_query_filter",
                    summary=f"BLOCKED web_image_search q={q[:80]!r} ({reason})",
                )
            except Exception:
                pass
            return {"error": f"ОТКАЗ_ФИЛЬТРА: запрос заблокирован фильтром безопасности ({reason})."}
        lim = max(1, min(12, int(max_results or 6)))
        offset = max(0, int(cursor or 0))
        source = str(source or "all").strip().lower()
        if image_providers is not None:
            default_img_provs = image_providers
        elif source in ("booru", "anime", "danbooru"):
            default_img_provs = ("danbooru", "konachan", "safebooru", "artstation", "pages", "bing_images")
        elif (
            "_do_web_search" in vars(self)
            and bing_image_search is _ORIG_BING_IMAGE_SEARCH
            and free_image_search_ex is _ORIG_FREE_IMAGE_SEARCH_EX
        ):
            default_img_provs = ("pages",)
        else:
            default_img_provs = ("pages", "bing_images", "ddgs_images", "danbooru", "artstation", "safebooru", "konachan")
        names = tuple(dict.fromkeys(str(p).strip().lower() for p in default_img_provs))
        unknown = [
            p for p in names
            if p not in ("pages", "bing_images", "ddgs_images", "commons", "danbooru", "safebooru", "artstation", "konachan", "zerochan")
        ]
        if not names or unknown:
            return {"error": "unsupported_provider: " + ", ".join(unknown or ["[]"]),
                    "provider_status": "unsupported_provider", "images": []}
        scope = DomainScope.build(q, include_domains, exclude_domains, _platform_domains(source))
        filters = dict(time_range=time_range, region=region, size=size, image_type=image_type)
        key = (q, names, scope, source, prefer_canon, allow_nsfw, tuple(filters.values()))
        ctx = self.ctx
        if not hasattr(ctx, "_turn_image_search_snapshots"):
            ctx._turn_image_search_snapshots = {}
        if not hasattr(ctx, "_turn_image_search_locks"):
            ctx._turn_image_search_locks = {}
        snapshots = ctx._turn_image_search_snapshots
        async with ctx._turn_image_search_locks.setdefault(key, asyncio.Lock()):
            if key not in snapshots:
                snapshots[key] = await self._image_snapshot(q, names, scope, source, prefer_canon, allow_nsfw, filters)
        snapshot = snapshots[key]
        page = [dict(it) for it in snapshot["images"][offset:offset + lim]]
        # Attach pure verifiable facts about URLs already posted in this chat (zero download cost)
        if page and getattr(self.ctx, "db", None) is not None and hasattr(self.ctx.db, "check_chat_urls_seen"):
            try:
                cand_urls = []
                for it in page:
                    for uf in (it.get("url"), it.get("source_url"), it.get("post_url")):
                        if uf:
                            cand_urls.append(str(uf))
                seen_map = await self.ctx.db.check_chat_urls_seen(self.ctx.chat_id, cand_urls)
                if seen_map:
                    for it in page:
                        hit = (
                            seen_map.get(str(it.get("url") or ""))
                            or seen_map.get(str(it.get("source_url") or ""))
                            or seen_map.get(str(it.get("post_url") or ""))
                        )
                        if hit:
                            it["already_in_chat"] = hit
            except Exception:
                pass
        urls = {item["url"] for item in page}
        wiki_pages = []
        for wiki in snapshot["canon_wiki_pages"]:
            main = wiki.get("main_image")
            gallery = [im for im in wiki.get("gallery_images", []) if im.get("url") in urls]
            if main and main.get("url") not in urls:
                main = None
            if main or gallery:
                wiki_pages.append(dict(wiki, main_image=main, gallery_images=gallery))
        return dict(snapshot, images=page, cursor=offset, canon_wiki_pages=wiki_pages,
                    direct_files=[i for i in page if i.get("detected_via") == "direct_search_result"],
                    social_images=[i for i in page if i.get("detected_via") == "social_post"],
                    next_cursor=offset + lim if offset + lim < snapshot["total_candidates"] else None)

    async def _fetch_and_verify_web_image(
        self, url: str, *, context_hint: str = ""
    ) -> tuple[bytes, str, str, dict[str, Any]]:
        """3-layer SSRF-safe + Fail-Closed NSFW/Extremism/Gore/Shock verification for web images."""
        u = str(url or "").strip()
        if not u.startswith(("http://", "https://")):
            raise ValueError("Нужен прямой http/https URL изображения")
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        # In-turn memoization: never re-download or re-run safety VLM for the exact same verified URL in one turn!
        _img_memo: dict[tuple[str, bool], tuple[bytes, str, str, dict[str, Any]]] = getattr(self.ctx, "_turn_web_img_cache", None)
        if _img_memo is None:
            _img_memo = {}
            setattr(self.ctx, "_turn_web_img_cache", _img_memo)
        _memo_key = (u, allow_nsfw)
        if _memo_key in _img_memo:
            return _img_memo[_memo_key]
        # Layer 1: URL & hint blocklist (SFW strict when allow_nsfw=0; universal red-lines always enforced!)
        bad, reason = (
            is_hard_banned_web_query_or_url(f"{u} {context_hint}")
            if allow_nsfw else
            is_unsafe_web_query_or_url(f"{u} {context_hint}")
        )
        if bad:
            try:
                await self.ctx.db.log_audit(
                    chat_id=self.ctx.chat_id, user_id=self.ctx.sender_id,
                    kind="image_safety", model="layer1_url_filter",
                    summary=f"BLOCKED url={u[:100]!r} ({reason})",
                )
            except Exception:
                pass
            raise PermissionError(f"ОТКАЗ_ФИЛЬТРА: URL/контекст заблокирован фильтром безопасности ({reason}).")

        # Layer 1b: Fast JSON/oEmbed resolution for artwork webpage URLs (DeviantArt, ArtStation, Pixiv, Zerochan)
        resolved_art_meta: Optional[dict[str, Any]] = None
        fetch_url = u
        try:
            from ..art_platforms import host_download_semaphore, resolve_art_platform_url
            resolved_art_meta = await resolve_art_platform_url(u)
            if resolved_art_meta and resolved_art_meta.get("images"):
                fetch_url = str(resolved_art_meta["images"][0]).strip()
                bad_r, reason_r = (
                    is_hard_banned_web_query_or_url(f"{fetch_url} {context_hint}")
                    if allow_nsfw else
                    is_unsafe_web_query_or_url(f"{fetch_url} {context_hint}")
                )
                if bad_r:
                    raise PermissionError(f"ОТКАЗ_ФИЛЬТРА: URL/контекст заблокирован фильтром безопасности ({reason_r}).")
        except PermissionError:
            raise
        except Exception:
            host_download_semaphore = None  # type: ignore[assignment]
            resolved_art_meta = None

        # Layer 2: SSRF-safe download + magic-byte validation (with CDN Referer & per-host concurrency cap)
        soc_hdrs = dict(social_download_headers(fetch_url))
        if resolved_art_meta and resolved_art_meta.get("referer") and "Referer" not in soc_hdrs:
            soc_hdrs["Referer"] = str(resolved_art_meta["referer"])
        _hsem = host_download_semaphore(fetch_url) if host_download_semaphore is not None else None
        try:
            async def _do_get_img():
                if soc_hdrs:
                    return await _call_safe_get(fetch_url, max_bytes=8_000_000, timeout=18.0, headers=soc_hdrs)
                return await _call_safe_get(fetch_url, max_bytes=8_000_000, timeout=18.0)
            if _hsem is not None:
                async with _hsem:
                    r = await _do_get_img()
            else:
                r = await _do_get_img()
        except SSRFError as e:
            raise ValueError(f"URL заблокирован защитой SSRF: {e}") from None
        r.raise_for_status()
        raw = r.content
        direct_url = str(getattr(r, "url", "") or u)
        mime, ext = self._sniff_img_bytes(raw)
        if not mime and (r.content_type or "").startswith("text/html"):
            doc = await asyncio.to_thread(web_documents.parse_html_document, r.text()[:120_000], direct_url)
            cand_urls = [im["url"] for im in web_documents.extract_media_candidates(doc, allow_nsfw=allow_nsfw)]
            cand_urls.sort(key=lambda u: not re.search(r"\.gif(?:[?#]|$)", u, re.I))
            for cand_u in cand_urls[:3]:
                bad_c, _ = (
                    is_hard_banned_web_query_or_url(f"{cand_u} {context_hint}")
                    if allow_nsfw else
                    is_unsafe_web_query_or_url(f"{cand_u} {context_hint}")
                )
                if bad_c:
                    continue
                try:
                    c_hdrs = social_download_headers(cand_u)
                    r2 = await (
                        _call_safe_get(cand_u, max_bytes=8_000_000, timeout=18.0, headers=c_hdrs)
                        if c_hdrs else
                        _call_safe_get(cand_u, max_bytes=8_000_000, timeout=18.0)
                    )
                    r2.raise_for_status()
                    m2, e2 = self._sniff_img_bytes(r2.content)
                    if m2:
                        raw, mime, ext = r2.content, m2, e2
                        direct_url = str(getattr(r2, "url", "") or cand_u)
                        break
                except Exception:
                    continue
        if not mime:
            raise ValueError(
                f"По этому URL не поддерживаемая картинка (content-type={r.content_type or 'unknown'}, ожидается JPG/PNG/WEBP/GIF)."
            )
        verdict = await self._verify_image_bytes(raw, mime, ext, u, direct_url, context_hint)
        if resolved_art_meta:
            verdict["resolved_art"] = {
                "site": resolved_art_meta.get("site", ""),
                "work_url": resolved_art_meta.get("work_url", u),
                "author": resolved_art_meta.get("author", ""),
                "author_url": resolved_art_meta.get("author_url", ""),
                "title": resolved_art_meta.get("title", ""),
            }
        if len(_img_memo) < 24:
            _img_memo[_memo_key] = (raw, mime, ext, verdict)
        return raw, mime, ext, verdict

    async def _verify_image_bytes(self, raw, mime, ext, u, direct_url, context_hint):
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        animated = bool(ext == "gif" or (ext == "webp" and b"ANIM" in raw[:4096]))

        # Layer 3: Fail-closed multimodal safety gate (gemini-decision-1 + Vision backup)
        from ..llm import resolve_vision_model
        vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
        verdict = await self.ctx.llm.check_image_safety(
            raw,
            mime_type=mime,
            context_hint=context_hint,
            vision_model=vis_mdl,
            fallback_models=await self._search_fallback_models(),
            allow_nsfw=allow_nsfw,
        )
        try:
            await self.ctx.db.log_audit(
                chat_id=self.ctx.chat_id, user_id=self.ctx.sender_id,
                kind="image_safety", model=str(verdict.get("model") or "unknown"),
                latency_ms=int(verdict.get("latency_ms") or 0),
                summary=f"{'SAFE' if verdict.get('safe') else 'BLOCKED'} cat={verdict.get('category')} p={verdict.get('score')} url={u[:80]}",
            )
        except Exception:
            pass
        if not verdict.get("safe"):
            raise PermissionError(
                f"ОТКАЗ_ФИЛЬТРА: картинка не прошла проверку безопасности ({verdict.get('reason') or verdict.get('category')}). "
                "Отправлять и сохранять такой контент запрещено."
            )
        verdict = dict(verdict)
        verdict.setdefault("direct_url", direct_url)
        verdict.setdefault("mime", mime)
        verdict.setdefault("animated", animated)
        verdict.setdefault("bytes", len(raw))
        return verdict

    async def _load_chat_compare_image(self, compare_msg_id: int) -> Optional[bytes]:
        """Load image bytes from a chat message in the current chat for side-by-side contact-sheet comparison."""
        mid = int(compare_msg_id or 0)
        if mid <= 0:
            return None
        art = getattr(self.ctx, "art", None)
        if art is not None and hasattr(art, "load_art_original_sync"):
            try:
                orig = await asyncio.to_thread(art.load_art_original_sync, self.ctx.chat_id, mid)
                if orig and orig[0]:
                    return orig[0]
            except Exception:
                pass
        try:
            if self.ctx.client is not None:
                m = await self.ctx.client.get_messages(self.ctx.chat_id, ids=mid)
                if isinstance(m, list):
                    m = m[0] if m else None
                if m and getattr(m, "media", None):
                    raw_m, _mime_m = await download_best_visual(self.ctx.client, m, max_bytes=10_000_000)
                    if raw_m:
                        return raw_m
        except Exception as e:
            log.debug("compare_msg_id #%s telegram load skipped: %s", mid, e)
        try:
            ro = getattr(self.ctx.db, "ro_conn", None)
            if ro is not None:
                cur = await ro.execute(
                    "SELECT file_path FROM media_vault WHERE chat_id=? AND source_msg_id=? AND file_path != '' ORDER BY id DESC LIMIT 1",
                    (int(self.ctx.chat_id), mid),
                )
                row = await cur.fetchone()
                fp = str(row[0] or "") if row else ""
                if fp and Path(fp).is_file():
                    return await asyncio.to_thread(Path(fp).read_bytes)
        except Exception:
            pass
        return None

    async def _load_source_image_bytes(
        self,
        *,
        source_msg_id: int = 0,
        media_id: int = 0,
        file_path: str = "",
        image_url: str = "",
        artifact: str = "",
    ) -> tuple[Optional[bytes], str, str]:
        """Load raw image bytes from a chat message, media vault, /workspace file, or public URL.
        Returns `(raw_bytes, source_label, error_or_empty)`."""
        art_s = str(artifact or "").strip()
        if art_s:
            m_msg = re.fullmatch(r"(?:msg:#?|chat:#?|#)(\d+)", art_s, re.I)
            m_vault = re.fullmatch(r"(?:vault|media):(\d+)", art_s, re.I)
            if m_msg:
                source_msg_id = int(m_msg.group(1))
                art_s = ""
            elif m_vault:
                media_id = int(m_vault.group(1))
                art_s = ""
            elif art_s.lower().startswith("ws:"):
                file_path = art_s[3:].strip()
                art_s = ""
            elif art_s.startswith("/workspace/"):
                file_path = art_s
                art_s = ""
            elif art_s.lower().startswith(("http://", "https://")):
                image_url = art_s
                art_s = ""
        if art_s:
            from . import browser_files
            try:
                _, data = await browser_files.read_artifact(self.ctx, art_s)
            except (ValueError, OSError) as exc:
                return None, "", str(exc) if isinstance(exc, ValueError) else "Файл недоступен"
            return data, "artifact:" + art_s, ""
        if int(media_id or 0) > 0 and self.ctx.db is not None:
            it = await self.ctx.db.get_media_item_for_chat(int(media_id), self.ctx.chat_id)
            if not it or not Path(str(it.get("file_path") or "")).is_file():
                return None, "", f"В медиа-сейфе чата не найден файл media_id={int(media_id)}."
            return Path(str(it["file_path"])).read_bytes(), f"vault:{int(media_id)}", ""
        if int(source_msg_id or 0) > 0:
            mid = int(source_msg_id)
            if self.ctx.client is None:
                return None, "", "Telegram-клиент недоступен."
            msg = await self.ctx.client.get_messages(self.ctx.chat_id, ids=mid)
            if not msg or not getattr(msg, "media", None):
                return None, "", f"В сообщении #{mid} нет медиа."
            self.ctx.verified_msg_ids.add(mid)
            raw_b, _bm = await download_best_visual(self.ctx.client, msg, max_bytes=16_000_000)
            if not raw_b:
                return None, "", f"Не удалось извлечь изображение из сообщения #{mid}."
            return raw_b, f"msg:#{mid}", ""
        if str(file_path or "").strip():
            fp, raw_ws = self._read_ws_file(str(file_path).strip())
            return raw_ws, f"ws:{fp.name}", ""
        if str(image_url or "").strip():
            raw_u, _mime, _ext, _v = await self._fetch_and_verify_web_image(str(image_url).strip())
            return raw_u, str(image_url).strip()[:120], ""
        return None, "", "Укажи source_msg_id, media_id, file_path или image_url для обратного поиска по картинке."

    async def _reverse_strip(self, query, result, source):
        hits = (result.get("images") or [])[:4]
        if not native(self.ctx) or not hits:
            return
        from .batch_helpers import build_labeled_contact_sheet

        async def thumbnail(i, hit):
            url = hit.get("thumbnail") or hit.get("thumb_url") or hit.get("url")
            if not url:
                return None
            try:
                # Same SSRF, redirect and media safety checks as web_inspect_image.
                raw, *_ = await asyncio.wait_for(self._fetch_and_verify_web_image(url), timeout=4.0)
                return (str(i), raw)
            except Exception:
                return None

        thumbs = await asyncio.gather(*(thumbnail(i, hit) for i, hit in enumerate(hits, 1)))
        labeled = [("Query", query), *(item for item in thumbs if item)]
        if len(labeled) > 1:
            sheet = await asyncio.to_thread(build_labeled_contact_sheet, labeled, cell_size=(240, 240), max_cols=5)
            if sheet:
                result["comparison"] = await observe(self.ctx, sheet, "sheet:" + source,
                                                     label=" | ".join(n for n, _ in labeled))

    async def _do_reverse_image_search(
        self,
        *,
        source_msg_id: int = 0,
        media_id: int = 0,
        file_path: str = "",
        image_url: str = "",
        artifact: str = "",
        crop: Any = None,
        regions: Optional[list[dict[str, Any]]] = None,
        providers: Optional[list[str]] = None,
        frame_secs: Optional[list[float]] = None,
        max_results: int = 8,
    ) -> dict[str, Any]:
        """Run host-level reverse visual search (Yandex CBIR + Ascii2D color/bovw + SauceNAO + IQDB + Trace.moe)
        across 1 image/crop, batch regions, OR extracted video/GIF keyframes (`frame_secs`)."""
        from ..reverse_image_search import apply_image_crop, auto_trim_letterbox, reverse_search_image

        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        sn_key = str(getattr(self.ctx.settings, "saucenao_api_key", "") or "").strip()
        lim = max(1, min(12, int(max_results or 8)))
        prov_list = [str(p).strip().lower() for p in (providers or []) if str(p).strip()] or None

        # Video/GIF keyframe reverse search when `frame_secs` is passed OR message contains a video!
        raw_vid_bytes: Optional[bytes] = None
        vid_label = ""
        if frame_secs or (int(source_msg_id or 0) > 0 and self.ctx.client is not None):
            try:
                if int(source_msg_id or 0) > 0 and self.ctx.client is not None:
                    _m_chk = await self.ctx.client.get_messages(self.ctx.chat_id, ids=int(source_msg_id))
                    _dm_chk, _dsz_chk = msg_mime_and_size(_m_chk) if _m_chk and getattr(_m_chk, "media", None) else ("", 0)
                    if _m_chk and (_dm_chk.startswith("video/") or _dm_chk == "image/gif" or frame_secs):
                        if _dm_chk.startswith("video/") or _dm_chk == "image/gif":
                            if not _dsz_chk or _dsz_chk <= 45_000_000:
                                raw_vid_bytes = await self._download_msg_media(_m_chk, max_bytes=45_000_000)
                                vid_label = f"video:msg:#{int(source_msg_id)}"
                elif str(file_path or "").strip() and frame_secs:
                    _fp_v, raw_vid_bytes = self._read_ws_file(str(file_path).strip())
                    vid_label = f"video:ws:{_fp_v.name}"
            except Exception:
                raw_vid_bytes = None

        if raw_vid_bytes:
            from ..media_identify import extract_video_keyframes
            kframes = await extract_video_keyframes(raw_vid_bytes, frame_secs=frame_secs, count=3)
            if kframes:
                async def _run_kf(ts_s: float, fbytes: bytes) -> dict[str, Any]:
                    kf_kw: dict[str, Any] = {
                        "allow_nsfw": allow_nsfw,
                        "max_results": lim,
                        "saucenao_api_key": sn_key,
                    }
                    if prov_list:
                        kf_kw["providers"] = prov_list
                    rr = await reverse_search_image(fbytes, **kf_kw)
                    await self._reverse_strip(fbytes, rr, f"{vid_label}@{ts_s}")
                    return {"id": f"t={ts_s:.1f}s", "op": "search", "image_meta": {}, **rr}

                kf_outs = list(await asyncio.gather(*(_run_kf(t_v, fb_v) for t_v, fb_v in kframes[:3]), return_exceptions=True))
                norm_kfs: list[dict[str, Any]] = []
                for (t_v, _), ko in zip(kframes[:3], kf_outs):
                    if isinstance(ko, BaseException):
                        norm_kfs.append({"id": f"t={t_v:.1f}s", "ok": False, "error": str(ko)[:200]})
                    else:
                        norm_kfs.append(ko)
                return {
                    "ok": any(bool(r.get("ok")) for r in norm_kfs),
                    "multi_region": True,
                    "source_label": vid_label,
                    "regions": norm_kfs,
                }

        raw, src_label, err = await self._load_source_image_bytes(
            source_msg_id=source_msg_id,
            media_id=media_id,
            file_path=file_path,
            image_url=image_url,
            artifact=artifact,
        )
        if err or not raw:
            return {"error": err or "Не удалось загрузить исходное изображение."}

        # Multi-region batch reverse search & OCR (`regions=[{"id":"full","op":"search"}, {"id":"text","crop":[...],"op":"ocr"}]`)
        clean_regions: list[dict[str, Any]] = []
        if isinstance(regions, list) and regions:
            for idx_r, reg in enumerate(regions[:4], 1):
                if isinstance(reg, dict):
                    rid = str(reg.get("id") or f"region_{idx_r}").strip()[:40]
                    rcrop = reg.get("crop")
                    rop = str(reg.get("op") or "search").strip().lower()
                    if rop not in ("search", "ocr"):
                        rop = "search"
                    clean_regions.append({"id": rid, "crop": rcrop, "op": rop})
        if clean_regions:
            async def _run_region(reg_spec: dict[str, Any]) -> dict[str, Any]:
                rid = reg_spec["id"]
                rop = reg_spec["op"]
                try:
                    r_bytes, rmime, r_meta = await asyncio.to_thread(
                        apply_image_crop, raw, reg_spec.get("crop"), upscale_small=(rop == "ocr")
                    )
                except Exception as ce:
                    return {"id": rid, "op": rop, "ok": False, "error": f"Ошибка crop: {ce}"}
                if rop == "ocr":
                    ocr_txt = ""
                    if getattr(self.ctx, "llm", None) is not None and hasattr(self.ctx.llm, "ocr_image"):
                        ocr_txt = str(
                            await self.ctx.llm.ocr_image(
                                r_bytes,
                                mime_type=rmime or "image/png",
                                allow_nsfw=allow_nsfw,
                            )
                            or ""
                        ).strip()
                    else:
                        return {"id": rid, "op": "ocr", "ok": False, "image_meta": r_meta, "error": "OCR недоступен."}
                    return {
                        "id": rid,
                        "op": "ocr",
                        "ok": bool(ocr_txt),
                        "ocr_text": ocr_txt,
                        "image_meta": r_meta,
                        "backend_status": {"ocr": "ok" if ocr_txt else "no_text"},
                        "images": [],
                        "pages": [],
                        "anime_matches": [],
                        "visual_tags": [],
                    }
                r_kwargs: dict[str, Any] = {
                    "allow_nsfw": allow_nsfw,
                    "max_results": lim,
                    "saucenao_api_key": sn_key,
                }
                if prov_list:
                    r_kwargs["providers"] = prov_list
                res_r = await reverse_search_image(r_bytes, **r_kwargs)
                await self._reverse_strip(r_bytes, res_r, f"{src_label}/{rid}")
                return {"id": rid, "op": "search", "image_meta": r_meta, **res_r}

            reg_outs = list(await asyncio.gather(*(_run_region(r) for r in clean_regions), return_exceptions=True))
            norm_regions: list[dict[str, Any]] = []
            for spec, ro in zip(clean_regions, reg_outs):
                if isinstance(ro, BaseException):
                    norm_regions.append({"id": spec["id"], "ok": False, "error": str(ro)[:200]})
                else:
                    norm_regions.append(ro)
            return {
                "ok": any(bool(r.get("ok")) for r in norm_regions),
                "multi_region": True,
                "source_label": src_label,
                "regions": norm_regions,
            }

        crop_meta: dict[str, Any] = {}
        try:
            if crop is None:
                search_bytes, _cmime, crop_meta = await asyncio.to_thread(auto_trim_letterbox, raw)
            else:
                search_bytes, _cmime, crop_meta = await asyncio.to_thread(
                    apply_image_crop, raw, crop, upscale_small=False
                )
        except Exception as ce:
            return {"error": f"Ошибка crop: {ce}"}

        rev_kwargs: dict[str, Any] = {
            "allow_nsfw": allow_nsfw,
            "max_results": lim,
            "saucenao_api_key": sn_key,
        }
        if prov_list:
            rev_kwargs["providers"] = prov_list
        res = await reverse_search_image(search_bytes, **rev_kwargs)
        await self._reverse_strip(search_bytes, res, src_label)
        res["source_label"] = src_label
        res["image_meta"] = crop_meta
        return res

    async def _do_web_inspect_image(self, url: str = "", question: str = "", *, compare_msg_id: int = 0, artifact: str = "", view: str = "auto") -> str:
        if int(compare_msg_id or 0) > 0:
            return await self._do_batch_web_inspect_images([url], question=question, compare_msg_id=int(compare_msg_id), view=view)
        ref = artifact or url
        if ref.startswith("img#"):
            return await self._do_inspect_image(ref, question, view=view)
        if artifact:
            raw, label, error = await self._load_source_image_bytes(artifact=artifact)
            if error or not raw:
                raise ValueError(error or "Файл недоступен")
            mime, ext = self._sniff_img_bytes(raw)
            if not mime:
                raise ValueError("Формат изображения не поддерживается")
            verdict = await self._verify_image_bytes(raw, mime, ext, label, "", question)
        else:
            raw, mime, ext, verdict = await self._fetch_and_verify_web_image(url, context_hint=question)
        from ..harness import record_call_effect
        from ..llm import resolve_vision_model
        source = "browser:" + artifact if artifact else "url:" + str(verdict.get("direct_url") or url)
        fact, describe = await inspect_pixels(self.ctx, view, raw, source)
        desc = ""
        if describe:
            vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
            q = (question or "").strip() or (
                "Подробно и точно опиши это изображение на русском: что изображено, стиль, качество, видимый текст и суть мема/картинки."
            )
            desc = await self.ctx.llm.vision_describe(raw, mime_type=mime, prompt=q, model=vis_mdl,
                                                      allow_nsfw=bool(self.ctx.chat.get("allow_nsfw", 0)))
        media_facts = {
            **({"artifact": artifact} if artifact else {"direct_url": str(verdict.get("direct_url") or url)}),
            "mime": str(verdict.get("mime") or mime),
            "animated": bool(verdict.get("animated", ext == "gif")),
            "bytes": int(verdict.get("bytes") or len(raw)),
        }
        if isinstance(verdict.get("resolved_art"), dict):
            media_facts["art_meta"] = verdict["resolved_art"]
        # Pure verifiable chat-history duplicate fact (SHA-256 + perceptual dHash + URL)
        if getattr(self.ctx, "db", None) is not None and hasattr(self.ctx.db, "check_chat_visual_duplicate"):
            try:
                import hashlib as _hl_wi
                from ..media_gate import compute_dhash
                _sha_wi = _hl_wi.sha256(raw).hexdigest()
                _dh_wi = (await asyncio.to_thread(compute_dhash, raw)) if not media_facts["animated"] else ""
                _work_u = str((verdict.get("resolved_art") or {}).get("work_url") or url or "")
                _dup = await self.ctx.db.check_chat_visual_duplicate(
                    self.ctx.chat_id, sha256=_sha_wi, dhash=_dh_wi,
                    canonical_url=str(verdict.get("direct_url") or url or ""), work_url=_work_u,
                )
                media_facts["already_in_chat"] = bool(_dup)
                if _dup:
                    media_facts["chat_duplicate"] = _dup
            except Exception:
                pass
        record_call_effect("web_media", media_facts)
        facts_json = json.dumps(media_facts, ensure_ascii=False)
        return (
            f"[Фильтр безопасности: OK ({verdict.get('model')}, риск={verdict.get('score')})]\n"
            f"[Медиа: {facts_json}]\n"
            + ("\n".join(filter(None, (fact, desc))) or "Не удалось описать картинку.")
        )

    async def _do_batch_web_inspect_images(
        self, urls: list[str], question: str = "", *, compare_msg_id: int = 0, view: str = "auto"
    ) -> str:
        """v9.6+v32.0 Batch Web Vision: concurrently fetch & safety-check up to 6 URLs (or 5 + [TARGET] chat image),
        compose 1 labeled contact sheet, and inspect/compare all of them in ONE Vision LLM call!"""
        from ..harness import record_call_effect
        from .batch_helpers import build_labeled_contact_sheet

        cmp_mid = int(compare_msg_id or 0)
        cap_urls = 5 if cmp_mid > 0 else 6

        async def _one(idx: int, u: str) -> tuple[int, str, Optional[bytes], str, Optional[dict[str, Any]]]:
            try:
                raw, mime, ext, verdict = await self._fetch_and_verify_web_image(u, context_hint=question)
                facts: dict[str, Any] = {
                    "direct_url": str(verdict.get("direct_url") or u),
                    "mime": str(verdict.get("mime") or mime),
                    "animated": bool(verdict.get("animated", ext == "gif")),
                    "bytes": int(verdict.get("bytes") or len(raw)),
                }
                if isinstance(verdict.get("resolved_art"), dict):
                    facts["art_meta"] = verdict["resolved_art"]
                if getattr(self.ctx, "db", None) is not None and hasattr(self.ctx.db, "check_chat_visual_duplicate"):
                    try:
                        import hashlib as _hl_bi
                        from ..media_gate import compute_dhash
                        _sha_bi = _hl_bi.sha256(raw).hexdigest()
                        _dh_bi = (await asyncio.to_thread(compute_dhash, raw)) if not facts["animated"] else ""
                        _work_bi = str((verdict.get("resolved_art") or {}).get("work_url") or u)
                        _dup_bi = await self.ctx.db.check_chat_visual_duplicate(
                            self.ctx.chat_id, sha256=_sha_bi, dhash=_dh_bi,
                            canonical_url=facts["direct_url"], work_url=_work_bi,
                        )
                        facts["already_in_chat"] = bool(_dup_bi)
                        if _dup_bi:
                            facts["chat_duplicate"] = _dup_bi
                    except Exception:
                        pass
                dup_tag = (
                    f" ⚠️ ALREADY_IN_CHAT(#{facts['chat_duplicate']['msg_id']}, {facts['chat_duplicate']['match_kind']})"
                    if facts.get("already_in_chat") and isinstance(facts.get("chat_duplicate"), dict)
                    else ""
                )
                return idx, u, raw, f"OK ({verdict.get('model')}, риск={verdict.get('score')}){dup_tag}", facts
            except Exception as e:
                return idx, u, None, f"ПРОПУЩЕНО: {str(e)[:140]}", None

        target_raw: Optional[bytes] = None
        if cmp_mid > 0:
            target_raw, fetched = await asyncio.gather(
                self._load_chat_compare_image(cmp_mid),
                asyncio.gather(*(_one(i, u) for i, u in enumerate(urls[:cap_urls], 1))),
            )
            fetched = list(fetched)
        else:
            fetched = list(await asyncio.gather(*(_one(i, u) for i, u in enumerate(urls[:cap_urls], 1))))
        labeled: list[tuple[str, bytes]] = []
        manifest: list[str] = []
        media_items: list[dict[str, Any]] = []
        if cmp_mid > 0:
            if target_raw:
                labeled.append((f"[TARGET #{cmp_mid}]", target_raw))
                manifest.append(f"[TARGET] Исходник из чата #{cmp_mid}")
            else:
                manifest.append(f"[TARGET] ⚠️ Не удалось загрузить картинку из чата #{cmp_mid} — сравниваю только кандидатов")
        number = 0
        for _, u, raw, st, facts in fetched:
            if not raw:
                manifest.append(f"[пропуск] {u} — {st}")
                continue
            number += 1
            f_str = f" | {json.dumps(facts, ensure_ascii=False)}" if facts else ""
            manifest.append(f"[{number}] {u} — {st}{f_str}")
            if facts:
                media_items.append({"index": number, **facts})
            labeled.append((f"[{number}] URL #{number}", raw))
        if media_items:
            record_call_effect("web_media", media_items)
        if not any(lbl.startswith("[") and not lbl.startswith("[TARGET") for lbl, _ in labeled):
            return "Ни одна из веб-картинок не прошла загрузку/фильтр безопасности:\n" + "\n".join(manifest)
        sheet_bytes = await asyncio.to_thread(build_labeled_contact_sheet, labeled)
        if not sheet_bytes:
            return "Не удалось собрать контакт-лист изображений:\n" + "\n".join(manifest)
        fact, describe = await inspect_pixels(self.ctx, view, sheet_bytes, "sheet:web",
                                             label=", ".join(lbl for lbl, _ in labeled))
        if fact:
            manifest.append(fact)
        if not describe:
            return "\n".join(manifest)
        from ..llm import resolve_vision_model
        vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
        if cmp_mid > 0 and target_raw:
            base_q = (question or "").strip() or (
                "Сравни [TARGET] с каждым кандидатом [1]..[N]: какой именно совпадает по сцене/панели/персонажу/композиции? "
                "Учитывай кроп, отзеркаливание, другой перевод, перекраску и водяные знаки — и прямо отметь различия в надписях/деталях."
            )
            q = (
                f"Перед тобой контакт-лист: первый тайл [TARGET #{cmp_mid}] — исходная картинка из чата, "
                f"остальные [1]..[{len(labeled) - 1}] — кандидаты из сети. "
                f"Оцени каждого кандидата по сравнению с [TARGET] и назови лучшего (или честно скажи, что точного совпадения нет).\nЗадача: {base_q}"
            )
        else:
            base_q = (question or "").strip() or "Опиши каждое пронумерованное изображение [1]..[N]: кто/что изображено, стиль (канон/фанарт/скриншот/мем), качество и видимый текст."
            q = (
                f"Перед тобой контакт-лист с пронумерованными картинками [1]..[{len(labeled)}]. "
                f"Дай краткий точный разбор ПО КАЖДОМУ номеру отдельно.\nЗадача: {base_q}"
            )
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        desc = await self.ctx.llm.vision_describe(sheet_bytes, mime_type="image/jpeg", prompt=q, model=vis_mdl, allow_nsfw=allow_nsfw)
        return "Проверенные URL:\n" + "\n".join(manifest) + "\n\nРазбор Vision (1 вызов по контакт-листу):\n" + (desc or "Не удалось описать.")

    async def _record_web_visual_sent(
        self,
        msg_id: int,
        raw: bytes,
        url: str,
        *,
        verdict: Optional[dict[str, Any]] = None,
        animated: bool = False,
    ) -> None:
        if not msg_id or getattr(self.ctx, "db", None) is None:
            return
        try:
            import hashlib as _hl_sv
            from ..media_gate import compute_dhash
            sha = _hl_sv.sha256(raw).hexdigest() if raw else ""
            dh = (await asyncio.to_thread(compute_dhash, raw)) if (raw and not animated) else ""
            rm = (verdict or {}).get("resolved_art") if isinstance(verdict, dict) else None
            work_u = str((rm or {}).get("work_url") or "")
            author = str((rm or {}).get("author") or "")
            direct_u = str((verdict or {}).get("direct_url") or url or "")
            if hasattr(self.ctx.db, "record_chat_visual"):
                await self.ctx.db.record_chat_visual(
                    self.ctx.chat_id,
                    msg_id=int(msg_id),
                    thread_id=int(self.ctx.delivery_topic or self.ctx.thread_id or 0),
                    sender_id=0,
                    is_bot=True,
                    sha256=sha,
                    dhash=dh,
                    canonical_url=direct_u or url,
                    work_url=work_u or url,
                    author=author,
                )
            from ..memory_engine.visual_memory import record_sent_media
            await record_sent_media(
                self.ctx.db,
                chat_id=self.ctx.chat_id,
                msg_id=int(msg_id),
                media_source="web_image",
                media_key=f"web:{sha[:24] or url[:80]}",
                turn_id=str(getattr(self.ctx, "turn_id", "") or ""),
            )
        except Exception:
            pass

    async def _stage_web_images_in_project(
        self,
        items: list[tuple[str, bytes, str, dict[str, Any]]],
        failed: list[dict[str, str]],
    ) -> dict[str, Any]:
        """Stage safety-verified web images into ProjectTarget workspace + ArtifactRegistry with provenance."""
        from ..project_artifacts import stage_bytes
        staged_refs: list[dict[str, Any]] = []
        for idx, (u, raw, ext, verdict) in enumerate(items, 1):
            is_gif = ext == "gif"
            save_bytes = raw
            save_ext = ext or "jpg"
            if not is_gif:
                try:
                    save_bytes = await asyncio.to_thread(album_photo_bytes, raw)
                    save_ext = "jpg"
                except Exception:
                    pass
            rm = verdict.get("resolved_art") if isinstance(verdict, dict) else {}
            fname = f"web_{uuid.uuid4().hex[:8]}_{idx:02d}.{save_ext}"
            meta = {
                "source_url": str(verdict.get("direct_url") or u)[:400],
                "work_url": str((rm or {}).get("work_url") or u)[:400],
                "author": str((rm or {}).get("author") or "")[:120],
                "title": str((rm or {}).get("title") or "")[:160],
            }
            ref = await stage_bytes(
                self.ctx,
                save_bytes,
                "web_image",
                f".{save_ext}",
                filename=fname,
                mime=("image/gif" if is_gif else "image/jpeg"),
                **meta,
            )
            staged_refs.append(ref)
        if not staged_refs:
            return {"ok": False, "error": "Ни одна картинка не прошла загрузку/фильтр безопасности.", "failed": failed}
        out: dict[str, Any] = {
            "ok": True,
            "staged_in_project": True,
            "count": len(staged_refs),
            "ready_for_send_album": 2 <= len(staged_refs) <= 10,
            "paths": [r["path"] for r in staged_refs],
            "artifacts": staged_refs,
            "failed": failed,
        }
        if len(staged_refs) == 1:
            out.update(staged_refs[0])
        return out

    async def _do_send_web_album(self, urls: list[str], caption: str = "") -> dict[str, Any]:
        """v9.6 + v43 Batch Web Album: safety-verify up to 20 URLs concurrently, support ProjectTarget staging,
        and auto-chunk >10 stills into native <=10-photo Telegram albums with visual dedup logging."""
        from ..project_artifacts import ProjectTarget

        async def _one(u: str) -> tuple[str, Optional[bytes], str, str, dict[str, Any]]:
            try:
                raw, _mime, ext, _v = await self._fetch_and_verify_web_image(u, context_hint=caption)
                return u, raw, ext, "", _v
            except Exception as e:
                return u, None, "", str(e)[:120], {}

        checked = list(await asyncio.gather(*(_one(u) for u in urls[:20])))
        stills: list[tuple[str, bytes, dict[str, Any]]] = []
        gifs: list[tuple[str, bytes, dict[str, Any]]] = []
        failed: list[dict[str, str]] = []
        for u, raw, ext, err, verd in checked:
            if not raw:
                failed.append({"url": u, "error": err})
            elif ext == "gif":
                gifs.append((u, raw, verd))  # an animation can not sit in a photo album: it goes on its own
            else:
                stills.append((u, raw, verd))
        if not stills and not gifs:
            return {"ok": False, "error": "Ни одна картинка не прошла загрузку/фильтр безопасности.", "failed": failed}

        if isinstance(getattr(self.ctx, "output_target", None), ProjectTarget):
            staged_items = [(u, r, "jpg", v) for u, r, v in stills] + [(u, r, "gif", v) for u, r, v in gifs]
            return await self._stage_web_images_in_project(staged_items, failed)

        self._consume_media_send()
        cap = (caption or "").strip()[:900]
        links = bool(self.ctx.chat.get("allow_tg_links", 1))

        album = self.ctx.turn_album
        if album is not None and not album.sealed:
            # Arts of this turn are being drawn: found pictures join them in ONE album.
            for n, (u, raw, verd) in enumerate(stills[:10]):
                async def _rec(mid: int, note: str, _u: str = u, _r: bytes = raw, _v: dict = verd, _c: str = (cap if n == 0 else "")) -> None:
                    await self._record_bot_media(mid, "photo", f"веб-картинка ({_u[:100]})" + (f" [{note}]" if note else ""), _c)
                    await self._record_web_visual_sent(mid, _r, _u, verdict=_v, animated=False)
                album.add_ready("web", u[:80], raw, name=f"web_{n + 1}.jpg", caption=(cap if n == 0 else ""), on_sent=_rec)
            gif_ids = await self._send_web_gifs([(u, r) for u, r, _ in gifs], cap if not stills else "")
            return {
                "ok": True, "queued_in_album": min(len(stills), 10), "sent_msg_ids": gif_ids, "failed": failed,
                "note": "Картинки встали в альбом этого хода и уйдут одним сообщением вместе с артами, когда те дорисуются.",
            }

        sent_ids: list[int] = []
        sent_chunks = 0
        tid_w = int(self.ctx.delivery_topic or 0)
        valid_stills: list[tuple[str, bytes, dict[str, Any]]] = []
        for u_i, raw, verd in stills:
            try:
                norm = await asyncio.to_thread(album_photo_bytes, raw)
            except Exception as norm_e:
                failed.append({"url": u_i, "error": f"Невалидная картинка для альбома ({str(norm_e)[:90]})"})
                continue
            valid_stills.append((u_i, norm, verd))

        if not valid_stills and not gifs:
            return {"ok": False, "error": "Все картинки в пачке оказались невалидными для отправки.", "failed": failed}

        chunks = [valid_stills[i:i + 10] for i in range(0, len(valid_stills), 10)]
        total_chunks = len(chunks)
        for ch_idx, chunk in enumerate(chunks, 1):
            ch_cap = cap if ch_idx == 1 else (f"{cap[:860]} (часть {ch_idx}/{total_chunks})" if cap else f"Часть {ch_idx}/{total_chunks}")
            ch_ids: list[int] = []
            ch_as_album = False
            if len(chunk) == 1:
                bio = io.BytesIO(chunk[0][1])
                bio.name = f"web_image_{ch_idx}.jpg"
                sid1 = await self.ctx.sender.send_file_safe(
                    self.ctx.client, self.ctx.chat_id, bio, caption=ch_cap or None,
                    reply_to=self.ctx.delivery_reply, action="photo", allow_tg_links=links, thread_id=tid_w,
                )
                ch_ids = [int(sid1)] if sid1 else []
            else:
                files = []
                for idx, (_, norm_b, _) in enumerate(chunk, 1):
                    bio = io.BytesIO(norm_b)
                    bio.name = f"web_album_{ch_idx}_{idx}.jpg"
                    files.append(bio)
                try:
                    ch_ids = await self.ctx.sender.send_album_safe(
                        self.ctx.client, self.ctx.chat_id, files, caption=ch_cap or None,
                        reply_to=self.ctx.delivery_reply, allow_tg_links=links, thread_id=tid_w,
                    )
                    ch_as_album = len(ch_ids) > 1
                except Exception:
                    ch_ids = []
                    sent_sub: list[tuple[str, bytes, dict[str, Any]]] = []
                    for pos_f, (u_f, norm_f, verd_f) in enumerate(chunk):
                        try:
                            b_f = io.BytesIO(norm_f)
                            b_f.name = f"web_photo_{ch_idx}_{pos_f + 1}.jpg"
                            s_f = await self.ctx.sender.send_file_safe(
                                self.ctx.client, self.ctx.chat_id, b_f,
                                caption=(ch_cap if not ch_ids else "") or None,
                                reply_to=self.ctx.delivery_reply, action="photo", allow_tg_links=links, thread_id=tid_w,
                            )
                            if s_f:
                                ch_ids.append(int(s_f))
                                sent_sub.append((u_f, norm_f, verd_f))
                        except Exception as one_e:
                            failed.append({"url": u_f, "error": str(one_e)[:120]})
                    chunk = sent_sub
            if ch_ids:
                sent_chunks += 1
                sent_ids.extend(ch_ids)
                n_all = len(ch_ids)
                for pos, sid in enumerate(ch_ids):
                    if not sid:
                        continue
                    note = f" [часть альбома из {n_all} шт. (#{ch_ids[0]}–#{ch_ids[-1]}), это {pos + 1}-я]" if (ch_as_album and n_all > 1) else ""
                    u_pos = chunk[pos][0] if pos < len(chunk) else ""
                    b_pos = chunk[pos][1] if pos < len(chunk) else b""
                    v_pos = chunk[pos][2] if pos < len(chunk) else {}
                    await self._record_bot_media(sid, "photo", f"веб-картинка ({u_pos[:100]}){note}", ch_cap if pos == 0 else "")
                    await self._record_web_visual_sent(sid, b_pos, u_pos, verdict=v_pos, animated=False)
        if not sent_ids and not gifs:
            return {"ok": False, "error": "Telegram отклонил все картинки в пачке.", "failed": failed}
        self.ctx.sent_media_in_turn = bool(sent_ids) or self.ctx.sent_media_in_turn
        gif_ids = await self._send_web_gifs([(u, r) for u, r, _ in gifs], cap if not valid_stills else "")
        for g_pos, g_sid in enumerate(gif_ids):
            if g_pos < len(gifs):
                await self._record_web_visual_sent(g_sid, gifs[g_pos][1], gifs[g_pos][0], verdict=gifs[g_pos][2], animated=True)
        sent_ids += gif_ids
        if not sent_ids:
            return {"ok": False, "error": "Не удалось отправить ни одного изображения.", "failed": failed}
        return {"ok": True, "sent_msg_ids": sent_ids, "sent_count": len(sent_ids), "albums_sent": sent_chunks, "failed": failed}

    async def _send_web_gifs(self, gifs: list[tuple[str, bytes]], caption: str = "") -> list[int]:
        out: list[int] = []
        for n, (u, raw) in enumerate(gifs):
            bio = io.BytesIO(raw)
            bio.name = "web_image.gif"
            sid = await self.ctx.sender.send_file_safe(
                self.ctx.client, self.ctx.chat_id, bio, caption=(caption if n == 0 else "") or None,
                reply_to=self.ctx.delivery_reply, thread_id=self.ctx.delivery_topic, action="video", allow_tg_links=bool(self.ctx.chat.get("allow_tg_links", 1)),
            )
            if sid:
                out.append(int(sid))
                self.ctx.sent_media_in_turn = True
                await self._record_bot_media(sid, "gif", f"веб-гифка ({u[:100]})", caption if n == 0 else "")
        return out

    async def _do_save_web_image(self, url: str, title: str, tags: str = "", note: str = "") -> dict[str, Any]:
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        raw, mime, ext, verdict = await self._fetch_and_verify_web_image(url, context_hint=f"{title} {tags} {note}")
        await self._check_vault_quota(len(raw))
        uid_hex = uuid.uuid4().hex[:10]
        kind = "gif" if ext == "gif" else "photo"
        dest = self.vault_dir / f"mv_{self.ctx.chat_id}_web_{uid_hex}.{ext}"
        dest.write_bytes(raw)

        vision_desc = ""
        from ..llm import resolve_vision_model
        try:
            vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
            vision_desc = await self.ctx.llm.vision_describe(
                raw, mime_type=mime,
                prompt="Кратко (1-2 предложения на русском) опиши, что изображено на картинке/меме.",
                model=vis_mdl,
                allow_nsfw=allow_nsfw,
            )
        except Exception as e:
            log.debug("save_web_image vision_desc skipped: %s", e)

        clean_title = (title or "").strip()[:120] or "Картинка из интернета"
        clean_note = (note or "").strip()
        src_note = f"{clean_note} [web: {url[:140]}]".strip() if clean_note else f"[web: {url[:140]}]"
        # STRICT FAIL-CLOSED SAFETY GUARD BEFORE SAVING ANY IMAGE/GIF/STICKER TO VAULT!
        if kind in ("photo", "sticker", "gif") and dest.is_file():
            try:
                chk_bytes = dest.read_bytes()
                chk_mime = mime if mime.startswith("image/") else "image/jpeg"
                vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
                verdict = await self.ctx.llm.check_image_safety(
                    chk_bytes, mime_type=chk_mime, context_hint=f"{title} {tags} {note}", vision_model=vis_mdl, allow_nsfw=allow_nsfw
                )
                try:
                    await self.ctx.db.log_audit(
                        chat_id=self.ctx.chat_id, user_id=self.ctx.sender_id,
                        kind="image_safety", model=str(verdict.get("model") or "unknown"),
                        latency_ms=int(verdict.get("latency_ms") or 0),
                        summary=f"VAULT {'SAFE' if verdict.get('safe') else 'BLOCKED'} cat={verdict.get('category')} p={verdict.get('score')} title={title[:50]!r}",
                    )
                except Exception:
                    pass
                if not verdict.get("safe"):
                    dest.unlink(missing_ok=True)
                    raise PermissionError(
                        f"ОТКАЗ_ФИЛЬТРА: нельзя сохранять это изображение в сейф ({verdict.get('reason') or verdict.get('category')})."
                    )
            except PermissionError:
                raise
            except Exception as e_sf:
                dest.unlink(missing_ok=True)
                raise PermissionError(f"ОТКАЗ_ФИЛЬТРА: не удалось проверить безопасность изображения ({e_sf}).")

        if dest.is_file():
            await self._check_vault_quota(dest.stat().st_size)
        mid = await self.ctx.db.save_media_item(
            chat_id=self.ctx.chat_id,
            source_msg_id=0,
            media_kind=kind,
            title=clean_title,
            tags=(tags or "").strip()[:200],
            note=src_note[:300],
            vision_desc=(vision_desc or "")[:300],
            file_path=str(dest),
            mime_type=mime,
            added_by=self.ctx.sender_id,
        )
        return {
            "ok": True,
            "media_id": mid,
            "kind": kind,
            "title": clean_title,
            "vision_desc": vision_desc,
            "safety": {"safe": True, "model": verdict.get("model"), "score": verdict.get("score")},
        }

    async def _do_send_web_image(
        self,
        url: str,
        caption: str = "",
        *,
        save_to_vault: bool = False,
        title: str = "",
        tags: str = "",
    ) -> dict[str, Any]:
        from ..project_artifacts import ProjectTarget
        raw, mime, ext, verdict = await self._fetch_and_verify_web_image(url, context_hint=f"{caption} {title} {tags}")
        if isinstance(getattr(self.ctx, "output_target", None), ProjectTarget) and not save_to_vault:
            return await self._stage_web_images_in_project([(url, raw, ext, verdict)], [])
        self._consume_media_send()
        cap = (caption or "").strip()[:900]
        album = self.ctx.turn_album
        if album is not None and not album.sealed and ext != "gif" and not save_to_vault:
            async def _rec(mid: int, note: str) -> None:
                await self._record_bot_media(mid, "photo", f"веб-картинка ({url[:100]})" + (f" [{note}]" if note else ""), cap)
                await self._record_web_visual_sent(mid, raw, url, verdict=verdict, animated=False)
            album.add_ready("web", url[:80], raw, name="web_image.jpg", caption=cap, on_sent=_rec)
            return {"ok": True, "queued_in_album": 1, "safety": {"safe": True, "model": verdict.get("model"), "score": verdict.get("score")},
                    "note": "Картинка встала в альбом этого хода и уйдёт вместе с артами, когда те дорисуются."}
        bio = io.BytesIO(raw)
        bio.name = f"web_image.{ext}"
        sent_id = await self.ctx.sender.send_file_safe(
            self.ctx.client,
            self.ctx.chat_id,
            bio,
            caption=cap or None,
            reply_to=self.ctx.delivery_reply, thread_id=self.ctx.delivery_topic,
            action="video" if ext == "gif" else "photo",
            allow_tg_links=bool(self.ctx.chat.get("allow_tg_links", 1)),
        )
        self.ctx.sent_media_in_turn = True
        await self._record_bot_media(sent_id, "gif" if ext == "gif" else "photo", f"веб-картинка ({url[:100]})", cap)
        await self._record_web_visual_sent(sent_id, raw, url, verdict=verdict, animated=(ext == "gif"))

        saved_info: Optional[dict[str, Any]] = None
        if save_to_vault:
            await self._check_vault_quota(len(raw))
            uid_hex = uuid.uuid4().hex[:10]
            kind = "gif" if ext == "gif" else "photo"
            dest = self.vault_dir / f"mv_{self.ctx.chat_id}_web_{uid_hex}.{ext}"
            dest.write_bytes(raw)
            vdesc = ""
            try:
                from ..llm import resolve_vision_model
                vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
                vdesc = await self.ctx.llm.vision_describe(
                    raw, mime_type=mime,
                    prompt="Кратко (1-2 предложения на русском) опиши, что изображено на картинке/меме.",
                    model=vis_mdl,
                )
            except Exception:
                pass
            clean_title = (title or cap or "Картинка из интернета").strip()[:120]
            mid = await self.ctx.db.save_media_item(
                chat_id=self.ctx.chat_id,
                source_msg_id=sent_id or 0,
                media_kind=kind,
                title=clean_title,
                tags=(tags or "").strip()[:200],
                note=f"[web: {url[:140]}]"[:300],
                vision_desc=(vdesc or "")[:300],
                file_path=str(dest),
                mime_type=mime,
                added_by=self.ctx.sender_id,
            )
            saved_info = {"media_id": mid, "title": clean_title, "vision_desc": vdesc}

        return {
            "ok": True,
            "sent_msg_id": sent_id,
            "safety": {"safe": True, "model": verdict.get("model"), "score": verdict.get("score")},
            "saved": saved_info,
        }

    # Legacy attribute only. File names no longer influence ranking.
    _WIKI_DEMOTE_IMG_RE = re.compile(
        r"(?<![a-zа-яё0-9])(?:пиктограмм\w*|pictogram|icon|logo|wordmark|badge|arrow|stub|flag|commons|edit|pencil|button|placeholder|avatar_default|discord|youtube|telegram|vk|twitter)(?![a-zа-яё0-9])",
        re.I,
    )
    _WIKI_SKIP_NS_PREFIXES = (
        "special:", "category:", "file:", "talk:", "user:", "template:", "help:", "mediawiki:", "module:",
        "служебная:", "категория:", "файл:", "обсуждение:", "участник:", "шаблон:", "справка:",
    )

    @classmethod
    def _parse_mediawiki_url(cls, url: str) -> Optional[tuple[str, str]]:
        """Parse *.fandom.com, *.wiki.gg, *.wikipedia.org, *.miraheze.org /wiki/<Page> -> (api_base, page_title)."""
        from urllib.parse import unquote, urlparse

        try:
            pu = urlparse(str(url or "").strip())
        except Exception:
            return None
        if pu.scheme not in ("http", "https"):
            return None
        host = (pu.hostname or "").lower()
        is_mw = (
            host.endswith(".fandom.com")
            or host.endswith(".wiki.gg")
            or host.endswith(".wikipedia.org")
            or host.endswith(".miraheze.org")
        )
        if not is_mw or "/wiki/" not in pu.path:
            return None
        prefix, page_raw = pu.path.split("/wiki/", 1)
        page = unquote(page_raw).split("#", 1)[0].strip("/")
        if not page or page.lower().startswith(cls._WIKI_SKIP_NS_PREFIXES):
            return None
        if host.endswith(".wikipedia.org") or host.endswith(".miraheze.org"):
            api_base = f"{pu.scheme}://{host}/w"
        else:
            api_base = f"{pu.scheme}://{host}{prefix.rstrip('/')}"
        return api_base, page

    @classmethod
    def _build_fandom_api_url(cls, url: str) -> Optional[str]:
        """Rewrite *.fandom.com / *.wiki.gg / *.wikipedia.org / *.miraheze.org /wiki/<Page> to MediaWiki api.php?action=parse."""
        from urllib.parse import quote

        parsed = cls._parse_mediawiki_url(url)
        if not parsed:
            return None
        api_base, page = parsed
        return f"{api_base}/api.php?action=parse&page={quote(page, safe='/:()')}&prop=text|images&format=json&redirects=1"

    async def _fetch_mediawiki_canon_images(
        self, url: str, *, max_images: int = 8, include_extract: bool = False
    ) -> dict[str, Any]:
        """Extract direct downloadable canon infobox portrait + gallery image URLs from ANY Fandom/Wiki.gg/Wikipedia/Miraheze page."""
        from urllib.parse import urlencode

        parsed = self._parse_mediawiki_url(url)
        doc = web_documents.cached_document(self.ctx, url)
        if doc and doc.get("wiki_api") and "/wiki/" in urlsplit(url).path:
            title = unquote(urlsplit(url).path.split("/wiki/", 1)[1])
            parsed = (doc["wiki_api"].removesuffix("/api.php"), title)
        if not parsed:
            return {}
        api_base, page = parsed
        out: dict[str, Any] = {
            "page_url": url,
            "title": page.replace("_", " "),
            "appearance_hint": "",
            "main_image": None,
            "gallery_images": [],
        }
        try:
            props = "pageimages|images|extracts" if include_extract else "pageimages|images"
            params: dict[str, Any] = {
                "action": "query",
                "titles": page,
                "prop": props,
                "piprop": "original|thumbnail",
                "pithumbsize": 1024,
                "imlimit": 200,
                "redirects": 1,
                "format": "json",
            }
            if include_extract:
                params["exintro"] = 1
                params["explaintext"] = 1
                params["exchars"] = 520
            q_url = f"{api_base}/api.php?{urlencode(params)}"
            r1 = await _call_safe_get(q_url, max_bytes=1_500_000, timeout=12.0)
            if r1.status_code != 200:
                return {}
            j1 = json.loads(r1.text())
            pages = list(((j1.get("query") or {}).get("pages") or {}).values()) if isinstance(j1, dict) else []
            if not pages or not isinstance(pages[0], dict) or pages[0].get("missing") is not None:
                return {}
            pg = pages[0]
            out["title"] = str(pg.get("title") or out["title"])
            if include_extract and pg.get("extract"):
                out["appearance_hint"] = re.sub(r"\s+", " ", str(pg.get("extract") or "")).strip()[:480]

            seen_urls: set[str] = set()
            orig = pg.get("original") or pg.get("thumbnail") or {}
            if isinstance(orig, dict) and str(orig.get("source") or "").startswith(("http://", "https://")):
                src_u = str(orig["source"]).strip()
                bad_u, _ = is_unsafe_web_query_or_url(src_u)
                if not bad_u:
                    seen_urls.add(src_u)
                    out["main_image"] = {
                        "name": src_u.rsplit("/", 1)[-1].split("?", 1)[0][:80],
                        "url": src_u,
                        "width": int(orig.get("width") or 0),
                        "height": int(orig.get("height") or 0),
                    }

            cand_files: list[str] = []
            for im in (pg.get("images") or []):
                ft = str((im or {}).get("title") or "").strip()
                if not ft:
                    continue
                low_ft = ft.lower()
                # Skip strictly non-raster-image attachments (SVGs, audio, video, PDFs); keep GIFs & all PNG/JPG/WEBP!
                if low_ft.endswith((".svg", ".ogg", ".mp3", ".mp4", ".webm", ".pdf")):
                    continue
                cand_files.append(ft)
            cand_files = cand_files[:20]

            if cand_files:
                ii_url = f"{api_base}/api.php?" + urlencode({
                    "action": "query",
                    "titles": "|".join(cand_files),
                    "prop": "imageinfo",
                    "iiprop": "url|size|mime",
                    "format": "json",
                })
                r2 = await _call_safe_get(ii_url, max_bytes=1_500_000, timeout=12.0)
                if r2.status_code == 200:
                    j2 = json.loads(r2.text())
                    g_items: list[dict[str, Any]] = []
                    for fpg in (((j2.get("query") or {}).get("pages") or {}).values() if isinstance(j2, dict) else []):
                        if not isinstance(fpg, dict):
                            continue
                        inf_list = fpg.get("imageinfo") or []
                        if not inf_list or not isinstance(inf_list[0], dict):
                            continue
                        inf = inf_list[0]
                        iu = str(inf.get("url") or "").strip()
                        imime = str(inf.get("mime") or "").lower()
                        iw = int(inf.get("width") or 0)
                        ih = int(inf.get("height") or 0)
                        if not iu.startswith(("http://", "https://")) or iu in seen_urls:
                            continue
                        if not imime.startswith("image/") or "svg" in imime:
                            continue
                        if (iw and iw < 90) or (ih and ih < 90):
                            continue
                        bad_i, _ = is_unsafe_web_query_or_url(iu)
                        if bad_i:
                            continue
                        seen_urls.add(iu)
                        fname = str(fpg.get("title") or "").split(":", 1)[-1][:80]
                        g_items.append({"name": fname, "url": iu, "width": iw, "height": ih})
                    out["gallery_images"] = g_items[: max(1, int(max_images))]
            return out if (out["main_image"] or out["gallery_images"]) else {}
        except SSRFError:
            return {}
        except Exception as e:
            log.debug("MediaWiki canon image fetch skipped for %s: %s", url[:80], e)
            return {}

    async def _do_fetch_url(
        self,
        url: str,
        *,
        _allow_tavily_fallback: bool = True,
        offset: int = 0,
        max_chars: int = 0,
    ) -> str:
        """SSRF-safe smart fetch:
        1) Auto-rewrites *.fandom.com / *.wiki.gg / *.wikipedia.org /wiki/<Page> to MediaWiki api.php
           AND resolves direct downloadable canon infobox + gallery image URLs!
        2) Direct SSRF-guarded HTTP GET (2 MB cap) with factual date/author extraction & separate image tail.
        3) Auto-falls back to free keyless Extract ring on 403/429/503/Cloudflare/empty SPA pages."""
        u = str(url or "").strip()
        if not u:
            raise ValueError("Пустой URL")
        off = max(0, int(offset or 0))
        cap_override = max(0, int(max_chars or 0))
        # In-turn fetch memoization (keyed by URL + offset + cap)
        _fetch_memo: dict[Any, str] = getattr(self.ctx, "_turn_fetch_url_cache", None)
        if _fetch_memo is None:
            _fetch_memo = {}
            setattr(self.ctx, "_turn_fetch_url_cache", _fetch_memo)
        memo_key = u if (off == 0 and cap_override == 0) else (u, off, cap_override)
        if memo_key in _fetch_memo:
            return _fetch_memo[memo_key]

        # 0. Social media post extractor (Instagram / X / TikTok / Telegram)
        if is_private_telegram_url(u):
            return f"[TELEGRAM] Приватная ссылка Telegram ({u}): инвайт или /c/ недоступны через публичный веб."
        if detect_social_platform(u) is not None:
            try:
                sp = await extract_social_post(u)
                if sp and sp.ok:
                    return sp.format_text(max_text_chars=4500)
                if sp and sp.platform == "telegram" and sp.error_code in ("deleted", "private"):
                    return sp.format_text(max_text_chars=1200)
            except Exception as se:
                log.debug("Social fetch_url bypass skipped for %s: %s", u[:80], se)

        # 1. Fandom / Wiki.gg / Wikipedia MediaWiki API smart bypass + direct canon image URLs
        mw_url = None if web_documents.cached_document(self.ctx, u) else self._build_fandom_api_url(u)
        if mw_url:
            try:
                rm, wiki_imgs = await asyncio.gather(
                    _call_safe_get(mw_url, max_bytes=2_000_000, timeout=18.0),
                    self._fetch_mediawiki_canon_images(u, max_images=8, include_extract=False),
                    return_exceptions=True,
                )
                if isinstance(rm, SSRFError):
                    raise rm
                if not isinstance(rm, BaseException) and rm.status_code == 200:
                    j = json.loads(rm.text())
                    parse_obj = j.get("parse") if isinstance(j, dict) else None
                    if isinstance(parse_obj, dict):
                        raw_html = ((parse_obj.get("text") or {}).get("*") or "")
                        title = str(parse_obj.get("title") or "")
                        body_full = html_to_text(raw_html, limit=24000)
                        img_lines: list[str] = []
                        if isinstance(wiki_imgs, dict) and wiki_imgs:
                            mi = wiki_imgs.get("main_image")
                            if isinstance(mi, dict) and mi.get("url"):
                                dims = f" ({mi['width']}x{mi['height']})" if mi.get("width") else ""
                                img_lines.append(f"★ КАНОНИЧНЫЙ ПОРТРЕТ (инфобокс){dims}: {mi['url']}")
                            for gi in (wiki_imgs.get("gallery_images") or [])[:6]:
                                dims = f" ({gi['width']}x{gi['height']})" if gi.get("width") else ""
                                img_lines.append(f"• {gi['name']}{dims}: {gi['url']}")
                        if not img_lines:
                            imgs = [str(im) for im in (parse_obj.get("images") or [])[:10]]
                            if imgs:
                                img_lines.append("Изображения на странице: " + ", ".join(imgs))
                        if body_full or img_lines:
                            hdr = f"[Wiki API: {title}]\n" if title else "[Wiki API]\n"
                            tail = ("\n\nИЗОБРАЖЕНИЯ MEDIAWIKI (название поля инфобокса не подтверждает канон):\n" + "\n".join(img_lines)) if img_lines else ""
                            total_budget = cap_override if cap_override > 0 else 6500
                            body_budget = max(1200, total_budget - len(hdr) - len(tail) - 48)
                            sliced = body_full[off : off + body_budget]
                            more_note = f"\n…[offset={off}, next_offset={off + len(sliced)}, total_chars={len(body_full)}]" if (off + len(sliced) < len(body_full)) else ""
                            return hdr + sliced.rstrip() + more_note + tail
            except SSRFError:
                raise
            except Exception as e:
                log.debug("Fandom MediaWiki bypass skipped for %s: %s", u[:80], e)

        # 1b. YouTube structured extraction via yt_dlp (description + top/pinned comments + author + duration!)
        from ..link_digest import extract_youtube_id
        if extract_youtube_id(u):
            try:
                from ..media_identify import extract_youtube_full_meta
                ym = await extract_youtube_full_meta(u, include_comments=True, max_comments=6, timeout=18.0)
                if ym.get("ok"):
                    yt_lines = [
                        f"[YouTube: {ym.get('title') or u}]",
                        f"Канал: {ym.get('uploader') or '?'} | Длительность: {ym.get('duration_sec') or 0}с | Просмотры: {ym.get('view_count') or 0}",
                    ]
                    if ym.get("description"):
                        yt_lines.append("Описание:\n" + str(ym["description"])[:3600])
                    if ym.get("comments"):
                        yt_lines.append("Топ/закреплённые комментарии:")
                        for cm in ym["comments"][:6]:
                            pin_t = "[PIN] " if cm.get("is_pinned") else ""
                            yt_lines.append(f"- {pin_t}{cm.get('author') or '?'}: {cm.get('text') or ''}")
                    if ym.get("thumbnail"):
                        yt_lines.append(f"Превью: {ym['thumbnail']}")
                    out_yt = "\n\n".join(yt_lines)
                    return out_yt[off : off + (cap_override if cap_override > 0 else 6200)]
            except Exception as e_yt:
                log.debug("YouTube yt_dlp fetch_url skipped: %s", e_yt)

        # 2. Direct SSRF-guarded HTTP GET
        failure = None
        txt_slice = ""
        try:
            doc = await web_documents.fetch_document(u, ctx=self.ctx, getter=_call_safe_get)
        except SSRFError as e:
            raise ValueError(f"URL заблокирован (разрешены только публичные http/https адреса): {e}") from None
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (401, 403, 429, 503):
                raise
            failure = exc
            fallback_reason = f"HTTP {exc.response.status_code}"
        else:
            ct = doc["content_type"]
            if doc.get("content_kind") == "binary":
                return f"[{ct}, {doc['size_bytes']} байт — не текстовая страница]"
            final_url = doc["final_url"]
            date_meta = doc
            page_imgs = web_documents.extract_media_candidates(
                doc, allow_nsfw=bool(self.ctx.chat.get("allow_nsfw", 0)), limit=12,
            )
            img_tail = ""
            if page_imgs:
                ilines = []
                for pi in page_imgs:
                    dims = f" ({pi['width']}x{pi['height']})" if pi.get("width") and pi.get("height") else ""
                    alt_s = f" | {pi['alt']}" if pi.get("alt") else ""
                    ilines.append(f"{pi['index']}. [{pi['detected_via']}{dims}] {pi['url']}{alt_s}")
                img_tail = "\n\n=== ИЗОБРАЖЕНИЯ НА СТРАНИЦЕ (прямые URL для web_inspect_image / send_web_image) ===\n" + "\n".join(ilines)
            full_txt = doc["text"]
            total_budget = cap_override if cap_override > 0 else 6200
            body_cap = max(1400, total_budget - len(img_tail))
            txt_slice = full_txt[off : off + body_cap]
            low_t = full_txt[:3000].lower()
            is_empty_reddit_shell = (
                "reddit.com" in (urlsplit(u).hostname or "").lower()
                and len(full_txt.strip()) < 160
                and not page_imgs
            )
            is_cf_gate = (
                "just a moment" in low_t
                or "checking your browser" in low_t
                or "enable javascript and cookies" in low_t
                or is_empty_reddit_shell
                or ("text/html" in (ct or "") and not full_txt.strip() and not page_imgs)
            )
            if not is_cf_gate:
                meta_bits: list[str] = []
                if date_meta.get("published_at"):
                    meta_bits.append(f"published={date_meta['published_at']} ({date_meta.get('date_source') or 'html'})")
                if date_meta.get("modified_at") and date_meta.get("modified_at") != date_meta.get("published_at"):
                    meta_bits.append(f"modified={date_meta['modified_at']}")
                if date_meta.get("author"):
                    meta_bits.append(f"author={date_meta['author']}")
                if final_url and final_url.rstrip("/") != u.rstrip("/"):
                    meta_bits.append(f"final_url={final_url}")
                if off > 0 or (off + len(txt_slice) < len(full_txt)):
                    meta_bits.append(f"chars={off}..{off + len(txt_slice)}/{len(full_txt)}")
                    if off + len(txt_slice) < len(full_txt):
                        meta_bits.append(f"next_offset={off + len(txt_slice)}")
                if page_imgs:
                    meta_bits.append(f"images={len(page_imgs)}")
                meta_hdr = (f"[Метаданные: {' | '.join(meta_bits)}]\n" if meta_bits else "")
                trunc_note = " …[обрезано]" if (doc["truncated"] or (off + len(txt_slice) < len(full_txt))) else ""
                out_fetch = meta_hdr + txt_slice + trunc_note + img_tail
                if len(_fetch_memo) < 16:
                    _fetch_memo[memo_key] = out_fetch
                return out_fetch
            fallback_reason = "Cloudflare/JS-заглушка"

        # 3a. Reddit fast fallback via PullPush archive / quick Camofox browser tab (avoids 403 empty "Reddit" shell!)
        if "reddit.com" in (urlsplit(u).hostname or "").lower():
            m_rid = re.search(r"/comments/([a-z0-9]{5,10})(?:/|$|\?)", u, re.I)
            if m_rid:
                try:
                    r_pp = await _call_safe_get(
                        f"https://api.pullpush.io/reddit/search/submission/?ids={m_rid.group(1)}",
                        max_bytes=500_000,
                        timeout=10.0,
                    )
                    if r_pp.status_code == 200:
                        pp_rows = (r_pp.json() or {}).get("data") or []
                        if pp_rows and isinstance(pp_rows[0], dict):
                            sub = pp_rows[0]
                            r_lines = [
                                f"[Reddit r/{sub.get('subreddit') or '?'}: {sub.get('title') or ''}]",
                                f"Автор: u/{sub.get('author') or '?'} | URL: {sub.get('url') or u}",
                            ]
                            if sub.get("selftext"):
                                r_lines.append(str(sub["selftext"])[:2400])
                            if sub.get("url") and _DIRECT_IMG_EXT_RE.search(urlsplit(str(sub["url"])).path):
                                r_lines.append(f"=== ИЗОБРАЖЕНИЯ НА СТРАНИЦЕ ===\n1. [reddit_direct] {sub['url']}")
                            return "\n\n".join(r_lines)
                except Exception:
                    pass
            if getattr(self.ctx, "browser_enabled", False):
                try:
                    from . import browser as _br
                    if _br.available():
                        b_out = await _br.run(self.ctx, {"action": "open", "url": u, "view": "media"})
                        if isinstance(b_out, str) and len(b_out.strip()) > 120:
                            return f"[Извлечено через Camofox browser после {fallback_reason}]\n" + b_out[: (cap_override if cap_override > 0 else 5800)]
                except Exception:
                    pass

        # 2.5 Fast local Blood Browser render fallback on 403/429/JS shell before external extract ring
        if _allow_tavily_fallback and blood_browser.available():
            try:
                await assert_public_url(u)
                bb = await blood_browser.render_markdown(u, max_chars=WEB_EXTRACT_MAX_CHARS, timeout_ms=14000)
                if bb.get("ok") and (bb.get("content") or "").strip():
                    full_bb = str(bb["content"])
                    cap_bb = cap_override if cap_override > 0 else 5800
                    return f"[Извлечено через Blood Browser после {fallback_reason}]\n" + full_bb[off : off + cap_bb]
            except asyncio.CancelledError:
                raise
            except Exception as be:
                log.debug("fetch_url blood_browser fallback failed for %s: %s", u[:80], be)

        # 3. Auto-fallback to free keyless Extract ring on 403/429/Cloudflare/empty SPA
        if _allow_tavily_fallback:
            try:
                await assert_public_url(u)
                ext_res = await free_web_extract([u], max_chars=WEB_EXTRACT_MAX_CHARS, timeout=25.0)
                pages = ext_res.get("pages") or []
                if pages and pages[0].get("content"):
                    log.info("fetch_url auto-fallback to free extract succeeded (%s) for %s", fallback_reason, u[:80])
                    full_ext = str(pages[0]["content"])
                    cap_ext = cap_override if cap_override > 0 else 5800
                    return f"[Извлечено через бесплатный extract после {fallback_reason}]\n" + full_ext[off : off + cap_ext]
            except Exception as fe:
                log.debug("fetch_url free extract fallback failed for %s: %s", u[:80], fe)

        if failure:
            raise failure
        return txt_slice

    async def _do_web_extract(
        self,
        urls: list[str],
        *,
        extract_depth: str = "basic",
        format: str = "markdown",
        include_images: bool = False,
    ) -> dict[str, Any]:
        if isinstance(urls, str):
            urls = [urls]
        stripped = (str(x).strip() for x in urls or [] if x)
        clean_urls = list(dict.fromkeys(u for u in stripped if u))[:WEB_EXTRACT_MAX_URLS]
        if not clean_urls:
            return {"error": "Нет допустимых публичных URL"}
        pages, backups, errors = {}, {}, {}

        async def extract_one(u):
            # Preserve platform-specific APIs for posts and MediaWiki. Ordinary pages share a single GET.
            doc = web_documents.cached_document(self.ctx, u)
            if doc is None:
                body = await self._do_fetch_url(u, _allow_tavily_fallback=False, max_chars=WEB_EXTRACT_MAX_CHARS)
                doc = web_documents.cached_document(self.ctx, u)
                if doc is None:
                    return {"url": u, "content": body, "title": ""}
            pg = web_documents.evidence(doc, WEB_EXTRACT_MAX_CHARS)
            pg["content"] = pg.pop("text")
            if include_images:
                candidates = web_documents.extract_media_candidates(
                    doc, allow_nsfw=bool(self.ctx.chat.get("allow_nsfw", 0)), limit=12,
                )
                pg["images"] = [item["url"] for item in candidates]
            return pg

        async def read_static(u):
            try:
                page = await extract_one(u)
            except SSRFError:
                raise
            except Exception:
                page = None
            if page and not _looks_like_js_shell(page.get("content")):
                pages[u] = page
                return
            if page and (page.get("content") or page.get("images") or page.get("tables")):
                backups[u] = page
            # External extractors also require a public URL, even when the sidecar is off.
            await assert_public_url(u)

        results = await asyncio.gather(*(read_static(u) for u in clean_urls), return_exceptions=True)
        remaining_urls = []
        for u, result in zip(clean_urls, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, BaseException):
                errors[u] = str(result)
            elif u not in pages:
                remaining_urls.append(u)

        def add_error(u, error):
            if error and u in remaining_urls:
                errors[u] = f"{errors[u]}; {error}" if u in errors else str(error)

        def promote(batch):
            for failure in batch.get("failed", []):
                u = failure.get("requested_url") or failure.get("url")
                add_error(u, failure.get("error"))
            for page in batch.get("pages", []):
                u = page.get("requested_url") or page.get("url")
                if u in remaining_urls and (page.get("content") or "").strip():
                    if backups.get(u, {}).get("images") and not page.get("images"):
                        page = dict(page, images=backups[u]["images"])
                    pages[u] = page
                    remaining_urls.remove(u)
                    errors.pop(u, None)

        fallback_deadline = time.monotonic() + 26.0
        if remaining_urls and blood_browser.available():
            try:
                bb_ms = max(4000, min(14000, int((fallback_deadline - time.monotonic()) * 1000)))
                promote(await blood_browser.render_markdown_batch(
                    remaining_urls.copy(), max_chars=WEB_EXTRACT_MAX_CHARS, timeout_ms=bb_ms,
                    max_concurrency=min(10, len(remaining_urls)),
                ))
            except Exception as exc:
                log.debug("Blood Browser batch failed: %s", type(exc).__name__)
        if remaining_urls:
            rem_sec = max(5.0, min(25.0, fallback_deadline - time.monotonic()))
            try:
                promote(await free_web_extract(remaining_urls.copy(), max_chars=WEB_EXTRACT_MAX_CHARS, timeout=rem_sec))
            except Exception as exc:
                for u in remaining_urls:
                    add_error(u, str(exc))
        for u in remaining_urls:
            if u in backups:
                pages[u] = backups[u]
        return {
            "pages": [pages[u] for u in clean_urls if u in pages],
            "failed": [{"url": u, "error": errors.get(u) or "empty"} for u in clean_urls if u not in pages],
        }

    async def _do_web_crawl(
        self, url: str, instructions: str = "", *, max_depth: int = 2, limit: int = WEB_CRAWL_MAX_PAGES
    ) -> dict[str, Any]:
        try:
            await assert_public_url(url)
        except SSRFError:
            return {"error": "Недопустимый URL"}
        lim = max(1, min(WEB_CRAWL_MAX_PAGES, int(limit or WEB_CRAWL_MAX_PAGES)))
        mapped = await self._do_web_map(url, instructions=instructions, max_depth=max_depth, limit=max(lim * 2, 10))
        target_urls = [url] + [u for u in (mapped.get("urls") or []) if u != url]
        ext = await self._do_web_extract(target_urls[:lim])
        return {
            "base_url": url,
            "pages": [
                {
                    "url": str(p.get("url") or ""),
                    "content": str(p.get("content") or "").strip()[:WEB_CRAWL_PAGE_CHARS],
                    "truncated": len(str(p.get("content") or "").strip()) > WEB_CRAWL_PAGE_CHARS,
                }
                for p in (ext.get("pages") or [])[:lim]
            ],
        }

    async def _do_web_map(
        self, url: str, *, instructions: str = "", max_depth: int = 2, limit: int = WEB_MAP_MAX_URLS
    ) -> dict[str, Any]:
        from urllib.parse import urljoin, urlparse
        try:
            await assert_public_url(url)
        except SSRFError:
            return {"error": "Недопустимый URL"}
        lim = max(1, min(WEB_MAP_MAX_URLS, int(limit or WEB_MAP_MAX_URLS)))
        base_host = (urlparse(url).hostname or "").lower()
        found: list[str] = [url]
        seen: set[str] = {url}
        raw_html = ""
        try:
            r = await _call_safe_get(url, max_bytes=1_500_000, timeout=15.0)
            if r.status_code == 200:
                raw_html = r.text()
        except Exception:
            raw_html = ""
        if raw_html:
            for href in re.findall(r'href=["\']([^"\'#]+)["\']', raw_html, flags=re.I):
                full = urljoin(url, href.strip())
                parsed = urlparse(full)
                if parsed.scheme in ("http", "https") and (parsed.hostname or "").lower() == base_host:
                    clean_u = full.split("#", 1)[0]
                    if clean_u not in seen:
                        seen.add(clean_u)
                        found.append(clean_u)
                        if len(found) >= lim:
                            break
        if len(found) < min(lim, 5) and blood_browser.available():
            try:
                rendered = await blood_browser.extract_links(url, same_host_only=True, limit=lim, timeout_ms=12000)
                bare_base = base_host.removeprefix("www.")
                for target in rendered.get("urls", []):
                    thost = (urlparse(target).hostname or "").lower()
                    if target not in seen and (thost == base_host or thost.removeprefix("www.") == bare_base):
                        seen.add(target)
                        found.append(target)
                        if len(found) >= lim:
                            break
            except Exception as exc:
                log.debug("Blood Browser link extraction failed: %s", type(exc).__name__)
        if len(found) < min(lim, 5) and base_host:
            try:
                q_map = f"site:{base_host} {instructions.strip()[:120]}".strip()
                sr = await free_web_search(q_map, max_results=min(10, lim), timeout=16.0)
                for item in (sr.get("results") or []):
                    cu = str(item.get("url") or "").strip()
                    if cu and cu not in seen and (urlparse(cu).hostname or "").lower() == base_host:
                        seen.add(cu)
                        found.append(cu)
                        if len(found) >= lim:
                            break
            except Exception:
                pass
        return {"base_url": url, "urls": found[:lim]}

    async def _do_tavily_api(self, endpoint: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Web Search API proxy for the isolated Python sandbox (now served via Hermes-style free keyless stack
        with SSRF validation, NSFW image guards, and bounded response payloads)."""
        ep = str(endpoint or "").strip().lstrip("/").lower()
        if ep not in ("search", "extract", "crawl", "map"):
            return {"error": f"Недопустимый эндпоинт Tavily: {ep!r}. Разрешены: search, extract, crawl, map."}
        body = dict(payload) if isinstance(payload, dict) else {}
        body.pop("api_key", None)
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))

        if ep == "search":
            q = str(body.get("query") or "").strip()
            if not q:
                return {"error": "Поле query обязательно для tavily_api('search', ...)"}
            if body.get("include_images"):
                bad, reason = is_hard_banned_web_query_or_url(q) if allow_nsfw else is_unsafe_web_query_or_url(q)
                if bad:
                    return {"error": f"ОТКАЗ_ФИЛЬТРА: поиск картинок по этому запросу заблокирован ({reason})."}
            exc_d = self._clean_domains(body.get("exclude_domains"))
            if body.get("include_images") and not allow_nsfw:
                for ad in _ADULT_EXCLUDE_DOMAINS:
                    if ad not in exc_d:
                        exc_d.append(ad)
            data = await free_web_search(
                q,
                topic=str(body.get("topic") or "general"),
                time_range=str(body.get("time_range") or ""),
                max_results=max(1, min(10, int(body.get("max_results") or 5))),
                include_images=bool(body.get("include_images", False)),
                include_domains=self._clean_domains(body.get("include_domains")) or None,
                exclude_domains=exc_d or None,
                allow_nsfw=allow_nsfw,
                timeout=22.0,
            )
        elif ep == "extract":
            raw_urls = body.get("urls")
            if isinstance(raw_urls, str):
                raw_urls = [raw_urls]
            clean_urls: list[str] = []
            for u in [str(x).strip() for x in (raw_urls or []) if x][:WEB_EXTRACT_MAX_URLS]:
                try:
                    await assert_public_url(u)
                    clean_urls.append(u)
                except SSRFError:
                    continue
            if not clean_urls:
                return {"error": "Нет допустимых публичных URL для extract"}
            ext = await self._do_web_extract(clean_urls)
            data = {
                "results": [
                    {"url": p.get("url", ""), "title": p.get("title", ""), "raw_content": p.get("content", "")}
                    for p in (ext.get("pages") or [])
                ],
                "failed_results": ext.get("failed") or [],
            }
        elif ep == "crawl":
            u = str(body.get("url") or "").strip()
            try:
                await assert_public_url(u)
            except SSRFError:
                return {"error": "Недопустимый URL для crawl"}
            cr = await self._do_web_crawl(
                u,
                instructions=str(body.get("instructions") or ""),
                max_depth=max(1, min(3, int(body.get("max_depth") or 2))),
                limit=max(1, min(WEB_CRAWL_MAX_PAGES, int(body.get("limit") or WEB_CRAWL_MAX_PAGES))),
            )
            data = {
                "base_url": cr.get("base_url") or u,
                "results": [{"url": p.get("url", ""), "raw_content": p.get("content", "")} for p in (cr.get("pages") or [])],
            }
        else:  # map
            u = str(body.get("url") or "").strip()
            try:
                await assert_public_url(u)
            except SSRFError:
                return {"error": "Недопустимый URL для map"}
            mp = await self._do_web_map(
                u,
                instructions=str(body.get("instructions") or ""),
                max_depth=max(1, min(3, int(body.get("max_depth") or 2))),
                limit=max(1, min(50, int(body.get("limit") or WEB_MAP_MAX_URLS))),
            )
            data = {"base_url": mp.get("base_url") or u, "results": mp.get("urls") or []}

        # Filter unsafe image URLs if returned & cap huge raw_content fields for safe IPC transfer
        if isinstance(data.get("images"), list):
            safe_imgs = []
            for im in data["images"]:
                if isinstance(im, str):
                    chk = is_hard_banned_web_query_or_url(im)[0] if allow_nsfw else is_unsafe_web_query_or_url(im)[0]
                    if im.startswith(("http://", "https://")) and not chk:
                        safe_imgs.append(im)
                elif isinstance(im, dict):
                    u_i = str(im.get("url") or "")
                    hay_i = f"{u_i} {im.get('title', '')} {im.get('description', '')}"
                    chk = is_hard_banned_web_query_or_url(hay_i)[0] if allow_nsfw else is_unsafe_web_query_or_url(hay_i)[0]
                    if u_i.startswith(("http://", "https://")) and not chk:
                        safe_imgs.append(im)
            data["images"] = safe_imgs[:10]
        if isinstance(data.get("results"), list):
            for item in data["results"]:
                if isinstance(item, dict) and isinstance(item.get("raw_content"), str) and len(item["raw_content"]) > 16000:
                    item["raw_content"] = item["raw_content"][:16000] + "\n…[truncated_at_16k]"
        return data

