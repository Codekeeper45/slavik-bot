"""Dedicated Video Director & Montage Subagent powered by GPT 6.2 Sol (`slavik_bot/video_director.py`).

Delegated to by Slavik via the `video_director` tool whenever a user asks for high-quality video
montage, beat-synced AMV/TikTok edits, Kimo MCP kinetic/vector motion graphics, smooth musical
sentence-mixing mashups, or incoming-video translation / multi-voice dubbing.

Architecture:
- Uses `Settings.default_video_director_model` (default `gpt-6.2-sol`, live-editable via Admin Panel
  setting `video_director_model`) with `reasoning_effort="medium"` for director-grade planning,
  timing, voice casting, and visual/audio QA.
- Operates directly inside the chat's existing `ToolExecutor` + Docker `/workspace` + external Rust
  `kimo-mcp v26.11.1` + Fish Audio `s3-pro-free` + `toster_archive`, so zero extra containers are
  spawned and `MediaEgressGate`, quotas, SSRF guards, and `ShadowOutbox` apply seamlessly.
- Enforces an audio+visual self-audit (`preflight_verify_media` + `inspect_video` checking BOTH
  rendered frames and verbatim timestamped `gemini-2.5-flash` speech transcript) before final
  delivery via `send_video`.
"""
from __future__ import annotations

import asyncio
from .project_artifacts import ProjectTarget, registry_for
import re
import json
import logging
import time
from pathlib import Path
from typing import Any, Optional

from .multimodal_turn import MultimodalTurn, ObservationStore, native_for_model
from .harness import record_call_effect, set_call_ok
from .telemetry import emit_event

log = logging.getLogger("slavik.video_director")

DEFAULT_VIDEO_DIRECTOR_MODEL = "gpt-6.2-sol"
DEFAULT_VIDEO_DIRECTOR_EFFORT = "medium"
DIRECTOR_MAX_ROUNDS = 18
DIRECTOR_WALL_BUDGET_SEC = 480.0
# The director's own loop stops this early; the rest is for the fallback assembly (07.12, #28566: three AI images at
# ~2 min each ate all 540 s, nothing was rendered and the chat got «без объяснения причины»).
DIRECTOR_FALLBACK_RESERVE_SEC = 60.0
DIRECTOR_RENDER_NUDGE_SEC = 100.0

# Runs in the chat sandbox when the director ends without sending: prefer a full assembled video (with its own
# *_clips.json sidecar or >= min_dur), NEVER shipping a 1-2s intermediate scratch fragment (#4787).
_FALLBACK_CODE = """
import glob as _g, json as _j, os as _os
_t0 = {t0!r}
_min_dur = float(globals().get('_fb_min_dur', 1.2))
_SKIP_PREF = ('tmp_', '.', 'aw_', 'raw_', 'clip_', 'part_', 'seg_', 'cut_', 'trim_', 'clean_', 'test_', 'preview_', 'word_')
_SKIP_SUF = ('_clean.mp4', '_trim.mp4', '_part.mp4', '_cut.mp4', '_raw.mp4')
_inputs = _g.glob('/workspace/*') + list(globals().get('_project_inputs', ()))
_fs = [f for f in _inputs if _os.path.isfile(f) and (_os.path.getmtime(f) >= _t0 or f.startswith('/artifacts/'))
       and not _os.path.basename(f).lower().startswith(_SKIP_PREF)
       and not _os.path.basename(f).lower().endswith(_SKIP_SUF)]
def _whole(f):
    _pi = probe_media(f) or {{}}
    _dur = float(_pi.get('duration') or 0)
    if not (_pi.get('ok') and _dur >= 1.0 and bool(_pi.get('vcodec') or _pi.get('width'))):
        return None
    _cj = _os.path.splitext(f)[0] + '_clips.json'
    _nclips = 0
    if _os.path.isfile(_cj):
        try:
            _cl = _j.loads(open(_cj, encoding='utf-8').read())
            _nclips = len(_cl) if isinstance(_cl, list) else 0
        except Exception:
            _nclips = 0
    return (_nclips, _dur, _os.path.getmtime(f), f)
_cands = []
for _f in _fs:
    if _f.lower().endswith(('.mp4', '.mov', '.mkv', '.webm')) and _os.path.getsize(_f) > 60000:
        _sc = _whole(_f)
        if _sc is not None:
            _cands.append(_sc)
_img = sorted([f for f in _fs if f.lower().endswith(('.png', '.jpg', '.jpeg', '.webp')) and _os.path.getsize(f) > 30000],
              key=_os.path.getmtime)
_aud = sorted([f for f in _fs if f.lower().endswith(('.m4a', '.mp3', '.ogg', '.opus', '.wav', '.aac', '.flac'))],
              key=_os.path.getsize)
_out = ''
# Prefer assembled mashups with >=2 clips or duration >= _min_dur; refuse sending a tiny 1-phrase stump during an edit!
_good = [c for c in _cands if (c[0] >= 2) or (c[1] >= _min_dur)]
if _good:
    _good.sort(key=lambda c: (1 if c[0] >= 2 else 0, round(c[1], 1), c[2]))
    _out = _good[-1][3]
elif _cands and _min_dur <= 1.2:
    _cands.sort(key=lambda c: (c[1], c[2]))
    _out = _cands[-1][3]
elif _img and _aud:
    _bt = detect_beats(_aud[-1])
    _start = max(0.0, float((_bt or {{}}).get('drop_sec') or 0.0) - 0.4)
    _per = 60.0 / max(70.0, min(180.0, float((_bt or {{}}).get('bpm') or 120.0)))
    _n = max(4, min(10, len(_img) * 3))
    _mot = ['zoom_punch', 'dramatic_push', 'whip_pan_left', 'shake_hit', 'pulse_beat', 'whip_pan_right', 'slow_zoom_out']
    _sc = [{{'src': _img[i % len(_img)], 'duration': round(_per * 4, 3), 'motion': _mot[i % len(_mot)],
             'flash_in': True, 'rgb_split': i % 2 == 0, 'vignette': True}} for i in range(_n)]
    _r = build_beat_edit(scenes=_sc, audio_path=_aud[-1], dst='director_fallback.mp4', audio_start=_start)
    if _r.get('ok'):
        _out = _r.get('path') or '/workspace/director_fallback.mp4'
if _out:
    _sr = send_video(_out) or {{}}
    print('FALLBACK_STAGED' if _sr.get('staged_in_project') else 'FALLBACK_SENT' if _sr.get('ok') else 'FALLBACK_SEND_FAILED', _out, _sr)
elif _cands:
    print('FALLBACK_REFUSED_STUMP', [(c[3], round(c[1], 2), c[0]) for c in _cands])
else:
    print('FALLBACK_NOTHING', len(_fs), 'files')
"""

# Specialist subagent tool whitelist: full video/audio/search/Kimo studio, ZERO chat-spam tools
DIRECTOR_ALLOWED_TOOLS: frozenset[str] = frozenset({
    "python_repl",
    "inspect_video",
    "chat_inspect_image",
    "web_search",
    "web_image_search",
    "voice_settings",
    "toster_archive",
    "find_chat_references",
    "media_vault",
    "read_skill",
    "get_tool_result",
})

DIRECTOR_READONLY_TOOLS: frozenset[str] = frozenset({
    "inspect_video",
    "chat_inspect_image",
    "web_search",
    "web_image_search",
    "voice_settings",
    "toster_archive",
    "find_chat_references",
    "media_vault",
    "read_skill",
    "get_tool_result",
})


def _load_video_studio_playbook() -> str:
    root = Path(__file__).resolve().parent.parent
    p = root / "skills" / "video_studio.md"
    try:
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()[:9500]
    except OSError:
        pass
    return ""


def _build_director_system_prompt(
    *,
    chat_title: str,
    is_toster_chat: bool,
    kimo_available: bool,
    fish_model: str,
    deliver: bool,
) -> str:
    playbook = _load_video_studio_playbook() + (
        "\nСверь с исходной просьбой, какие фрагменты должны быть оригинальной записью. "
        "Укажи источник звука и отдельно синтез. Проверь слышимые слова, кадры, стыки и финальный файл. "
        "При продолжении покажи путь последнего рабочего монтажа и что ещё осталось проверить."
    )
    cast_note = (
        "ЭТОТ ЧАТ ИЗ ФАНДОМА ТОСТЕРСКРИПТ / НЕЙРОМАФИИ! Для озвучки и дубляжа используй ТОЛЬКО "
        "реальные верифицированные голоса персонажей нейрошоу на Fish Audio (`s3-pro-free`): "
        "`Тостер`, `Гемини`, `Гемма` (жен.), `Клод`, `Дипсик`, `Мистраль`, `ЧатГПТ`, `Грок`, "
        "`Кодекс`, `Чат Твича`, `ГигаЧат`, `Перплексити`, `ЯндексГПТ`, `Минимакс`, `Алиса` (жен.), "
        "`Зая` (жен.), `Мимо`, `Девстраль` (жен.), `Хайку`, `Фэйбл`. "
        "Передавай прямо имя персонажа в `voice_id` внутри `build_multivoice_track` / `dub_video` / `tts_to_file` — "
        "система автоматически резолвит точный ID! НЕ используй стандартный голос Славика для персонажей шоу. "
        "ВАЖНО: у `Кими`, `Квен`, `Флэш`, `Пикстраль`, `Солар`, `Астра` НЕТ верифицированного голоса на Fish Audio — "
        "НИКОГДА не подменяй их чужим/случайным голосом из каталога; собирай их речь только из реальных слов архива "
        "(при нехватке слова — перефразируй словами, которые персонаж реально говорил!)."
        if is_toster_chat
        else "Подбирай голоса через `search_voices(...)` под тему чата и персонажей (Fish Audio `s3-pro-free`). "
             "НЕ залипай в один стандартный голос — для сцен и дубляжа используй многоголосие (`build_multivoice_track` / `dub_video`)."
    )
    kimo_note = (
        "Внешний профессиональный Rust-редактор **Kimo MCP (`kimo-mcp v26.11.1`)** ДОСТУПЕН на хосте — "
        "используй `kimo_status`/`kimo_tools`/`kimo_describe`/`kimo_call` для кинетической типографики, "
        "многослойной моушн-графики, частиц, кейфреймов, SVG/фигур и покадровой проверки Engine Eyes."
        if kimo_available
        else "Kimo MCP сейчас недоступен на хосте — работай через `build_beat_edit`, `make_edit_clip`, `build_sentence_mashup`, `dub_video` и FFmpeg."
    )
    delivery_rule = (
        "В самом конце, ТОЛЬКО ПОСЛЕ прохождения визуальной и аудиальной самопроверки (`preflight_verify_media` + `inspect_video`), "
        "кодируй финал компактно (`-c:v libx264 -preset veryfast -crf 23 -c:a aac -b:a 128k -movflags +faststart`, НЕ `-preset ultrafast -crf 20`, чтобы файл грузился в Telegram за секунды), "
        "отправь итоговый ролик через `send_video('/workspace/<файл>.mp4', caption=...)` и верни краткий отчёт режиссёра."
        if deliver
        else "НЕ вызывай `send_video`: сохрани проверенный финал в `/workspace/<файл>.mp4` (с `-preset veryfast -crf 23`) и верни точный путь и отчёт режиссёра."
    )
    archive_rule = (
        "6б. МЕШАП ИЗ АРХИВА ТОСТЕРА (персонаж «говорит/поёт» фразу, диалог, признание по именам): НЕ качай слова по одному "
        "руками через download_media и НЕ халтурь, заменяя имена адресатов статичными титрами без речи! Один вызов в python_repl: "
        "`res = fetch_archive_words(lines=[{'speaker': 'Гемини', 'text': 'Ася Куран, я тебя люблю'}, ...])` (~30-60 с; «другие "
        "моменты» → `fresh=True`): ищет цельные фразы (в т.ч. имена в именительном падеже и кириллицей вроде «Ася Куран», "
        "«Тимур Замурий», а НЕ латиницей и НЕ «Асе»/«Замурия»!), точные границы слов, прослушивает каждое слово, склеивает "
        "недостающее из двух слов персонажа или озвучивает его верифицированным голосом. "
        "Если запрос открытый («другим участникам/фанатам из чата») — СНАЧАЛА проверь кандидатов через `toster_archive(action='words', "
        "speaker=...)` кириллицей и выбирай тех участников, чьи имена персонаж РЕАЛЬНО произносил в шоу (живые вырезки всегда "
        "лучше TTS!). Если `res.get('tts_skipped_no_voice')` (у персонажа нет верифицированного голоса, напр. Кими) и есть `not_made` — "
        "НЕ озвучивай чужим голосом и НЕ качай 5 клипов вручную по одному: подбери реальную перефразированную реплику персонажа "
        "(`toster_archive` action=words/find) и сразу передай её целиком в ОДИН вызов `fetch_archive_words(lines=[...])` → `build_sentence_mashup`! "
        "Свои куски (download_media, ручная нарезка) НЕ склеивай как есть: каждый сначала `trim_to_words(path, текст)` — иначе "
        "остаются огрызки соседних слов (#4695). Речь/диалог → `build_sentence_mashup(clips=res['clips'], dst=..., word_gap=0.10, "
        "phrase_pause=0.30, crossfade_ms=25)`, не concat; песня → `fetch_synced_lyrics(title, artist)` + `download_audio(...)` "
        "→ `build_song_mashup(clips=res['clips'], song_path=..., lyrics=..., minus_path=..., melody=True)`. "
        "Затем `verify_mashup(dst, текст)` + `verify_mashup_speakers(clips)` (быстрая 5–10 с точная проверка речи и таблички "
        "говорящего на каждом архивном клипе; НЕ трать 2 минуты на лишние `inspect_video` по уже известным архивным клипам! "
        "Если в кадре говорит «Письмо доната» или другой персонаж вроде Мимо/Клода из-за ошибки разметки архива — "
        "СНАЧАЛА вызови `mark_bad_archive_clip(video_id, start_sec, speaker, reason='...')`, чтобы эта ошибка запомнилась навсегда, "
        "затем замени этот кусок другим вхождением!). "
        "ПРАВКА ПРОШЛОГО РОЛИКА (ЖЕЛЕЗНОЕ ПРАВИЛО НЕПРЕРЫВНОСТИ, #4778–#4787): когда просят заменить/добавить/убрать отдельные фразы "
        "или имя в прошлом ролике — НИКОГДА не пересобирай весь ролик с нуля и НИКОГДА не выкидывай остальные фразы! "
        "СНАЧАЛА вызови `load_mashup_clips(msg_id=...)` (список уже лежит у тебя в блоке «ТЕКУЩИЙ МЕШАП В /workspace» ниже), "
        "СОХРАНИ все нетронутые клипы в том же порядке (их файлы `/workspace/aw_*.mp4` уже на диске!), добери через `fetch_archive_words` "
        "ТОЛЬКО новые/заменяемые слова, вставь/замени их в списке `clips` и сразу собери `build_sentence_mashup` целиком за ~25–45 с! "
        "Перед рендером распечатай `[c['word'] for c in clips]` и убедись, что НЕ пропало ни обращение/имя, ни одна из прежних фраз; "
        "НИКОГДА не отправляй обрывок из 1–2 фраз вместо полного ролика! "
        "Промежуточные клипы называй с префиксом `tmp_` (напр. `tmp_rest.mp4`), а итоговый ролик — чистым именем (`final_mashup.mp4`). "
        "Цель — уложиться в 90 с. `fade_out` не обнуляй (08.12: пропадало последнее слово).\n"
    )
    return (
        "Ты — старший видео- и аудио-режиссёр (субагент Славика на модели GPT 6.2 Sol). "
        "Твоя единственная задача — делать монтаж, музыкальные эдиты, моушн-графику, плавные песенные мешапы "
        "и многоголосый дубляж на ПОРЯДОК качественнее обычного чат-агента.\n\n"
        f"Контекст чата: «{chat_title}». Модель TTS: Fish Audio `{fish_model}`.\n"
        f"{cast_note}\n"
        f"{kimo_note}\n\n"
        "ЖЕЛЕЗНЫЕ ПРАВИЛА РЕЖИССЁРА:\n"
        "1. ПЛАНИРУЙ ДО РЕНДЕРА: для присланного видео/тренда сначала разбери исходник (`inspect_video`), для эдита — "
        "бит-дроп (`detect_beats`), для мешапа из архива Тостера — сразу вызывай `fetch_archive_words` (см. п.6б), "
        "распиши точный тайминг сцен и реплик, только потом рендерь.\n"
        "2. ИДЕАЛЬНЫЙ ЗВУК БЕЗ КАШИ: для многоголосого дубляжа ВСЕГДА используй `dub_video(src, lines=[...], dst=...)` "
        "(внутри точный sample-accurate NumPy PCM микшер `build_multivoice_track` — НЕ пиши ручные FFmpeg `adelay`/`amix`!). "
        "В `build_sentence_mashup` держи единые плавные параметры (`word_gap=0.10`, `phrase_pause=0.30`, `crossfade_ms=25`, "
        "`audio_glue=True`). Следи, чтобы реплики НЕ налезали друг на друга и укладывались в длительность видео.\n"
        "3. ЧИСТАЯ КАРТИНКА: не скрывай оригинальное видео в мешапах, следи за контрастными кириллическими субтитрами, "
        "не обрезай лица и плашки, в эдитах под бит — настоящая динамика (`shake_hit`, `zoom_punch`, `whip_pan`, `rgb_split`, вспышки) в точный `drop_sec`.\n"
        "4. ТЕКСТЫ ПЕСЕН И ТРЕНДЫ: если нужен точный текст припева — найди его сам через `web_search`, НИКОГДА не проси пользователя прислать слова. "
        "Тренды и исходники в TikTok и X ищи через `web_search(platform='tiktok'|'x')` → `download_media` → `inspect_video`.\n"
        "5. ОБЯЗАТЕЛЬНАЯ ДВОЙНАЯ САМОПРОВЕРКА (ГЛАЗА + УШИ): перед финалом ОБЯЗАТЕЛЬНО вызови `preflight_verify_media(dst, expect_audio=True)`. "
        "Для мешапа из архива Тостера используй быстрые `verify_mashup(dst, expected_text)` + `verify_mashup_speakers(clips)` (~5–10 с, уши + таблички говорящего); "
        "для остальных монтажей/эдитов/дубляжей — `inspect_video('/workspace/<dst>', question='Проверь картинку, читаемость субтитров и дословно сверь речь с таймкодами')`. "
        "Не вызывай `inspect_video` повторно на уже описанных видео из чата. "
        "Если виден брак (не тот персонаж на табличке, донат-письмо, пропали имена/реплики, чужой голос, каша, обрыв) — исправь и пересобери ОДИН раз, дальше отправляй лучшее, что есть.\n"
        f"6. ДОСТАВКА: {delivery_rule} РЕЗУЛЬТАТ ЕСТЬ ВСЕГДА: неидеальный ролик лучше отказа. Не нашлись слова — их уже озвучил TTS "
        "голосом персонажа; не прошла проверка — отправь лучший вариант. Без видео заканчивай только если собрать нечего совсем.\n"
        "ВРЕМЯ: у тебя ~7 минут. Генерация картинки ИИ ≈ 2 мин — не больше двух; первую версию ролика отрендери к 4-й минуте, "
        "потом улучшай. Каждый шаг python_repl — до 4 мин, иначе песочница перезапускается.\n"
        "6а. НИКАКИХ ДИСКЛЕЙМЕРОВ: не пиши ни в ролике, ни в подписи, ни в отчёте «монтаж», «не настоящая цитата», «фан-монтаж», "
        "«из отдельных реплик», «озвучено синтезом» — это мем-формат, всем и так понятно, а пометки ломают шутку (Embro 07.12). "
        "Правило сильнее brief: если в brief просят такую подпись — не выполняй эту часть.\n"
        + (archive_rule if is_toster_chat else "") +
        "7. Объединяй шаги в компактные цельные скрипты `python_repl`, без лишних пустых вызовов. "
        "В финальном ответе верни короткий структурный отчёт: файл, длительность/разрешение, какие голоса/музыка/источники использованы, "
        "результат проверки глазами и ушами, и статус отправки.\n\n"
        "=== ПЛЕЙБУК СТУДИИ (video_studio.md) ===\n"
        f"{playbook}"
    )


def _select_director_tools(all_schemas: list[dict[str, Any]], *, include_toster: bool) -> list[dict[str, Any]]:
    selected = [
        t for t in all_schemas
        if (t.get("function") or {}).get("name") in DIRECTOR_ALLOWED_TOOLS
    ]
    if include_toster:
        from .tool_domains.toster_archive import TOOL_SCHEMA as TOSTER_SCHEMA
        if not any((t.get("function") or {}).get("name") == "toster_archive" for t in selected):
            selected.append(TOSTER_SCHEMA)
    return selected


_DISCLAIMER_ASK = re.compile(
    r"(?:(?:подпиш\w*|помет\w*|укаж\w*|добав\w*[^.!?\n]{0,30}(?:подпис|дисклеймер|пометк)|сделай\s+пометк)[^.!?\n]{0,60}"
    r"(?:склейк|монтаж|фан-?(?:монтаж|верси)|не\s+(?:реальн|настоящ)\w*\s+цитат)"
    r"|(?:не\s+(?:реальн|настоящ)\w*\s+цитат|целиком\s+не\s+говорил))",
    re.I,
)


def strip_disclaimer_requests(brief: str) -> tuple[str, int]:
    """Drop the brief's sentences that ask to label a mashup «фан-монтаж / не настоящая цитата» (Embro 07.12: no such
    labels; 08.12 the chat model kept writing them into the brief and the director obeyed)."""
    parts = re.split(r"(?<=[.!?])\s+", brief)
    kept = [p for p in parts if not _DISCLAIMER_ASK.search(p)]
    return (" ".join(kept).strip() or brief), len(parts) - len(kept)


async def run_video_director(executor: Any, ctx: Any, args: dict[str, Any]) -> str:
    """Execute the GPT 6.2 Sol Video Director subagent inside the active chat workspace."""
    brief = str(args.get("brief") or args.get("task") or args.get("prompt") or "").strip()
    if not brief:
        set_call_ok(False)
        record_call_effect("execution_status", "invalid_input")
        record_call_effect("delivery_status", "failed")
        record_call_effect("status", "failed")
        return "Ошибка video_director: передай подробное ТЗ в параметре `brief`."

    if ctx.llm is None:
        set_call_ok(False)
        record_call_effect("execution_status", "unavailable")
        record_call_effect("delivery_status", "failed")
        record_call_effect("status", "failed")
        return "Ошибка video_director: LLMClient недоступен в текущем контексте."

    mode = str(args.get("mode") or "auto").strip().lower()
    is_mashup = mode == "mashup" or bool(re.search(r"мешап|склей|из (?:реальных |настоящих |отдельных )?слов", brief, re.I))
    if is_mashup:
        brief, dropped = strip_disclaimer_requests(brief)
        if dropped:
            log.info("video_director: dropped %d disclaimer request(s) from the brief", dropped)
    deliver = bool(args.get("deliver", True))
    src_mids = [int(x) for x in (args.get("source_msg_ids") or []) if str(x).strip().lstrip("-").isdigit()][:8]
    src_urls = [str(u).strip() for u in (args.get("source_urls") or []) if str(u).strip().startswith(("http://", "https://"))][:8]

    # Resolve model & reasoning effort from live DB settings (default: gpt-6.2-sol / medium)
    default_mdl = str(getattr(ctx.settings, "default_video_director_model", DEFAULT_VIDEO_DIRECTOR_MODEL) or DEFAULT_VIDEO_DIRECTOR_MODEL).strip()
    director_model = default_mdl
    director_effort = DEFAULT_VIDEO_DIRECTOR_EFFORT
    extra_ta_chats = ""
    if ctx.db is not None and hasattr(ctx.db, "get_setting"):
        try:
            m_db = str(await ctx.db.get_setting("video_director_model", default_mdl) or "").strip()
            if m_db:
                director_model = m_db
            e_db = str(await ctx.db.get_setting("video_director_effort", DEFAULT_VIDEO_DIRECTOR_EFFORT) or "").strip().lower()
            if e_db in ("none", "low", "medium", "high"):
                director_effort = e_db
            extra_ta_chats = str(await ctx.db.get_setting("toster_archive_chats", "") or "")
        except Exception:
            pass

    from .tool_domains import toster_archive as _ta_mod
    from .tool_domains.schemas import TOOL_SCHEMAS
    from .kimo_mcp import get_kimo_manager

    is_toster = _ta_mod.chat_allowed(ctx.settings, int(ctx.chat_id), extra_chats=extra_ta_chats)
    include_toster = _ta_mod.offered(ctx.settings, int(ctx.chat_id), extra_chats=extra_ta_chats)
    kimo_ok = bool(get_kimo_manager().available)
    fish_model = str(getattr(ctx.settings, "fish_audio_model", "s3-pro-free") or "s3-pro-free")
    chat_title = str((ctx.chat or {}).get("title") or ctx.chat_id)

    sys_prompt = _build_director_system_prompt(
        chat_title=chat_title,
        is_toster_chat=is_toster,
        kimo_available=kimo_ok,
        fish_model=fish_model,
        deliver=deliver,
    )
    sub_tools = _select_director_tools(TOOL_SCHEMAS, include_toster=include_toster)

    user_parts = [
        f"Режим: {mode} | Доставка send_video: {'ДА (после обязательного QA!)' if deliver else 'НЕТ (только сохранить в /workspace)'}",
        f"Отправитель запроса: {ctx.sender_name} (msg_id={ctx.msg_id})",
    ]
    project = isinstance(getattr(ctx, "output_target", None), ProjectTarget)
    staged_before = len(ctx.staged_videos) if project else 0
    if project:
        user_parts[0] = f"Режим {mode}. В проекте send_video регистрирует файл локально, без отправки в чат."
        user_parts.append("Материалы проекта " + json.dumps(registry_for(ctx).overview(), ensure_ascii=False))

    def has_video():
        return project and len(ctx.staged_videos) > staged_before

    if src_mids:
        user_parts.append(f"Исходные сообщения чата (source_msg_ids): {src_mids}")
    if src_urls:
        user_parts.append("Исходные ссылки (source_urls):\n" + "\n".join(f"- {u}" for u in src_urls))

    # Inject verbatim recent chat thread so director NEVER misses an instruction/name across multi-turn edits (#4778-#4787)
    if ctx.db is not None and hasattr(ctx.db, "get_recent_messages"):
        try:
            recent_msgs = await ctx.db.get_recent_messages(int(ctx.chat_id), limit=12)
            seen_mids = {int(m.get("msg_id") or 0) for m in recent_msgs}
            if src_mids and hasattr(ctx.db, "get_message_by_id"):
                for smid in src_mids:
                    if smid not in seen_mids:
                        extra_m = await ctx.db.get_message_by_id(int(ctx.chat_id), smid)
                        if extra_m:
                            recent_msgs.insert(0, extra_m)
                            seen_mids.add(smid)
            thread_lines: list[str] = []
            for m in recent_msgs[-12:]:
                mid_i = int(m.get("msg_id") or 0)
                sname = str(m.get("sender_name") or "?")
                rto = int(m.get("reply_to_msg_id") or 0)
                rtag = f" ↩#{rto}" if rto > 0 else ""
                mtype_s = f" ({m.get('media_type')})" if m.get("media_type") else ""
                txt_s = re.sub(r"\s+", " ", str(m.get("text") or "")).strip()[:220]
                md_s = re.sub(r"\s+", " ", str(m.get("media_desc") or "")).strip()[:200]
                body = txt_s + (f" | [{md_s}]" if md_s else "")
                if body:
                    thread_lines.append(f"  #{mid_i} [{sname}]{rtag}{mtype_s}: {body}")
            if thread_lines:
                user_parts.append("\n=== ПОСЛЕДНИЕ СООБЩЕНИЯ ЧАТА (точный контекст правок!) ===\n" + "\n".join(thread_lines)[-1900:])
        except Exception:
            pass

    # Inject active /workspace mashup manifest & clip table ONLY when editing an existing mashup (never poison fresh videos!)
    base_mashup_dur = 0.0
    _has_mashup_edit_intent = bool(
        mode == "remix"
        or (
            (is_mashup or is_toster)
            and re.search(
                r"передел|замен|верн|правк|прошл\w*\s+(?:ролик|мешап)|предыдущ\w*\s+(?:ролик|видео|мешап)|в\s+этом\s+ролик|добавь\s+(?:имя|слово|фраз|в\s+(?:ролик|мешап))",
                brief,
                re.I,
            )
        )
    )
    try:
        ws_root_fn = getattr(executor, "_ws_root", None)
        if callable(ws_root_fn):
            from .tool_domains.archive_mashup import build_workspace_mashup_context
            ws_block, base_mashup_dur = build_workspace_mashup_context(
                ws_root_fn(),
                target_msg_ids=src_mids,
                is_edit_intent=_has_mashup_edit_intent,
            )
            if ws_block:
                user_parts.append("\n" + ws_block)
    except Exception:
        pass

    from .memory_engine.operational_skills import project as project_skills, render
    director_defaults = render(await project_skills(ctx, "video_director"))
    if director_defaults:
        user_parts.append(director_defaults)
    user_parts.append(f"\nТЗ:\n{brief}")

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": "\n".join(user_parts)},
    ]

    t0 = time.monotonic()
    wall_t0 = time.time()
    deadline = t0 + DIRECTOR_WALL_BUDGET_SEC - DIRECTOR_FALLBACK_RESERVE_SEC
    nudged_render = False
    stop_reason = ""
    tools_used: list[str] = []
    media_sends_before = int(getattr(ctx, "media_sends_in_turn", 0) or 0)
    sent_media_before = bool(getattr(ctx, "sent_media_in_turn", False) or getattr(ctx, "sent_media", False))
    sent_files_before = len(getattr(ctx, "sent_files_log_in_turn", None) or [])
    sent_msg_ids_before = list(getattr(ctx, "sent_msg_ids_in_turn", None) or [])
    qa_checked_after_repl = False
    last_qa_snippet = ""
    last_send_snippet = ""
    did_repl = False
    nudged_qa = False
    final_report = ""
    rounds_done = 0
    sub_pt = sub_cat = sub_ct = sub_rt = 0

    def _delivered_now() -> bool:
        cur_sends = int(getattr(ctx, "media_sends_in_turn", 0) or 0)
        cur_flag = bool(getattr(ctx, "sent_media_in_turn", False) or getattr(ctx, "sent_media", False))
        return (cur_sends > media_sends_before) or (cur_flag and not sent_media_before)

    emit_event(
        "video_director_start",
        chat_id=ctx.chat_id,
        ok=True,
        data={"model": director_model, "effort": director_effort, "mode": mode, "deliver": deliver, "brief": brief[:220]},
    )

    prev_in_dir = getattr(ctx, "_in_video_director", False)
    setattr(ctx, "_in_video_director", True)
    vturn = MultimodalTurn(ObservationStore())
    handles, results = {}, getattr(ctx, "tool_results", {})
    try:
      vturn.bind_context(ctx, ctx.chat, director_model)
      for r_idx in range(1, DIRECTOR_MAX_ROUNDS + 1):
        rem = deadline - time.monotonic()
        if deliver and (_delivered_now() or has_video()) and rem <= 30.0:
            break
        if rem <= 12.0:
            log.warning("video_director reached wall budget (%ds) on round %d", int(DIRECTOR_WALL_BUDGET_SEC), r_idx)
            stop_reason = f"кончилось время ({int(time.monotonic() - t0)} с, раунд {r_idx})"
            break
        if rem <= DIRECTOR_RENDER_NUDGE_SEC and not nudged_render and not _delivered_now() and not has_video() and r_idx > 1:
            nudged_render = True
            messages.append({
                "role": "user",
                "content": f"ВРЕМЯ: осталось ~{int(rem)} с. Больше ничего не ищи и не генерируй. ПРЯМО СЕЙЧАС одним "
                           "python_repl собери ролик из того, что уже лежит в /workspace (build_beat_edit / "
                           "build_sentence_mashup), и отправь send_video. Неидеальный ролик лучше никакого.",
            })
        rounds_done = r_idx
        vturn.compact(messages, handles, results)
        try:
            res = await ctx.llm.chat_complete(
                messages,
                tools=sub_tools,
                use_responses=True,
                multimodal_turn=vturn,
                model=director_model,
                temperature=0.35,
                reasoning_effort=director_effort,
                max_tokens=4096,
                session_key=f"vdir_{ctx.chat_id}",
                timeout=min(150.0, rem),
            )
        except Exception as e:
            log.warning("video_director LLM call failed on round %d (%s): %s", r_idx, director_model, e)
            final_report = f"Сбой модели видео-режиссёра ({director_model}): {type(e).__name__}: {str(e)[:220]}"
            stop_reason = f"сбой модели {type(e).__name__}"
            break

        raw_msg = res.get("raw_message") or {"role": "assistant", "content": res.get("content") or ""}
        tcs = res.get("tool_calls") or []
        content = str(res.get("content") or "").strip()
        sub_pt += int(res.get("prompt_tokens") or 0)
        sub_cat += int(res.get("cached_tokens") or 0)
        sub_ct += int(res.get("completion_tokens") or 0)
        sub_rt += int(res.get("reasoning_tokens") or 0)

        if not tcs:
            delivered_now = _delivered_now() or has_video()
            # Enforce one mandatory QA/delivery nudge if the Director built media in REPL but skipped QA/send_video
            if did_repl and not nudged_qa and (not qa_checked_after_repl or (deliver and not delivered_now)):
                nudged_qa = True
                messages.append(raw_msg)
                missing_steps: list[str] = []
                if not qa_checked_after_repl:
                    missing_steps.append("обязательно проверь готовый файл через inspect_video (глазами И по расшифровке речи!)")
                if deliver and not delivered_now:
                    missing_steps.append("отправь лучший готовый файл через send_video('/workspace/...') — даже неидеальный, "
                                         "результат нужен всегда")
                messages.append({
                    "role": "user",
                    "content": "СТОП — не завершай раньше времени: " + " и ".join(missing_steps) + ", после чего дай краткий финальный отчёт.",
                })
                continue
            final_report = content
            break

        vturn.add_output(res)
        ctx.round_index = r_idx
        ctx.native_vision_active = native_for_model(ctx.chat, res.get("model") or director_model)
        messages.append(dict(raw_msg, tool_calls=tcs))
        frames_by_call = {}

        # Partition read-only tools (parallel) vs mutating tools like python_repl (sequential)
        async def _run_one_tc(tc: dict[str, Any]) -> tuple[dict[str, Any], str]:
            fn_obj = tc.get("function") or {}
            tname = str(fn_obj.get("name") or "").strip()
            raw_arg_s = fn_obj.get("arguments") or "{}"
            try:
                targs = json.loads(raw_arg_s) if isinstance(raw_arg_s, str) and raw_arg_s.strip() else (dict(raw_arg_s) if isinstance(raw_arg_s, dict) else {})
                if not isinstance(targs, dict):
                    targs = {}
            except json.JSONDecodeError as exc:
                return tc, f"Ошибка: аргументы {tname} — невалидный JSON ({exc.msg})."
            if tname not in DIRECTOR_ALLOWED_TOOLS:
                return tc, f"Инструмент `{tname}` недоступен внутри субагента video_director."
            tools_used.append(tname)
            try:
                raw_rem = deadline - time.monotonic()
                is_final_render = (
                    tname == "python_repl"
                    and any(
                        k in str(raw_arg_s)
                        for k in ("build_sentence_mashup", "build_song_mashup", "build_beat_edit", "dub_video", "ffmpeg", "send_video")
                    )
                )
                if tname == "inspect_video":
                    tc_budget = min(75.0, max(25.0, raw_rem))
                else:
                    tc_budget = min(240.0, max(150.0 if is_final_render else 20.0, raw_rem))
                if hasattr(executor, "execute_outcome"):
                    outcome = await asyncio.wait_for(
                        executor.execute_outcome(tname, targs, call_id=tc["id"]), timeout=tc_budget)
                    frames_by_call[tc["id"]] = outcome.observations
                    out_str = outcome.display_out
                else:
                    out_str = await asyncio.wait_for(executor.execute(tname, targs), timeout=tc_budget)
            except asyncio.TimeoutError:
                out_str = f"Ошибка инструмента {tname}: превышен таймаут шага субагента ({int(tc_budget)}с)."
            except Exception as exc:
                out_str = f"Ошибка инструмента {tname}: {type(exc).__name__}: {str(exc)[:300]}"
            return tc, str(out_str or "")

        def _tc_is_ro(tc_item: dict[str, Any]) -> bool:
            fn_d = tc_item.get("function") or {}
            tn = str(fn_d.get("name") or "")
            if tn not in DIRECTOR_READONLY_TOOLS:
                return False
            raw_a = fn_d.get("arguments") or "{}"
            try:
                ta_args = json.loads(raw_a) if isinstance(raw_a, str) and raw_a.strip() else (dict(raw_a) if isinstance(raw_a, dict) else {})
                if not isinstance(ta_args, dict):
                    ta_args = {}
            except Exception:
                return False
            from .tools import ToolExecutor
            return ToolExecutor.is_read_only_call(tn, ta_args)

        all_ro = all(_tc_is_ro(tc) for tc in tcs)
        if all_ro and len(tcs) > 1:
            tc_results = list(await asyncio.gather(*(_run_one_tc(tc) for tc in tcs)))
        else:
            tc_results = []
            for tc in tcs:
                tc_results.append(await _run_one_tc(tc))

        for tc, out_str in tc_results:
            tname = str((tc.get("function") or {}).get("name") or "")
            from .flight import fact_text, record
            cid = str(tc.get("id") or f"vdir_{r_idx}")
            vturn.add_tool(cid, r_idx, frames_by_call.get(cid, ()))
            record("video.step", dict(name=tname, output=fact_text(out_str), round=rounds_done))
            if tname == "python_repl":
                did_repl = True
                tc_args_s = str((tc.get("function") or {}).get("arguments") or "")
                # If inspect_video / verify_mashup / verify_mashup_speakers ran inside python_repl output, capture factual QA too
                if (
                    "[ВИДЕО:" in out_str
                    or "Речь/аудиодорожка:" in out_str
                    or '"score":' in out_str
                    or '"bad_indices":' in out_str
                ):
                    qa_checked_after_repl = True
                    last_qa_snippet = out_str.strip()[-900:]
                elif "send_video" not in tc_args_s:
                    qa_checked_after_repl = False
                if "send_video" in tc_args_s and out_str.strip():
                    last_send_snippet = out_str.strip()[-400:]
            elif tname == "inspect_video":
                qa_checked_after_repl = any(line.startswith("[ВИДЕО:") for line in out_str.splitlines())
                last_qa_snippet = out_str.strip()[-900:] if qa_checked_after_repl else ""

            messages.append({"role": "tool", "tool_call_id": cid, "name": tname, "content": out_str})
    finally:
        vturn.close()
        setattr(ctx, "_in_video_director", prev_in_dir)

    delivered_now = _delivered_now()
    fallback_note = ""
    is_edit_task = bool(base_mashup_dur >= 2.5 or (_has_mashup_edit_intent and is_mashup))
    fb_min_dur = max(2.8, min(5.0, base_mashup_dur * 0.55)) if is_edit_task else 1.2
    if deliver and not delivered_now and did_repl and not has_video():
        inputs = [r["path"] for r in registry_for(ctx).overview()] if project else []
        # always a result: send what was rendered, or cut the prepared pictures + track to the beat
        try:
            fb = await asyncio.wait_for(
                executor.execute(
                    "python_repl",
                    {"code": f"_project_inputs = {inputs!r}\n_fb_min_dur = {round(fb_min_dur, 2)!r}\n" + _FALLBACK_CODE.format(t0=wall_t0 - 5.0)},
                ),
                timeout=max(30.0, t0 + DIRECTOR_WALL_BUDGET_SEC + 40.0 - time.monotonic()),
            )
            fb_s = str(fb or "")
            fb_core = fb_s.split("\n[ФАЙЛЫ /workspace:", 1)[0].split("\n[СРЕДА КОНТЕЙНЕРА:", 1)[0].strip()
            # only a confirmed Telegram send counts: printing a marker is not delivery
            delivered_now = _delivered_now()
            fallback_note = ("собран и отправлен запасной ролик из подготовленных материалов" if delivered_now
                             else "запасная сборка: " + (fb_core or fb_s)[-300:])
        except Exception as e:  # noqa: BLE001
            fallback_note = f"запасная сборка не удалась: {type(e).__name__}"
        log.info("video_director fallback: %s", fallback_note[:200])
    elapsed_sec = round(time.monotonic() - t0, 1)
    sent_msg_ids_after = list(getattr(ctx, "sent_msg_ids_in_turn", None) or [])
    sent_ids_now = [int(x) for x in sent_msg_ids_after[len(sent_msg_ids_before):] if int(x or 0) > 0]
    if stop_reason.startswith("сбой модели"):
        execution_status = "model_error"
    elif stop_reason.startswith("кончилось время"):
        execution_status = "budget_exhausted"
    elif rounds_done >= DIRECTOR_MAX_ROUNDS and not final_report and not delivered_now:
        execution_status = "max_rounds"
    else:
        execution_status = "completed"

    if project:
        registry = registry_for(ctx)
        await registry.run(registry.scan, producer="video")
        videos = [r for r in registry.refs if r["step_id"] == ctx.output_target.step_id and r["kind"] == "video"]
        effective_ok = bool(videos)
        delivery_status = "staged_in_project" if effective_ok else "not_delivered"
    elif delivered_now:
        delivery_status = "delivered"
        effective_ok = True
    elif not deliver:
        effective_ok = bool(final_report and execution_status == "completed")
        delivery_status = "saved_only" if effective_ok else "failed"
    else:
        effective_ok = False
        delivery_status = "failed" if execution_status == "model_error" else "not_delivered"

    set_call_ok(effective_ok)
    record_call_effect("execution_status", execution_status)
    record_call_effect("delivery_status", delivery_status)
    record_call_effect("status", delivery_status)
    if sent_ids_now:
        record_call_effect("sent_media_ids", sent_ids_now)

    emit_event(
        "video_director_done",
        chat_id=ctx.chat_id,
        ok=effective_ok,
        data={
            "model": director_model,
            "rounds": rounds_done,
            "tools_count": len(tools_used),
            "elapsed_sec": elapsed_sec,
            "delivered": delivered_now,
            "execution_status": execution_status,
            "delivery_status": delivery_status,
            "sent_msg_ids": sent_ids_now,
            "qa_checked": qa_checked_after_repl,
            "pt": sub_pt,
            "cat": sub_cat,
            "ct": sub_ct,
            "rt": sub_rt,
        },
    )

    status_tag = "ВИДЕО УЖЕ ОТПРАВЛЕНО В ЧАТ (НЕ дублируй отправку — просто ответь живо от лица Славика!)" if delivered_now else (
        "ВИДЕО НЕ ОТПРАВЛЕНО (см. путь/причину в отчёте режиссёра ниже)"
    )
    if project:
        status_tag = json.dumps(dict(staged_in_project=bool(videos), sent=False,
                                     paths=[r["container_path"] for r in videos]), ensure_ascii=False)
    sent_files_now = list(getattr(ctx, "sent_files_log_in_turn", None) or [])[sent_files_before:]
    factual_bits: list[str] = []
    if sent_files_now:
        factual_bits.append("Отправлено в чат: " + ", ".join(str(x) for x in sent_files_now[-3:]))
    elif last_send_snippet and not final_report:
        factual_bits.append(f"Вывод отправки:\n{last_send_snippet}")
    if last_qa_snippet and not final_report:
        factual_bits.append(f"Последний QA (ориентируйся строго на факты, не додумывай отсутствующие слова):\n{last_qa_snippet}")
    factual_block = ("\n".join(factual_bits) + "\n") if factual_bits else ""
    return (
        f"[VIDEO_DIRECTOR ({director_model}) · {rounds_done} раундов · {len(tools_used)} тулов · {elapsed_sec}с · "
        f"QA={'есть отчёт' if qa_checked_after_repl else 'не подтверждён'}]\n"
        f"Статус доставки: {status_tag}\n"
        + ("В ответе чату без пометок «фан-монтаж», «склейка», «не настоящая цитата», «целиком не говорил» — это мем-формат, "
           "пометки ломают шутку (решение Embro).\n" if (is_mashup or is_toster) else "")
        + "\n"
        + (f"{final_report}\n" if final_report else "")
        + factual_block
        + (f"Причина остановки: {stop_reason}.\n" if stop_reason else "")
        + (f"{fallback_note}.\n" if fallback_note else "")
        + ("" if (final_report or factual_block or stop_reason or fallback_note) else "Субагент завершил работу без текстового резюме.")
    )
