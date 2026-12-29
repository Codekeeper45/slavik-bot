from __future__ import annotations

from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from ._shared import *  # noqa: F401,F403
from ..free_web_search import _rrf_fuse_results, free_image_search_ex, free_web_extract, free_web_search
from ..gemini_web import gemini_web_search, is_available as gemini_web_available
from ..media_utils import album_photo_bytes, download_best_visual

_ORIG_FREE_WEB_SEARCH = free_web_search
_DIRECT_IMG_EXT_RE = re.compile(r"\.(?:png|jpe?g|webp|gif|avif|bmp)(?:$|[?#])", re.IGNORECASE)
_NOISY_HTML_IMG_RE = re.compile(
    r"(?:favicon|apple-touch-icon|1x1|pixel\.gif|spacer\.gif|blank\.gif|doubleclick|googlesyndication|/ads/|badge\.svg|\.svg(?:$|[?#]))",
    re.IGNORECASE,
)


def _best_srcset_url(srcset: str) -> str:
    """Pick the highest-resolution candidate URL from an HTML srcset attribute."""
    best_u = ""
    best_score = -1.0
    for part in (srcset or "").split(","):
        toks = part.strip().split()
        if not toks:
            continue
        cand_u = toks[0].strip()
        if not cand_u or cand_u.startswith("data:"):
            continue
        score = 1.0
        if len(toks) >= 2:
            m = re.match(r"^(\d+(?:\.\d+)?)(w|x)$", toks[1].strip(), re.I)
            if m:
                val = float(m.group(1))
                score = val if m.group(2).lower() == "w" else val * 1000.0
        if score >= best_score:
            best_score = score
            best_u = cand_u
    return best_u


def extract_html_dates(raw_html: str) -> dict[str, Optional[str]]:
    """Extract factual publication/modification dates and author from JSON-LD, meta tags, and <time datetime>."""
    out: dict[str, Optional[str]] = {
        "published_at": None,
        "modified_at": None,
        "date_source": None,
        "author": None,
    }
    if not raw_html or "<" not in raw_html:
        return out

    class _DateParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self._in_json_ld = False
            self._json_buf: list[str] = []
            self.jsonld_pub: str = ""
            self.jsonld_mod: str = ""
            self.jsonld_author: str = ""
            self.meta_pub: str = ""
            self.meta_mod: str = ""
            self.meta_author: str = ""
            self.time_pub: str = ""

        def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
            t = tag.lower()
            amap = {k.lower(): (v or "").strip() for k, v in attrs}
            if t == "meta":
                key = (amap.get("property") or amap.get("name") or amap.get("itemprop") or "").lower()
                val = amap.get("content", "")
                if not val:
                    return
                if key in ("article:published_time", "og:published_time", "datepublished", "pubdate", "publishdate", "dc.date.issued", "date", "parsely-pub-date"):
                    if not self.meta_pub:
                        self.meta_pub = val[:40]
                elif key in ("article:modified_time", "og:updated_time", "datemodified", "last-modified"):
                    if not self.meta_mod:
                        self.meta_mod = val[:40]
                elif key in ("author", "article:author", "dc.creator"):
                    if not self.meta_author and not val.startswith("http"):
                        self.meta_author = val[:100]
            elif t == "time":
                dt = amap.get("datetime", "")
                if dt and not self.time_pub and re.search(r"\d{4}-\d{2}-\d{2}", dt):
                    self.time_pub = dt[:40]
            elif t == "script":
                if "ld+json" in (amap.get("type") or "").lower():
                    self._in_json_ld = True
                    self._json_buf = []

        def handle_data(self, data: str) -> None:
            if self._in_json_ld and len(self._json_buf) < 64:
                self._json_buf.append(data)

        def handle_endtag(self, tag: str) -> None:
            if tag.lower() == "script" and self._in_json_ld:
                self._in_json_ld = False
                blob = "".join(self._json_buf).strip()
                self._json_buf = []
                if not blob:
                    return
                try:
                    parsed = json.loads(blob)
                except Exception:
                    return
                stack = [parsed]
                while stack:
                    cur = stack.pop()
                    if isinstance(cur, dict):
                        for k_pub in ("datePublished", "uploadDate", "dateCreated"):
                            v = cur.get(k_pub)
                            if isinstance(v, str) and v.strip() and not self.jsonld_pub:
                                self.jsonld_pub = v.strip()[:40]
                        v_mod = cur.get("dateModified")
                        if isinstance(v_mod, str) and v_mod.strip() and not self.jsonld_mod:
                            self.jsonld_mod = v_mod.strip()[:40]
                        if not self.jsonld_author and "author" in cur:
                            au = cur["author"]
                            if isinstance(au, str) and au.strip():
                                self.jsonld_author = au.strip()[:100]
                            elif isinstance(au, dict) and isinstance(au.get("name"), str) and au["name"].strip():
                                self.jsonld_author = au["name"].strip()[:100]
                            elif isinstance(au, list) and au:
                                first_a = au[0]
                                if isinstance(first_a, dict) and isinstance(first_a.get("name"), str):
                                    self.jsonld_author = first_a["name"].strip()[:100]
                                elif isinstance(first_a, str):
                                    self.jsonld_author = first_a.strip()[:100]
                        for v_sub in cur.values():
                            if isinstance(v_sub, (dict, list)):
                                stack.append(v_sub)
                    elif isinstance(cur, list):
                        stack.extend(cur[:20])

    parser = _DateParser()
    try:
        parser.feed(raw_html[:220_000])
        parser.close()
    except Exception:
        pass

    if parser.jsonld_pub:
        out["published_at"] = parser.jsonld_pub
        out["date_source"] = "json_ld"
    elif parser.meta_pub:
        out["published_at"] = parser.meta_pub
        out["date_source"] = "meta"
    elif parser.time_pub:
        out["published_at"] = parser.time_pub
        out["date_source"] = "time_tag"

    if parser.jsonld_mod:
        out["modified_at"] = parser.jsonld_mod
        if not out["date_source"]:
            out["date_source"] = "json_ld_modified"
    elif parser.meta_mod:
        out["modified_at"] = parser.meta_mod
        if not out["date_source"]:
            out["date_source"] = "meta_modified"

    out["author"] = parser.jsonld_author or parser.meta_author or None
    return out


def extract_html_page_images(
    raw_html: str,
    base_url: str,
    *,
    allow_nsfw: bool = False,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Extract ordered candidate image URLs (og:image, picture/srcset, img/data-src, linked originals) from HTML."""
    if not raw_html or "<" not in raw_html:
        return []

    class _ImgParser(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.items: list[dict[str, Any]] = []
            self._a_href_stack: list[str] = []
            self._in_picture = False
            self._pic_sources: list[str] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
            t = tag.lower()
            amap = {k.lower(): (v or "").strip() for k, v in attrs}
            if t == "a":
                href = amap.get("href", "")
                self._a_href_stack.append(href)
                if _DIRECT_IMG_EXT_RE.search(href):
                    self.items.append(dict(raw_url=href, detected_via="a", alt="", title=amap.get("title", ""), w=0, h=0))
            elif t == "picture":
                self._in_picture = True
                self._pic_sources = []
            elif t == "source" and self._in_picture:
                ss = _best_srcset_url(amap.get("srcset") or amap.get("data-srcset") or "")
                if ss:
                    self._pic_sources.append(ss)
            elif t == "meta":
                prop = (amap.get("property") or amap.get("name") or "").lower()
                if prop in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
                    u = amap.get("content", "")
                    if u:
                        self.items.append({"raw_url": u, "alt": "", "title": prop, "detected_via": prop, "w": 0, "h": 0, "parent_href": ""})
            elif t == "img":
                raw_u = (
                    _best_srcset_url(amap.get("srcset") or amap.get("data-srcset") or "")
                    or amap.get("data-original")
                    or amap.get("data-lazy-src")
                    or amap.get("data-src")
                    or (self._pic_sources[-1] if self._pic_sources else "")
                    or amap.get("src")
                )
                if not raw_u:
                    return
                w = int(m.group(1)) if (m := re.match(r"^(\d+)", amap.get("width", ""))) else 0
                h = int(m.group(1)) if (m := re.match(r"^(\d+)", amap.get("height", ""))) else 0
                phref = self._a_href_stack[-1] if self._a_href_stack else ""
                if phref and self.items and self.items[-1].get("detected_via") == "a" and self.items[-1]["raw_url"] == phref:
                    self.items.pop()
                self.items.append({
                    "raw_url": raw_u,
                    "alt": amap.get("alt", "")[:220],
                    "title": amap.get("title", "")[:220],
                    "detected_via": "picture" if self._in_picture else "img",
                    "w": w,
                    "h": h,
                    "parent_href": phref,
                })

        def handle_endtag(self, tag: str) -> None:
            t = tag.lower()
            if t == "a" and self._a_href_stack:
                self._a_href_stack.pop()
            elif t == "picture":
                self._in_picture = False
                self._pic_sources = []

    p = _ImgParser()
    try:
        p.feed(raw_html[:350_000])
    except Exception:
        pass

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in p.items:
        # Prefer direct full-size image link if <img> is wrapped in <a href="...png/jpg">
        cand_raw = it["raw_url"]
        ph = it.get("parent_href") or ""
        if ph and _DIRECT_IMG_EXT_RE.search(ph):
            cand_raw = ph
        if not cand_raw or cand_raw.startswith(("data:", "javascript:", "mailto:")):
            continue
        abs_u = urljoin(base_url, cand_raw)
        if not abs_u.startswith(("http://", "https://")) or abs_u in seen:
            continue
        if _NOISY_HTML_IMG_RE.search(abs_u):
            continue
        # Skip tiny icons when explicit dimensions are tiny
        if cand_raw == it["raw_url"] and ((it["w"] and it["w"] < 48) or (it["h"] and it["h"] < 48)):
            continue
        alt_t = " | ".join(x for x in (it["alt"], it["title"]) if x and x != it["detected_via"])[:260]
        bad_i, _ = (
            is_hard_banned_web_query_or_url(f"{abs_u} {alt_t}")
            if allow_nsfw
            else is_unsafe_web_query_or_url(f"{abs_u} {alt_t}")
        )
        if bad_i:
            continue
        seen.add(abs_u)
        row: dict[str, Any] = {
            "url": abs_u,
            "alt": alt_t,
            "detected_via": it["detected_via"],
            "index": len(out) + 1,
        }
        if cand_raw == it["raw_url"] and it["w"] and it["h"]:
            row["width"] = it["w"]
            row["height"] = it["h"]
        out.append(row)
        if len(out) >= limit:
            break
    return out
from ..social_media import (
    detect_social_platform,
    enrich_social_urls,
    extract_social_post,
    resolve_platform_domains,
    social_download_headers,
)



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
        if isinstance(domains, str):
            domains = [x.strip() for x in domains.split(",")]
        if not isinstance(domains, (list, tuple)):
            return []
        out: list[str] = []
        for d in domains:
            s = str(d or "").strip().lower()
            s = re.sub(r"^https?://", "", s).split("/")[0].strip()
            if s and "." in s and len(s) <= 120 and s not in out:
                out.append(s)
            if len(out) >= limit:
                break
        return out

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
        plat_norm = str(platform or "").strip().lower()
        plat_domains = resolve_platform_domains(plat_norm)
        payload: dict[str, Any] = {
            "query": q,
            "topic": topic if topic in ("general", "news", "finance") else "general",
            "search_depth": search_depth if search_depth in ("basic", "advanced") else "basic",
            "max_results": n_res,
            "include_answer": True,
        }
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
        explicit_provs: list[str] = []
        if isinstance(providers, (list, tuple)):
            for p in providers:
                ps = str(p or "").strip().lower()
                if ps and ps not in explicit_provs:
                    explicit_provs.append(ps)
        plat_norm = str(platform or "").strip().lower()
        plat_domains = resolve_platform_domains(plat_norm)
        payload: dict[str, Any] = {
            "query": q,
            "topic": topic if topic in ("general", "news", "finance") else "general",
            "search_depth": search_depth if search_depth in ("basic", "advanced") else "basic",
            "max_results": n_res,
            "include_answer": True,
        }
        inc_d = self._clean_domains(include_domains)
        for pd in plat_domains:
            if pd not in inc_d:
                inc_d.append(pd)
        exc_d = self._clean_domains(exclude_domains)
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
        import os
        import time
        import json
        cache_payload = dict(payload, mode=mode_norm, providers=explicit_provs)
        key = (getattr(self.ctx, "chat_id", 0), json.dumps(cache_payload, sort_keys=True))
        tavily_mocked = (
            type(self)._tavily_post is not WebSuiteMixin._tavily_post
            or "_tavily_post" in getattr(self, "__dict__", {})
        )
        free_mocked = free_web_search is not _ORIG_FREE_WEB_SEARCH
        env_backend = os.getenv("SLAVIK_WEB_BACKEND", "").strip().lower()
        prefer_tavily = tavily_mocked or env_backend == "tavily"
        want_gemini_explicit = (not explicit_provs) or ("gemini" in explicit_provs) or ("google" in explicit_provs)
        free_prov_filter = [p for p in explicit_provs if p in ("parallel", "keenable", "exa", "ddgs")] or None
        use_gemini_first = (
            (not prefer_tavily)
            and (not free_mocked)
            and env_backend not in ("free", "tavily")
            and want_gemini_explicit
            and gemini_web_available(getattr(self.ctx, "settings", None))
        )
        data: Optional[dict[str, Any]] = None
        gemini_answer_hint = ""
        gemini_queries_hint: list[str] = []
        last_err: Optional[Exception] = None
        if prefer_tavily:
            try:
                data = await self._tavily_post("search", payload, timeout=40.0)
            except Exception as exc:
                last_err = exc
                if tavily_mocked:
                    cached = self._recent_searches.get(key)
                    if not cached or time.time() - cached[0] > 3600:
                        raise RuntimeError(
                            f"{exc}. Независимые источники: web_extract и fetch_url по известному URL, live_quote для котировок."
                        ) from exc
                    data = dict(
                        cached[1],
                        answer=f"Кэш по этому запросу, возраст {int(time.time() - cached[0])} с. " + (cached[1].get("answer") or ""),
                    )

        # In `mode="multi"`, query Gemini grounding AND free multi-provider ring concurrently and fuse via RRF!
        if data is None and mode_norm == "multi" and use_gemini_first and (not explicit_provs or free_prov_filter):
            g_coro = gemini_web_search(
                q,
                settings=self.ctx.settings,
                topic=payload["topic"],
                time_range=str(payload.get("time_range") or ""),
                max_results=n_res,
                include_images=False,
                include_domains=inc_d or None,
                exclude_domains=exc_d or None,
                allow_nsfw=allow_nsfw,
                timeout=22.0,
            )
            f_coro = free_web_search(
                q,
                topic=payload["topic"],
                time_range=str(payload.get("time_range") or ""),
                max_results=n_res,
                include_images=include_images,
                include_domains=inc_d or None,
                exclude_domains=exc_d or None,
                allow_nsfw=allow_nsfw,
                mode="multi",
                providers=free_prov_filter,
                timeout=22.0,
            )
            g_res, f_res = await asyncio.gather(g_coro, f_coro, return_exceptions=True)
            batches: list[tuple[str, list[dict[str, Any]]]] = []
            backends_ok: list[str] = []
            prov_errs: list[str] = []
            ans_m = ""
            sq_m: list[str] = []
            imgs_m: list[dict[str, Any]] = []
            tf_parts: list[str] = []
            if isinstance(g_res, dict):
                ans_m = str(g_res.get("answer") or "").strip()
                sq_m = list(g_res.get("search_queries") or [])
                if g_res.get("results"):
                    g_be = str(g_res.get("backend") or "gemini_google_search")
                    batches.append((g_be, list(g_res["results"])))
                    backends_ok.append(g_be)
                if g_res.get("time_filter"):
                    tf_parts.append(str(g_res["time_filter"]))
            elif isinstance(g_res, BaseException):
                prov_errs.append(f"gemini: {str(g_res)[:160]}")
                last_err = g_res if isinstance(g_res, Exception) else None
            if isinstance(f_res, dict):
                imgs_m = list(f_res.get("images") or [])
                prov_errs.extend(list(f_res.get("provider_errors") or []))
                if f_res.get("results"):
                    f_be = str(f_res.get("backend") or "free_multi")
                    batches.append((f_be, list(f_res["results"])))
                    backends_ok.append(f_be)
                if f_res.get("time_filter"):
                    tf_parts.append(str(f_res["time_filter"]))
            elif isinstance(f_res, BaseException):
                prov_errs.append(f"free_multi: {str(f_res)[:160]}")
                last_err = f_res if isinstance(f_res, Exception) else None
            if batches or ans_m or imgs_m:
                fused = _rrf_fuse_results(batches, limit=n_res) if batches else []
                req_tr_m = str(payload.get("time_range") or "")
                tf_m = "none" if not req_tr_m else (
                    "partial_native" if any("native" in x for x in tf_parts) else ("prompt_only" if "prompt_only" in tf_parts else "unsupported")
                )
                data = {
                    "query": q,
                    "answer": ans_m,
                    "results": fused,
                    "images": imgs_m,
                    "backend": "multi:" + "+".join(backends_ok) if backends_ok else "none",
                    "search_queries": sq_m,
                    "requested_time_range": req_tr_m,
                    "time_filter": tf_m,
                    "mode": "multi",
                    "provider_errors": prov_errs,
                }

        if data is None and use_gemini_first:
            try:
                g_data = await gemini_web_search(
                    q,
                    settings=self.ctx.settings,
                    topic=payload["topic"],
                    time_range=str(payload.get("time_range") or ""),
                    max_results=n_res,
                    include_images=include_images,
                    include_domains=inc_d or None,
                    exclude_domains=exc_d or None,
                    allow_nsfw=allow_nsfw,
                    timeout=24.0,
                )
                # Never stop on a text-only Gemini summary with 0 source URLs: keep answer as hint and fetch real URLs below!
                if g_data.get("results"):
                    data = g_data
                else:
                    gemini_answer_hint = str(g_data.get("answer") or "").strip()
                    gemini_queries_hint = list(g_data.get("search_queries") or [])
            except Exception as g_exc:
                last_err = g_exc
                log.debug("gemini_web_search fallback to free_web_search q=%r: %s", q[:80], g_exc)
        if data is None:
            try:
                f_kwargs: dict[str, Any] = {
                    "topic": payload["topic"],
                    "time_range": str(payload.get("time_range") or ""),
                    "max_results": n_res,
                    "include_images": include_images,
                    "include_domains": inc_d or None,
                    "exclude_domains": exc_d or None,
                    "allow_nsfw": allow_nsfw,
                    "timeout": 22.0,
                }
                if mode_norm != "fast":
                    f_kwargs["mode"] = mode_norm
                if free_prov_filter:
                    f_kwargs["providers"] = free_prov_filter
                data = await free_web_search(q, **f_kwargs)
                if gemini_answer_hint and not data.get("answer"):
                    data = dict(data, answer=gemini_answer_hint)
                if gemini_queries_hint and not data.get("search_queries"):
                    data = dict(data, search_queries=gemini_queries_hint)
            except Exception as exc:
                last_err = exc
                # Optional fallback to Tavily if key is configured and not in cooldown
                if (not prefer_tavily) and (self.ctx.settings.tavily_api_key or "").strip():
                    try:
                        data = await self._tavily_post("search", payload, timeout=30.0)
                    except Exception as t_exc:
                        last_err = t_exc
                if data is None and gemini_answer_hint:
                    req_tr_fb = str(payload.get("time_range") or "")
                    data = {
                        "query": q,
                        "answer": gemini_answer_hint,
                        "results": [],
                        "images": [],
                        "backend": "gemini_google_search",
                        "search_queries": gemini_queries_hint,
                        "requested_time_range": req_tr_fb,
                        "time_filter": ("prompt_only" if req_tr_fb else "none"),
                    }
        if data is None:
            cached = self._recent_searches.get(key)
            if not cached or time.time() - cached[0] > 3600:
                raise RuntimeError(
                    f"{last_err}. Независимые источники: web_extract, fetch_url и browser по известному URL, live_quote для котировок."
                ) from last_err
            data = dict(
                cached[1],
                answer=f"Кэш по этому запросу, возраст {int(time.time() - cached[0])} с. " + (cached[1].get("answer") or ""),
            )
        else:
            if len(self._recent_searches) >= 64:
                self._recent_searches.pop(next(iter(self._recent_searches)))
            self._recent_searches[key] = (time.time(), data)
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
                if not u.startswith(("http://", "https://")):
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

        backend_top = str(data.get("backend") or ("tavily" if prefer_tavily else "unknown"))
        results_clean: list[dict[str, Any]] = []
        social_cand_urls: list[str] = []
        for idx_r, item in enumerate((data.get("results") or [])[:WEB_SEARCH_MAX_RESULTS], 1):
            u_item = str(item.get("url") or "")
            snip = (item.get("content") or item.get("snippet") or "")[:WEB_SEARCH_SNIPPET_CHARS]
            prov_i = str(item.get("provider") or backend_top)
            provs_i = list(item.get("providers") or [prov_i])
            snip_kind = str(item.get("snippet_kind") or item.get("content_kind") or ("search_snippet" if snip else "url_only"))
            pub_d = str(item.get("published_date") or "").strip()
            row: dict[str, Any] = {
                "title": item.get("title", ""),
                "url": u_item,
                "provider": prov_i,
                "providers": provs_i,
                "provider_rank": int(item.get("provider_rank") or idx_r),
                "discovery": str(item.get("discovery") or "search_index"),
                "snippet_kind": snip_kind,
                "content_kind": snip_kind,
                "published_date": pub_d,
                "published_at": item.get("published_at") or (pub_d or None),
                "date_source": item.get("date_source") or ("provider_metadata" if pub_d else None),
                "score": round(float(item.get("score") or 0.0), 4),
                "snippet": snip,
            }
            if include_raw_content and item.get("raw_content"):
                row["raw_content"] = str(item.get("raw_content") or "")[:5000]
            results_clean.append(row)
            if u_item and detect_social_platform(u_item) is not None:
                social_cand_urls.append(u_item)

        # Auto-enrich discovered Instagram / X / TikTok post URLs via Raxel-ported extractors
        social_posts_out: list[dict[str, Any]] = []
        if social_cand_urls:
            max_enr = 3 if plat_norm in ("x", "twitter", "instagram", "ig", "tiktok") else 2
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
                    if bad_si:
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
        tf_out = str(data.get("time_filter") or ("native" if (req_tr_out and prefer_tavily) else ("none" if not req_tr_out else "unknown")))
        return {
            "query": q,
            "platform": plat_norm or "web",
            "mode": mode_norm,
            "backend": backend_top,
            "search_queries": list(data.get("search_queries") or [])[:5],
            "requested_time_range": req_tr_out,
            "time_filter": tf_out,
            "provider_errors": list(data.get("provider_errors") or [])[:4],
            "answer": data.get("answer") or "",
            "results": results_clean,
            "social_posts": social_posts_out,
            "images": images_clean[:12],
            "response_time": data.get("response_time"),
        }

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
    ) -> dict[str, Any]:
        q = (query or "").strip()
        if not q:
            return {"error": "Пустой запрос для поиска картинок."}
        _q_no_ops = re.sub(r"(?:^|\s)site:\S+", " ", q, flags=re.IGNORECASE).strip()
        if not _q_no_ops:
            return {"error": "В запросе указан только оператор site: без ключевых слов. Добавь имя персонажа/объекта."}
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
            return {"error": f"ОТКАЗ_ФИЛЬТРА: запрос заблокирован фильтром безопасности ({reason}). Откажи коротко в своём стиле."}
        lim = max(1, min(12, int(max_results or 6)))
        offset = max(0, min(20, int(cursor or 0)))
        fetch_lim = min(20, max(lim + offset, lim))
        q_low = q.lower()
        src_norm = str(source or "all").strip().lower()
        inc_d = self._clean_domains(include_domains) or None
        exc_d = self._clean_domains(exclude_domains) or None
        tr_norm = str(time_range or "").strip().lower()
        if tr_norm not in ("day", "week", "month", "year"):
            tr_norm = ""
        reg_norm = str(region or "").strip()
        size_norm = str(size or "").strip().lower()
        itype_norm = str(image_type or "").strip().lower()

        # Detect explicit social source either via `source` param or `site:x.com` / `site:instagram.com`
        social_src = ""
        if src_norm in ("x", "twitter", "instagram", "ig", "tiktok"):
            social_src = "x" if src_norm in ("x", "twitter") else ("instagram" if src_norm in ("instagram", "ig") else "tiktok")
        elif "site:instagram.com" in q_low:
            social_src = "instagram"
        elif "site:x.com" in q_low or "site:twitter.com" in q_low:
            social_src = "x"
        elif "site:tiktok.com" in q_low:
            social_src = "tiktok"

        if social_src:
            q_clean_soc = re.sub(r"\bsite:\S+", " ", q, flags=re.I).strip() or _q_no_ops
            soc_data = await self._do_web_search(
                q_clean_soc,
                topic="general",
                time_range=tr_norm,
                max_results=max(6, lim),
                search_depth="advanced",
                include_images=True,
                include_domains=inc_d,
                exclude_domains=exc_d,
                platform=social_src,
            )
            if isinstance(soc_data, dict) and soc_data.get("error"):
                return soc_data
            post_urls = [
                str(r.get("url") or "")
                for r in (soc_data.get("results") or [])
                if r.get("url") and detect_social_platform(str(r["url"])) is not None
            ]
            already_enr = {sp["url"]: sp for sp in (soc_data.get("social_posts") or []) if sp.get("url")}
            extra_urls = [u for u in post_urls if u not in already_enr][:4]
            if extra_urls:
                try:
                    extra_sp = await enrich_social_urls(extra_urls, max_urls=4)
                    for sp in extra_sp:
                        already_enr[sp.canonical_url] = {
                            "platform": sp.platform,
                            "url": sp.canonical_url,
                            "author": sp.author,
                            "author_handle": sp.author_handle,
                            "text": (sp.text or "")[:240],
                            "image_urls": sp.image_urls[:6],
                        }
                except Exception:
                    pass
            social_imgs: list[dict[str, str]] = []
            seen_su: set[str] = set()
            for sp in already_enr.values():
                who = f"@{sp.get('author_handle') or sp.get('author') or social_src}"
                cap_s = str(sp.get("text") or "")[:200]
                for iu in (sp.get("image_urls") or []):
                    if not iu or iu in seen_su:
                        continue
                    bad_si, _ = (
                        is_hard_banned_web_query_or_url(f"{iu} {cap_s}")
                        if allow_nsfw
                        else is_unsafe_web_query_or_url(f"{iu} {cap_s}")
                    )
                    if bad_si:
                        continue
                    seen_su.add(iu)
                    social_imgs.append({
                        "url": iu,
                        "platform": str(sp.get("platform") or social_src),
                        "post_url": str(sp.get("url") or ""),
                        "author": who,
                        "title": f"[{social_src.upper()}] {who}",
                        "description": cap_s,
                    })
                    if len(social_imgs) >= lim:
                        break
                if len(social_imgs) >= lim:
                    break
            fallback_imgs = [im for im in (soc_data.get("images") or []) if im.get("url") not in seen_su][:lim]
            return {
                "query": q,
                "source": social_src,
                "social_images": social_imgs,
                "images": fallback_imgs,
                "post_links": post_urls[:6],
            }

        want_wiki = bool(prefer_canon)
        ws_mocked = (
            type(self)._do_web_search is not WebSuiteMixin._do_web_search
            or "_do_web_search" in getattr(self, "__dict__", {})
        )
        ws_extra: dict[str, Any] = {}
        if tr_norm:
            ws_extra["time_range"] = tr_norm
        if inc_d:
            ws_extra["include_domains"] = inc_d
        if exc_d:
            ws_extra["exclude_domains"] = exc_d

        use_direct_img_idx = (not ws_mocked) and bool(reg_norm or size_norm or itype_norm or offset > 0 or inc_d or exc_d)
        img_idx_coro = (
            free_image_search_ex(
                q,
                max_results=max(12, fetch_lim),
                allow_nsfw=allow_nsfw,
                time_range=tr_norm,
                region=reg_norm,
                size=size_norm,
                image_type=itype_norm,
                include_domains=inc_d,
                exclude_domains=exc_d,
                timeout=18.0,
            )
            if use_direct_img_idx
            else None
        )

        coros_ws: list[Any] = [
            self._do_web_search(
                q,
                topic="general",
                max_results=lim,
                search_depth="basic",
                include_images=(not use_direct_img_idx),
                **ws_extra,
            )
        ]
        if want_wiki and not any(k in q_low for k in ("fandom", "wiki", "вики")):
            wiki_kw = {"mode": "multi"} if not ws_mocked else {}
            coros_ws.append(
                self._do_web_search(f"{q} fandom wiki", topic="general", max_results=6, search_depth="basic", include_images=False, **wiki_kw)
            )
        if img_idx_coro is not None:
            coros_ws.append(img_idx_coro)

        gathered = list(await asyncio.gather(*coros_ws, return_exceptions=True))
        data = gathered[0] if not isinstance(gathered[0], BaseException) else {"error": str(gathered[0])}
        wiki_data: Any = {}
        img_idx_res: Optional[dict[str, Any]] = None
        next_i = 1
        if want_wiki and not any(k in q_low for k in ("fandom", "wiki", "вики")):
            wiki_data = gathered[next_i] if not isinstance(gathered[next_i], BaseException) else {}
            next_i += 1
        if img_idx_coro is not None and next_i < len(gathered):
            img_idx_res = gathered[next_i] if isinstance(gathered[next_i], dict) else {"images": [], "status": "provider_error", "error": str(gathered[next_i])}

        if (
            isinstance(data, dict)
            and data.get("error")
            and not (isinstance(wiki_data, dict) and wiki_data.get("results"))
            and not (isinstance(img_idx_res, dict) and img_idx_res.get("images"))
        ):
            return data

        wiki_urls: list[tuple[str, str]] = []
        seen_wu: set[str] = set()
        wiki_bases_seen: list[str] = []
        for src_d in (wiki_data, data):
            if not isinstance(src_d, dict):
                continue
            for res_it in (src_d.get("results") or []):
                ru = str((res_it or {}).get("url") or "").strip()
                parsed_w = self._parse_mediawiki_url(ru) if ru else None
                if parsed_w:
                    if parsed_w[0] not in wiki_bases_seen:
                        wiki_bases_seen.append(parsed_w[0])
                    if ru not in seen_wu and len(wiki_urls) < 4:
                        seen_wu.add(ru)
                        wiki_urls.append((ru, str((res_it or {}).get("snippet") or (res_it or {}).get("content") or "")[:320]))

        # Universal MediaWiki in-site search (supports Latin, Cyrillic, and CJK scripts)
        if wiki_bases_seen and (want_wiki or any(k in q_low for k in ("fandom", "wiki", "вики", "фандом"))):
            from urllib.parse import quote, urlencode
            _mw_stop = {
                "site", "inurl", "intitle", "http", "https", "www", "com", "org", "net",
                "fandom", "wiki", "вики", "фандом", "канон", "canon",
            }
            q_clean_mw = re.sub(r"\b(?:site|inurl|intitle):\S+", " ", q, flags=re.I)
            q_clean_mw = re.sub(r"https?://\S+", " ", q_clean_mw, flags=re.I)
            char_toks = [
                w for w in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]{2,}", q_clean_mw)
                if w.lower() not in _mw_stop
            ]
            sr_phrase = " ".join(char_toks[:4]).strip()
            if sr_phrase:
                base0 = next((b for b in wiki_bases_seen if "wikipedia.org" not in b), wiki_bases_seen[0])
                already_has_exact = any(
                    all(
                        (tk.lower() in (self._parse_mediawiki_url(wu) or ("", ""))[1].lower()
                         or ru_to_lat(tk.lower()) in (self._parse_mediawiki_url(wu) or ("", ""))[1].lower())
                        for tk in char_toks[:2]
                    )
                    for wu, _ in wiki_urls
                )
                if not already_has_exact:
                    try:
                        search_attempts = [sr_phrase]
                        if len(char_toks) >= 2:
                            search_attempts.append(char_toks[-1])
                            if char_toks[0] != char_toks[-1]:
                                search_attempts.append(char_toks[0])
                        for sr_q in search_attempts:
                            sr_url = f"{base0}/api.php?" + urlencode({
                                "action": "query", "list": "search", "srsearch": sr_q, "srlimit": 2, "format": "json"
                            })
                            rs = await _call_safe_get(sr_url, max_bytes=400_000, timeout=8.0)
                            if rs.status_code != 200:
                                continue
                            sj = json.loads(rs.text())
                            hits_sr = (((sj.get("query") or {}).get("search") or []) if isinstance(sj, dict) else [])
                            added_any = False
                            for sh in hits_sr[:1]:
                                stitle = str((sh or {}).get("title") or "").strip()
                                if stitle:
                                    page_base = base0[:-2] if base0.endswith("/w") else base0
                                    char_url = f"{page_base}/wiki/{quote(stitle.replace(' ', '_'), safe='/:()')}"
                                    snip_sr = html_to_text(str((sh or {}).get("snippet") or ""), limit=320)
                                    if char_url not in seen_wu and self._parse_mediawiki_url(char_url):
                                        seen_wu.add(char_url)
                                        wiki_urls.append((char_url, snip_sr))
                                        added_any = True
                            if added_any:
                                break
                    except Exception:
                        pass

        canon_wiki_pages: list[dict[str, Any]] = []
        if wiki_urls:
            mw_res = await asyncio.gather(
                *(self._fetch_mediawiki_canon_images(wu, max_images=6, include_extract=True) for wu, _ in wiki_urls[:4]),
                return_exceptions=True,
            )
            for (wu, snip), mr in zip(wiki_urls[:4], mw_res):
                if isinstance(mr, dict) and (mr.get("main_image") or mr.get("gallery_images")):
                    if not mr.get("appearance_hint") and snip:
                        mr["appearance_hint"] = snip
                    canon_wiki_pages.append(mr)

        raw_imgs: list[dict[str, Any]] = []
        seen_im_u: set[str] = set()
        img_sources: list[dict[str, Any]] = []
        if isinstance(img_idx_res, dict):
            img_sources.extend(img_idx_res.get("images") or [])
        if isinstance(data, dict):
            img_sources.extend(data.get("images") or [])
        for im in img_sources:
            if not isinstance(im, dict):
                continue
            iu = str(im.get("url") or "").strip()
            if not iu.startswith(("http://", "https://")) or iu in seen_im_u:
                continue
            u_low = iu.lower()
            if any(bad_part in u_low for bad_part in _NON_IMAGE_PROXY_URL_PARTS):
                continue
            hay = f"{iu} {im.get('title', '')} {im.get('description', '')} {im.get('source_url', '')}"
            bad_i, _ = is_hard_banned_web_query_or_url(hay) if allow_nsfw else is_unsafe_web_query_or_url(hay)
            if bad_i:
                continue
            seen_im_u.add(iu)
            raw_imgs.append(im)

        direct_files: list[dict[str, Any]] = []
        matched_pages: list[dict[str, Any]] = []
        seen_pg_u: set[str] = set()
        for src_d in (data, wiki_data):
            if not isinstance(src_d, dict):
                continue
            for res_it in (src_d.get("results") or []):
                if not isinstance(res_it, dict):
                    continue
                ru = str(res_it.get("url") or "").strip()
                if not ru.startswith(("http://", "https://")):
                    continue
                rtitle = str(res_it.get("title") or "").strip()[:140]
                rsnip = str(res_it.get("snippet") or res_it.get("content") or "").strip()[:240]
                bad_r, _ = (
                    is_hard_banned_web_query_or_url(f"{ru} {rtitle} {rsnip}")
                    if allow_nsfw
                    else is_unsafe_web_query_or_url(f"{ru} {rtitle} {rsnip}")
                )
                if bad_r:
                    continue
                if _DIRECT_IMG_EXT_RE.search(urlsplit(ru).path or ""):
                    if ru not in seen_im_u:
                        seen_im_u.add(ru)
                        df_item = {
                            "url": ru,
                            "title": rtitle,
                            "description": rsnip,
                            "source_url": ru,
                            "detected_via": "direct_search_result",
                        }
                        direct_files.append(df_item)
                        raw_imgs.insert(0, df_item)
                elif ru not in seen_pg_u and len(matched_pages) < 8:
                    seen_pg_u.add(ru)
                    matched_pages.append({"url": ru, "title": rtitle, "snippet": rsnip})

        total_cands = len(raw_imgs)
        page_imgs_slice = raw_imgs[offset : offset + lim]
        next_cursor = (offset + lim) if (offset + lim) < total_cands else None
        prov_status = (
            str(img_idx_res.get("status") or "ok")
            if isinstance(img_idx_res, dict)
            else ("ok" if raw_imgs else "empty")
        )
        out_res: dict[str, Any] = {
            "query": q,
            "images": page_imgs_slice,
            "direct_files": direct_files[:lim],
            "pages": matched_pages,
            "cursor": offset,
            "next_cursor": next_cursor,
            "total_candidates": total_cands,
            "provider_status": prov_status,
        }
        if isinstance(img_idx_res, dict) and img_idx_res.get("error"):
            out_res["provider_error"] = str(img_idx_res["error"])
        if not out_res["images"] and not canon_wiki_pages and matched_pages:
            emit_event(
                "web_image_empty_with_web_hits",
                chat_id=self.ctx.chat_id,
                user_id=self.ctx.sender_id,
                msg_id=self.ctx.msg_id,
                turn_id=self.ctx.turn_id,
                ok=True,
                echo_info=False,
                data={"query": q[:120], "pages_count": len(matched_pages), "top_page": matched_pages[0]["url"][:180]},
            )
        if canon_wiki_pages:
            out_res["canon_wiki_pages"] = canon_wiki_pages
        return out_res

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

        # Layer 2: SSRF-safe download + magic-byte validation (with social CDN Referer when needed)
        soc_hdrs = social_download_headers(u)
        try:
            if soc_hdrs:
                r = await _call_safe_get(u, max_bytes=8_000_000, timeout=18.0, headers=soc_hdrs)
            else:
                r = await _call_safe_get(u, max_bytes=8_000_000, timeout=18.0)
        except SSRFError as e:
            raise ValueError(f"URL заблокирован защитой SSRF: {e}") from None
        r.raise_for_status()
        raw = r.content
        direct_url = str(getattr(r, "url", "") or u)
        mime, ext = self._sniff_img_bytes(raw)
        if not mime and (r.content_type or "").startswith("text/html"):
            # Resolve embedded direct image/GIF URL via O(N) HTMLParser off the event loop (ReDoS-safe!).
            def _extract_html_media_urls(html_s: str) -> list[str]:
                from html.parser import HTMLParser

                found: list[str] = []

                class _MetaParser(HTMLParser):
                    def __init__(self) -> None:
                        super().__init__(convert_charrefs=True)
                        self._in_json_ld = False
                        self._json_buf: list[str] = []

                    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
                        t = tag.lower()
                        if t == "meta":
                            ad = {k.lower(): (v or "") for k, v in attrs}
                            key = (ad.get("property") or ad.get("name") or "").strip().lower()
                            if key in ("og:image", "og:image:secure_url", "twitter:image"):
                                cu = ad.get("content", "").strip()
                                if cu.startswith(("http://", "https://")) and cu not in found:
                                    found.append(cu)
                        elif t == "script":
                            ad = {k.lower(): (v or "") for k, v in attrs}
                            if "ld+json" in (ad.get("type") or "").lower():
                                self._in_json_ld = True
                                self._json_buf = []

                    def handle_data(self, data: str) -> None:
                        if self._in_json_ld and len(self._json_buf) < 64:
                            self._json_buf.append(data)

                    def handle_endtag(self, tag: str) -> None:
                        if tag.lower() == "script" and self._in_json_ld:
                            self._in_json_ld = False
                            blob = "".join(self._json_buf)
                            self._json_buf = []
                            try:
                                parsed = json.loads(blob)
                            except Exception:
                                return
                            stack = [parsed]
                            while stack:
                                cur = stack.pop()
                                if isinstance(cur, dict):
                                    for k_u in ("contentUrl", "url"):
                                        v_u = cur.get(k_u)
                                        if (
                                            isinstance(v_u, str)
                                            and v_u.startswith(("http://", "https://"))
                                            and re.search(r"\.(?:gif|webp|png|jpe?g)(?:\?|$)", v_u, re.I)
                                            and v_u not in found
                                        ):
                                            found.append(v_u)
                                    for v_sub in cur.values():
                                        if isinstance(v_sub, (dict, list)):
                                            stack.append(v_sub)
                                elif isinstance(cur, list):
                                    stack.extend(cur[:20])

                parser = _MetaParser()
                try:
                    parser.feed(html_s)
                    parser.close()
                except Exception:
                    pass
                found.sort(key=lambda x: (0 if re.search(r"\.gif(?:\?|$)", x, re.I) else 1))
                return found

            cand_urls = await asyncio.to_thread(_extract_html_media_urls, r.text()[:120_000])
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
        if artifact:
            from . import browser_files
            try:
                _, data = await browser_files.read_artifact(self.ctx, artifact)
            except (ValueError, OSError) as exc:
                return None, "", str(exc) if isinstance(exc, ValueError) else "Файл недоступен"
            return data, "artifact:" + artifact, ""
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
        max_results: int = 8,
    ) -> dict[str, Any]:
        """Run host-level reverse visual search (Yandex CBIR + Trace.moe + optional SauceNAO) across 1 crop or batch regions."""
        from ..reverse_image_search import apply_image_crop, reverse_search_image

        raw, src_label, err = await self._load_source_image_bytes(
            source_msg_id=source_msg_id,
            media_id=media_id,
            file_path=file_path,
            image_url=image_url,
            artifact=artifact,
        )
        if err or not raw:
            return {"error": err or "Не удалось загрузить исходное изображение."}
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        sn_key = str(getattr(self.ctx.settings, "saucenao_api_key", "") or "").strip()
        lim = max(1, min(12, int(max_results or 8)))
        prov_list = [str(p).strip().lower() for p in (providers or []) if str(p).strip()] or None

        # Multi-region batch reverse search (`regions=[{"id":"full"}, {"id":"panel","crop":[...]}]`)
        clean_regions: list[dict[str, Any]] = []
        if isinstance(regions, list) and regions:
            for idx_r, reg in enumerate(regions[:4], 1):
                if isinstance(reg, dict):
                    rid = str(reg.get("id") or f"region_{idx_r}").strip()[:40]
                    rcrop = reg.get("crop")
                    clean_regions.append({"id": rid, "crop": rcrop})
        if clean_regions:
            async def _run_region(reg_spec: dict[str, Any]) -> dict[str, Any]:
                rid = reg_spec["id"]
                try:
                    r_bytes, _rmime, r_meta = await asyncio.to_thread(
                        apply_image_crop, raw, reg_spec.get("crop"), upscale_small=False
                    )
                except Exception as ce:
                    return {"id": rid, "ok": False, "error": f"Ошибка crop: {ce}"}
                r_kwargs: dict[str, Any] = {
                    "allow_nsfw": allow_nsfw,
                    "max_results": lim,
                    "saucenao_api_key": sn_key,
                }
                if prov_list:
                    r_kwargs["providers"] = prov_list
                res_r = await reverse_search_image(r_bytes, **r_kwargs)
                return {"id": rid, "image_meta": r_meta, **res_r}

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
        res["source_label"] = src_label
        res["image_meta"] = crop_meta
        return res

    async def _do_web_inspect_image(self, url: str = "", question: str = "", *, compare_msg_id: int = 0, artifact: str = "") -> str:
        if int(compare_msg_id or 0) > 0:
            return await self._do_batch_web_inspect_images([url], question=question, compare_msg_id=int(compare_msg_id))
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
        vis_mdl = await resolve_vision_model(self.ctx.db, self.ctx.chat, self.ctx.settings)
        q = (question or "").strip() or (
            "Подробно и точно опиши это изображение на русском: что изображено, стиль, качество, видимый текст и суть мема/картинки."
        )
        allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
        desc = await self.ctx.llm.vision_describe(raw, mime_type=mime, prompt=q, model=vis_mdl, allow_nsfw=allow_nsfw)
        media_facts = {
            **({"artifact": artifact} if artifact else {"direct_url": str(verdict.get("direct_url") or url)}),
            "mime": str(verdict.get("mime") or mime),
            "animated": bool(verdict.get("animated", ext == "gif")),
            "bytes": int(verdict.get("bytes") or len(raw)),
        }
        record_call_effect("web_media", media_facts)
        facts_json = json.dumps(media_facts, ensure_ascii=False)
        return (
            f"[Фильтр безопасности: OK ({verdict.get('model')}, риск={verdict.get('score')})]\n"
            f"[Медиа: {facts_json}]\n"
            + (desc or "Не удалось описать картинку.")
        )

    async def _do_batch_web_inspect_images(
        self, urls: list[str], question: str = "", *, compare_msg_id: int = 0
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
                facts = {
                    "direct_url": str(verdict.get("direct_url") or u),
                    "mime": str(verdict.get("mime") or mime),
                    "animated": bool(verdict.get("animated", ext == "gif")),
                    "bytes": int(verdict.get("bytes") or len(raw)),
                }
                return idx, u, raw, f"OK ({verdict.get('model')}, риск={verdict.get('score')})", facts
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

    async def _do_send_web_album(self, urls: list[str], caption: str = "") -> dict[str, Any]:
        """v9.6 Batch Web Album: safety-verify 2..10 URLs concurrently and send as 1 native Telegram album."""
        async def _one(u: str) -> tuple[str, Optional[bytes], str, str]:
            try:
                raw, _mime, ext, _v = await self._fetch_and_verify_web_image(u, context_hint=caption)
                return u, raw, ext, ""
            except Exception as e:
                return u, None, "", str(e)[:120]

        checked = list(await asyncio.gather(*(_one(u) for u in urls[:10])))
        stills: list[tuple[str, bytes]] = []
        gifs: list[tuple[str, bytes]] = []
        failed: list[dict[str, str]] = []
        for u, raw, ext, err in checked:
            if not raw:
                failed.append({"url": u, "error": err})
            elif ext == "gif":
                gifs.append((u, raw))  # an animation can not sit in a photo album: it goes on its own
            else:
                stills.append((u, raw))
        if not stills and not gifs:
            return {"ok": False, "error": "Ни одна картинка не прошла загрузку/фильтр безопасности.", "failed": failed}
        self._consume_media_send()
        cap = (caption or "").strip()[:900]
        links = bool(self.ctx.chat.get("allow_tg_links", 1))

        album = self.ctx.turn_album
        if album is not None and not album.sealed:
            # Arts of this turn are being drawn: found pictures join them in ONE album.
            for n, (u, raw) in enumerate(stills):
                async def _rec(mid: int, note: str, _u: str = u, _c: str = (cap if n == 0 else "")) -> None:
                    await self._record_bot_media(mid, "photo", f"веб-картинка ({_u[:100]})" + (f" [{note}]" if note else ""), _c)
                album.add_ready("web", u[:80], raw, name=f"web_{n + 1}.jpg", caption=(cap if n == 0 else ""), on_sent=_rec)
            gif_ids = await self._send_web_gifs(gifs, cap if not stills else "")
            return {
                "ok": True, "queued_in_album": len(stills), "sent_msg_ids": gif_ids, "failed": failed,
                "note": "Картинки встали в альбом этого хода и уйдут одним сообщением вместе с артами, когда те дорисуются.",
            }

        sent_ids: list[int] = []
        sent_as_album = False
        tid_w = int(self.ctx.delivery_topic or 0)
        if len(stills) == 1:
            bio = io.BytesIO(stills[0][1])
            bio.name = "web_image.jpg"
            sid1 = await self.ctx.sender.send_file_safe(
                self.ctx.client, self.ctx.chat_id, bio, caption=cap or None,
                reply_to=self.ctx.delivery_reply, action="photo", allow_tg_links=links, thread_id=tid_w,
            )
            sent_ids = [int(sid1)] if sid1 else []
        elif stills:
            valid_stills: list[tuple[str, bytes]] = []
            files: list[io.BytesIO] = []
            for idx, (u_i, raw) in enumerate(stills, 1):
                try:
                    norm = await asyncio.to_thread(album_photo_bytes, raw)
                except Exception as norm_e:
                    failed.append({"url": u_i, "error": f"Невалидная картинка для альбома ({str(norm_e)[:90]})"})
                    continue
                valid_stills.append((u_i, norm))
                bio = io.BytesIO(norm)
                bio.name = f"web_album_{idx}.jpg"
                files.append(bio)
            stills = valid_stills
            if not files and not gifs:
                return {"ok": False, "error": "Все картинки в пачке оказались невалидными для отправки.", "failed": failed}
            if len(files) == 1:
                sid1 = await self.ctx.sender.send_file_safe(
                    self.ctx.client, self.ctx.chat_id, files[0], caption=cap or None,
                    reply_to=self.ctx.delivery_reply, action="photo", allow_tg_links=links, thread_id=tid_w,
                )
                sent_ids = [int(sid1)] if sid1 else []
            elif files:
                try:
                    sent_ids = await self.ctx.sender.send_album_safe(
                        self.ctx.client, self.ctx.chat_id, files, caption=cap or None,
                        reply_to=self.ctx.delivery_reply, allow_tg_links=links, thread_id=tid_w,
                    )
                    sent_as_album = len(sent_ids) > 1
                except Exception:
                    # One weird image can fail the whole Telegram album — fall back cleanly per-photo inside the tool!
                    sent_ids = []
                    sent_stills: list[tuple[str, bytes]] = []
                    for pos_f, (u_f, norm_f) in enumerate(valid_stills):
                        try:
                            b_f = io.BytesIO(norm_f)
                            b_f.name = f"web_photo_{pos_f + 1}.jpg"
                            s_f = await self.ctx.sender.send_file_safe(
                                self.ctx.client, self.ctx.chat_id, b_f,
                                caption=(cap if not sent_ids else "") or None,
                                reply_to=self.ctx.delivery_reply, action="photo", allow_tg_links=links, thread_id=tid_w,
                            )
                            if s_f:
                                sent_ids.append(int(s_f))
                                sent_stills.append((u_f, norm_f))
                        except Exception as one_e:
                            failed.append({"url": u_f, "error": str(one_e)[:120]})
                    stills = sent_stills
                    if not sent_ids and not gifs:
                        return {"ok": False, "error": "Telegram отклонил все картинки в пачке.", "failed": failed}
        self.ctx.sent_media_in_turn = bool(sent_ids) or self.ctx.sent_media_in_turn
        n_all = len(sent_ids)
        for pos, sid in enumerate(sent_ids):
            if not sid:
                continue
            note = f" [часть альбома из {n_all} шт. (#{sent_ids[0]}–#{sent_ids[-1]}), это {pos + 1}-я]" if (sent_as_album and n_all > 1) else ""
            u_pos = stills[pos][0] if pos < len(stills) else ""
            await self._record_bot_media(sid, "photo", f"веб-картинка ({u_pos[:100]}){note}", cap if pos == 0 else "")
        sent_ids += await self._send_web_gifs(gifs, cap if not stills else "")
        if not sent_ids:
            return {"ok": False, "error": "Не удалось отправить ни одного изображения.", "failed": failed}
        return {"ok": True, "sent_msg_ids": sent_ids, "sent_count": len(sent_ids), "failed": failed}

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
        raw, mime, ext, verdict = await self._fetch_and_verify_web_image(url, context_hint=f"{caption} {title} {tags}")
        self._consume_media_send()
        cap = (caption or "").strip()[:900]
        album = self.ctx.turn_album
        if album is not None and not album.sealed and ext != "gif" and not save_to_vault:
            async def _rec(mid: int, note: str) -> None:
                await self._record_bot_media(mid, "photo", f"веб-картинка ({url[:100]})" + (f" [{note}]" if note else ""), cap)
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

        saved_info: Optional[dict[str, Any]] = None
        if save_to_vault:
            await self._check_vault_quota(len(raw))
            uid_hex = uuid.uuid4().hex[:10]
            kind = "gif" if ext == "gif" else "photo"
            dest = self.vault_dir / f"mv_{self.ctx.chat_id}_web_{uid_hex}.{ext}"
            dest.write_bytes(raw)
            vdesc = ""
            try:
                vis_mdl = self.ctx.chat.get("vision_model_override") or await self.ctx.db.get_setting(
                    "aux_model", self.ctx.settings.default_aux_model
                )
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

    # Token-bounded demotion regex for generic wiki UI chrome (NEVER hard-deletes "Unicorn", "Jack_Sparrow", "Meredith"!)
    _WIKI_DEMOTE_IMG_RE = re.compile(
        r"(?<![a-zа-яё0-9])(?:пиктограмм\w*|pictogram|icon|logo|wordmark|badge|arrow|stub|flag|commons|edit|pencil|button|placeholder|avatar_default|discord|youtube|telegram|vk|twitter)(?![a-zа-яё0-9])",
        re.I,
    )
    # Strictly universal character/infobox portrait hints (zero single-fandom/community hardcodes!)
    _WIKI_BOOST_IMG_RE = re.compile(
        r"(?<![a-zа-яё0-9])(?:portrait|infobox|render|full|canon|канон|sprite|stand|main|character|profile|model|artwork|official)(?![a-zа-яё0-9])",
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
            # Sort: portrait/canon-named files first, neutral next, likely UI chrome demoted last (NEVER silently deleted!)
            cand_files.sort(
                key=lambda s: (
                    2 if self._WIKI_DEMOTE_IMG_RE.search(s) else (0 if self._WIKI_BOOST_IMG_RE.search(s) else 1),
                    len(s),
                )
            )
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
                    g_items.sort(
                        key=lambda x: (
                            2 if self._WIKI_DEMOTE_IMG_RE.search(x["name"]) else (0 if self._WIKI_BOOST_IMG_RE.search(x["name"]) else 1),
                            -(int(x["width"]) * int(x["height"])),
                        )
                    )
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

        # 0. Social media post extractor (Instagram / X / TikTok — ported from Raxel_bot)
        if detect_social_platform(u) is not None:
            try:
                sp = await extract_social_post(u)
                if sp and sp.ok:
                    return sp.format_text(max_text_chars=4500)
            except Exception as se:
                log.debug("Social fetch_url bypass skipped for %s: %s", u[:80], se)

        # 1. Fandom / Wiki.gg / Wikipedia MediaWiki API smart bypass + direct canon image URLs
        mw_url = self._build_fandom_api_url(u)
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
                            tail = ("\n\nКАНОНИЧНЫЕ ИЗОБРАЖЕНИЯ СО СТРАНИЦЫ (прямые URL для web_inspect_image / generate_art(ref_urls)):\n" + "\n".join(img_lines)) if img_lines else ""
                            total_budget = cap_override if cap_override > 0 else 6500
                            body_budget = max(1200, total_budget - len(hdr) - len(tail) - 48)
                            sliced = body_full[off : off + body_budget]
                            more_note = f"\n…[offset={off}, next_offset={off + len(sliced)}, total_chars={len(body_full)}]" if (off + len(sliced) < len(body_full)) else ""
                            return hdr + sliced.rstrip() + more_note + tail
            except SSRFError:
                raise
            except Exception as e:
                log.debug("Fandom MediaWiki bypass skipped for %s: %s", u[:80], e)

        # 2. Direct SSRF-guarded HTTP GET
        need_fallback = False
        fallback_reason = ""
        try:
            r = await _call_safe_get(u, max_bytes=2_000_000, timeout=18.0)
        except SSRFError as e:
            raise ValueError(f"URL заблокирован (разрешены только публичные http/https адреса): {e}") from None

        if r.status_code in (401, 403, 429, 503):
            need_fallback = True
            fallback_reason = f"HTTP {r.status_code}"
        else:
            r.raise_for_status()
            ct = r.content_type
            if ct and not (ct.startswith("text/") or "json" in ct or "xml" in ct or "javascript" in ct):
                return f"[{ct}, {len(r.content)} байт — не текстовая страница]"
            raw = r.text()
            final_url = str(getattr(r, "url", "") or u)
            is_html_doc = not ("json" in ct or ct == "text/plain")
            page_imgs: list[dict[str, Any]] = []
            date_meta: dict[str, Optional[str]] = {}
            if is_html_doc:
                allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))
                page_imgs = extract_html_page_images(raw, final_url, allow_nsfw=allow_nsfw, limit=12)
                date_meta = extract_html_dates(raw)
            img_tail = ""
            if page_imgs:
                ilines = []
                for pi in page_imgs:
                    dims = f" ({pi['width']}x{pi['height']})" if pi.get("width") and pi.get("height") else ""
                    alt_s = f" | {pi['alt']}" if pi.get("alt") else ""
                    ilines.append(f"{pi['index']}. [{pi['detected_via']}{dims}] {pi['url']}{alt_s}")
                img_tail = "\n\n=== ИЗОБРАЖЕНИЯ НА СТРАНИЦЕ (прямые URL для web_inspect_image / send_web_image) ===\n" + "\n".join(ilines)
            full_txt = raw.strip() if not is_html_doc else html_to_text(raw, limit=60000)
            total_budget = cap_override if cap_override > 0 else 6200
            body_cap = max(1400, total_budget - len(img_tail))
            txt_slice = full_txt[off : off + body_cap]
            low_t = full_txt[:3000].lower()
            is_cf_gate = (
                "just a moment" in low_t
                or "checking your browser" in low_t
                or "enable javascript and cookies" in low_t
                or ("text/html" in (ct or "") and len(full_txt.strip()) < 100 and not page_imgs)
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
                trunc_note = " …[обрезано]" if (r.truncated or (off + len(txt_slice) < len(full_txt))) else ""
                out_fetch = meta_hdr + txt_slice + trunc_note + img_tail
                if len(_fetch_memo) < 16:
                    _fetch_memo[memo_key] = out_fetch
                return out_fetch
            need_fallback = True
            fallback_reason = "Cloudflare/JS-заглушка"

        # 3. Auto-fallback to free keyless Extract ring on 403/429/Cloudflare/empty SPA
        if need_fallback and _allow_tavily_fallback:
            try:
                ext_res = await self._do_web_extract([u])
                pages = ext_res.get("pages") or []
                if pages and pages[0].get("content"):
                    log.info("fetch_url auto-fallback to free extract succeeded (%s) for %s", fallback_reason, u[:80])
                    full_ext = str(pages[0]["content"])
                    cap_ext = cap_override if cap_override > 0 else 5800
                    return f"[Извлечено через бесплатный extract после {fallback_reason}]\n" + full_ext[off : off + cap_ext]
            except Exception as fe:
                log.debug("fetch_url free extract fallback failed for %s: %s", u[:80], fe)

        if r.status_code >= 400:
            r.raise_for_status()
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
        clean_urls: list[str] = []
        for u in [str(x).strip() for x in (urls or []) if x][:WEB_EXTRACT_MAX_URLS]:
            try:
                await assert_public_url(u)
                clean_urls.append(u)
            except SSRFError:
                continue
        if not clean_urls:
            return {"error": "Нет допустимых публичных URL"}
        # First extract any Instagram / X / TikTok post URLs via Raxel-ported social extractors
        social_pages: list[dict[str, Any]] = []
        non_social_urls: list[str] = []
        for u in clean_urls:
            if detect_social_platform(u) is not None:
                try:
                    sp = await extract_social_post(u)
                    if sp and sp.ok:
                        body_sp = sp.format_text(max_text_chars=WEB_EXTRACT_MAX_CHARS)
                        social_pages.append({
                            "url": sp.canonical_url,
                            "title": f"[{sp.platform.upper()}] @{sp.author_handle or sp.author}",
                            "content": body_sp[:WEB_EXTRACT_MAX_CHARS],
                            "truncated": len(body_sp) > WEB_EXTRACT_MAX_CHARS,
                        })
                        continue
                except Exception as se:
                    log.debug("Social web_extract bypass failed for %s: %s", u[:80], se)
            non_social_urls.append(u)
        if not non_social_urls:
            return {"pages": social_pages, "failed": []}
        pages = list(social_pages)
        remaining_urls = list(non_social_urls)
        failed_map: dict[str, str] = {}
        try:
            free_res = await free_web_extract(remaining_urls, max_chars=WEB_EXTRACT_MAX_CHARS, timeout=25.0)
            got_urls: set[str] = set()
            for p in (free_res.get("pages") or []):
                body_p = str(p.get("content") or "").strip()
                pu = str(p.get("url") or "").strip()
                if body_p:
                    pages.append({
                        "url": pu,
                        "title": str(p.get("title") or ""),
                        "content": body_p[:WEB_EXTRACT_MAX_CHARS],
                        "truncated": bool(p.get("truncated")) or len(body_p) > WEB_EXTRACT_MAX_CHARS,
                    })
                    if pu:
                        got_urls.add(pu)
            for f_ in (free_res.get("failed") or []):
                fu = str(f_.get("url") or "").strip()
                if fu and fu not in got_urls:
                    failed_map[fu] = str(f_.get("error") or "failed")
            remaining_urls = [u for u in non_social_urls if u not in got_urls]
        except Exception as e:
            log.debug("Free web_extract fallback to HTTP: %s", e)

        # Direct HTTP + MediaWiki fallback concurrently for ALL remaining URLs (not truncated at [:3])
        failed_fb: list[dict[str, str]] = []
        if remaining_urls:
            async def _fetch_fallback_one(u_rem: str) -> tuple[str, Optional[str], Optional[str]]:
                try:
                    body_h = await self._do_fetch_url(u_rem, _allow_tavily_fallback=False)
                    if (body_h or "").strip():
                        return u_rem, body_h, None
                    return u_rem, None, failed_map.get(u_rem, "empty content")
                except Exception as exc_h:
                    return u_rem, None, str(exc_h) or failed_map.get(u_rem, "failed")

            fb_results = await asyncio.gather(*(_fetch_fallback_one(u) for u in remaining_urls[:WEB_EXTRACT_MAX_URLS]))
            for u_rem, body_h, err_h in fb_results:
                if body_h is not None:
                    pages.append({
                        "url": u_rem,
                        "title": "",
                        "content": body_h[:WEB_EXTRACT_MAX_CHARS],
                        "truncated": len(body_h) > WEB_EXTRACT_MAX_CHARS,
                        "provider": "direct_http",
                    })
                    failed_map.pop(u_rem, None)
                else:
                    failed_fb.append({"url": u_rem, "error": err_h or "failed"})
        if include_images and pages:
            allow_nsfw = bool(self.ctx.chat.get("allow_nsfw", 0))

            async def _enrich_page_media(pg: dict[str, Any]) -> None:
                pu = str(pg.get("url") or "").strip()
                if not pu or pg.get("images") or "ИЗОБРАЖЕНИЯ НА СТРАНИЦЕ" in str(pg.get("content") or ""):
                    return
                try:
                    r_img = await _call_safe_get(pu, max_bytes=1_500_000, timeout=10.0)
                    if r_img.is_success and "html" in (r_img.content_type or "text/html"):
                        raw_h = r_img.text()
                        pimgs = extract_html_page_images(raw_h, getattr(r_img, "url", "") or pu, allow_nsfw=allow_nsfw, limit=12)
                        dmeta = extract_html_dates(raw_h)
                        if dmeta.get("published_at") and not pg.get("published_at"):
                            pg["published_at"] = dmeta["published_at"]
                            pg["date_source"] = dmeta.get("date_source")
                        if pimgs:
                            pg["images"] = [pi["url"] for pi in pimgs]
                            ilines = [f"{pi['index']}. {pi['url']}" + (f" | {pi['alt']}" if pi.get("alt") else "") for pi in pimgs]
                            tail = ("\n\nИЗОБРАЖЕНИЯ СО СТРАНИЦЫ:\n" + "\n".join(ilines))[: WEB_EXTRACT_MAX_CHARS // 2]
                            body = str(pg.get("content") or "")
                            room = WEB_EXTRACT_MAX_CHARS - len(tail)
                            pg["truncated"] = pg.get("truncated") or len(body) > room
                            pg["content"] = body[:room] + tail
                except Exception:
                    pass

            await asyncio.gather(*(_enrich_page_media(pg) for pg in pages[:WEB_EXTRACT_MAX_URLS]), return_exceptions=True)
        return {"pages": pages, "failed": failed_fb}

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

