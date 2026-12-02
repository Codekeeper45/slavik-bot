from __future__ import annotations

from collections import OrderedDict
import logging
import re
import time
from typing import Any, Optional

import httpx

log = logging.getLogger("slavik.fish")

FISH_VOICE_ID_RE = re.compile(r"^[a-f0-9]{24,40}$", re.I)

DEFAULT_FISH_VOICE_ID = "6ada82e315e648b6a30a2e2210844cbf"  # Дерзкий Парень (RU)

# Verified live community voice IDs on Fish Audio (s2.1-pro-free)
CURATED_FISH_VOICES: list[dict[str, str]] = [
    {"id": "6ada82e315e648b6a30a2e2210844cbf", "label": "Дерзкий Парень (Славик дефолт · муж. живой)", "gender": "male"},
    {"id": "7312c38557eb4fb384e3874e8e9cea67", "label": "Мужской Профессиональный (аналитик/техлид)", "gender": "male"},
    {"id": "48ec28a45588422b977a86460c11977f", "label": "Энергичный Рассказчик (чилл/разговорный)", "gender": "male"},
    {"id": "09e4e5d928484aa2a6b14471cd0e29b1", "label": "Опытный Детектив (нуар)", "gender": "male"},
    {"id": "409e4846617747e7b35291d323670fa5", "label": "Диктор Радио Рекорд (радиоведущий)", "gender": "male"},
    {"id": "2a1036d645634680b3cc69aeeb60375b", "label": "Спокойный женский голос (RU)", "gender": "female"},
    {"id": "6dc11f3f67a543f6ad4537a4a347e224", "label": "Mita Miside (жен. RU/EN)", "gender": "female"},
    {"id": "c35aeeb5f9c145199fbffdbc2ef8ed95", "label": "Рената Литвинова (жен. выразительный)", "gender": "female"},
    {"id": "0a690dbeb3984a9f88cd39353880775f", "label": "Меллстрой (муж. энергичный)", "gender": "male"},
    {"id": "bc8eb8dcdc184763b0a769ee03275724", "label": "Жириновский (муж. экспрессивный)", "gender": "male"},
    {"id": "f7f78502700846d0b26a4188d2ffb0d8", "label": "Шаман (муж. вокал/рок)", "gender": "male"},
]

_CURATED_MAP: dict[str, str] = {v["id"]: v["label"] for v in CURATED_FISH_VOICES}


def is_fish_voice_id(voice: str) -> bool:
    return bool(FISH_VOICE_ID_RE.fullmatch((voice or "").strip()))


def fish_voice_label(voice_id: str) -> str:
    vid = (voice_id or "").strip()
    return _CURATED_MAP.get(vid, vid)


class FishVoiceCatalog:
    """Async Fish Audio voice discovery & selection (s2.1-pro-free)."""

    _MAX_CACHE = 256
    _TTL_SEC = 180.0

    def __init__(self, api_key: str):
        self.api_key = (api_key or "").strip()
        self._cache: OrderedDict[tuple[str, str, int], tuple[float, list[dict[str, Any]]]] = OrderedDict()
        self._http: Optional[httpx.AsyncClient] = None

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(timeout=15.0)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            try:
                await self._http.aclose()
            except Exception:
                pass
        self._http = None

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    async def _fetch(self, query: str, language: str, limit: int) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "page_size": max(1, min(limit, 20)),
            "page_number": 1,
            "sort_by": "task_count",
        }
        if query:
            params["title"] = query
        if language:
            params["language"] = language
        r = await self._client().get(
            "https://api.fish.audio/model",
            headers={"Authorization": f"Bearer {self.api_key}"},
            params=params,
        )
        r.raise_for_status()
        items = r.json().get("items") or []
        out: list[dict[str, Any]] = []
        for it in items[:limit]:
            vid = str(it.get("_id") or it.get("id") or "").strip()
            if not vid:
                continue
            out.append({
                "voice_id": vid,
                "title": str(it.get("title") or "").strip(),
                "description": str(it.get("description") or "").strip()[:140],
                "languages": it.get("languages") or [],
                "likes": int(it.get("like_count") or 0),
                "uses": int(it.get("task_count") or 0),
            })
        return out

    async def search(self, query: str = "", language: str = "ru", limit: int = 8) -> list[dict[str, Any]]:
        if not self.api_key:
            return []
        q_raw = (query or "").strip()[:120]
        if q_raw.lower() in ("все", "all", "список", "list", "топ", "top", "популярные"):
            q_raw = ""
        lang_clean = (language or "").strip().lower()
        if lang_clean in ("all", "any", "*"):
            lang_clean = ""
        lim = max(1, min(int(limit or 8), 20))
        cache_key = (q_raw.lower(), lang_clean, lim)
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached and (now - cached[0]) < self._TTL_SEC:
            self._cache.move_to_end(cache_key)
            return list(cached[1])

        hits: list[dict[str, Any]] = []
        seen: set[str] = set()
        had_error = False
        try:
            primary = await self._fetch(q_raw, lang_clean, lim)
            for h in primary:
                if h["voice_id"] not in seen:
                    seen.add(h["voice_id"])
                    hits.append(h)
        except Exception as e:
            had_error = True
            log.warning("Fish Audio search primary error (q=%r, lang=%r): %s", q_raw, lang_clean, e)

        # If a specific character/artist/voice query returned few language-filtered hits, widen to global catalog
        # and re-rank merged hits by popularity (with a mild preference for the requested language, never letting
        # a 5-use clone outrank a 50k-use voice!).
        if q_raw and lang_clean and len(hits) < min(3, lim):
            try:
                wider = await self._fetch(q_raw, "", lim)
                for h in wider:
                    if h["voice_id"] not in seen:
                        seen.add(h["voice_id"])
                        hits.append(h)
            except Exception as e:
                had_error = True
                log.debug("Fish Audio search global fallback error (q=%r): %s", q_raw, e)
            if len(hits) > 1:
                hits.sort(
                    key=lambda h: float(h.get("uses") or 0) * (1.5 if lang_clean in [str(x).lower() for x in (h.get("languages") or [])] else 1.0),
                    reverse=True,
                )

        result = hits[:lim]
        # NEVER poison the cache with an empty list caused by a transient network/API error!
        if result or not had_error:
            self._cache[cache_key] = (now, result)
            self._cache.move_to_end(cache_key)
            while len(self._cache) > self._MAX_CACHE:
                self._cache.popitem(last=False)
        return result
