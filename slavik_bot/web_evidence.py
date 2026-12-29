"""Search observations, URL identities and scope shared by text and media providers."""
from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass
from typing import Any, Iterable, TypedDict
from urllib.parse import unquote, urlsplit, urlunsplit


class SearchHit(TypedDict, total=False):
    url: str
    title: str
    provider: str
    provider_rank: int
    providers: list[str]
    provider_ranks: dict[str, int]
    discovery: str
    observations: list[dict[str, Any]]
    snippet: str
    snippet_kind: str
    published_at: str | None
    modified_at: str | None
    date_source: str | None
    score: float


class MediaCandidate(TypedDict, total=False):
    url: str
    source_url: str
    thumbnail_url: str
    provider: str
    detected_via: str
    variants: list[dict[str, str]]
    width: int
    height: int
    mime: str
    alt: str
    match_kind: str
    similarity: float
    verification: str


class ProviderResult(TypedDict, total=False):
    provider: str
    status: str
    elapsed_ms: int
    requested_filters: dict[str, Any]
    applied_filters: dict[str, Any]
    results: list[SearchHit]
    images: list[MediaCandidate]
    errors: list[str]
    retry_after: str


_TRACKING = {"fbclid", "gclid", "yclid", "dclid", "msclkid", "mc_cid", "mc_eid",
             "igshid", "spm", "_hsenc", "_hsmi", "ref_src", "ref_url"}
_SITE = re.compile(r"(?<![\w-])site:([^\s()]+)", re.I)


def canonicalize_url(url: str) -> str:
    """Comparison key only. Never decode, re-encode or reorder CDN query values."""
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower().rstrip(".").removeprefix("www.")
        if (not host or parts.scheme not in ("http", "https") or parts.username is not None
                or any(c in parts.netloc for c in (" ", "\\"))):
            return ""
        if ":" in host:
            host = f"[{host}]"
        if parts.port and parts.port != (443 if parts.scheme == "https" else 80):
            host += f":{parts.port}"
        fields = []
        for field in parts.query.split("&"):
            name = field.partition("=")[0].lower()
            if not name.startswith("utm_") and name not in _TRACKING:
                fields.append(field)
        return urlunsplit((parts.scheme, host, parts.path.rstrip("/") or "/", "&".join(fields), ""))
    except ValueError:
        return ""


def clean_domains(values) -> list[str]:
    if isinstance(values, str):
        values = values.split(",")
    return list(dict.fromkeys(
        re.sub(r"^https?://", "", str(d).strip().lower()).split("/")[0].strip(".")
        for d in values or () if str(d).strip()
    ))


def _matches(host: str, domain: str) -> bool:
    return bool(domain) and (host == domain or host.endswith("." + domain))


def _path_matches(path: str, prefix: str) -> bool:
    path = posixpath.normpath(unquote(path or "/").replace("\\", "/"))
    prefix = unquote(prefix)
    if prefix.endswith("@"):
        return path.startswith(prefix)
    if prefix.endswith("/"):
        return path == prefix.rstrip("/") or path.startswith(prefix)
    return path == prefix or path.startswith(prefix + "/")


def site_constraints(query: str) -> list[tuple[str, str]]:
    pairs = []
    for match in _SITE.finditer(query or ""):
        host, _, path = match[1].rstrip(".,;:").partition("/")
        pairs.append((host.lower().strip("."), "/" + path if path else ""))
    return pairs


def without_sites(query: str) -> str:
    cleaned = _SITE.sub("", query)
    if cleaned == query:
        return query.strip()
    return " ".join(re.sub(r"\(\s*(?:OR\s*)*\)", "", cleaned).split())


def extract_site_constraints(query: str) -> tuple[str, list[str], list[str]]:
    pairs = site_constraints(query)
    normalized = _SITE.sub(lambda m: "site:" + m[1].split("/")[0], query).strip()
    return normalized, list(dict.fromkeys(h for h, _ in pairs)), list(dict.fromkeys(p for _, p in pairs if p))


@dataclass(frozen=True)
class DomainScope:
    """Intersect explicit constraints. Match each site path only on its own host."""
    include: tuple[str, ...]
    exclude: tuple[str, ...]
    sites: tuple[tuple[str, str], ...]
    platform: tuple[str, ...]

    @classmethod
    def build(cls, query="", include_domains=None, exclude_domains=None, platform_domains=None):
        return cls(tuple(clean_domains(include_domains)), tuple(clean_domains(exclude_domains)),
                   tuple(site_constraints(query)), tuple(clean_domains(platform_domains)))

    def allows(self, url: str, source_url: str = "") -> bool:
        # A page can embed an off-site CDN. Exclusions veto either endpoint.
        if not canonicalize_url(url):
            return False
        matched = False
        for candidate in (url, source_url):
            if not candidate or not canonicalize_url(candidate):
                continue
            parsed = urlsplit(candidate)
            host = parsed.hostname.lower().rstrip(".")
            if any(_matches(host, d) for d in self.exclude):
                return False
            if any(group and not any(_matches(host, d) for d in group)
                   for group in (self.include, self.platform)):
                continue
            if not self.sites or any(_matches(host, h) and (not p or _path_matches(parsed.path, p))
                                     for h, p in self.sites):
                matched = True
        return matched


def annotate_provider_rows(rows, provider: str) -> list[SearchHit]:
    out = []
    for rank, raw in enumerate(rows, 1):
        if not isinstance(raw, dict) or not canonicalize_url(raw.get("url")):
            continue
        row = dict(raw)
        name = row.get("provider") or provider
        pos = int(row.get("provider_rank") or rank)
        discovery = row.get("discovery") or "search_index"
        content = str(row.get("content") or row.get("snippet") or "").strip()
        kind = row.get("snippet_kind") or row.get("content_kind") or ("search_snippet" if content else "url_only")
        pub = row.get("published_date") or row.get("published_at") or ""
        row.update(provider=name, provider_rank=pos, discovery=discovery, content=content,
                   snippet=content, snippet_kind=kind, content_kind=kind, published_date=pub,
                   published_at=pub or None, date_source=row.get("date_source") or ("provider_metadata" if pub else None))
        if discovery == "generated_text":
            row.update(providers=[], provider_ranks={}, score=0.0)
        else:
            row.setdefault("providers", [name])
            row.setdefault("provider_ranks", {name: pos})
        out.append(row)
    return out


def rrf_fuse_batches(provider_batches: Iterable[tuple[str, list[SearchHit]]], *,
                     limit: int = 10, k: int = 60) -> list[SearchHit]:
    """One vote per index at its best original rank. Generated mentions never vote."""
    groups = {}
    for provider, batch in provider_batches:
        for row in annotate_provider_rows(batch, provider):
            groups.setdefault(canonicalize_url(row["url"]), []).append(row)
    fused = []
    for observations in groups.values():
        real = [r for r in observations if r["discovery"] != "generated_text"]
        ranks = {}
        for row in real:
            for name, rank in row["provider_ranks"].items():
                ranks[name] = min(rank, ranks.get(name, rank))
        candidates = real or observations
        hit = dict(min(candidates, key=lambda r: r["provider_rank"]))
        snippet = max(candidates, key=lambda r: (r["snippet_kind"] == "search_snippet", len(r["content"])))
        for field in ("content", "snippet", "content_kind", "snippet_kind"):
            hit[field] = snippet[field]
        hit["snippet_provider"] = snippet["provider"]
        for row in real:
            if row["published_at"] and not hit["published_at"]:
                for field in ("published_at", "published_date", "date_source"):
                    hit[field] = row[field]
        hit.update(providers=list(ranks), provider_ranks=ranks,
                   score=sum(1 / (k + rank) for rank in ranks.values()),
                   observations=[{key: value for key, value in r.items()
                                  if key in ("provider", "provider_rank", "url", "discovery", "snippet_kind",
                                             "snippet", "published_at", "date_source", "chunk_index")}
                                 for r in observations])
        fused.append(hit)
    return sorted(fused, key=lambda r: (-r["score"], r["provider_rank"]))[:limit]
