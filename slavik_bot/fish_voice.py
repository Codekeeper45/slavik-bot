from __future__ import annotations

import logging
from typing import Any
import httpx

log = logging.getLogger("slavik.fish")


class FishVoiceCatalog:
    """Async Fish Audio voice discovery & selection (ported from Pocket_bitik)."""

    def __init__(self, api_key: str):
        self.api_key = api_key or ""

    async def search(self, query: str = "", language: str = "ru", limit: int = 8) -> list[dict[str, Any]]:
        if not self.api_key:
            return []
        params: dict[str, Any] = {
            "page_size": max(1, min(limit, 20)),
            "page_number": 1,
            "sort_by": "task_count",
        }
        if query.strip():
            params["title"] = query.strip()
        if language.strip():
            params["language"] = language.strip()
        async with httpx.AsyncClient(timeout=15.0) as hc:
            r = await hc.get(
                "https://api.fish.audio/model",
                headers={"Authorization": f"Bearer {self.api_key}"},
                params=params,
            )
            r.raise_for_status()
            items = r.json().get("items") or []
        out = []
        for it in items[:limit]:
            out.append({
                "voice_id": it.get("_id") or it.get("id") or "",
                "title": it.get("title") or "",
                "description": (it.get("description") or "")[:120],
                "languages": it.get("languages") or [],
                "likes": it.get("like_count") or 0,
                "uses": it.get("task_count") or 0,
            })
        return out
