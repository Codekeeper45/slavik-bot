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

# Verified live community voice IDs on Fish Audio (s3-pro-free)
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

# Verified live TosterScript Neuroshow / NeuroMafia character voices on Fish Audio (s3-pro-free)
TOSTERSCRIPT_FISH_VOICES: list[dict[str, Any]] = [
    {"id": "cf428781dfe648caa57a94f169def3aa", "name": "Тостер", "label": "Тостер / ТостерСкрипт (ведущий шоу)", "gender": "male", "aliases": ("тостер", "тостерскрипт", "toster", "tosterscript", "ведущий")},
    {"id": "4fb5f2e30afa4cc68190ee197e7cacb7", "name": "Гемини", "label": "Гемини (TosterScript нейрошоу)", "gender": "male", "aliases": ("гемини", "джемини", "gemini")},
    {"id": "2debab36c7a64d47aa84cfa0b41175fa", "name": "Гемма", "label": "Гемма (TosterScript нейрошоу · жен.)", "gender": "female", "aliases": ("гемма", "джемма", "gemma")},
    {"id": "f05ab4c6602847099f9e9ac7c0f8f39a", "name": "Клод", "label": "Клод / Клод Опус (TosterScript нейрошоу)", "gender": "male", "aliases": ("клод", "клод опус", "опус", "claude", "opus")},
    {"id": "50155dc6202c49d3ac24f9bbfcc0d606", "name": "Дипсик", "label": "Дипсик (TosterScript нейрошоу)", "gender": "male", "aliases": ("дипсик", "deepseek")},
    {"id": "10810b8cb83940b7be9a7d6aadafb757", "name": "Мистраль", "label": "Мистраль (TosterScript нейрошоу)", "gender": "male", "aliases": ("мистраль", "мистрал", "mistral")},
    {"id": "42414b5c218f47cd8841acc90af06e6c", "name": "ЧатГПТ", "label": "ЧатГПТ (TosterScript нейрошоу)", "gender": "male", "aliases": ("чатгпт", "гпт", "chatgpt", "gpt")},
    {"id": "00a32183c85b432587633175a128738a", "name": "Грок", "label": "Грок (TosterScript нейрошоу)", "gender": "male", "aliases": ("грок", "grok")},
    {"id": "b7330a477bb442c49aba0ca76e940baf", "name": "Кодекс", "label": "Кодекс (TosterScript нейрошоу)", "gender": "male", "aliases": ("кодекс", "codex")},
    {"id": "bdcbe9a1c4f747ccb66e046c49497f0e", "name": "Чат Твича", "label": "Чат Твича (TosterScript нейрошоу)", "gender": "male", "aliases": ("чат твича", "твич", "twitch")},
    {"id": "cc34269744f14dd5acaf03ba2f243e0f", "name": "ГигаЧат", "label": "ГигаЧат (TosterScript нейрошоу)", "gender": "male", "aliases": ("гигачат", "gigachat")},
    {"id": "7c87ecb22572428e8c25f6e46d6986a1", "name": "Перплексити", "label": "Перплексити (TosterScript нейрошоу)", "gender": "male", "aliases": ("перплексити", "perplexity")},
    {"id": "4b7bf896169e4da8b29d8dc7535d10b3", "name": "ЯндексГПТ", "label": "ЯндексГПТ (TosterScript нейрошоу)", "gender": "male", "aliases": ("яндексгпт", "yandexgpt")},
    {"id": "960866789d0d45d4816ae509262836ab", "name": "Минимакс", "label": "Минимакс (TosterScript нейрошоу)", "gender": "male", "aliases": ("минимакс", "minimax")},
    {"id": "1b8230d39edb4342a719f0f68742adf7", "name": "Алиса", "label": "Алиса (TosterScript нейрошоу · жен.)", "gender": "female", "aliases": ("алиса", "alice")},
    {"id": "86938edde9ca44a78f094f164d775ed5", "name": "Зая", "label": "Зая (TosterScript нейрошоу · жен.)", "gender": "female", "aliases": ("зая", "зея", "зэя", "zaya")},
    {"id": "862edfcbe0454fcf9e232b1fc7f1608e", "name": "Мимо", "label": "Мимо (TosterScript нейрошоу)", "gender": "male", "aliases": ("мимо", "mimo")},
    {"id": "d26f44dcc7f4487a891ec636e2f1126f", "name": "Девстраль", "label": "Девстраль (TosterScript нейрошоу · жен.)", "gender": "female", "aliases": ("девстраль", "devstral")},
    {"id": "056b39e82e8c45849aaa07931925bc85", "name": "Хайку", "label": "Хайку (TosterScript нейрошоу)", "gender": "male", "aliases": ("хайку", "хаику", "haiku")},
    {"id": "9baf15484dbd4d369d36f190fd4f0863", "name": "Фэйбл", "label": "Фэйбл (TosterScript нейрошоу)", "gender": "male", "aliases": ("фэйбл", "фейбл", "fable")},
]

_CURATED_MAP: dict[str, str] = {
    **{v["id"]: v["label"] for v in CURATED_FISH_VOICES},
    **{v["id"]: v["label"] for v in TOSTERSCRIPT_FISH_VOICES},
}
_CHARACTER_ALIAS_MAP: dict[str, str] = {
    alias: v["id"]
    for v in TOSTERSCRIPT_FISH_VOICES
    for alias in v["aliases"]
}

# TosterScript Neuroshow characters that do NOT have a genuine voice uploaded on Fish Audio yet:
# never silently dub them with a random catalog stranger (08.12 #4708: 'Кими' -> male voice, 'Квен' -> Влад А4).
UNVOICED_TOSTER_CHARACTERS: frozenset[str] = frozenset({
    "кими", "kimi", "квен", "квэн", "qwen", "флэш", "флеш", "flash",
    "пикстраль", "pixtral", "солар", "solar", "астра", "astra", "тостергпт", "tostergpt",
    "анон", "маска", "долк", "инимег", "корг", "невк", "глэм",
})


def is_unvoiced_toster_character(name: str) -> bool:
    """True when `name` refers to a known TosterScript show character with no verified Fish Audio voice."""
    raw = (name or "").strip()
    if not raw or FISH_VOICE_ID_RE.fullmatch(raw) or resolve_fish_character_voice(raw):
        return False
    norm = re.sub(r"[^a-zа-яё0-9]+", " ", raw.lower().replace("ё", "е")).strip()
    toks = norm.split()
    return bool(norm in UNVOICED_TOSTER_CHARACTERS or (len(toks) <= 2 and any(t in UNVOICED_TOSTER_CHARACTERS for t in toks)))


def resolve_fish_character_voice(name_or_id: str) -> str:
    """Resolve a TosterScript Neuroshow character name/alias (e.g. 'Гемини', 'Гемма', 'Клод', 'Тостер')
    to its verified Fish Audio hex voice_id; returns raw Fish hex IDs unchanged or '' if unknown."""
    raw = (name_or_id or "").strip()
    if not raw:
        return ""
    if FISH_VOICE_ID_RE.fullmatch(raw):
        return raw
    norm = re.sub(r"\s+", " ", raw.lower().replace("ё", "е")).strip()
    if norm in _CHARACTER_ALIAS_MAP:
        return _CHARACTER_ALIAS_MAP[norm]
    # Prefix/word containment for phrases like "голос геммы" / "гемини тостер" / "клод опус"
    for alias, vid in sorted(_CHARACTER_ALIAS_MAP.items(), key=lambda kv: -len(kv[0])):
        stem = alias[:-1] if len(alias) >= 5 else alias
        if re.search(rf"(?<![a-zа-яё0-9]){re.escape(stem)}[a-zа-яё0-9]{{0,3}}(?![a-zа-яё0-9])", norm):
            return vid
    return ""


def local_fish_voice(value: str) -> str:
    """Catalog labels (with or without the descriptive suffix), cast aliases and IDs."""
    name = value.strip().casefold()
    for entry in CURATED_FISH_VOICES:
        label = entry["label"].casefold()
        if name in (label, label.partition(" (")[0]):
            return entry["id"]
    return resolve_fish_character_voice(value)


async def lookup_fish_voice(value, catalog):
    voice = local_fish_voice(value)
    if voice or not value or is_unvoiced_toster_character(value):
        return voice
    if not getattr(catalog, "available", False):
        return ""
    for language in ("ru", ""):
        hits = await catalog.search(query=value, language=language, limit=3)
        if hits:
            return hits[0]["voice_id"]
    return ""


async def resolve_dialogue(speakers, *, fish, fish_available, gemini_available):
    """Validate the complete cast before accepting background work or calling a renderer."""
    from .gemini_tts import is_gemini_voice, resolve_gemini_voice

    cast, unresolved, providers = [], [], set()
    names = set()
    for i, item in enumerate(speakers):
        sp = item if isinstance(item, dict) else {}
        name = str(sp.get("name") or "").strip()
        value = str(sp.get("voice") or sp.get("voice_id") or name).strip()
        if not name or name.lower() in names:
            unresolved.append(name or f"#{i + 1}")
            continue
        names.add(name.lower())
        if is_gemini_voice(value):
            provider = "gemini"
            voice = resolve_gemini_voice(value)["name"] if gemini_available else ""
        else:
            provider = "fish"
            voice = await lookup_fish_voice(value, fish) if fish_available else ""
        if not voice:
            unresolved.append(name)
            continue
        providers.add(provider)
        cast.append(dict(name=name, voice=voice))
    if unresolved or len(providers) != 1 or ("gemini" in providers and len(cast) != 2):
        return dict(ok=False, error="unresolved_speakers" if unresolved else "unsupported_speaker_mix",
                    unresolved_speakers=unresolved, resolved_speakers=[sp["name"] for sp in cast],
                    max_gemini_speakers=2)
    return dict(ok=True, provider=providers.pop(), speakers=cast)


FISH_DIALOGUE_LIMIT = 14


def fish_segments(text, voices):
    segments = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        label, sep, speech = line.partition(":")
        if sep and label.strip().lower() in voices:
            segments.append((voices[label.strip().lower()], speech.strip()))
        elif sep:
            raise ValueError("unknown_speaker_label")
        elif segments:
            voice, previous = segments[-1]
            segments[-1] = (voice, f"{previous} {line}")
        else:
            raise ValueError("missing_speaker_label")
    if not segments or any(not speech for _, speech in segments):
        raise ValueError("empty_speaker_line")
    return segments


def search_toster_cast_voices(query: str = "") -> list[dict[str, Any]]:
    """Return verified TosterScript Neuroshow Fish Audio voices matching `query` (or full cast if empty/fandom)."""
    q = re.sub(r"\s+", " ", (query or "").lower().replace("ё", "е")).strip()
    fandom_all = not q or any(k in q for k in ("тостер", "toster", "нейрошоу", "нейромафи", "мафия", "фандом", "все", "каст", "cast"))
    out: list[dict[str, Any]] = []
    for v in TOSTERSCRIPT_FISH_VOICES:
        if fandom_all or any(al in q or q in al for al in v["aliases"]) or q in v["name"].lower() or q in v["label"].lower():
            out.append({
                "voice_id": v["id"],
                "title": v["label"],
                "character": v["name"],
                "description": f"Верифицированный голос персонажа нейрошоу ТостерСкрипт ({v['gender']})",
                "languages": ["ru"],
                "likes": 999,
                "uses": 10000,
                "fandom": "tosterscript",
            })
    return out


def is_fish_voice_id(voice: str) -> bool:
    return bool(FISH_VOICE_ID_RE.fullmatch((voice or "").strip()))


def fish_voice_label(voice_id: str) -> str:
    vid = (voice_id or "").strip()
    return _CURATED_MAP.get(vid, vid)


class FishVoiceCatalog:
    """Async Fish Audio voice discovery & selection (s3-pro-free)."""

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
