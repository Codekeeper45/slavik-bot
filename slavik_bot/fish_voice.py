from __future__ import annotations

import logging
import re
import time
from typing import Any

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

    def __init__(self, api_key: str):
        self.api_key = (api_key or "").strip()
        self._cache: dict[tuple[str, str, int], tuple[float, list[dict[str, Any]]]] = {}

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
        async with httpx.AsyncClient(timeout=15.0) as hc:
            r = await hc.get(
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
        q_raw = (query or "").strip()
        if q_raw.lower() in ("все", "all", "список", "list", "топ", "top", "популярные"):
            q_raw = ""
        lang_clean = (language or "").strip().lower()
        if lang_clean in ("all", "any", "*"):
            lang_clean = ""
        lim = max(1, min(int(limit or 8), 20))
        cache_key = (q_raw.lower(), lang_clean, lim)
        now = time.monotonic()
        cached = self._cache.get(cache_key)
        if cached and (now - cached[0]) < 180.0:
            return list(cached[1])

        hits: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            primary = await self._fetch(q_raw, lang_clean, lim)
            for h in primary:
                if h["voice_id"] not in seen:
                    seen.add(h["voice_id"])
                    hits.append(h)
        except Exception as e:
            log.warning("Fish Audio search primary error (q=%r, lang=%r): %s", q_raw, lang_clean, e)

        # If a specific character/artist/voice query returned few Russian hits, automatically widen to global catalog!
        if q_raw and lang_clean and len(hits) < min(3, lim):
            try:
                wider = await self._fetch(q_raw, "", lim)
                for h in wider:
                    if h["voice_id"] not in seen:
                        seen.add(h["voice_id"])
                        hits.append(h)
            except Exception as e:
                log.debug("Fish Audio search global fallback error (q=%r): %s", q_raw, e)

        result = hits[:lim]
        self._cache[cache_key] = (now, result)
        return result
