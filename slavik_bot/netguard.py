"""
Shared outbound-HTTP guard (anti-SSRF) for tools.py, web_panel.py and art_pipeline.py.

Defence layers:
1. Static URL check: only http/https, no userinfo, no single-label / *.local / *.internal / *.ts.net
   hosts, literal IPs (incl. legacy forms like 2130706433, 0x7f.1, 127.1, ::ffff:127.0.0.1) must be global.
2. DNS check: EVERY resolved address must be public (blocks evil.com -> 127.0.0.1 / 100.64.0.0/10 tailnet).
3. IP pinning: the request is sent to the already-validated IP (Host header + TLS SNI keep the original
   hostname), which closes the DNS-rebinding TOCTOU window.
4. Redirects are followed manually and every hop is re-validated; body size is capped while streaming.
"""
from __future__ import annotations

import asyncio
import html
from html.parser import HTMLParser
import ipaddress
import re
import socket
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

DEFAULT_UA = "Mozilla/5.0 (compatible; SlavikAgent/2.1)"
ALLOWED_PORTS = {None, 80, 443, 8080, 8443}
BLOCKED_HOSTNAMES = {
    "localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback",
    "metadata", "metadata.google.internal", "host.docker.internal", "gateway.docker.internal",
}
BLOCKED_SUFFIXES = (
    ".localhost", ".local", ".internal", ".lan", ".home", ".home.arpa", ".corp", ".intranet",
    ".ts.net", ".tailscale.net", ".docker",
)
EXTRA_BLOCKED_NETS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12",
        "192.0.0.0/24", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4",
        "::/128", "::1/128", "fc00::/7", "fe80::/10", "ff00::/8",
    )
)


class SSRFError(ValueError):
    """Raised when a URL / resolved address points to a non-public destination."""


def _parse_ip_literal(host: str) -> Optional[ipaddress._BaseAddress]:
    h = (host or "").strip().strip("[]")
    if not h:
        return None
    try:
        return ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        pass
    # Legacy / shorthand IPv4 notations accepted by many resolvers: 2130706433, 0x7f000001, 127.1, 0177.0.0.1
    if re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)(?:\.(?:0x[0-9a-f]+|[0-9]+)){0,3}", h, flags=re.I):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(h))
        except OSError:
            return None
    return None


_NAT64_NET = ipaddress.ip_network("64:ff9b::/96")


def ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        for embedded in (ip.ipv4_mapped, ip.sixtofour, (ip.teredo or (None, None))[1]):
            if embedded is not None and not ip_is_public(embedded):
                return False
        if ip in _NAT64_NET:
            emb_v4 = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
            if not ip_is_public(emb_v4):
                return False
    if any(ip.version == n.version and ip in n for n in EXTRA_BLOCKED_NETS):
        return False
    return bool(ip.is_global) and not ip.is_multicast and not ip.is_reserved


def check_url_static(url: str) -> tuple[bool, str]:
    """Cheap synchronous validation (no DNS). Returns (ok, reason)."""
    raw = (url or "").strip()
    if not raw or any(c in raw for c in ("\r", "\n", "\t", " ", "\\")):
        return False, "некорректный URL"
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return False, "некорректный URL"
    if parts.scheme.lower() not in ("http", "https"):
        return False, "разрешены только http/https"
    if parts.username is not None or parts.password is not None:
        return False, "URL с логином/паролем запрещены"
    if port not in ALLOWED_PORTS:
        return False, f"порт {port} запрещён"
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        return False, "нет хоста"
    ip = _parse_ip_literal(host)
    if ip is not None:
        return (True, "") if ip_is_public(ip) else (False, "приватный/служебный IP")
    if host in BLOCKED_HOSTNAMES or host.endswith(BLOCKED_SUFFIXES) or "." not in host:
        return False, "внутренний хост"
    return True, ""


def is_ssrf_blocked(url: str) -> bool:
    return not check_url_static(url)[0]


async def resolve_public_ips(host: str, timeout: float = 6.0) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout=timeout
        )
    except (OSError, asyncio.TimeoutError) as e:
        raise SSRFError(f"DNS не резолвится: {host}") from e
    ips: list[str] = []
    for *_, sockaddr in infos:
        ip_s = str(sockaddr[0]).split("%", 1)[0]
        if ip_s not in ips:
            ips.append(ip_s)
    if not ips:
        raise SSRFError(f"DNS не вернул адресов: {host}")
    for ip_s in ips:
        if not ip_is_public(ipaddress.ip_address(ip_s)):
            raise SSRFError(f"{host} указывает на приватный адрес")
    # Prefer IPv4 (more universally routable from this host)
    return sorted(ips, key=lambda s: ":" in s)


async def assert_public_url(url: str) -> None:
    ok, reason = check_url_static(url)
    if not ok:
        raise SSRFError(f"URL заблокирован: {reason}")
    host = (urlsplit(url).hostname or "").rstrip(".")
    if _parse_ip_literal(host) is None:
        await resolve_public_ips(host)


@dataclass
class SafeResponse:
    url: str
    status_code: int
    headers: dict[str, str]
    content: bytes
    truncated: bool = False
    redirects: list[str] = field(default_factory=list)

    @property
    def content_type(self) -> str:
        return (self.headers.get("content-type") or "").split(";")[0].strip().lower()

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def raise_for_status(self) -> None:
        if not self.is_success:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code} для {self.url}",
                request=httpx.Request("GET", self.url),
                response=httpx.Response(self.status_code),
            )

    def text(self) -> str:
        cands: list[str] = []
        m = re.search(r"charset=([\w.-]+)", self.headers.get("content-type") or "", flags=re.I)
        if m:
            cands.append(m.group(1))
        m2 = re.search(rb"<meta[^>]+charset=[\"']?([\w.-]+)", self.content[:4096], flags=re.I)
        if m2:
            cands.append(m2.group(1).decode("ascii", "ignore"))
        cands += ["utf-8", "cp1251"]
        for enc in cands:
            try:
                return self.content.decode(enc)
            except (LookupError, UnicodeDecodeError):
                continue
        return self.content.decode("utf-8", errors="replace")


async def safe_get(
    url: str,
    *,
    max_bytes: int = 2_000_000,
    timeout: float = 18.0,
    max_redirects: int = 4,
    return_redirect: bool = False,
    headers: Optional[dict[str, str]] = None,
) -> SafeResponse:
    """SSRF-safe GET with DNS validation, IP pinning, manual redirect validation, overall deadline and strict body cap."""
    cur = (url or "").strip()
    hops: list[str] = []
    cap = max(1, int(max_bytes))
    async with asyncio.timeout(max(1.0, float(timeout))):
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(8.0, timeout)),
            follow_redirects=False,
            trust_env=False,
        ) as hc:
            for _ in range(max_redirects + 1):
                ok, reason = check_url_static(cur)
                if not ok:
                    raise SSRFError(f"URL заблокирован: {reason}")
                parts = urlsplit(cur)
                host = (parts.hostname or "").rstrip(".")
                lit = _parse_ip_literal(host)
                ip = str(lit) if lit is not None else (await resolve_public_ips(host))[0]
                netloc = f"[{ip}]" if ":" in ip else ip
                if parts.port:
                    netloc += f":{parts.port}"
                pinned = urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))
                # Default to identity encoding to prevent gzip decompression bombs blowing past max_bytes
                req_headers = {
                    "User-Agent": DEFAULT_UA,
                    "Accept": "*/*",
                    "Accept-Encoding": "identity",
                    **(headers or {}),
                    "Host": parts.netloc,
                }
                ext = {"sni_hostname": host} if parts.scheme.lower() == "https" and lit is None else {}
                async with hc.stream("GET", pinned, headers=req_headers, extensions=ext) as r:
                    if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                        if return_redirect:
                            return SafeResponse(
                                url=cur,
                                status_code=r.status_code,
                                headers={k.lower(): v for k, v in r.headers.items()},
                                content=b"",
                                truncated=False,
                                redirects=hops,
                            )
                        hops.append(cur)
                        cur = urljoin(cur, r.headers["location"])
                        continue
                    buf = bytearray()
                    truncated = False
                    async for chunk in r.aiter_bytes(chunk_size=16384):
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
                        status_code=r.status_code,
                        headers={k.lower(): v for k, v in r.headers.items()},
                        content=bytes(buf),
                        truncated=truncated,
                        redirects=hops,
                    )
    raise SSRFError("Слишком много редиректов")


class _LinearHTMLTextExtractor(HTMLParser):
    """O(N) non-backtracking HTML text extractor that skips script/style/svg/noscript/template blocks."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})

    def __init__(self, limit: int):
        super().__init__(convert_charrefs=True)
        self._limit = max(1, int(limit))
        self._skip_depth = 0
        self._parts: list[str] = []
        self._len = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in self._SKIP_TAGS:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or self._len >= self._limit + 256:
            return
        if data:
            self._parts.append(data)
            self._len += len(data)

    def get_text(self) -> str:
        txt = " ".join(self._parts)
        txt = re.sub(r"\s+", " ", txt).strip()
        return txt[: self._limit]


def html_to_text(raw: str, limit: int = 6000) -> str:
    if not raw:
        return ""
    # Cap raw input fed to parser so pathological 2 MB documents stay sub-millisecond
    src = raw[: max(limit * 40, 400_000)]
    parser = _LinearHTMLTextExtractor(limit=limit)
    try:
        parser.feed(src)
        parser.close()
        return parser.get_text()
    except Exception:
        return re.sub(r"\s+", " ", html.unescape(src))[:limit].strip()
