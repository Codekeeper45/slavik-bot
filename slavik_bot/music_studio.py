"""Google Lyria 4 (`openrouter/google/lyria-4`) Music Generation & Studio Co-Production Engine.

Implements 100% of Google Lyria 4's documented capabilities over OpenRouter SSE:
  - Full-length 48 kHz stereo songs (~45 s to 5 min), default 192 kbps MP3 or 48 kHz stereo 16-bit PCM WAV
  - Custom lyrics with section tags (`[Intro]`, `[Verse]`, `[Chorus]`, `[Bridge]`, `[Outro]`, `(ad-libs)`),
    auto-generated lyrics in any language, vocal profiles, BPM, key, timestamps, and instrumental-only tracks
  - Purely instrumental audio references (WAV/MP3, 3 s to 307 s) from chat messages, media_vault,
    sandbox workspace, or previous Lyria tracks:
      * `style_reference`: unlocked new composition guided by the clip's groove/tempo/palette (~30 s window)
      * `direct_arrange`: timeline-locked arrangement, remix, cover, vocal addition, or instrument swap
  - Multi-turn iterative song editing via persisted `reasoning_details` (Google `Part.thought_signature`):
      * `inpaint` (localized time window), `extend` (right-edge), `prepend` (left-edge), `insert`
      * Single-stem edits (`stem_isolate`, `stem_remove`, `stem_add`, `stem_swap` — 1 stem per call, chainable)
      * `cover` (genre flip), `lyrics_edit`, and `translate_lyrics` (keeps original voice, melody & cadence)
  - Persistent `music_tracks` SQLite history + native Telegram Music Player delivery (`DocumentAttributeAudio`),
    optional WAV/voice-note output, optional `send_to_chat=False` for multi-stem chaining, and workspace export.
"""
from __future__ import annotations

import asyncio

from .project_artifacts import ProjectTarget, registry_for, staged, stage_bytes
import base64
import copy
import io
import json
import logging
import re
import shutil
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename

from .harness import record_call_effect, set_call_ok
from .telemetry import emit_event

log = logging.getLogger("slavik.music")
TZ_LOCAL = timezone(timedelta(hours=5))

DEFAULT_MUSIC_MODEL = "openrouter/google/lyria-4"
LYRIA_MIN_REF_SEC = 3.0
LYRIA_MAX_REF_SEC = 307.0
LYRIA_MAX_REF_BYTES = 18 * 1024 * 1024
LYRIA_TIMEOUT_SEC = 260.0

VALID_ACTIONS = frozenset({
    "generate",
    "cover",
    "style_reference",
    "direct_arrange",
    "edit",
    "list_tracks",
    "get_track",
})

VALID_EDIT_KINDS = frozenset({
    "",
    "general",
    "inpaint",
    "repaint",
    "extend",
    "prepend",
    "insert",
    "stem_isolate",
    "stem_remove",
    "stem_add",
    "stem_swap",
    "cover",
    "lyrics_edit",
    "translate_lyrics",
})

ACE_STEP_VOCAL_LANGUAGES = frozenset({
    "unknown", "ar", "az", "bg", "bn", "ca", "cs", "da", "de", "el", "en", "es",
    "fa", "fi", "fr", "he", "hi", "hr", "ht", "hu", "id", "is", "it", "ja", "ko",
    "la", "lt", "ms", "ne", "nl", "no", "pa", "pl", "pt", "ro", "ru", "sa", "sk",
    "sr", "sv", "sw", "ta", "te", "th", "tl", "tr", "uk", "ur", "vi", "yue", "zh",
})

_MUSIC_MODEL_ALIASES: dict[str, str] = {
    "lyria-4": "nanogpt/google/lyria-4",
    "lyria4": "nanogpt/google/lyria-4",
    "google/lyria-4": "nanogpt/google/lyria-4",
    "nanogpt/google/lyria-4": "nanogpt/google/lyria-4",
    "openrouter/google/lyria-4": "openrouter/google/lyria-4",
    "lyria-3.5": "nanogpt/google/lyria-3.5",
    "lyria3.5": "nanogpt/google/lyria-3.5",
    "google/lyria-3.5": "nanogpt/google/lyria-3.5",
    "nanogpt/google/lyria-3.5": "nanogpt/google/lyria-3.5",
    "ace-step": "nanogpt/ACE-Step-v1.5-XL-Turbo",
    "acestep": "nanogpt/ACE-Step-v1.5-XL-Turbo",
    "ace-step-v1.5-xl-turbo": "nanogpt/ACE-Step-v1.5-XL-Turbo",
    "nanogpt/ace-step-v1.5-xl-turbo": "nanogpt/ACE-Step-v1.5-XL-Turbo",
    "yue2": "nanogpt/yue2-3b/music-to-music",
    "yue2-3b/music-to-music": "nanogpt/yue2-3b/music-to-music",
    "nanogpt/yue2-3b/music-to-music": "nanogpt/yue2-3b/music-to-music",
    "minimax-cover": "nanogpt/minimax/music-cover",
    "minimax/music-cover": "nanogpt/minimax/music-cover",
    "nanogpt/minimax/music-cover": "nanogpt/minimax/music-cover",
    "minimax-3": "nanogpt/minimax/music-3",
    "minimax/music-3": "nanogpt/minimax/music-3",
    "nanogpt/minimax/music-3": "nanogpt/minimax/music-3",
}


def normalize_music_model_spec(raw: str) -> str:
    s = str(raw or "").strip()
    if not s or s.lower() == "auto":
        return ""
    return _MUSIC_MODEL_ALIASES.get(s.lower(), s)


def _parse_time_token_sec(tok: str) -> Optional[float]:
    s = str(tok or "").strip().lower().rstrip("sс")
    if not s:
        return None
    sign = -1.0 if s.startswith("-") else 1.0
    s_abs = s.lstrip("+-").strip()
    if ":" in s_abs:
        parts = s_abs.split(":")
        try:
            if len(parts) == 2:
                return sign * (int(parts[0]) * 60.0 + float(parts[1]))
            if len(parts) == 3:
                return sign * (int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2]))
        except ValueError:
            return None
        return None
    try:
        return sign * float(s_abs)
    except ValueError:
        return None


def parse_time_range_sec(time_range: str, *, track_dur: float = 0.0) -> tuple[float, float]:
    """Parse human time window ('1:15 - 1:45', '30..55', '0:40') into clamped (start_sec, end_sec)."""
    raw = str(time_range or "").strip()
    if not raw:
        end_d = min(300.0, track_dur) if track_dur > 10.0 else 30.0
        start_d = max(0.0, round(end_d * 0.35, 1))
        end_d = min(300.0, max(start_d + 10.0, round(end_d * 0.70, 1)))
        return start_d, end_d
    # Split on '-', '–', '—', '..', 'to', 'до' while keeping leading minus sign on first token
    m = re.match(r"^\s*([+-]?\d+(?::\d{1,2})?(?:\.\d+)?[sс]?)\s*(?:[-–—]|\.\.|to|до)\s*([+-]?\d+(?::\d{1,2})?(?:\.\d+)?[sс]?)\s*$", raw, re.I)
    if m:
        t0 = _parse_time_token_sec(m.group(1))
        t1 = _parse_time_token_sec(m.group(2))
        if t0 is not None and t1 is not None:
            t0 = max(-300.0, min(295.0, t0))
            t1 = max(0.5, min(300.0, t1))
            if t1 <= t0:
                t1 = min(300.0, max(0.5, t0 + 15.0))
            return round(t0, 2), round(t1, 2)
    single = _parse_time_token_sec(raw)
    if single is not None:
        t0 = max(-300.0, min(285.0, single))
        cap = min(300.0, track_dur) if track_dur > t0 + 5.0 else min(300.0, max(15.0, t0 + 15.0))
        t1 = min(300.0, max(0.5, t0 + 15.0, cap if cap <= t0 + 25.0 else t0 + 15.0))
        return round(t0, 2), round(t1, 2)
    return 0.0, min(300.0, max(15.0, track_dur or 30.0))


def _normalize_key_scale(raw: str) -> str:
    s = str(raw or "").strip()
    m = re.match(r"^\s*([A-Ga-g])\s*(#|b)?\s*(major|minor|maj|min|мажор|минор|маж|мин)\.?\s*$", s, re.I)
    if not m:
        return ""
    note = m.group(1).upper() + (m.group(2) or "")
    qual = "minor" if m.group(3).lower().startswith(("min", "мин")) else "major"
    return f"{note} {qual}"


TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "generate_music",
        "description": (
            "КОГДА: создать песню, сделать настоящий аудио-кавер на любой трек (с вокалом или без) или отредактировать песню "
            "в мультимодельной музыкальной студии (48 кГц стерео, MP3/WAV; отдельная студия поверх send_voice). "
            "Модели (`model`): "
            "• `lyria-4` (по умолчанию для `generate`) — флагманская генерация новых песен с нуля до 5 мин (вокал/инструментал); "
            "• `lyria-3.5` — генерация песни/саундтрека по картинке (`ref_image_msg_id`/`ref_image_url`/`ref_image_media_id`); "
            "• `ace-step` (`ACE-Step-v1.5-XL-Turbo`, по умолчанию для `cover`/`edit`) — быстрый и точный аудио-кавер любого трека (вкл. с вокалом!), "
            "репейнт участка (`edit_kind='inpaint'`+`time_range`), продление концовки (`extend`) и интро (`prepend`), смена текста/языка, контроль `strength` (0..1), `steps` (10..20), `bpm`, `musical_key`, `time_signature`; "
            "• `yue2` (`yue2-3b/music-to-music`) — полная вокальная перепевка/кавер с новым или переведённым текстом (`lyrics` обязателен!) по референсному треку; "
            "• `minimax-cover` — жанровый трансфер стиля с сохранением мелодии; `minimax-3` — альтернативная генерация с нуля. "
            "Режимы (`action`): `generate`, `cover` (кавер на песню из чата `ref_message_id`, YouTube/URL `ref_url`, `ref_workspace_path` или прошлого `track_id`), "
            "`edit` (inpaint/repaint, extend, prepend, cover, lyrics_edit, translate_lyrics, стемы на OpenRouter), `style_reference`, `direct_arrange`, `list_tracks`, `get_track`. "
            "Перед созданием песни/кавера прочти `read_skill(names=['songwriting_and_genres', 'lyria_music_studio'])`. "
            "У участников отдельный лимит — 3 песни/день. Для фоновой сборки можно использовать `project_control`."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["generate", "cover", "style_reference", "direct_arrange", "edit", "list_tracks", "get_track"],
                    "default": "generate",
                },
                "model": {
                    "type": "string",
                    "enum": ["auto", "lyria-4", "lyria-3.5", "ace-step", "yue2", "minimax-cover", "minimax-3"],
                    "default": "auto",
                    "description": "Выбор модели студии: 'auto' (lyria-4 для generate, lyria-3.5 при фото-рефе, ace-step для cover/edit), либо явно 'lyria-4', 'lyria-3.5', 'ace-step', 'yue2', 'minimax-cover', 'minimax-3'.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Подробное описание жанра, стиля, аранжировки, настроения, инструментов и вокала (или что изменить в правке/кавере).",
                },
                "lyrics": {
                    "type": "string",
                    "description": "Текст песни с секциями `[Intro]`, `[Verse 1]`, `[Chorus]`, `[Bridge]`, `[Outro]` и `(бэк-вокал)`. Для `yue2` обязателен; для `ace-step` позволяет спеть новый/переведённый текст поверх мелодии оригинала.",
                },
                "instrumental": {"type": "boolean", "description": "Только инструментал без вокала."},
                "language": {"type": "string", "description": "Язык вокала/перевода (напр. 'ru', 'en', 'kk', 'ja', 'es', 'de', 'fr', 'ko', 'uk', 'zh')."},
                "vocal_style": {"type": "string", "description": "Профиль вокала (напр. 'Male Baritone', 'Female Soprano', 'Weathered Rocker', шёпот, хор)."},
                "duration_sec": {"type": "integer", "description": "Целевая длительность в секундах (30..300; для extend/prepend — на сколько секунд расширить трек)."},
                "bpm": {"type": "integer", "description": "Темп в BPM (30..300, напр. 82, 120, 145)."},
                "musical_key": {"type": "string", "description": "Тональность (напр. 'D minor', 'G major', 'F# minor')."},
                "time_signature": {"type": "integer", "enum": [2, 3, 4, 6], "description": "Музыкальный размер для ace-step (2, 3=вальс, 4=стандарт, 6=6/8)."},
                "strength": {
                    "type": "number",
                    "description": "Сила переработки рефа для ace-step (0.0..1.0): 0.3–0.45 бережная аранжировка/правка текста, 0.55–0.75 жанровый кавер, 0.8–0.95 радикальный ремикс.",
                },
                "steps": {
                    "type": "integer",
                    "description": "Число шагов диффузии ace-step (10..20 для cover/repaint/extend; default 10; 14–18 для максимальной чистоты микса).",
                },
                "structure": {"type": "string", "description": "Структура секций или таймкоды (напр. '[0:00 - 0:15] Intro -> [0:15 - 0:45] Verse 1 ...')."},
                "edit_kind": {
                    "type": "string",
                    "enum": [
                        "general", "inpaint", "repaint", "extend", "prepend", "insert",
                        "stem_isolate", "stem_remove", "stem_add", "stem_swap",
                        "cover", "lyrics_edit", "translate_lyrics",
                    ],
                    "description": "Тип правки для action='edit': inpaint/repaint (участок time_range), extend (продлить конец), prepend (дописать интро), cover (сменить жанр), lyrics_edit/translate_lyrics, stem_* (на OpenRouter).",
                },
                "track_id": {
                    "type": ["integer", "string"],
                    "description": "ID прошлого трека из music_tracks или 'last' для action='edit'/'cover'/'get_track'.",
                },
                "edit_msg_id": {
                    "type": "integer",
                    "description": "Telegram #msg_id прошлого трека Славика для action='edit'/'cover'/'get_track'.",
                },
                "time_range": {
                    "type": "string",
                    "description": "Окно времени для inpaint/repaint/insert (напр. '0:30 - 0:55' или '1:15 - 1:45').",
                },
                "stem": {
                    "type": "string",
                    "description": "Целевой стем для stem_* правки (напр. 'drums', 'bass', 'vocals', 'lead guitar', 'cello', 'synth pad').",
                },
                "ref_message_id": {
                    "type": "integer",
                    "description": "#msg_id аудио/видео/голосового из чата для кавера/редакции/референса (для ace-step/yue2/minimax-cover подходят ЛЮБЫЕ песни, в т.ч. с вокалом!).",
                },
                "ref_url": {
                    "type": "string",
                    "description": "URL песни/видео (YouTube, SoundCloud, TikTok, прямой .mp3/.wav) для кавера или редакции — скачается автоматически.",
                },
                "ref_media_id": {"type": "integer", "description": "media_id из media_vault для аудио-референса."},
                "ref_workspace_path": {"type": "string", "description": "Путь аудиофайла из /workspace или /chat_workspace для кавера/редакции/рефа."},
                "ref_track_id": {"type": "integer", "description": "track_id прошлого трека студии как аудио-референс."},
                "ref_image_msg_id": {"type": "integer", "description": "#msg_id картинки/фото/стикера из чата для генерации музыки по изображению (lyria-3.5)."},
                "ref_image_media_id": {"type": "integer", "description": "media_id картинки из media_vault для lyria-3.5."},
                "ref_image_url": {"type": "string", "description": "Публичный HTTPS URL картинки для lyria-3.5."},
                "ref_image_workspace_path": {"type": "string", "description": "Путь картинки в /workspace для lyria-3.5."},
                "output_format": {
                    "type": "string",
                    "enum": ["mp3", "wav"],
                    "default": "mp3",
                    "description": "Формат вывода: 'mp3' (48 кГц стерео 192 kbps, плеер Telegram) или 'wav' (48 кГц стерео 16-bit PCM WAV).",
                },
                "as_voice": {"type": "boolean", "default": False, "description": "Отправить как голосовое сообщение (.ogg) вместо аудио-трека."},
                "temperature": {"type": "number", "description": "Sampling temperature (опционально, OpenRouter)."},
                "top_p": {"type": "number", "description": "Sampling top_p (опционально, OpenRouter)."},
                "seed": {"type": "integer", "description": "Seed для воспроизводимости (опционально)."},
                "title": {"type": "string", "description": "Название трека в плеере Telegram."},
                "performer": {"type": "string", "default": "Славик", "description": "Исполнитель в метаданных аудио."},
                "caption": {"type": "string", "description": "Короткая подпись к треку в чате (необязательно)."},
                "send_to_chat": {
                    "type": "boolean",
                    "default": True,
                    "description": "Отправить сразу в чат (True) или только сохранить на диск/в БД (False — для цепочки из 2+ правок перед финальной отправкой).",
                },
                "copy_to_workspace": {
                    "type": "string",
                    "description": "Имя файла (напр. 'song.mp3') для копии в /chat_workspace песочницы (для python_repl / video_director).",
                },
            },
            "required": [],
        },
    },
}


def offered(settings: Any, chat: Optional[dict[str, Any]] = None) -> bool:
    """Return True when Lyria 4 music studio is configured (NanoGPT or OpenRouter key) and allowed in this chat."""
    if not (getattr(settings, "nanogpt_api_key", "") or getattr(settings, "openrouter_api_key", "")):
        return False
    if isinstance(chat, dict) and not int(chat.get("allow_music", 1)):
        return False
    return True


def _extract_title_from_plan(song_plan: str, fallback_prompt: str = "") -> str:
    for line in (song_plan or "").splitlines():
        s = line.strip()
        if s.startswith("#"):
            cand = s.lstrip("#").strip().strip("\"'«»*`")
            if cand and len(cand) <= 90:
                return cand
    fb = re.sub(r"\s+", " ", (fallback_prompt or "").strip())
    if fb:
        return (fb[:48].rstrip(" ,.;:-") + ("…" if len(fb) > 48 else ""))
    return "Slavik Track"


def _safe_filename_slug(name: str, fallback: str = "track") -> str:
    s = re.sub(r"[^A-Za-z0-9А-Яа-яЁё._-]+", "_", (name or "").strip()).strip("._-")
    return s[:64] or fallback


def build_lyria_prompt(
    *,
    action: str,
    prompt: str = "",
    lyrics: str = "",
    instrumental: bool = False,
    language: str = "",
    vocal_style: str = "",
    duration_sec: int = 0,
    bpm: int = 0,
    musical_key: str = "",
    structure: str = "",
    edit_kind: str = "",
    time_range: str = "",
    stem: str = "",
) -> str:
    """Assemble a clean, non-bloated Lyria 4 prompt honoring every documented control cue."""
    act = (action or "generate").strip().lower()
    ek = (edit_kind or "").strip().lower()
    base = (prompt or "").strip()
    lines: list[str] = []

    if act == "style_reference":
        lead = (
            "Using the groove, tempo, sonic texture, and harmonic palette of this uploaded instrumental reference, "
            "compose a brand-new original track with its own structure."
        )
        lines.append(f"{lead} {base}".strip() if base else lead)
    elif act == "direct_arrange":
        lead = "Keep this uploaded instrumental track intact on its exact timeline and"
        if base:
            lines.append(f"{lead} {base}")
        else:
            lines.append(f"{lead} build a full, studio-polished arrangement around it.")
    elif act == "edit":
        span = (time_range or "").strip()
        st = (stem or "").strip()
        dur_s = int(duration_sec or 0)
        if ek == "inpaint":
            pref = f"Perform a localized inpainting edit on {span} without altering the rest of the track:" if span else "Perform a localized section edit without altering the rest of the track:"
            lines.append(f"{pref} {base}".strip())
        elif ek == "extend":
            dur_bit = f" by approximately {dur_s} seconds" if dur_s > 0 else ""
            lines.append(f"Extend the ending of this track{dur_bit}. {base}".strip())
        elif ek == "prepend":
            dur_bit = f" {dur_s}-second" if dur_s > 0 else ""
            lines.append(f"Prepend a new{dur_bit} intro before 0:00 while keeping the rest of the song seamless. {base}".strip())
        elif ek == "insert":
            where = f" around {span}" if span else ""
            lines.append(f"Insert a new musical section{where} cleanly into the arrangement. {base}".strip())
        elif ek == "stem_isolate":
            tgt = st or "the requested instrument"
            lines.append(f"Isolate only the {tgt} stem across the track. {base}".strip())
        elif ek == "stem_remove":
            tgt = st or "the requested instrument"
            where = f" during {span}" if span else " across the entire track"
            lines.append(f"Remove the {tgt} stem{where} while keeping all other layers unchanged. {base}".strip())
        elif ek == "stem_add":
            tgt = st or "the requested instrument"
            where = f" in {span}" if span else ""
            lines.append(f"Add a {tgt} stem{where} seamlessly into the existing arrangement without disturbing the rest of the mix. {base}".strip())
        elif ek == "stem_swap":
            tgt = st or "the target instrument"
            where = f" in {span}" if span else ""
            lines.append(f"Swap the {tgt} stem{where} while keeping all other stems and the overall timing unchanged. {base}".strip())
        elif ek == "cover":
            lines.append(f"Cover and restyle this entire track into a new genre while preserving its core melody and hooks. {base}".strip())
        elif ek == "translate_lyrics":
            lang_s = (language or "").strip() or "the requested target language"
            lines.append(
                f"Translate the lyrics of this song into {lang_s}, preserving the original singer's vocal timbre, "
                f"melody, phrasing, and rhythmic cadence. {base}".strip()
            )
        elif ek == "lyrics_edit":
            where = f" in {span}" if span else ""
            lines.append(
                f"Revise the lyrics{where} while keeping the original singer's voice, melody, and instrumental arrangement intact. {base}".strip()
            )
        else:
            if base:
                lines.append(base)
            else:
                lines.append("Refine and polish the arrangement and mix of this track.")
    else:
        if base:
            lines.append(base)

    # Optional structured musical controls (only appended when explicitly passed!)
    meta_bits: list[str] = []
    if act != "edit" and duration_sec and int(duration_sec) > 0:
        clamped = max(45, min(300, int(duration_sec)))
        meta_bits.append(f"Target duration: approximately {clamped} seconds.")
    if bpm and int(bpm) > 0:
        meta_bits.append(f"Tempo: {int(bpm)} BPM.")
    if (musical_key or "").strip():
        meta_bits.append(f"Key: {musical_key.strip()}.")
    if (language or "").strip() and ek != "translate_lyrics":
        meta_bits.append(f"Language: {language.strip()}.")
    if instrumental:
        meta_bits.append("Instrumental only, no vocals.")
    elif (vocal_style or "").strip():
        meta_bits.append(f"Vocal delivery: {vocal_style.strip()}.")
    if meta_bits:
        lines.append(" ".join(meta_bits))

    if (structure or "").strip():
        lines.append(f"Song structure & timing:\n{structure.strip()}")

    if (lyrics or "").strip() and not instrumental:
        lines.append(f"Lyrics:\n{lyrics.strip()}")

    return "\n\n".join(x for x in lines if x.strip()).strip()


def _detect_audio_format(raw: bytes) -> tuple[str, str]:
    """Return (ext, mime_type) from real audio magic bytes."""
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WAVE":
        return "wav", "audio/wav"
    if len(raw) >= 4 and raw[:4] == b"OggS":
        return "ogg", "audio/ogg"
    if len(raw) >= 4 and raw[:4] == b"fLaC":
        return "flac", "audio/flac"
    if len(raw) >= 3 and (raw[:3] == b"ID3" or (raw[0] == 0xFF and (raw[1] & 0xE0) == 0xE0)):
        return "mp3", "audio/mpeg"
    return "mp3", "audio/mpeg"


async def _ffprobe_audio(path: Path) -> dict[str, Any]:
    try:
        p = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration,bit_rate:stream=codec_name,sample_rate,channels",
            "-of", "json", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(p.communicate(), timeout=15.0)
        data = json.loads((out or b"{}").decode("utf-8", errors="replace"))
        fmt = data.get("format") or {}
        st = (data.get("streams") or [{}])[0]
        return {
            "duration_sec": round(float(fmt.get("duration") or 0.0), 2),
            "bit_rate": int(float(fmt.get("bit_rate") or 0)),
            "codec": str(st.get("codec_name") or ""),
            "sample_rate": int(float(st.get("sample_rate") or 0)),
            "channels": int(float(st.get("channels") or 0)),
        }
    except Exception:
        return {"duration_sec": 0.0, "bit_rate": 0, "codec": "", "sample_rate": 0, "channels": 0}


async def _convert_audio_file(src: Path, dst: Path, *, target_fmt: str) -> bool:
    """Transcode audio cleanly via ffmpeg (48 kHz stereo PCM WAV, 192k MP3, or Telegram OGG Opus)."""
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(src), "-vn"]
    if target_fmt == "wav":
        cmd += ["-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(dst)]
    elif target_fmt == "ogg":
        cmd += ["-ar", "48000", "-ac", "1", "-c:a", "libopus", "-b:a", "64k", str(dst)]
    else:
        cmd += ["-ar", "48000", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k", str(dst)]
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        rc = await asyncio.wait_for(p.wait(), timeout=45.0)
        return rc == 0 and dst.is_file() and dst.stat().st_size > 256
    except asyncio.TimeoutError:
        try:
            p.kill()
        except Exception:
            pass
        return False


def _format_lyria_error(status: int, raw_body: str) -> str:
    low = (raw_body or "").lower()
    if "prohibited_content" in low or "vocal" in low or "singing" in low or "speech" in low:
        return (
            "Lyria 4 отклонила аудио-референс (`prohibited_content`): в загруженном аудио обнаружен человеческий вокал/речь/напевание. "
            "Для защиты от имитации голосов Lyria 4 принимает в качестве сырого аудио-референса ТОЛЬКО чистый инструментал без вокала (WAV/MP3, 3с–5мин). "
            "Чтобы отредактировать песню с вокалом, сгенерированную самой Lyria 4, используй `action='edit'` с `track_id`/`edit_msg_id` вместо повторной загрузки файла."
        )
    if status == 402 or "insufficient" in low or "credits" in low:
        return f"Недостаточно средств/кредитов OpenRouter для Lyria 4 ($0.10/трек): {raw_body[:220]}"
    if status == 429:
        return f"Временный лимит OpenRouter на Lyria 4 (HTTP 429): {raw_body[:200]}"
    return f"Ошибка Lyria 4 (HTTP {status}): {raw_body[:260]}"


def _rehydrate_messages_for_api(saved_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Restore any disk-stored `ref_audio_path` back into inline `input_audio` parts for multi-turn Lyria 4 chaining."""
    out: list[dict[str, Any]] = []
    for msg in saved_messages:
        m_copy = copy.deepcopy(msg)
        content = m_copy.get("content")
        if isinstance(content, list):
            new_parts: list[dict[str, Any]] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "_slavik_ref_audio_file":
                    fp = Path(str(part.get("path") or ""))
                    fmt = str(part.get("format") or "mp3")
                    if fp.is_file():
                        b64 = base64.b64encode(fp.read_bytes()).decode("ascii")
                        new_parts.append({"type": "input_audio", "input_audio": {"data": b64, "format": fmt}})
                    continue
                new_parts.append(part)
            m_copy["content"] = new_parts
        out.append(m_copy)
    return out


def _track_visible(ctx, track):
    path = Path(track.get("audio_path") or "")
    projects = Path(ctx.settings.db_path).parent / "sandbox" / "projects"
    target = getattr(ctx, "output_target", None)
    return not path.is_relative_to(projects) or (
        isinstance(target, ProjectTarget) and path.parent == target.artifacts_dir)


class MusicStudio:
    """OpenRouter Google Lyria 4 studio engine attached to Slavik's runtime."""

    def __init__(self, settings: Any, db: Any, llm: Any):
        self.settings = settings
        self.db = db
        self.llm = llm
        self.tracks_dir = Path(settings.db_path).parent / "music_tracks"
        self.refs_dir = self.tracks_dir / "refs"
        self.tracks_dir.mkdir(parents=True, exist_ok=True)
        self.refs_dir.mkdir(parents=True, exist_ok=True)

    async def call_lyria_nanogpt(
        self,
        *,
        prompt: str,
        model_spec: str = "nanogpt/google/lyria-4",
        timeout_sec: float = LYRIA_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        """Generate music via NanoGPT `/api/v1/audio/speech` (`google/lyria-4`, `google/lyria-3.5`, etc.)."""
        ng_key = str(getattr(self.settings, "nanogpt_api_key", "") or "").strip()
        if not ng_key:
            raise RuntimeError("NANOGPT_API_KEY не задан — генерация через NanoGPT недоступна.")
        wire_model = model_spec.split("/", 1)[1] if model_spec.lower().startswith("nanogpt/") else model_spec
        wire_model = wire_model.strip() or "google/lyria-4"
        full_model = f"nanogpt/{wire_model}"
        base_url = str(getattr(self.settings, "nanogpt_base_url", "https://api.nano-gpt.com/api/v1") or "https://api.nano-gpt.com/api/v1").rstrip("/")
        url = f"{base_url}/audio/speech"
        headers = {
            "Authorization": f"Bearer {ng_key}",
            "Content-Type": "application/json",
            "Accept": "audio/mpeg, application/json",
        }
        payload: dict[str, Any] = {
            "model": wire_model,
            "input": str(prompt or "").strip()[:5000],
            "voice": "alloy",
            "response_format": "mp3",
        }
        t0 = time.monotonic()
        client_http = getattr(self.llm, "_http", None)
        if client_http is not None:
            resp = await client_http.post(url, headers=headers, json=payload, timeout=timeout_sec)
        else:
            async with httpx.AsyncClient(timeout=timeout_sec) as hc:
                resp = await hc.post(url, headers=headers, json=payload)
        lat_ms = int((time.monotonic() - t0) * 1000)

        if resp.status_code != 200:
            err_body = (resp.text or "")[:300]
            self.llm._dispatch_usage(
                subsystem="music_gen",
                model=full_model,
                latency_ms=lat_ms,
                ok=False,
                error=f"HTTP {resp.status_code}: {err_body[:180]}",
            )
            low = err_body.lower()
            if resp.status_code == 402 or "insufficient" in low or "balance" in low:
                raise RuntimeError(f"Недостаточно баланса NanoGPT для {wire_model}: {err_body[:220]}")
            if resp.status_code == 429:
                raise RuntimeError(f"Временный лимит NanoGPT для {wire_model} (HTTP 429): {err_body[:200]}")
            raise RuntimeError(f"Ошибка NanoGPT {wire_model} (HTTP {resp.status_code}): {err_body[:240]}")

        ctype = str(resp.headers.get("content-type") or "").lower()
        audio_bytes = bytes(resp.content or b"")
        song_plan = ""
        cost_usd = 0.08 if "lyria-3-pro" in wire_model.lower() else 0.11

        # Handle optional JSON wrapper (base64 audio or signed download URL) if NanoGPT returns JSON instead of raw bytes
        if "application/json" in ctype or audio_bytes.lstrip().startswith(b"{"):
            try:
                jdata = resp.json()
            except Exception as je:
                raise RuntimeError(f"NanoGPT вернул невалидный JSON вместо аудио: {je}")
            if isinstance(jdata, dict):
                if jdata.get("error"):
                    err_s = json.dumps(jdata["error"], ensure_ascii=False)[:240]
                    self.llm._dispatch_usage(subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False, error=err_s)
                    raise RuntimeError(f"Ошибка NanoGPT {wire_model}: {err_s}")
                song_plan = str(jdata.get("lyrics") or jdata.get("text") or jdata.get("title") or "").strip()
                if jdata.get("cost") is not None:
                    try:
                        cost_usd = float(jdata["cost"])
                    except (TypeError, ValueError):
                        pass
                b64_aud = jdata.get("audio") or jdata.get("audio_base64") or jdata.get("data")
                aud_url = jdata.get("audioUrl") or jdata.get("audio_url") or jdata.get("url")
                if isinstance(b64_aud, str) and b64_aud.strip():
                    b64_clean = b64_aud.split(",", 1)[-1].strip()
                    audio_bytes = base64.b64decode(b64_clean)
                elif isinstance(aud_url, str) and aud_url.startswith(("http://", "https://")):
                    if client_http is not None:
                        dl_r = await client_http.get(aud_url, timeout=60.0)
                    else:
                        async with httpx.AsyncClient(timeout=60.0) as hc:
                            dl_r = await hc.get(aud_url)
                    if dl_r.status_code != 200:
                        raise RuntimeError(f"Не удалось скачать аудио NanoGPT (HTTP {dl_r.status_code})")
                    audio_bytes = bytes(dl_r.content or b"")
                else:
                    audio_bytes = b""

        if not audio_bytes or len(audio_bytes) < 512:
            self.llm._dispatch_usage(
                subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False, error="empty_audio_nanogpt"
            )
            raise RuntimeError(f"NanoGPT {wire_model} вернул пустые аудиоданные.")

        self.llm._dispatch_usage(
            subsystem="music_gen",
            model=full_model,
            input_tokens=0,
            output_tokens=0,
            latency_ms=lat_ms,
            ok=True,
        )
        return {
            "audio_bytes": audio_bytes,
            "song_plan": song_plan,
            "reasoning_details": [],
            "model": full_model,
            "latency_ms": lat_ms,
            "cost_usd": cost_usd,
            "usage": {"provider": "nanogpt", "cost": cost_usd},
            "finish_reason": "stop",
        }

    def _nanogpt_api_root(self) -> str:
        base_url = str(
            getattr(self.settings, "nanogpt_base_url", "https://api.nano-gpt.com/api/v1")
            or "https://api.nano-gpt.com/api/v1"
        ).rstrip("/")
        if base_url.endswith("/v1"):
            return base_url[:-3]
        return base_url

    async def _upload_ephemeral_file(self, file_path: Path, *, mime_type: str = "audio/mpeg") -> str:
        """Upload a local reference audio/image file to a short-lived ephemeral HTTPS host so NanoGPT's
        audio-to-audio / image-to-music endpoints (which require a public HTTP(S) URL) can fetch it."""
        raw = await asyncio.to_thread(file_path.read_bytes)
        fname = file_path.name or ("ref.mp3" if mime_type.startswith("audio/") else "ref.jpg")
        errors: list[str] = []

        async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as hc:
            # Primary: tmpfile.link (returns direct downloadLink immediately, short-lived ephemeral storage)
            try:
                r1 = await hc.post(
                    "https://tmpfile.link/api/upload",
                    files={"file": (fname, raw, mime_type)},
                )
                if r1.status_code == 200:
                    j1 = r1.json()
                    dl = str((j1 or {}).get("downloadLink") or (j1 or {}).get("downloadLinkEncoded") or "").strip()
                    if dl.startswith(("http://", "https://")):
                        return dl
                errors.append(f"tmpfile.link HTTP {r1.status_code}")
            except Exception as e1:
                errors.append(f"tmpfile.link {type(e1).__name__}: {str(e1)[:80]}")

            # Fallback: tmpfiles.org (1-hour auto-expiry; resolve real /dl/<token>/... link from page)
            try:
                r2 = await hc.post(
                    "https://tmpfiles.org/api/v1/upload",
                    files={"file": (fname, raw, mime_type)},
                )
                if r2.status_code == 200:
                    j2 = r2.json()
                    page_u = str(((j2 or {}).get("data") or {}).get("url") or "").strip()
                    if page_u.startswith(("http://", "https://")):
                        pg = await hc.get(page_u)
                        m_dl = re.search(r'https?://tmpfiles\.org/dl/[^\s"\'<>]+', pg.text or "")
                        if m_dl:
                            return m_dl.group(0)
                errors.append(f"tmpfiles.org HTTP {r2.status_code}")
            except Exception as e2:
                errors.append(f"tmpfiles.org {type(e2).__name__}: {str(e2)[:80]}")

        raise RuntimeError(f"Не удалось временно загрузить референс-файл по HTTPS для NanoGPT ({'; '.join(errors)}).")

    async def call_nanogpt_tts_job(
        self,
        *,
        payload: dict[str, Any],
        model_spec: str,
        timeout_sec: float = LYRIA_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        """Submit a NanoGPT `/api/tts` music/cover/edit job (sync 200 or async 202 + `/api/tts/status` polling)."""
        ng_key = str(getattr(self.settings, "nanogpt_api_key", "") or "").strip()
        if not ng_key:
            raise RuntimeError("NANOGPT_API_KEY не задан — генерация через NanoGPT недоступна.")
        wire_model = str(payload.get("model") or "").strip()
        if not wire_model:
            wire_model = model_spec.split("/", 1)[1] if model_spec.lower().startswith("nanogpt/") else model_spec
            payload = {**payload, "model": wire_model}
        full_model = f"nanogpt/{wire_model}"
        api_root = self._nanogpt_api_root()
        url_post = f"{api_root}/tts"
        url_status = f"{api_root}/tts/status"
        headers = {
            "Authorization": f"Bearer {ng_key}",
            "x-api-key": ng_key,
            "Content-Type": "application/json",
            "Accept": "application/json, audio/mpeg",
        }
        t0 = time.monotonic()
        client_http = getattr(self.llm, "_http", None)

        async def _do_post(u: str, body: dict[str, Any], to: float) -> httpx.Response:
            if client_http is not None:
                return await client_http.post(u, headers=headers, json=body, timeout=to)
            async with httpx.AsyncClient(timeout=to) as hc:
                return await hc.post(u, headers=headers, json=body)

        async def _do_get(u: str, *, params: Optional[dict[str, Any]] = None, with_auth: bool = True, to: float = 30.0) -> httpx.Response:
            h = headers if with_auth else {}
            if client_http is not None:
                return await client_http.get(u, headers=h, params=params, timeout=to)
            async with httpx.AsyncClient(timeout=to, follow_redirects=True) as hc:
                return await hc.get(u, headers=h, params=params)

        resp = await _do_post(url_post, payload, min(90.0, timeout_sec))
        if resp.status_code not in (200, 202):
            lat_ms = int((time.monotonic() - t0) * 1000)
            err_body = (resp.text or "")[:320]
            self.llm._dispatch_usage(
                subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False,
                error=f"HTTP {resp.status_code}: {err_body[:180]}",
            )
            low = err_body.lower()
            if resp.status_code == 402 or "insufficient" in low or "balance" in low:
                raise RuntimeError(f"Недостаточно баланса NanoGPT для {wire_model}: {err_body[:220]}")
            if resp.status_code == 429:
                raise RuntimeError(f"Временный лимит NanoGPT для {wire_model} (HTTP 429): {err_body[:200]}")
            raise RuntimeError(f"Ошибка NanoGPT {wire_model} (HTTP {resp.status_code}): {err_body[:260]}")

        ctype = str(resp.headers.get("content-type") or "").lower()
        audio_bytes = b""
        audio_url_final = ""
        cost_usd = 0.05
        song_plan = ""

        if resp.status_code == 200 and "application/json" not in ctype and not bytes(resp.content or b"").lstrip().startswith(b"{"):
            audio_bytes = bytes(resp.content or b"")
        else:
            ticket = resp.json()
            if not isinstance(ticket, dict):
                raise RuntimeError(f"NanoGPT {wire_model} вернул неожиданный формат ответа.")
            if ticket.get("cost") is not None:
                try:
                    cost_usd = float(ticket["cost"])
                except (TypeError, ValueError):
                    pass
            status = str(ticket.get("status") or "").lower()
            if ticket.get("audioUrl") and status in ("", "completed"):
                audio_url_final = str(ticket["audioUrl"]).strip()
            elif status == "pending" and ticket.get("runId"):
                run_id = str(ticket["runId"]).strip()
                poll_params: dict[str, Any] = {
                    "runId": run_id,
                    "model": str(ticket.get("model") or wire_model),
                }
                for pk in ("cost", "paymentSource", "isApiRequest"):
                    if pk in ticket and ticket[pk] is not None:
                        poll_params[pk] = str(ticket[pk]).lower() if pk == "isApiRequest" else ticket[pk]
                deadline = t0 + max(30.0, float(timeout_sec))
                while time.monotonic() < deadline:
                    await asyncio.sleep(2.5)
                    st_resp = await _do_get(url_status, params=poll_params, with_auth=True, to=25.0)
                    if st_resp.status_code != 200:
                        continue
                    st_data = st_resp.json()
                    if not isinstance(st_data, dict):
                        continue
                    st_val = str(st_data.get("status") or "").lower()
                    if st_data.get("cost") is not None:
                        try:
                            cost_usd = float(st_data["cost"])
                        except (TypeError, ValueError):
                            pass
                    if st_val == "completed" and (st_data.get("audioUrl") or st_data.get("audioUrls")):
                        urls_list = st_data.get("audioUrls") if isinstance(st_data.get("audioUrls"), list) else []
                        audio_url_final = str(st_data.get("audioUrl") or (urls_list[0] if urls_list else "")).strip()
                        song_plan = str(st_data.get("lyrics") or st_data.get("text") or "").strip()
                        break
                    if st_val not in ("pending", "queued", "processing", "in_progress", "running"):
                        lat_ms = int((time.monotonic() - t0) * 1000)
                        err_msg = str(st_data.get("error") or f"status={st_val}")[:220]
                        refunded = bool(st_data.get("refundProcessed"))
                        self.llm._dispatch_usage(
                            subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False, error=err_msg[:180],
                        )
                        raise RuntimeError(
                            f"NanoGPT {wire_model}: {err_msg}"
                            + (" (списание автоматически возвращено провайдером)" if refunded else "")
                        )
                if not audio_url_final:
                    lat_ms = int((time.monotonic() - t0) * 1000)
                    self.llm._dispatch_usage(
                        subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False, error=f"poll_timeout:{run_id}",
                    )
                    raise RuntimeError(f"Таймаут ожидания задачи NanoGPT {wire_model} (runId={run_id}).")
            else:
                err_msg = str(ticket.get("error") or json.dumps(ticket, ensure_ascii=False))[:240]
                lat_ms = int((time.monotonic() - t0) * 1000)
                self.llm._dispatch_usage(subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False, error=err_msg[:180])
                raise RuntimeError(f"Ошибка NanoGPT {wire_model}: {err_msg}")

            if audio_url_final:
                dl_resp = await _do_get(audio_url_final, with_auth=False, to=60.0)
                if dl_resp.status_code != 200:
                    raise RuntimeError(f"Не удалось скачать готовый трек NanoGPT {wire_model} (HTTP {dl_resp.status_code}).")
                audio_bytes = bytes(dl_resp.content or b"")

        lat_ms = int((time.monotonic() - t0) * 1000)
        if not audio_bytes or len(audio_bytes) < 512:
            self.llm._dispatch_usage(
                subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False, error="empty_audio_nanogpt"
            )
            raise RuntimeError(f"NanoGPT {wire_model} вернул пустые аудиоданные.")

        self.llm._dispatch_usage(
            subsystem="music_gen", model=full_model, input_tokens=0, output_tokens=0, latency_ms=lat_ms, ok=True,
        )
        return {
            "audio_bytes": audio_bytes,
            "song_plan": song_plan,
            "reasoning_details": [],
            "model": full_model,
            "latency_ms": lat_ms,
            "cost_usd": cost_usd,
            "usage": {"provider": "nanogpt", "cost": cost_usd, "audio_url": audio_url_final},
            "finish_reason": "stop",
            "remote_audio_url": audio_url_final,
        }

    async def call_nanogpt_music(
        self,
        *,
        model_spec: str,
        action: str,
        edit_kind: str = "",
        prompt: str = "",
        raw_prompt: str = "",
        lyrics: str = "",
        instrumental: bool = False,
        language: str = "",
        duration_sec: int = 0,
        bpm: int = 0,
        musical_key: str = "",
        time_signature: int = 0,
        strength: Optional[float] = None,
        steps: Optional[int] = None,
        time_range: str = "",
        seed: Optional[int] = None,
        output_format: str = "mp3",
        ref_audio_path: Optional[Path] = None,
        ref_audio_dur: float = 0.0,
        ref_image_url: str = "",
        timeout_sec: float = LYRIA_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        """Unified dispatcher for ALL NanoGPT music models:
        `google/lyria-4`, `google/lyria-3.5` (+image_url), `ACE-Step-v1.5-XL-Turbo` (text/cover/repaint/extend),
        `yue2-3b/music-to-music`, `minimax/music-cover`, `minimax/music-3`."""
        wire = model_spec.split("/", 1)[1] if model_spec.lower().startswith("nanogpt/") else model_spec
        wire = wire.strip() or "google/lyria-4"
        wire_low = wire.lower()

        # 1. Google Lyria 4 (fast direct /v1/audio/speech text->music)
        if wire_low == "google/lyria-4":
            return await self.call_lyria_nanogpt(prompt=prompt, model_spec=f"nanogpt/{wire}", timeout_sec=timeout_sec)

        # 2. Google Lyria 3.5 (text + optional image_url -> music)
        if wire_low == "google/lyria-3.5":
            if ref_image_url:
                payload_35: dict[str, Any] = {
                    "model": "google/lyria-3.5",
                    "text": str(prompt or raw_prompt or "expressive cinematic music matching the image").strip()[:5000],
                    "image_url": ref_image_url,
                }
                return await self.call_nanogpt_tts_job(payload=payload_35, model_spec="nanogpt/google/lyria-3.5", timeout_sec=timeout_sec)
            return await self.call_lyria_nanogpt(prompt=prompt, model_spec="nanogpt/google/lyria-3.5", timeout_sec=timeout_sec)

        # 3. MiniMax Music 3 (text-to-music)
        if wire_low == "minimax/music-3":
            payload_m3: dict[str, Any] = {
                "model": "minimax/music-3",
                "text": str(prompt or raw_prompt or "").strip()[:3000],
            }
            return await self.call_nanogpt_tts_job(payload=payload_m3, model_spec="nanogpt/minimax/music-3", timeout_sec=timeout_sec)

        # Helper to upload reference audio to a fresh public HTTPS URL (never reuses am.runware.ai URLs!)
        async def _ensure_public_audio_url() -> str:
            if ref_audio_path is None or not ref_audio_path.is_file():
                raise ValueError(
                    f"Модель `{wire}` в режиме `{action}` требует исходный аудиофайл "
                    "(передай `ref_message_id`, `ref_url`, `ref_workspace_path` или `track_id`)."
                )
            ext_a = ref_audio_path.suffix.lower()
            if ext_a in (".mp3", ".wav"):
                mime_a = "audio/wav" if ext_a == ".wav" else "audio/mpeg"
                return await self._upload_ephemeral_file(ref_audio_path, mime_type=mime_a)
            tmp_mp3 = self.refs_dir / f"conv_{int(time.time())}_{uuid.uuid4().hex[:6]}.mp3"
            try:
                ok_c = await _convert_audio_file(ref_audio_path, tmp_mp3, target_fmt="mp3")
                if not ok_c:
                    raise RuntimeError(f"Не удалось конвертировать референс `{ref_audio_path.name}` в MP3 для NanoGPT.")
                return await self._upload_ephemeral_file(tmp_mp3, mime_type="audio/mpeg")
            finally:
                tmp_mp3.unlink(missing_ok=True)

        # 4. ACE-Step-v1.5-XL-Turbo (text | cover | repaint | extend; ~$0.0025-$0.005/gen!)
        if wire_low == "ace-step-v1.5-xl-turbo":
            act = (action or "generate").strip().lower()
            ek = (edit_kind or "").strip().lower()
            if act == "generate" and ref_audio_path is None:
                music_mode = "text"
            elif act == "edit" and ek in ("inpaint", "repaint", "insert"):
                music_mode = "repaint"
            elif act == "edit" and ek in ("extend", "prepend"):
                music_mode = "extend"
            else:
                music_mode = "cover"

            style_txt = str(raw_prompt or prompt or "").strip()
            if instrumental and "instrumental" not in style_txt.lower():
                style_txt = (style_txt + ", instrumental only, no vocals").strip(", ")
            if len(style_txt) < 2:
                style_txt = "studio polished musical arrangement"

            payload_ace: dict[str, Any] = {
                "model": "ACE-Step-v1.5-XL-Turbo",
                "text": style_txt[:3000],
                "music_mode": music_mode,
                "output_format": ("wav" if output_format == "wav" else "mp3"),
            }
            if music_mode == "text":
                dur_v = max(30, min(300, int(duration_sec or 90)))
                payload_ace["duration"] = dur_v
                payload_ace["steps"] = max(8, min(20, int(steps or 10)))
            else:
                pub_audio_url = await _ensure_public_audio_url()
                payload_ace["audio_url"] = pub_audio_url
                # IMPORTANT: NanoGPT rejects steps<10 (e.g. default 8) with TTS_INVALID_STEPS on cover/repaint/extend!
                payload_ace["steps"] = max(10, min(20, int(steps or 10)))
                if strength is not None:
                    st_v = round(max(0.0, min(1.0, float(strength))), 2)
                elif music_mode == "cover":
                    if act == "style_reference":
                        st_v = 0.78
                    elif act == "direct_arrange" or ek in ("lyrics_edit", "translate_lyrics"):
                        st_v = 0.45
                    elif ek == "general":
                        st_v = 0.50
                    else:
                        st_v = 0.65
                else:
                    st_v = 0.70
                payload_ace["strength"] = st_v

                if music_mode == "repaint":
                    r_start, r_end = parse_time_range_sec(time_range, track_dur=ref_audio_dur)
                    payload_ace["repainting_start"] = max(0.0, r_start)
                    payload_ace["repainting_end"] = max(payload_ace["repainting_start"] + 2.0, min(300.0, r_end))
                elif music_mode == "extend":
                    add_s = float(max(10, min(120, int(duration_sec or 25))))
                    if ek == "prepend":
                        payload_ace["repainting_start"] = -min(120.0, add_s)
                        payload_ace["repainting_end"] = 0.5
                    else:
                        base_d = float(ref_audio_dur or 30.0)
                        if base_d >= 295.0:
                            base_d = 270.0
                        payload_ace["repainting_start"] = round(base_d, 2)
                        payload_ace["repainting_end"] = round(min(300.0, base_d + add_s), 2)

            clean_lyr = str(lyrics or "").strip()
            if clean_lyr and not instrumental and len(clean_lyr) >= 10:
                payload_ace["lyrics"] = clean_lyr[:3000]
            if bpm and 30 <= int(bpm) <= 300:
                payload_ace["bpm"] = int(bpm)
            ks = _normalize_key_scale(musical_key)
            if ks:
                payload_ace["key_scale"] = ks
            if time_signature in (2, 3, 4, 6):
                payload_ace["time_signature"] = int(time_signature)
            lang_l = str(language or "").strip().lower()[:10]
            if lang_l in ACE_STEP_VOCAL_LANGUAGES:
                payload_ace["vocal_language"] = lang_l
            if seed is not None and int(seed) >= 0:
                payload_ace["seed"] = min(2147483647, int(seed))

            return await self.call_nanogpt_tts_job(
                payload=payload_ace, model_spec="nanogpt/ACE-Step-v1.5-XL-Turbo", timeout_sec=timeout_sec
            )

        # 5. Yue2 3B Music-to-Music (vocal rendition / lyric cover anchored on reference track; $0.15)
        if wire_low == "yue2-3b/music-to-music":
            clean_lyr = str(lyrics or "").strip()
            if len(clean_lyr) < 10:
                raise ValueError(
                    "Модель `yue2` (`yue2-3b/music-to-music`) обязательно требует текст песни в параметре `lyrics` "
                    "(минимум 10 символов с секциями `[verse]`/`[chorus]`). Для инструментального/безтекстового кавера используй `model='ace-step'`."
                )
            pub_audio_url = await _ensure_public_audio_url()
            style_s = str(raw_prompt or prompt or "expressive studio cover").strip()[:1200]
            payload_y2: dict[str, Any] = {
                "model": "yue2-3b/music-to-music",
                "text": style_s,
                "style": style_s,
                "lyrics": clean_lyr[:3000],
                "audio": pub_audio_url,
            }
            if seed is not None:
                payload_y2["seed"] = max(-1, min(2147483647, int(seed)))
            return await self.call_nanogpt_tts_job(
                payload=payload_y2, model_spec="nanogpt/yue2-3b/music-to-music", timeout_sec=timeout_sec
            )

        # 6. MiniMax Music Cover (style transfer preserving melody; $0.15)
        if wire_low == "minimax/music-cover":
            pub_audio_url = await _ensure_public_audio_url()
            style_s = str(raw_prompt or prompt or "fresh studio genre cover").strip()[:2000]
            payload_mc: dict[str, Any] = {
                "model": "minimax/music-cover",
                "text": style_s,
                "audio": pub_audio_url,
            }
            return await self.call_nanogpt_tts_job(
                payload=payload_mc, model_spec="nanogpt/minimax/music-cover", timeout_sec=timeout_sec
            )

        # Fallback: any other NanoGPT model via /v1/audio/speech
        return await self.call_lyria_nanogpt(prompt=prompt, model_spec=f"nanogpt/{wire}", timeout_sec=timeout_sec)

    async def call_lyria_openrouter(
        self,
        *,
        messages: list[dict[str, Any]],
        model_spec: str = DEFAULT_MUSIC_MODEL,
        output_format: str = "mp3",
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        seed: Optional[int] = None,
        timeout_sec: float = LYRIA_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        """Execute a live SSE streaming call to `google/lyria-4` over OpenRouter `/api/v1/chat/completions`.
        Decodes each base64 audio chunk independently and preserves `reasoning_details` (`Part.thought_signature`)."""
        or_key = str(getattr(self.settings, "openrouter_api_key", "") or "").strip()
        if not or_key:
            raise RuntimeError("OPENROUTER_API_KEY не задан — Lyria 4 недоступна.")
        wire_model = model_spec.split("/", 1)[1] if model_spec.startswith("openrouter/") else model_spec
        if not wire_model:
            wire_model = "google/lyria-4"
        full_model = f"openrouter/{wire_model}"
        url = f"{self.settings.openrouter_base_url}/chat/completions"
        headers = self.llm._openrouter_headers()

        payload: dict[str, Any] = {
            "model": wire_model,
            "modalities": ["text", "audio"],
            "stream": True,
            "messages": messages,
        }
        if output_format == "wav":
            payload["response_format"] = {"type": "audio", "mime_type": "audio/wav"}
        if temperature is not None:
            payload["temperature"] = max(0.0, min(2.0, float(temperature)))
        if top_p is not None:
            payload["top_p"] = max(0.0, min(1.0, float(top_p)))
        if seed is not None:
            payload["seed"] = int(seed)

        t0 = time.monotonic()
        audio_chunks: list[bytes] = []
        text_parts: list[str] = []
        reasoning_details: list[dict[str, Any]] = []
        usage: dict[str, Any] = {}
        finish_reason = ""
        client_http = getattr(self.llm, "_http", None)

        async def _stream_once(req_payload: dict[str, Any]) -> tuple[int, str]:
            nonlocal finish_reason, usage
            audio_chunks.clear()
            text_parts.clear()
            reasoning_details.clear()
            usage = {}
            finish_reason = ""

            if client_http is not None:
                stream_cm = client_http.stream("POST", url, headers=headers, json=req_payload, timeout=timeout_sec)
            else:
                stream_cm = httpx.AsyncClient(timeout=timeout_sec).stream("POST", url, headers=headers, json=req_payload)

            async with stream_cm as resp:
                if resp.status_code != 200:
                    err_body = (await resp.aread()).decode("utf-8", errors="replace")
                    return resp.status_code, err_body
                async for line in resp.aiter_lines():
                    if not line:
                        continue
                    if not line.startswith("data: "):
                        continue
                    raw = line[6:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        chunk = json.loads(raw)
                    except Exception:
                        continue
                    if isinstance(chunk.get("error"), dict) and chunk["error"]:
                        err_msg = json.dumps(chunk["error"], ensure_ascii=False)
                        return 400, err_msg
                    if isinstance(chunk.get("usage"), dict) and chunk["usage"]:
                        usage = chunk["usage"]
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    ch0 = choices[0] or {}
                    fr = ch0.get("finish_reason")
                    if fr:
                        finish_reason = str(fr)
                        if finish_reason == "error":
                            return 500, json.dumps(ch0, ensure_ascii=False)
                    delta = ch0.get("delta") or ch0.get("message") or {}
                    c_txt = delta.get("content")
                    if isinstance(c_txt, str) and c_txt:
                        text_parts.append(c_txt)
                    rd = delta.get("reasoning_details")
                    if isinstance(rd, list) and rd:
                        reasoning_details.extend(x for x in rd if isinstance(x, dict))
                    aud = delta.get("audio")
                    if isinstance(aud, dict):
                        b64_part = aud.get("data")
                        if isinstance(b64_part, str) and b64_part:
                            # CRITICAL: decode each SSE chunk independently to prevent padding corruption!
                            audio_chunks.append(base64.b64decode(b64_part))
            return 200, ""

        status_code, err_body = await _stream_once(payload)
        # If upstream rejected `response_format` on WAV request, retry once cleanly as MP3 and convert locally
        if status_code == 400 and "response_format" in payload and "prohibited_content" not in err_body.lower():
            payload.pop("response_format", None)
            status_code, err_body = await _stream_once(payload)

        lat_ms = int((time.monotonic() - t0) * 1000)
        if status_code != 200:
            self.llm._dispatch_usage(
                subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False, error=f"HTTP {status_code}: {err_body[:180]}"
            )
            raise RuntimeError(_format_lyria_error(status_code, err_body))

        audio_bytes = b"".join(audio_chunks)
        if not audio_bytes or len(audio_bytes) < 512:
            self.llm._dispatch_usage(
                subsystem="music_gen", model=full_model, latency_ms=lat_ms, ok=False, error="empty_audio_stream"
            )
            raise RuntimeError(
                f"Lyria 4 завершила ответ без аудиоданных (finish_reason={finish_reason or 'unknown'}). "
                f"Текст ответа: {''.join(text_parts)[:240]}"
            )

        song_plan = "".join(text_parts).strip()
        in_tok = int(usage.get("prompt_tokens") or 0)
        out_tok = int(usage.get("completion_tokens") or 0)
        cost_usd = float(usage.get("cost") or 0.10)
        self.llm._dispatch_usage(
            subsystem="music_gen",
            model=full_model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            latency_ms=lat_ms,
            ok=True,
        )
        return {
            "audio_bytes": audio_bytes,
            "song_plan": song_plan,
            "reasoning_details": reasoning_details,
            "model": full_model,
            "latency_ms": lat_ms,
            "cost_usd": cost_usd,
            "usage": usage,
            "finish_reason": finish_reason,
        }

    async def _prepare_instrumental_ref(
        self,
        executor: Any,
        *,
        ref_message_id: int = 0,
        ref_media_id: int = 0,
        ref_workspace_path: str = "",
        ref_track_id: int = 0,
        ref_url: str = "",
    ) -> tuple[Path, str, float, str]:
        """Extract and normalize an audio reference clip (3s..307s) into `self.refs_dir`.
        Supports chat message, URL (YouTube/SoundCloud/TikTok/direct MP3), media_vault, workspace file, or prior track.
        Returns (saved_path, audio_format ('mp3'|'wav'), duration_sec, ref_label)."""
        c = executor.ctx
        raw_bytes: bytes = b""
        src_ext = "bin"
        ref_label = ""

        if ref_track_id and int(ref_track_id) > 0:
            tr = await self._resolve_target_track(c, raw_tid=ref_track_id)
            if not tr:
                raise ValueError(f"Трек #{ref_track_id} не найден в этом чате.")
            fp = Path(str(tr.get("audio_path") or ""))
            if not fp.is_file():
                raise ValueError(f"Аудиофайл трека #{ref_track_id} отсутствует на диске.")
            from .tool_domains._shared import safe_read_workspace
            raw_bytes = safe_read_workspace(fp, root=fp.parent)
            src_ext = fp.suffix.lstrip(".") or "mp3"
            ref_label = f"трек #{tr['id']} «{tr.get('title') or ''}»"
        elif (ref_url or "").strip():
            from .video_studio import download_external_media
            dl_dir = self.refs_dir / "dl_cache"
            dl_dir.mkdir(parents=True, exist_ok=True)
            dl_res = await download_external_media(ref_url.strip(), cache_dir=dl_dir, audio_only=True)
            if not dl_res.get("ok") or not dl_res.get("path"):
                raise ValueError(f"Не удалось скачать аудио по ссылке: {dl_res.get('error') or 'ошибка загрузки'}")
            fp = Path(str(dl_res["path"]))
            raw_bytes = await asyncio.to_thread(fp.read_bytes)
            src_ext = fp.suffix.lstrip(".") or "mp3"
            ref_label = f"URL «{str(dl_res.get('title') or ref_url.strip())[:80]}»"
        elif ref_media_id and int(ref_media_id) > 0:
            item = await executor._get_visible_media(int(ref_media_id))
            if not item:
                raise ValueError(f"Медиа #{ref_media_id} не найдено в сейфе этого чата.")
            fp = Path(str(item.get("file_path") or ""))
            if not fp.is_file():
                raise ValueError(f"Файл медиа #{ref_media_id} отсутствует на диске.")
            raw_bytes = fp.read_bytes()
            src_ext = fp.suffix.lstrip(".") or "bin"
            ref_label = f"медиа-сейф #{ref_media_id} ({item.get('title') or ''})"
        elif (ref_workspace_path or "").strip():
            fp, raw_bytes = executor._read_ws_file(ref_workspace_path.strip())
            src_ext = fp.suffix.lstrip(".") or "bin"
            ref_label = f"файл песочницы {fp.name}"
        else:
            mid = int(ref_message_id or 0) or int(c.reply_to_id or 0)
            if not mid:
                raise ValueError(
                    "Укажи источник аудио-референса: `ref_message_id` (или реплай на аудио/видео), "
                    "`ref_url` (YouTube/SoundCloud/MP3), `ref_media_id`, `ref_workspace_path` или `ref_track_id`."
                )
            if c.client is None:
                raise ValueError("Telegram-клиент недоступен для скачивания референс-аудио.")
            msg = await c.client.get_messages(c.chat_id, ids=mid)
            if not msg or not getattr(msg, "media", None):
                raise ValueError(f"В сообщении #{mid} нет аудио или видео для референса.")
            raw_bytes = await executor._download_msg_media(msg, max_bytes=35 * 1024 * 1024, thumb=False)
            if not raw_bytes:
                raise ValueError(f"Не удалось скачать медиа из сообщения #{mid}.")
            ref_label = f"сообщение #{mid}"

        if not raw_bytes or len(raw_bytes) < 512:
            raise ValueError(f"Референс-аудио ({ref_label}) пустое или повреждено.")

        with tempfile.TemporaryDirectory(prefix="slavik_lyria_ref_") as td:
            inp = Path(td) / f"in.{src_ext}"
            inp.write_bytes(raw_bytes)
            probe = await _ffprobe_audio(inp)
            dur = float(probe.get("duration_sec") or 0.0)
            if dur > 0.0 and dur < LYRIA_MIN_REF_SEC:
                raise ValueError(
                    f"Аудио-референс слишком короткий ({dur:.1f}с) — Lyria 4 требует минимум 3 секунды."
                )

            out_uid = f"ref_{int(c.chat_id)}_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            # Keep compact WAV if input is already WAV <= 8MB and <= 307s, else normalize to clean 48kHz stereo MP3
            if (
                raw_bytes[:4] == b"RIFF"
                and len(raw_bytes) <= 8 * 1024 * 1024
                and (dur <= 0.0 or dur <= LYRIA_MAX_REF_SEC)
            ):
                dst = self.refs_dir / f"{out_uid}.wav"
                dst.write_bytes(raw_bytes)
                return dst, "wav", dur, ref_label

            dst = self.refs_dir / f"{out_uid}.mp3"
            cmd = [
                "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(inp), "-vn", "-t", f"{LYRIA_MAX_REF_SEC - 2.0:.1f}",
                "-ar", "48000", "-ac", "2", "-c:a", "libmp3lame", "-b:a", "192k",
                str(dst),
            ]
            p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                rc = await asyncio.wait_for(p.wait(), timeout=45.0)
            except asyncio.TimeoutError:
                p.kill()
                raise RuntimeError("Таймаут конвертации аудио-референса через ffmpeg.")
            if rc != 0 or not dst.is_file() or dst.stat().st_size < 512:
                raise RuntimeError(f"Не удалось извлечь аудиодорожку из референса ({ref_label}).")
            if dst.stat().st_size > LYRIA_MAX_REF_BYTES:
                dst.unlink(missing_ok=True)
                raise ValueError("Референс-аудио превышает лимит размера (18 МБ).")
            probe_out = await _ffprobe_audio(dst)
            out_dur = float(probe_out.get("duration_sec") or dur)
            if out_dur > 0.0 and out_dur < LYRIA_MIN_REF_SEC:
                dst.unlink(missing_ok=True)
                raise ValueError(f"Аудио-референс слишком короткий ({out_dur:.1f}с) — Lyria 4 требует минимум 3 секунды.")
            return dst, "mp3", out_dur, ref_label

    async def _prepare_image_ref_url(
        self,
        executor: Any,
        *,
        ref_image_url: str = "",
        ref_image_msg_id: int = 0,
        ref_image_media_id: int = 0,
        ref_image_workspace_path: str = "",
    ) -> tuple[str, str]:
        """Resolve an optional visual reference into a public HTTPS URL for `google/lyria-3.5` (image_to_music)."""
        c = executor.ctx
        u_raw = str(ref_image_url or "").strip()
        if u_raw.startswith(("http://", "https://")):
            from .netguard import assert_public_url
            await assert_public_url(u_raw)
            return u_raw, f"URL {u_raw[:80]}"

        raw_img = b""
        ext = "jpg"
        lbl = ""
        if ref_image_media_id and int(ref_image_media_id) > 0:
            item = await executor._get_visible_media(int(ref_image_media_id))
            if not item:
                raise ValueError(f"Картинка #{ref_image_media_id} не найдена в медиа-сейфе.")
            fp = Path(str(item.get("file_path") or ""))
            if not fp.is_file():
                raise ValueError(f"Файл картинки #{ref_image_media_id} отсутствует на диске.")
            raw_img = fp.read_bytes()
            ext = fp.suffix.lstrip(".").lower() or "jpg"
            lbl = f"медиа-сейф #{ref_image_media_id}"
        elif (ref_image_workspace_path or "").strip():
            fp, raw_img = executor._read_ws_file(ref_image_workspace_path.strip())
            ext = fp.suffix.lstrip(".").lower() or "jpg"
            lbl = f"файл {fp.name}"
        elif ref_image_msg_id and int(ref_image_msg_id) > 0:
            if c.client is None:
                raise ValueError("Telegram-клиент недоступен для скачивания референс-картинки.")
            msg = await c.client.get_messages(c.chat_id, ids=int(ref_image_msg_id))
            if not msg or not getattr(msg, "media", None):
                raise ValueError(f"В сообщении #{ref_image_msg_id} нет изображения.")
            raw_img = await executor._download_msg_media(msg, max_bytes=12 * 1024 * 1024, thumb=False)
            lbl = f"фото #{ref_image_msg_id}"
        else:
            return "", ""

        if not raw_img or len(raw_img) < 128:
            raise ValueError(f"Не удалось прочитать изображение ({lbl}).")
        tmp_img = self.refs_dir / f"img_{int(c.chat_id)}_{int(time.time())}_{uuid.uuid4().hex[:6]}.{ext}"
        tmp_img.write_bytes(raw_img)
        mime_i = "image/png" if ext == "png" else ("image/webp" if ext == "webp" else "image/jpeg")
        try:
            pub_u = await self._upload_ephemeral_file(tmp_img, mime_type=mime_i)
            return pub_u, lbl
        finally:
            tmp_img.unlink(missing_ok=True)

    async def _acquire_music_quota(self, executor: Any) -> tuple[bool, str, Optional[Any]]:
        """Atomically check and reserve 1 Lyria 4 song slot via QuotaManager (fully decoupled from art/msg quotas).
        Always call `_refund_music_quota` if generation/validation fails so the user never loses their 1 song."""
        c = executor.ctx
        if not int(c.chat.get("allow_music", 1)):
            return False, "Генерация музыки Lyria 4 отключена в настройках этого чата.", None
        if c.quotas is not None and hasattr(c.quotas, "check_and_consume"):
            from .quotas import format_quota_denial_reason
            q_dec = await c.quotas.check_and_consume(
                c.chat_id, c.quota_user_id, kind="music", is_dm=bool(c.is_dm)
            )
            if not q_dec.allowed:
                return False, format_quota_denial_reason(q_dec), q_dec
            return True, "", q_dec
        # Fallback when QuotaManager is omitted (isolated unit tests)
        if c.is_owner and not int(c.chat.get("limit_owner", 0)):
            return True, "", None
        now_loc = datetime.now(TZ_LOCAL)
        day_start = now_loc.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        chat_lim = int(c.chat.get("daily_music_limit") or 0)
        raw_user_lim = c.chat.get("user_daily_music_limit")
        user_lim = 3 if raw_user_lim is None else max(0, int(raw_user_lim))
        if chat_lim > 0:
            chat_used = await c.db.count_music_tracks_since(c.chat_id, day_start)
            if chat_used >= chat_lim:
                return False, f"Дневной лимит песен Lyria 4 для этого чата исчерпан ({chat_used}/{chat_lim}).", None
        user_used = await c.db.count_music_tracks_since(c.chat_id, day_start, user_id=c.quota_user_id)
        if user_used >= user_lim:
            return False, f"Личный дневной лимит песен Lyria 4 исчерпан ({user_used}/{user_lim}).", None
        return True, "", None

    @staticmethod
    async def _refund_music_quota(c: Any, q_dec: Optional[Any]) -> None:
        if q_dec is not None and c.quotas is not None and hasattr(c.quotas, "refund_music"):
            try:
                await c.quotas.refund_music(c.chat_id, c.quota_user_id, q_dec)
            except Exception:
                pass

    async def execute_tool(self, executor: Any, args: dict[str, Any]) -> str:
        c = executor.ctx
        action = str(args.get("action") or "generate").strip().lower()
        if action not in VALID_ACTIONS:
            set_call_ok(False)
            return f"Неизвестный action='{action}'. Доступны: {', '.join(sorted(VALID_ACTIONS))}."

        target = getattr(c, "output_target", None)
        project = isinstance(target, ProjectTarget)
        # ---- Read-only inspection: list_tracks / get_track ----
        if action == "list_tracks":
            rows = [r for r in await c.db.list_recent_music_tracks(c.chat_id, limit=12) if _track_visible(c, r)]
            if not rows:
                return "В этом чате пока нет сгенерированных треков Lyria 4."
            lines = ["Треки Lyria 4 в этом чате:"]
            for r in rows:
                p_bit = f" (правка трека #{r['parent_track_id']}, ход {r['turn_number']})" if r.get("parent_track_id") else ""
                m_bit = f" | msg=#{r['msg_id']}" if r.get("msg_id") else " | не отправлен в чат"
                lines.append(
                    f"• track_id={r['id']} | «{r.get('title') or 'Без названия'}» "
                    f"({float(r.get('duration_sec') or 0):.1f}с, {r.get('mode')}{p_bit}{m_bit})"
                )
            return "\n".join(lines)

        if action == "get_track":
            raw_tid = args.get("track_id")
            emid = int(args.get("edit_msg_id") or 0)
            tr = await self._resolve_target_track(c, raw_tid=raw_tid, edit_msg_id=emid)
            if not tr:
                set_call_ok(False)
                return "Трек не найден. Вызови generate_music(action='list_tracks'), чтобы увидеть доступные track_id."
            fp = Path(str(tr.get("audio_path") or "")) if tr.get("audio_path") else None
            has_file = bool(fp and fp.is_file())
            sent_ids: list[int] = []
            ws_copied = ""
            if project and has_file:
                from .tool_domains._shared import safe_read_workspace
                data = await asyncio.to_thread(safe_read_workspace, fp, root=fp.parent)
                result = await stage_bytes(c, data, "music", fp.suffix, filename=f"track_{tr['id']}{fp.suffix}",
                                           mime=tr["mime_type"], track_id=tr["id"], title=tr["title"],
                                           duration_sec=tr["duration_sec"])
                return json.dumps(dict(result, sent_ids=[], sent_to_chat=False, has_audio_file=True,
                                       workspace_path=result["path"]), ensure_ascii=False)
            # Honor explicit send_to_chat=True on get_track (#7426 fix!)
            if args.get("send_to_chat") is True and has_file and c.client is not None and c.sender is not None:
                try:
                    as_voice_gt = bool(args.get("as_voice", False))
                    raw_bytes = await asyncio.to_thread(fp.read_bytes)
                    bio = io.BytesIO(raw_bytes)
                    ext_gt = fp.suffix.lower() or ".mp3"
                    safe_t = re.sub(r"[^A-Za-zА-Яа-яЁё0-9_-]+", "_", str(tr.get("title") or f"track_{tr['id']}"))[:48].strip("_") or f"track_{tr['id']}"
                    bio.name = f"{safe_t}{ext_gt}"
                    attrs: list[Any] = [
                        DocumentAttributeAudio(
                            duration=max(1, int(round(float(tr.get("duration_sec") or 30.0)))),
                            voice=as_voice_gt,
                            title=str(tr.get("title") or "Slavik Track")[:64],
                            performer="Slavik",
                        )
                    ]
                    sent_id = await c.sender.send_file_safe(
                        c.client,
                        c.chat_id,
                        bio,
                        caption=f"🎵 {tr.get('title') or 'Трек'}" if not as_voice_gt else "",
                        reply_to=c.reply_to_id,
                        thread_id=c.thread_id,
                        action=("record-audio" if as_voice_gt else "audio"),
                        attributes=attrs,
                    )
                    if sent_id:
                        sent_ids.append(int(sent_id))
                        c.sent_media_in_turn = True
                except Exception as send_e:
                    log.warning("generate_music get_track send_to_chat failed: %s", send_e)
            copy_ws_gt = str(args.get("copy_to_workspace") or "").strip()
            if copy_ws_gt and has_file and c.sandbox is not None:
                try:
                    raw_b = await asyncio.to_thread(fp.read_bytes)
                    from .sandbox_repl import scope_for
                    dest_gt = c.sandbox.resolve_workspace_path(scope_for(c), copy_ws_gt, is_owner=c.is_owner, for_write=True)
                    dest_gt.parent.mkdir(parents=True, exist_ok=True)
                    await asyncio.to_thread(dest_gt.write_bytes, raw_b)
                    ws_copied = f"/workspace/{dest_gt.name}"
                except Exception as ws_e:
                    log.warning("generate_music get_track copy_to_workspace failed: %s", ws_e)
            return json.dumps(
                {
                    "ok": True,
                    "track_id": tr["id"],
                    "msg_id": tr["msg_id"],
                    "parent_track_id": tr["parent_track_id"],
                    "turn_number": tr["turn_number"],
                    "title": tr["title"],
                    "mode": tr["mode"],
                    "duration_sec": tr["duration_sec"],
                    "mime_type": tr["mime_type"],
                    "has_audio_file": has_file,
                    "sent_ids": sent_ids,
                    **({"workspace_path": ws_copied} if ws_copied else {}),
                    "ref_summary": tr["ref_summary"],
                    "prompt": tr["prompt"],
                    "song_plan_and_lyrics": tr["song_plan"][:3500],
                },
                ensure_ascii=False,
            )

        # ---- Generative / editing actions ----
        allowed, deny_msg, q_dec = await self._acquire_music_quota(executor)
        if not allowed:
            set_call_ok(False)
            record_call_effect("status", "quota_denied")
            return f"ОТКАЗ: {deny_msg}"

        raw_prompt = str(args.get("prompt") or "").strip()
        lyrics = str(args.get("lyrics") or "").strip()
        instrumental = bool(args.get("instrumental", False))
        language = str(args.get("language") or "").strip()
        vocal_style = str(args.get("vocal_style") or "").strip()
        duration_sec = int(args.get("duration_sec") or 0)
        bpm = int(args.get("bpm") or 0)
        musical_key = str(args.get("musical_key") or "").strip()
        time_signature = int(args.get("time_signature") or 0)
        strength = args.get("strength")
        steps = args.get("steps")
        structure = str(args.get("structure") or "").strip()
        edit_kind = str(args.get("edit_kind") or "").strip().lower()
        if edit_kind not in VALID_EDIT_KINDS:
            edit_kind = "general"
        time_range = str(args.get("time_range") or "").strip()
        stem = str(args.get("stem") or "").strip()
        ref_url = str(args.get("ref_url") or "").strip()
        ref_image_url_arg = str(args.get("ref_image_url") or "").strip()
        ref_image_msg_id = int(args.get("ref_image_msg_id") or 0)
        ref_image_media_id = int(args.get("ref_image_media_id") or 0)
        ref_image_ws_path = str(args.get("ref_image_workspace_path") or "").strip()
        has_image_ref = bool(ref_image_url_arg or ref_image_msg_id or ref_image_media_id or ref_image_ws_path)
        explicit_model_arg = normalize_music_model_spec(str(args.get("model") or ""))
        output_format = str(args.get("output_format") or "mp3").strip().lower()
        if output_format not in ("mp3", "wav"):
            output_format = "mp3"
        as_voice = bool(args.get("as_voice", False))
        send_to_chat = bool(args.get("send_to_chat", True))
        copy_to_ws = str(args.get("copy_to_workspace") or "").strip()
        temperature = args.get("temperature")
        top_p = args.get("top_p")
        seed = args.get("seed")
        explicit_title = str(args.get("title") or "").strip()
        performer = str(args.get("performer") or "Славик").strip()[:64] or "Славик"
        caption = str(args.get("caption") or "").strip()

        if action == "generate" and not (raw_prompt or lyrics or has_image_ref):
            await self._refund_music_quota(c, q_dec)
            set_call_ok(False)
            return "Ошибка: укажи `prompt` (описание стиля/темы трека) и/или `lyrics` (текст песни)."

        configured_model = (
            str(c.chat.get("music_model_override") or "").strip()
            or str(await c.db.get_setting("music_model", getattr(c.settings, "default_music_model", DEFAULT_MUSIC_MODEL)) or "").strip()
            or DEFAULT_MUSIC_MODEL
        )
        has_ng_key = bool(str(getattr(self.settings, "nanogpt_api_key", "") or "").strip())
        has_or_key = bool(str(getattr(self.settings, "openrouter_api_key", "") or "").strip())

        final_prompt = build_lyria_prompt(
            action=("edit" if action == "cover" else action),
            prompt=raw_prompt,
            lyrics=lyrics,
            instrumental=instrumental,
            language=language,
            vocal_style=vocal_style,
            duration_sec=duration_sec,
            bpm=bpm,
            musical_key=musical_key,
            structure=structure,
            edit_kind=("cover" if action == "cover" else edit_kind),
            time_range=time_range,
            stem=stem,
        )

        parent_track_id = 0
        turn_number = 1
        ref_summary = ""
        api_messages: list[dict[str, Any]] = []
        persist_messages: list[dict[str, Any]] = []
        ref_audio_path: Optional[Path] = None
        ref_audio_dur: float = 0.0
        parent_has_or_sig: bool = False
        resolved_image_url = ""

        # Check whether caller supplied an explicit external audio ref (for cover / edit / style_reference / direct_arrange)
        has_explicit_ext_ref = bool(
            int(args.get("ref_message_id") or 0)
            or int(args.get("ref_media_id") or 0)
            or str(args.get("ref_workspace_path") or "").strip()
            or int(args.get("ref_track_id") or 0)
            or ref_url
        )

        if action == "edit":
            parent = None
            if not has_explicit_ext_ref or args.get("track_id") or int(args.get("edit_msg_id") or 0):
                parent = await self._resolve_target_track(
                    c, raw_tid=args.get("track_id"), edit_msg_id=int(args.get("edit_msg_id") or 0)
                )
            if parent is not None:
                parent_track_id = int(parent["id"])
                turn_number = int(parent.get("turn_number") or 1) + 1
                ref_summary = f"edit #{parent_track_id} ({edit_kind or 'general'})"
                prev_saved = list(parent.get("messages") or [])
                parent_has_or_sig = any(
                    isinstance(m, dict) and bool(m.get("reasoning_details"))
                    for m in prev_saved
                )
                p_fp = Path(str(parent.get("audio_path") or ""))
                if p_fp.is_file():
                    ref_audio_path = p_fp
                    ref_audio_dur = float(parent.get("duration_sec") or 0.0)
                if prev_saved:
                    persist_messages = copy.deepcopy(prev_saved) + [{"role": "user", "content": final_prompt}]
                    api_messages = _rehydrate_messages_for_api(persist_messages)
                else:
                    api_messages = [{"role": "user", "content": final_prompt}]
                    persist_messages = copy.deepcopy(api_messages)
            elif has_explicit_ext_ref or int(c.reply_to_id or 0) > 0:
                try:
                    ref_path, ref_fmt, ref_dur, ref_lbl = await self._prepare_instrumental_ref(
                        executor,
                        ref_message_id=int(args.get("ref_message_id") or 0),
                        ref_media_id=int(args.get("ref_media_id") or 0),
                        ref_workspace_path=str(args.get("ref_workspace_path") or ""),
                        ref_track_id=int(args.get("ref_track_id") or 0),
                        ref_url=ref_url,
                    )
                except Exception as re_err:
                    await self._refund_music_quota(c, q_dec)
                    set_call_ok(False)
                    return f"Ошибка подготовки аудио для редакции: {re_err}"
                ref_audio_path = ref_path
                ref_audio_dur = ref_dur
                ref_summary = f"edit({edit_kind or 'general'}): {ref_lbl} ({ref_dur:.1f}с)"
                api_messages = [{"role": "user", "content": final_prompt}]
                persist_messages = copy.deepcopy(api_messages)
            else:
                await self._refund_music_quota(c, q_dec)
                set_call_ok(False)
                return (
                    "Не найден трек для редактирования. Укажи `track_id`, `edit_msg_id`, `ref_message_id`, `ref_url` "
                    "или проверь список через `generate_music(action='list_tracks')`."
                )
        elif action in ("cover", "style_reference", "direct_arrange"):
            eff_ref_tid = int(args.get("ref_track_id") or 0)
            if not eff_ref_tid and action == "cover" and (args.get("track_id") or int(args.get("edit_msg_id") or 0)):
                parent_cov = await self._resolve_target_track(
                    c, raw_tid=args.get("track_id"), edit_msg_id=int(args.get("edit_msg_id") or 0)
                )
                if parent_cov:
                    eff_ref_tid = int(parent_cov["id"])
                    parent_track_id = eff_ref_tid
                    turn_number = int(parent_cov.get("turn_number") or 1) + 1
            try:
                ref_path, ref_fmt, ref_dur, ref_lbl = await self._prepare_instrumental_ref(
                    executor,
                    ref_message_id=int(args.get("ref_message_id") or 0),
                    ref_media_id=int(args.get("ref_media_id") or 0),
                    ref_workspace_path=str(args.get("ref_workspace_path") or ""),
                    ref_track_id=eff_ref_tid,
                    ref_url=ref_url,
                )
            except Exception as re_err:
                await self._refund_music_quota(c, q_dec)
                set_call_ok(False)
                return f"Ошибка подготовки аудио-референса: {re_err}"
            ref_audio_path = ref_path
            ref_audio_dur = ref_dur
            ref_summary = f"{action}: {ref_lbl} ({ref_dur:.1f}с, {ref_fmt})"
            ref_b64 = base64.b64encode(ref_path.read_bytes()).decode("ascii")
            api_messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": final_prompt},
                        {"type": "input_audio", "input_audio": {"data": ref_b64, "format": ref_fmt}},
                    ],
                }
            ]
            persist_messages = [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": final_prompt},
                        {"type": "_slavik_ref_audio_file", "path": str(ref_path), "format": ref_fmt},
                    ],
                }
            ]
        else:
            api_messages = [{"role": "user", "content": final_prompt}]
            persist_messages = copy.deepcopy(api_messages)
            if has_image_ref:
                try:
                    resolved_image_url, img_lbl = await self._prepare_image_ref_url(
                        executor,
                        ref_image_url=ref_image_url_arg,
                        ref_image_msg_id=ref_image_msg_id,
                        ref_image_media_id=ref_image_media_id,
                        ref_image_workspace_path=ref_image_ws_path,
                    )
                    if img_lbl:
                        ref_summary = f"image_to_music: {img_lbl}"
                except Exception as ie_err:
                    await self._refund_music_quota(c, q_dec)
                    set_call_ok(False)
                    return f"Ошибка подготовки картинки-референса: {ie_err}"

        # Smart model selection (explicit `model` always wins; else auto-routes cleanly by capability & keys)
        prefer_nanogpt_cfg = configured_model.lower().startswith("nanogpt/") or (has_ng_key and not has_or_key)
        if explicit_model_arg:
            music_model = explicit_model_arg
        elif action == "generate":
            if resolved_image_url and has_ng_key:
                music_model = "nanogpt/google/lyria-3.5"
            else:
                music_model = configured_model
        elif action == "cover":
            music_model = "nanogpt/ACE-Step-v1.5-XL-Turbo" if has_ng_key else configured_model
        elif action in ("style_reference", "direct_arrange"):
            music_model = "nanogpt/ACE-Step-v1.5-XL-Turbo" if (prefer_nanogpt_cfg and has_ng_key) else configured_model
        elif action == "edit":
            if edit_kind in ("stem_isolate", "stem_remove", "stem_add", "stem_swap") and parent_has_or_sig and has_or_key:
                music_model = "openrouter/google/lyria-4"
            elif has_ng_key and (prefer_nanogpt_cfg or not parent_has_or_sig or not has_or_key):
                music_model = "nanogpt/ACE-Step-v1.5-XL-Turbo"
            else:
                music_model = configured_model
        else:
            music_model = configured_model

        use_nanogpt = music_model.lower().startswith("nanogpt/") or (has_ng_key and not has_or_key)

        if use_nanogpt and not has_ng_key:
            await self._refund_music_quota(c, q_dec)
            set_call_ok(False)
            return f"Модель `{music_model}` требует `NANOGPT_API_KEY`, который не настроен."
        if (not use_nanogpt) and action == "edit" and not parent_has_or_sig and not has_ng_key:
            await self._refund_music_quota(c, q_dec)
            set_call_ok(False)
            return f"У трека #{parent_track_id} нет OpenRouter `thought_signature`, а NanoGPT не настроен."
        if use_nanogpt and edit_kind in ("stem_isolate", "stem_remove", "stem_add", "stem_swap") and not has_or_key:
            await self._refund_music_quota(c, q_dec)
            set_call_ok(False)
            return (
                f"Изоляция/удаление отдельного стема (`{edit_kind}`) поддерживается только в OpenRouter Lyria 4 с сохранённой цепочкой. "
                "На NanoGPT (`ACE-Step`) доступны `cover`, `inpaint`/`repaint` по `time_range`, `extend` и `prepend`."
            )

        try:
            if use_nanogpt:
                ng_spec = music_model if music_model.lower().startswith("nanogpt/") else "nanogpt/google/lyria-4"
                gen = await self.call_nanogpt_music(
                    model_spec=ng_spec,
                    action=action,
                    edit_kind=edit_kind,
                    prompt=final_prompt,
                    raw_prompt=raw_prompt,
                    lyrics=lyrics,
                    instrumental=instrumental,
                    language=language,
                    duration_sec=duration_sec,
                    bpm=bpm,
                    musical_key=musical_key,
                    time_signature=time_signature,
                    strength=(float(strength) if strength is not None else None),
                    steps=(int(steps) if steps is not None else None),
                    time_range=time_range,
                    seed=(int(seed) if seed is not None else None),
                    output_format=output_format,
                    ref_audio_path=ref_audio_path,
                    ref_audio_dur=ref_audio_dur,
                    ref_image_url=resolved_image_url,
                )
            else:
                or_spec = music_model if not music_model.lower().startswith("nanogpt/") else DEFAULT_MUSIC_MODEL
                try:
                    gen = await self.call_lyria_openrouter(
                        messages=api_messages,
                        model_spec=or_spec,
                        output_format=output_format,
                        temperature=(float(temperature) if temperature is not None else None),
                        top_p=(float(top_p) if top_p is not None else None),
                        seed=(int(seed) if seed is not None else None),
                    )
                except Exception as or_err:
                    err_l = str(or_err).lower()
                    if has_ng_key and any(k in err_l for k in ("402", "кредит", "insufficient", "openrouter_api_key")):
                        fb_spec = "nanogpt/google/lyria-4" if action == "generate" else "nanogpt/ACE-Step-v1.5-XL-Turbo"
                        log.info("Music OpenRouter failed (%s); falling back to %s", str(or_err)[:120], fb_spec)
                        gen = await self.call_nanogpt_music(
                            model_spec=fb_spec,
                            action=action,
                            edit_kind=edit_kind,
                            prompt=final_prompt,
                            raw_prompt=raw_prompt,
                            lyrics=lyrics,
                            instrumental=instrumental,
                            language=language,
                            duration_sec=duration_sec,
                            bpm=bpm,
                            musical_key=musical_key,
                            time_signature=time_signature,
                            strength=(float(strength) if strength is not None else None),
                            steps=(int(steps) if steps is not None else None),
                            time_range=time_range,
                            seed=(int(seed) if seed is not None else None),
                            output_format=output_format,
                            ref_audio_path=ref_audio_path,
                            ref_audio_dur=ref_audio_dur,
                            ref_image_url=resolved_image_url,
                        )
                    else:
                        raise
        except Exception as e:
            await self._refund_music_quota(c, q_dec)
            set_call_ok(False)
            record_call_effect("status", "provider_error")
            await c.db.log_audit(
                "music_gen_error",
                chat_id=c.chat_id,
                user_id=c.sender_id,
                model=music_model,
                summary=f"{action}/{edit_kind}: {raw_prompt[:100]}",
                error=str(e)[:400],
            )
            return f"Не удалось сгенерировать/отредактировать трек ({music_model}): {e}"

        audio_bytes: bytes = gen["audio_bytes"]
        song_plan: str = gen["song_plan"]
        reasoning_details: list[dict[str, Any]] = gen["reasoning_details"]
        det_ext, det_mime = _detect_audio_format(audio_bytes)
        title = explicit_title or _extract_title_from_plan(song_plan, raw_prompt)

        slug = _safe_filename_slug(title, "slavik_track")
        uid_hex = uuid.uuid4().hex[:8]
        output_dir = self.tracks_dir
        if project:
            # Conversion operates outside the writable mounts.
            output_dir = target.artifacts_dir.parent / "music"
            output_dir.mkdir(exist_ok=True)
        raw_path = output_dir / f"lyria_{int(c.chat_id)}_{int(time.time())}_{uid_hex}.{det_ext}"
        raw_path.write_bytes(audio_bytes)

        final_path = raw_path
        final_mime = det_mime
        if output_format == "wav" and det_ext != "wav":
            wav_path = raw_path.with_suffix(".wav")
            if await _convert_audio_file(raw_path, wav_path, target_fmt="wav"):
                final_path = wav_path
                final_mime = "audio/wav"
        elif as_voice:
            ogg_path = raw_path.with_suffix(".ogg")
            if await _convert_audio_file(raw_path, ogg_path, target_fmt="ogg"):
                final_path = ogg_path
                final_mime = "audio/ogg"

        probe = await _ffprobe_audio(final_path)
        dur_sec = float(probe.get("duration_sec") or 0.0)

        # Optional workspace export so python_repl / video_director can use the song directly
        ws_exported = ""
        if project:
            registry = registry_for(c)
            filename = final_path.name
            ref = await registry.run(registry.write_artifact, filename, final_path.read_bytes(),
                                     producer="music", mime=final_mime, title=title, duration_sec=dur_sec,
                                     source_refs=[parent_track_id] if parent_track_id else [])
            raw_path.unlink(missing_ok=True)
            final_path.unlink(missing_ok=True)
            final_path = target.artifacts_dir / filename
            ws_exported = ref["container_path"]
        elif copy_to_ws:
            try:
                ws_dir = Path(c.settings.db_path).parent / "sandboxes" / f"chat_{int(c.chat_id)}"
                ws_dir.mkdir(parents=True, exist_ok=True)
                ws_name = _safe_filename_slug(Path(copy_to_ws).stem, slug) + final_path.suffix
                ws_dst = ws_dir / ws_name
                shutil.copy2(final_path, ws_dst)
                ws_exported = f"/chat_workspace/{ws_name}"
            except Exception as wse:
                log.debug("music copy_to_workspace skipped: %s", wse)

        # Deliver to Telegram unless send_to_chat=False
        sent_msg_id = 0
        if not project and send_to_chat and c.client is not None and c.sender is not None:
            executor._consume_media_send()
            send_attrs: Optional[list[Any]] = None
            if as_voice and final_path.suffix.lower() == ".ogg":
                send_attrs = [DocumentAttributeAudio(duration=max(1, int(round(dur_sec))), voice=True)]
                tg_action = "record-audio"
            elif final_path.suffix.lower() == ".mp3":
                send_attrs = [
                    DocumentAttributeAudio(
                        duration=max(1, int(round(dur_sec))),
                        voice=False,
                        title=title[:64],
                        performer=performer[:64],
                    ),
                    DocumentAttributeFilename(file_name=f"{slug}.mp3"),
                ]
                tg_action = "document"
            else:
                send_attrs = [DocumentAttributeFilename(file_name=f"{slug}{final_path.suffix}")]
                tg_action = "document"

            cap_txt = caption[:1000] if caption else None
            sent_msg_id = int(
                await c.sender.send_file_safe(
                    c.client,
                    c.chat_id,
                    str(final_path),
                    caption=cap_txt,
                    reply_to=c.delivery_reply,
                    voice_note=bool(as_voice and final_path.suffix.lower() == ".ogg"),
                    action=tg_action,
                    attributes=send_attrs,
                    allow_tg_links=bool(c.chat.get("allow_tg_links", 1)),
                    thread_id=c.delivery_topic,
                )
                or 0
            )
            if sent_msg_id:
                c.sent_media_in_turn = True
                c.sent_voice_in_turn = True
                if cap_txt:
                    c.sent_media_caption_in_turn = True
                await executor._record_bot_media(
                    sent_msg_id,
                    "аудио-трек",
                    f"Трек ({gen['model']}) «{title}» ({dur_sec:.0f}с, {action}{f'/{edit_kind}' if edit_kind else ''})",
                    caption=(cap_txt or ""),
                )

        # Persist full multi-turn state (with reasoning_details = Part.thought_signature!) in SQLite
        assistant_turn: dict[str, Any] = {"role": "assistant", "content": song_plan}
        if reasoning_details:
            assistant_turn["reasoning_details"] = reasoning_details
        full_chain = persist_messages + [assistant_turn]

        track_id = await c.db.save_music_track(
            chat_id=c.chat_id,
            msg_id=sent_msg_id,
            user_id=c.quota_user_id,
            parent_track_id=parent_track_id,
            turn_number=turn_number,
            model=gen["model"],
            mode=(f"{action}:{edit_kind}" if (action == "edit" and edit_kind) else action),
            title=title,
            prompt=raw_prompt or final_prompt[:800],
            song_plan=song_plan,
            audio_path=str(final_path),
            mime_type=final_mime,
            duration_sec=dur_sec,
            ref_summary=ref_summary,
            messages=full_chain,
            cost_usd=float(gen["cost_usd"]),
        )
        if project:
            ref.update(track_id=track_id)
        await c.db.log_audit(
            "music_gen_ok",
            chat_id=c.chat_id,
            user_id=c.sender_id,
            model=gen["model"],
            latency_ms=int(gen["latency_ms"]),
            summary=f"track#{track_id} {action}/{edit_kind} «{title[:60]}» {dur_sec:.1f}s msg=#{sent_msg_id}",
        )
        emit_event(
            "music_generated",
            chat_id=c.chat_id,
            user_id=c.sender_id,
            msg_id=sent_msg_id or c.msg_id,
            ms=int(gen["latency_ms"]),
            ok=True,
            data={
                "track_id": track_id,
                "parent_track_id": parent_track_id,
                "turn_number": turn_number,
                "action": action,
                "edit_kind": edit_kind,
                "title": title,
                "duration_sec": dur_sec,
                "format": final_path.suffix.lstrip("."),
                "has_thought_signature": bool(reasoning_details),
                "sent_to_chat": bool(sent_msg_id),
                "cost_usd": gen["cost_usd"],
            },
        )
        record_call_effect("sent_msg_id", sent_msg_id)
        return json.dumps(
            {
                "ok": True,
                "track_id": track_id,
                "parent_track_id": parent_track_id,
                "turn_number": turn_number,
                "sent_msg_id": sent_msg_id,
                "sent_to_chat": bool(sent_msg_id),
                "title": title,
                "performer": performer,
                "duration_sec": dur_sec,
                "format": final_path.suffix.lstrip("."),
                "sample_rate": probe.get("sample_rate") or 48000,
                "channels": probe.get("channels") or 2,
                "model": gen["model"],
                "latency_ms": gen["latency_ms"],
                "cost_usd": gen["cost_usd"],
                "editable_next_turn": bool(reasoning_details or has_ng_key),
                "remaining_music_today": (int(q_dec.remaining_music) if q_dec is not None else None),
                "ref_summary": ref_summary,
                "workspace_path": ws_exported,
                **(staged(ref) if project else {}),
                "song_plan_and_lyrics": song_plan[:2600],
            },
            ensure_ascii=False,
        )

    async def _resolve_target_track(
        self, c: Any, *, raw_tid: Any = None, edit_msg_id: int = 0
    ) -> Optional[dict[str, Any]]:
        if edit_msg_id and int(edit_msg_id) > 0:
            tr = await c.db.get_music_track(c.chat_id, msg_id=int(edit_msg_id))
            if tr:
                return tr if _track_visible(c, tr) else None
        s_tid = str(raw_tid or "").strip().lower()
        if s_tid.isdigit() and int(s_tid) > 0:
            tr = await c.db.get_music_track(c.chat_id, track_id=int(s_tid))
            if tr:
                return tr if _track_visible(c, tr) else None
        if not s_tid and int(c.reply_to_id or 0) > 0:
            tr = await c.db.get_music_track(c.chat_id, msg_id=int(c.reply_to_id))
            if tr:
                return tr if _track_visible(c, tr) else None
        rows = await c.db.list_recent_music_tracks(c.chat_id, limit=30)
        return next((r for r in reversed(rows) if _track_visible(c, r)), None)


def format_recent_music_tracks_block(tracks: list[dict[str, Any]]) -> str:
    """Compact context block showing recent studio tracks in this chat so Slavik can edit/cover them by track_id / reply."""
    if not tracks:
        return ""
    lines = ["### НЕДАВНИЕ ПЕСНИ СТУДИИ В ЭТОМ ЧАТЕ (можно править/каверить через generate_music(action='edit'|'cover', track_id=...))"]
    for t in tracks[-3:]:
        m_s = f"msg=#{t['msg_id']}" if t.get("msg_id") else "черновик"
        p_s = f", правка #{t['parent_track_id']} (ход {t['turn_number']})" if t.get("parent_track_id") else ""
        lines.append(
            f"• track_id={t['id']} ({m_s}{p_s}) | «{str(t.get('title') or '')[:60]}» "
            f"| {float(t.get('duration_sec') or 0):.0f}с | {str(t.get('prompt') or '')[:110]}"
        )
    return "\n".join(lines)
