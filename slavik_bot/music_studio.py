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

TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "generate_music",
        "description": (
            "КОГДА: создать или отредактировать полноценную песню/трек в студии Google Lyria 4 (48 кГц стерео, 45с–5 мин, MP3/WAV; "
            "отдельная музыкальная студия поверх send_voice). Умеет: "
            "1) `generate` — новая песня (свои/авто-тексты, любой язык, вокал/инструментал, BPM, тональность, таймкоды); "
            "2) `style_reference` — новый трек по стилю/груву инструментального рефа; "
            "3) `direct_arrange` — аранжировка/ремикс/добавление вокала строго по таймлайну загруженного инструментала (без вокала в исходнике, 3с–5мин); "
            "4) `edit` — многоходовое редактирование прошлого трека Lyria по `track_id`/`edit_msg_id`/`'last'` "
            "(inpaint по таймкоду, extend/prepend/insert, single-stem isolate/remove/add/swap 1 стем за вызов, cover/смена жанра, правка/перевод текста); "
            "5) `list_tracks`/`get_track` — список и тексты прошлых треков чата. "
            "Перед созданием песни рекомендуется прочесть `read_skill(names=['songwriting_and_genres', 'lyria_music_studio'])` — "
            "там матрица жанров, приёмы анти-слоп лирики и техника промптинга Lyria 4 (у участников отдельный лимит — 1 песня/день, делай сразу качественно). "
            "Чтобы чат не ждал генерацию/правку трека, можешь делегировать задачу в фон через `background_task(action='start')`."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["generate", "style_reference", "direct_arrange", "edit", "list_tracks", "get_track"],
                    "default": "generate",
                },
                "prompt": {
                    "type": "string",
                    "description": "Подробное описание трека или правки (жанр, настроение, инструменты, динамика, что изменить).",
                },
                "lyrics": {
                    "type": "string",
                    "description": "Свой текст песни с секциями `[Intro]`, `[Verse 1]`, `[Chorus]`, `[Bridge]`, `[Outro]` и `(бэк-вокал)` (необязательно).",
                },
                "instrumental": {"type": "boolean", "description": "Только инструментал без вокала."},
                "language": {"type": "string", "description": "Язык песни или перевода (напр. 'ru', 'en', 'kk', 'ja', 'es')."},
                "vocal_style": {"type": "string", "description": "Профиль вокала (напр. 'Male Baritone', 'Female Soprano', 'Weathered Rocker', шёпот, хор)."},
                "duration_sec": {"type": "integer", "description": "Целевая длительность в секундах (45..300; для extend/prepend — на сколько расширить)."},
                "bpm": {"type": "integer", "description": "Темп в BPM (напр. 82, 120, 145)."},
                "musical_key": {"type": "string", "description": "Тональность (напр. 'D minor', 'G major', 'F# minor')."},
                "structure": {"type": "string", "description": "Структура секций или таймкоды (напр. '[0:00 - 0:15] Intro -> [0:15 - 0:45] Verse 1 ...')."},
                "edit_kind": {
                    "type": "string",
                    "enum": [
                        "general", "inpaint", "extend", "prepend", "insert",
                        "stem_isolate", "stem_remove", "stem_add", "stem_swap",
                        "cover", "lyrics_edit", "translate_lyrics",
                    ],
                    "description": "Тип правки для action='edit'. Для стемов — 1 стем за вызов (цепочкой через новый track_id).",
                },
                "track_id": {
                    "type": ["integer", "string"],
                    "description": "ID трека из music_tracks или 'last' для action='edit'/'get_track'.",
                },
                "edit_msg_id": {
                    "type": "integer",
                    "description": "Telegram #msg_id прошлого трека Славика для action='edit'/'get_track'.",
                },
                "time_range": {
                    "type": "string",
                    "description": "Окно времени для inpaint/insert/stem-правки (напр. '1:15 - 1:45' или '0:00 - 0:20').",
                },
                "stem": {
                    "type": "string",
                    "description": "Целевой стем для stem_* правки (напр. 'drums', 'bass', 'vocals', 'lead guitar', 'cello', 'synth pad').",
                },
                "ref_message_id": {
                    "type": "integer",
                    "description": "#msg_id аудио/видео из чата для инструментального референса (только чистый инструментал без речи/пения, 3с–5мин).",
                },
                "ref_media_id": {"type": "integer", "description": "media_id из media_vault для инструментального референса."},
                "ref_workspace_path": {"type": "string", "description": "Путь файла из /workspace или /chat_workspace для инструментального референса."},
                "ref_track_id": {"type": "integer", "description": "track_id прошлого инструментального трека Lyria как аудио-референс."},
                "output_format": {
                    "type": "string",
                    "enum": ["mp3", "wav"],
                    "default": "mp3",
                    "description": "Формат вывода: 'mp3' (48 кГц стерео 192 kbps, плеер Telegram) или 'wav' (48 кГц стерео 16-bit PCM WAV).",
                },
                "as_voice": {"type": "boolean", "default": False, "description": "Отправить как голосовое сообщение (.ogg) вместо аудио-трека."},
                "temperature": {"type": "number", "description": "Sampling temperature (опционально)."},
                "top_p": {"type": "number", "description": "Sampling top_p (опционально)."},
                "seed": {"type": "integer", "description": "Seed для воспроизводимости (опционально)."},
                "title": {"type": "string", "description": "Название трека в плеере Telegram (если не задано — берётся из плана Lyria)."},
                "performer": {"type": "string", "default": "Славик", "description": "Исполнитель в метаданных аудио."},
                "caption": {"type": "string", "description": "Короткая подпись к треку в чате (необязательно)."},
                "send_to_chat": {
                    "type": "boolean",
                    "default": True,
                    "description": "Отправить сразу в чат (True) или только сохранить на диск/в БД (False — удобно для цепочки из 2+ стемов перед финальной отправкой).",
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
    ) -> tuple[Path, str, float, str]:
        """Extract and normalize an instrumental audio clip (3s..307s) into `self.refs_dir`.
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
                    "Укажи источник инструментального референса: `ref_message_id` (или ответь реплаем на аудио/видео), "
                    "`ref_media_id`, `ref_workspace_path` или `ref_track_id`."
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
        user_lim = 1 if raw_user_lim is None else max(0, int(raw_user_lim))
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
        structure = str(args.get("structure") or "").strip()
        edit_kind = str(args.get("edit_kind") or "").strip().lower()
        if edit_kind not in VALID_EDIT_KINDS:
            edit_kind = "general"
        time_range = str(args.get("time_range") or "").strip()
        stem = str(args.get("stem") or "").strip()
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

        if action == "generate" and not (raw_prompt or lyrics):
            await self._refund_music_quota(c, q_dec)
            set_call_ok(False)
            return "Ошибка: укажи `prompt` (описание стиля/темы трека) и/или `lyrics` (текст песни)."

        music_model = (
            str(c.chat.get("music_model_override") or "").strip()
            or str(await c.db.get_setting("music_model", getattr(c.settings, "default_music_model", DEFAULT_MUSIC_MODEL)) or "").strip()
            or DEFAULT_MUSIC_MODEL
        )

        final_prompt = build_lyria_prompt(
            action=action,
            prompt=raw_prompt,
            lyrics=lyrics,
            instrumental=instrumental,
            language=language,
            vocal_style=vocal_style,
            duration_sec=duration_sec,
            bpm=bpm,
            musical_key=musical_key,
            structure=structure,
            edit_kind=edit_kind,
            time_range=time_range,
            stem=stem,
        )

        parent_track_id = 0
        turn_number = 1
        ref_summary = ""
        api_messages: list[dict[str, Any]] = []
        persist_messages: list[dict[str, Any]] = []

        if action == "edit":
            parent = await self._resolve_target_track(
                c, raw_tid=args.get("track_id"), edit_msg_id=int(args.get("edit_msg_id") or 0)
            )
            if not parent:
                await self._refund_music_quota(c, q_dec)
                set_call_ok(False)
                return (
                    "Не найден прошлый трек Lyria 4 для редактирования. Укажи `track_id`, `edit_msg_id` "
                    "или проверь список через `generate_music(action='list_tracks')`."
                )
            parent_track_id = int(parent["id"])
            turn_number = int(parent.get("turn_number") or 1) + 1
            ref_summary = f"edit #{parent_track_id} ({edit_kind or 'general'})"
            prev_saved = list(parent.get("messages") or [])
            if not prev_saved:
                await self._refund_music_quota(c, q_dec)
                set_call_ok(False)
                return f"У трека #{parent_track_id} не сохранена история цепочки для многоходового редактирования."
            persist_messages = copy.deepcopy(prev_saved) + [{"role": "user", "content": final_prompt}]
            api_messages = _rehydrate_messages_for_api(persist_messages)
        elif action in ("style_reference", "direct_arrange"):
            try:
                ref_path, ref_fmt, ref_dur, ref_lbl = await self._prepare_instrumental_ref(
                    executor,
                    ref_message_id=int(args.get("ref_message_id") or 0),
                    ref_media_id=int(args.get("ref_media_id") or 0),
                    ref_workspace_path=str(args.get("ref_workspace_path") or ""),
                    ref_track_id=int(args.get("ref_track_id") or 0),
                )
            except Exception as re_err:
                await self._refund_music_quota(c, q_dec)
                set_call_ok(False)
                return f"Ошибка подготовки аудио-референса: {re_err}"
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
            # Store disk pointer instead of huge base64 blob in SQLite so multi-turn edits stay lean & durable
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

        has_ng_key = bool(str(getattr(self.settings, "nanogpt_api_key", "") or "").strip())
        has_or_key = bool(str(getattr(self.settings, "openrouter_api_key", "") or "").strip())
        prefer_nanogpt = music_model.lower().startswith("nanogpt/") or (has_ng_key and not has_or_key)

        if prefer_nanogpt and action in ("edit", "style_reference", "direct_arrange") and not has_or_key:
            await self._refund_music_quota(c, q_dec)
            set_call_ok(False)
            return (
                f"Провайдер NanoGPT (`{music_model}`) поддерживает генерацию новых песен (`action='generate'`), "
                f"а `{action}` (редактирование по цепочке / аудио-референс) требует OpenRouter (`OPENROUTER_API_KEY`)."
            )

        try:
            if prefer_nanogpt and action == "generate":
                ng_spec = music_model if music_model.lower().startswith("nanogpt/") else "nanogpt/google/lyria-4"
                gen = await self.call_lyria_nanogpt(prompt=final_prompt, model_spec=ng_spec)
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
                    if action == "generate" and has_ng_key and any(k in err_l for k in ("402", "кредит", "insufficient", "openrouter_api_key")):
                        log.info("Lyria OpenRouter failed (%s); falling back to NanoGPT google/lyria-4", str(or_err)[:120])
                        gen = await self.call_lyria_nanogpt(prompt=final_prompt, model_spec="nanogpt/google/lyria-4")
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
            return f"Не удалось сгенерировать трек Lyria 4: {e}"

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
                    f"Песня Lyria 4 «{title}» ({dur_sec:.0f}с, {action}{f'/{edit_kind}' if edit_kind else ''})",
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
                "editable_next_turn": bool(reasoning_details),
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
    """Compact context block showing recent Lyria 4 tracks in this chat so Slavik can edit them by track_id / reply."""
    if not tracks:
        return ""
    lines = ["### НЕДАВНИЕ ПЕСНИ LYRIA 4 В ЭТОМ ЧАТЕ (можно править через generate_music(action='edit', track_id=...))"]
    for t in tracks[-3:]:
        m_s = f"msg=#{t['msg_id']}" if t.get("msg_id") else "черновик"
        p_s = f", правка #{t['parent_track_id']} (ход {t['turn_number']})" if t.get("parent_track_id") else ""
        lines.append(
            f"• track_id={t['id']} ({m_s}{p_s}) | «{str(t.get('title') or '')[:60]}» "
            f"| {float(t.get('duration_sec') or 0):.0f}с | {str(t.get('prompt') or '')[:110]}"
        )
    return "\n".join(lines)
