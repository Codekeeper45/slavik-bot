"""Shared dependency container & security guards for Admin Panel 2.0 (/api/v2)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request


@dataclass
class PanelContext:
    settings: Any
    db: Any
    llm: Any
    bot: Any
    memory_engine: Any = None
    ref_engine: Any = None


def verify_same_origin(request: Request) -> None:
    """Fail-closed CSRF Origin/Referer defense on mutating cookie-authenticated /api/* and /api/v2/* requests."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    # Bearer token clients are not vulnerable to ambient browser cookie CSRF
    auth_hdr = request.headers.get("authorization", "")
    if auth_hdr.lower().startswith("bearer "):
        return
    has_cookie = bool(request.cookies.get("slavik_session") or request.cookies.get("slavik_token"))
    origin = (request.headers.get("origin") or "").strip()
    referer = (request.headers.get("referer") or "").strip()
    if origin.lower() == "null":
        raise HTTPException(status_code=403, detail="Cross-origin mutation blocked (null origin)")
    check_url = origin or referer
    if not check_url:
        if has_cookie:
            raise HTTPException(status_code=403, detail="Missing Origin/Referer on cookie-authenticated mutation")
        return
    req_host = (request.headers.get("host") or "").strip().lower()
    orig_host = (urlparse(check_url).netloc or "").strip().lower()
    if not orig_host or (req_host and orig_host != req_host):
        raise HTTPException(status_code=403, detail="Cross-origin mutation blocked")
