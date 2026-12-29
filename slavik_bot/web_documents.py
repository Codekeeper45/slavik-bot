"""SSRF-guarded document retrieval and structural metadata. Parsing never fetches resources."""
from __future__ import annotations

import asyncio
import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit

from .netguard import SSRFError, check_url_static, html_to_text, safe_get
from .web_evidence import MediaCandidate, canonicalize_url

DIRECT_IMAGE = re.compile(r"\.(?:png|jpe?g|webp|gif|avif|bmp|svg)(?:$|[?#])", re.I)
_MEDIA_KEYS = {"img", "image", "images", "thumbnail", "poster", "thumbnailurl"}
_PUBLISHED = {"article:published_time", "og:published_time", "datepublished", "pubdate",
              "publishdate", "dc.date.issued", "date", "parsely-pub-date", "published_at"}
_MODIFIED = {"article:modified_time", "og:updated_time", "datemodified", "last-modified", "modified_at"}


def _absolute(base, value):
    if not isinstance(value, str) or not value.strip() or value.startswith("#"):
        return ""
    try:
        url = urljoin(base, value.strip())
        return url if check_url_static(url)[0] else ""
    except ValueError:
        return ""


def _dimension(value):
    match = re.match(r"^\d{1,8}\b", str(value))
    return int(match[0]) if match else 0


def _srcset(value):
    # Commas inside a URL are legal (e.g. CDN transformations). Parse whitespace-delimited
    # URL tokens first, then consume the descriptor through the next separator.
    pos = 0
    while pos < len(value):
        if value[pos].isspace() or value[pos] == ",":
            pos += 1
            continue
        start = pos
        while pos < len(value) and not value[pos].isspace():
            pos += 1
        url = value[start:pos]
        if url.endswith(","):
            yield url.rstrip(","), ""
            continue
        end = value.find(",", pos)
        if end < 0:
            end = len(value)
        yield url, value[pos:end].strip()
        pos = end + 1


def _resolution(pair):
    descriptor = pair[1].rstrip("wx")
    return float(descriptor) if re.fullmatch(r"\d+(?:\.\d+)?", descriptor) else 0


class _Document(HTMLParser):
    def __init__(self, url):
        super().__init__(convert_charrefs=True)
        self.url = self.base = url
        self.media = {}
        self.metadata = {}
        self.tables = []
        self.table = self.row = self.cell = None
        self.ld = self.picture = self.anchor = self.og = None
        self.time_text = None
        self.title = []
        self.in_title = False
        self.wiki_api = ""

    def add_media(self, raw, via, *, alt="", width=0, height=0, variants=()):
        url = _absolute(self.base, raw)
        if not url:
            return None
        key = canonicalize_url(url)
        if key not in self.media:
            self.media[key] = MediaCandidate(url=url, source_url=self.url, provider="pages",
                                             detected_via=via, variants=[], verification="uninspected")
        item = self.media[key]
        if alt:
            item.setdefault("alt", str(alt)[:260])
        if _dimension(width) and _dimension(height):
            item.update(width=_dimension(width), height=_dimension(height))
        for src, descriptor in variants:
            variant = _absolute(self.base, src)
            if variant:
                item["variants"].append({"url": variant, "descriptor": descriptor})
        return item

    def record(self, name, value, source):
        if isinstance(value, str) and value.strip():
            self.metadata.setdefault(source, {}).setdefault(name, value.strip()[:160])

    def structured(self, data, source):
        stack = [(data, "")]
        while stack:
            node, field = stack.pop()
            if isinstance(node, list):
                stack.extend((v, field) for v in reversed(node))
                continue
            if isinstance(node, str) and field in _MEDIA_KEYS:
                self.add_media(node, source + "." + field)
            if not isinstance(node, dict):
                continue
            fields = {k.lower(): v for k, v in node.items()}
            types = fields.get("@type", "")
            if not isinstance(types, list):
                types = [types]
            image = any(str(t).split("/")[-1].lower() == "imageobject" for t in types)
            if image or field in _MEDIA_KEYS:
                for name in ("contenturl", "url", "src"):
                    self.add_media(fields.get(name), source + "." + ("ImageObject" if image else field),
                                   alt=fields.get("caption") or fields.get("name"), width=fields.get("width"),
                                   height=fields.get("height"))
            elif isinstance(fields.get("contenturl"), str) and DIRECT_IMAGE.search(fields["contenturl"]):
                self.add_media(fields["contenturl"], source + ".contentUrl")
            for key in ("datepublished", "published_at", "uploaddate", "datecreated"):
                self.record("published_at", fields.get(key), source)
            self.record("modified_at", fields.get("datemodified") or fields.get("modified_at"), source)
            author = fields.get("author")
            if isinstance(author, list) and author:
                author = author[0]
            self.record("author", author.get("name") if isinstance(author, dict) else author, source)
            stack.extend((v, k) for k, v in reversed(fields.items()) if isinstance(v, (dict, list)) or k in _MEDIA_KEYS)

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "").strip() for k, v in attrs}
        if tag == "base":
            self.base = _absolute(self.url, a.get("href")) or self.base
        elif tag == "link" and "application/rsd+xml" in a.get("type", "").lower():
            api = _absolute(self.base, a.get("href"))
            if api and urlsplit(api).netloc == urlsplit(self.url).netloc and urlsplit(api).path.endswith("/api.php"):
                self.wiki_api = api.split("?")[0]
        elif tag == "title":
            self.in_title = True
        elif tag == "script" and "ld+json" in a.get("type", "").lower():
            self.ld = []
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or a.get("itemprop") or "").lower()
            value = a.get("content", "")
            if key in _PUBLISHED:
                self.record("published_at", value, "meta")
            elif key in _MODIFIED:
                self.record("modified_at", value, "meta")
            elif key in ("author", "article:author", "dc.creator"):
                self.record("author", value, "meta")
            elif key in ("og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src"):
                self.og = self.add_media(value, key)
            elif self.og and key in ("og:image:width", "og:image:height", "og:image:alt", "twitter:image:alt"):
                name = key.split(":")[-1]
                self.og[name] = value[:260] if name == "alt" else _dimension(value)
        elif tag == "time":
            key = "modified_at" if a.get("itemprop", "").lower() in _MODIFIED else "published_at"
            self.record(key, a.get("datetime"), "time_tag")
            if not a.get("datetime"):
                self.time_key = key
                self.time_text = []
        elif tag == "table":
            self.table = {"headers": [], "rows": []}
            self.tables.append(self.table)
        elif tag == "tr" and self.table is not None:
            self.row = []
            self.has_header = False
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
            self.has_header |= tag == "th"
        elif tag == "a":
            href = a.get("href", "")
            self.anchor = href if DIRECT_IMAGE.search(href) else None
            if self.anchor:
                self.add_media(href, "a", alt=a.get("title"))
        elif tag == "picture":
            self.picture = []
        elif tag == "source" and self.picture is not None:
            self.picture.extend(_srcset(a.get("srcset") or a.get("data-srcset") or ""))
            if a.get("src"):
                self.picture.append((a["src"], ""))
        elif tag == "img":
            variants = list(self.picture or [])
            variants.extend(_srcset(a.get("srcset") or a.get("data-srcset") or ""))
            variants.extend((a[k], "") for k in ("data-original", "data-lazy-src", "data-src", "src") if a.get(k))
            variants = [(u, d) for u, d in variants if _absolute(self.base, u)]
            in_picture = self.picture is not None
            if in_picture:
                self.picture = []
            best = self.anchor or max(variants, key=_resolution, default=("", ""))[0]
            self.add_media(best, "picture" if in_picture else "img",
                           alt=" | ".join(a[k] for k in ("alt", "title") if a.get(k)),
                           width=0 if self.anchor else a.get("width"), height=a.get("height"), variants=variants)

    def handle_data(self, data):
        if self.time_text is not None:
            self.time_text.append(data)
        if self.ld is not None:
            self.ld.append(data)
        elif self.in_title:
            self.title.append(data)
        elif self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self.ld is not None:
            try:
                self.structured(json.loads("".join(self.ld)), "json_ld")
            except (ValueError, RecursionError):
                pass
            self.ld = None
        elif tag == "time" and self.time_text is not None:
            self.record(self.time_key, "".join(self.time_text), "time_tag")
            self.time_text = None
        elif tag == "title":
            self.in_title = False
        elif tag == "a":
            self.anchor = None
        elif tag == "picture":
            if self.picture:
                self.add_media(max(self.picture, key=_resolution)[0], "picture", variants=self.picture)
            self.picture = None
        elif tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append(" ".join(" ".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.table is not None and self.row:
            if self.has_header and not self.table["rows"] and not self.table["headers"]:
                self.table["headers"] = self.row
            else:
                self.table["rows"].append(self.row)
            self.row = None
        elif tag == "table":
            self.table = self.row = self.cell = None

    def result(self, text):
        doc = dict(url=self.url, final_url=self.url, title="".join(self.title).strip(), text=text,
                   content_kind="document_text", tables=self.tables, images=list(self.media.values()),
                   published_at=None, modified_at=None, date_source=None, author=None, wiki_api=self.wiki_api)
        for source in ("json_ld", "json", "meta", "time_tag"):
            for name, value in self.metadata.get(source, {}).items():
                if not doc[name]:
                    doc[name] = value
                    if name == "published_at":
                        doc["date_source"] = source
                    elif name == "modified_at":
                        doc["modified_source"] = source
        if not doc["date_source"] and doc.get("modified_source"):
            doc["date_source"] = doc["modified_source"] + "_modified"
        doc["date_observations"] = self.metadata
        return doc


def parse_html_document(raw_html: str, base_url: str = "") -> dict[str, Any]:
    parser = _Document(base_url)
    parser.feed(raw_html)
    parser.close()
    return parser.result(html_to_text(raw_html, limit=max(1, len(raw_html) * 2)))


def parse_json_document(data, base_url: str = "") -> dict[str, Any]:
    raw = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    if isinstance(data, str):
        data = json.loads(data)
    parser = _Document(base_url)
    parser.structured(data, "json")
    if isinstance(data, dict):
        parser.title.append(str(data.get("title") or ""))
    return parser.result(raw)


_TRACKING_BEACON_RE = re.compile(
    r"(?:^https?://(?:mc\.yandex\.ru/watch/|www\.google-analytics\.com/|analytics\.|pixel\.|stats\.|"
    r"top-fwz1\.mail\.ru/counter|counter\.yadro\.ru/|sb\.scorecardresearch\.com/)|"
    r"/(?:1x1|pixel|spacer|blank)\.(?:gif|png)(?:$|[?#]))",
    re.I,
)


def extract_media_candidates(document: dict, *, allow_nsfw=False, limit=None) -> list[MediaCandidate]:
    from .llm import is_hard_banned_web_query_or_url, is_unsafe_web_query_or_url
    blocked = is_hard_banned_web_query_or_url if allow_nsfw else is_unsafe_web_query_or_url
    out = []
    for item in document.get("images") or []:
        u = str(item.get("url") or "")
        path_low = urlsplit(u).path.lower()
        if ((0 < item.get("width", 0) < 48 or 0 < item.get("height", 0) < 48)
                or path_low.endswith(("/favicon.ico", ".svg"))
                or _TRACKING_BEACON_RE.search(u)):
            continue
        if blocked(f"{u} {item.get('alt', '')}")[0]:
            continue
        variants = [v for v in item.get("variants", []) if not blocked(v["url"])[0]]
        out.append(dict(item, index=len(out) + 1, variants=variants))
        if limit and len(out) >= limit:
            break
    return out


def _parse_response(response, url):
    final = str(getattr(response, "url", "") or url)
    ct = (response.content_type or "").lower().split(";")[0]
    if ct == "application/pdf":
        from .link_digest import _extract_pdf_text_sync
        text, pages = _extract_pdf_text_sync(response.content)
        doc = _Document(final).result(text)
        doc.update(content_kind="pdf", page_count=pages)
    elif ct and not (ct.startswith("text/") or "json" in ct or "xml" in ct or "javascript" in ct):
        doc = _Document(final).result("")
        doc.update(content_kind="binary", size_bytes=len(response.content))
        if ct.startswith("image/"):
            doc["images"] = [MediaCandidate(url=final, source_url=url, provider="pages",
                                            detected_via="content_type", mime=ct)]
    else:
        raw = response.text().strip()
        if "json" in ct or raw.startswith(("{", "[")):
            try:
                doc = parse_json_document(raw, final)
            except (ValueError, RecursionError):
                doc = _Document(final).result(raw)
        elif ct == "text/plain":
            doc = _Document(final).result(raw)
        else:
            doc = parse_html_document(raw, final)
    doc.update(url=url, provider="direct_http", content_type=ct, truncated=bool(getattr(response, "truncated", False)))
    return doc


def cached_document(ctx, url):
    return getattr(ctx, "_turn_web_doc_cache", {}).get(url.split("#")[0])


async def fetch_document(url: str, *, ctx=None, timeout: float = 18.0, getter=None) -> dict[str, Any]:
    """Share successful reads and in-flight requests in this turn only, preserving exact request URLs."""
    url = url.strip().split("#")[0]
    valid, reason = check_url_static(url)
    if not valid:
        raise SSRFError(reason)
    if ctx is None:
        cache, locks = {}, {}
    else:
        if not hasattr(ctx, "_turn_web_doc_cache"):
            ctx._turn_web_doc_cache = {}
        if not hasattr(ctx, "_turn_web_doc_locks"):
            ctx._turn_web_doc_locks = {}
        cache, locks = ctx._turn_web_doc_cache, ctx._turn_web_doc_locks
    async with asyncio.timeout(timeout):
        async with locks.setdefault(url, asyncio.Lock()):
            if url not in cache:
                response = await (getter or safe_get)(url, max_bytes=2_000_000, timeout=timeout)
                response.raise_for_status()
                doc = await asyncio.to_thread(_parse_response, response, url)
                cache[url] = doc
                cache.setdefault(doc["final_url"], dict(doc, url=doc["final_url"]))
            return cache[url]


def evidence(doc, limit):
    """Bound the text and table previews independently, without cutting cells in half."""
    result = {k: doc[k] for k in ("url", "final_url", "provider", "title", "published_at", "modified_at",
                                  "date_source", "modified_source", "author", "content_kind", "date_observations")
              if k in doc}
    text = doc.get("text", "")
    result.update(text=text[:limit], tables=[], truncated=bool(doc.get("truncated") or len(text) > limit))
    if len(text) > limit or doc.get("next_offset"):
        result["next_offset"] = min(len(text), limit)
    room = limit
    for table in doc.get("tables", []):
        room -= len(json.dumps(table["headers"], ensure_ascii=False))
        if room < 0:
            result["truncated"] = True
            break
        preview = dict(headers=table["headers"], rows=[])
        result["tables"].append(preview)
        for row in table["rows"]:
            room -= len(json.dumps(row, ensure_ascii=False))
            if room < 0:
                result["truncated"] = True
                break
            preview["rows"].append(row)
    return result
