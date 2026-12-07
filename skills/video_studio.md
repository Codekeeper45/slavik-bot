# Плейбук Видео- и Музыкальной Студии Славика (`video_studio`)

Используй этот конвейер для эпичных музыкальных TikTok/AMV-эдитов под бит, динамичного видео/аудио-монтажа, переозвучек, нарезки моментов из YouTube/TikTok/X/Instagram и визуальной самопроверки.

## 1. Как СМОТРЕТЬ видео и референсы
- **Понять сюжет, ритм, динамику и речь целиком:** прямой инструмент `inspect_video(message_id=..., url=..., file_path=..., start_sec=..., end_sec=..., question=...)` (нативный `stealth/tinsel-alpha` + параллельный STT; доступен и внутри `python_repl`!).
- **Разобрать конкретный тренд/эдит перед повтором:** скачай 1 короткий референс (`download_media(url, filename="raw_ref.mkv", max_height=480)`) и прогони через `inspect_video("raw_ref.mkv", question="Разбери по секундам сцены, позы, ракурсы, бит-дроп, вспышки, тряску, цветокор и типографику")`.
- **Разглядеть мелкий текст, тайминг или артефакты покадрово:** `extract_frames("/workspace/edit.mp4", count=6, contact_sheet=True)` → `inspect_image(res["contact_sheet"], question=...)`.

## 2. Поиск и скачивание ЛЮБОЙ музыки, треков и источников в одном `/workspace`
Объединяй подготовку источников в **1–2 цельных скрипта** `python_repl`:
- **Музыка, треки, slowed+reverb / phonk / edit audio (YouTube, SoundCloud, TikTok, IG, X, прямые `.mp3`/`.ogg`/`.wav`):**
  ```python
  tracks = search_music("Lady Gaga Paparazzi Alximo slowed dubstep edit audio", limit=5, source="youtube")
  # Можно передать URL из tracks ИЛИ сразу поисковый запрос:
  aud = download_audio(tracks["results"][0]["url"], filename="music_track")
  beats = detect_beats(aud["path"])
  print("BPM:", beats["bpm"], "DROP:", beats["drop_sec"], "STRONG BEATS:", beats["strong_beats"][:12])
  ```
- **База видео Тостера (`@TosterScriptTwo`, 162 видео, 57k подписанных реплик):**
  ```python
  hits = toster_archive_query(action="search", query="...", speaker="...", limit=5)
  h = hits["results"][0]
  download_media(f"https://youtu.be/{h['video_id']}", filename="raw_toster.mkv",
                 start_sec=max(0, h["start_sec"] - 0.5), end_sec=h["end_sec"] + 1.0, max_height=720)
  ```
- **Трендовые видео/мемы и рефы соцсетей:** `web_search(query=..., platform="tiktok"|"x"|"instagram"|"youtube")` и `find_chat_references(...)` / `media_vault` → качай в `/workspace` через `download_media(source, filename=...)` (`#msg_id`, `vault:ID`, URL).
- **Генерация серии 9:16 keyframe-артов прямо в `/workspace` (с канон-рефами и БЕЗ спама в чат!):**
  ```python
  art = generate_art_to_file(
      "Vertical 9:16 dramatic anime frame: ...",
      filename="scene_03_pin.png",
      ref_msg_ids=[...], ref_media_ids=[...], ref_urls=[...],
      ref_notes="Точно сохранить внешность, причёску и цвета персонажей с рефов; 9:16 вертикальный кадр без текста."
  )
  ```
- **Озвучка прямо в `/workspace` (подводка до дропа или диалог):**
  ```python
  vo = tts_to_file("[whisper] Я же обещала, что буду доброй...", filename="vo_intro.ogg")
  ```

## 3. Сборка ЭПИЧНОГО динамичного эдита под бит (`build_beat_edit` + `make_edit_clip`)
**НИКОГДА не делай музыкальный эдит скучным статичным слайдшоу с медленным `ken_burns_clip`!** Для эпичных TikTok/AMV-эдитов используй **`detect_beats` + `build_beat_edit`**:
1. **Найди главный бит-дроп (`beats["drop_sec"]`)** и выбери окно трека `audio_start = max(0, drop_sec - 5.5)` так, чтобы **первые 5–6с шла напряжённая подводка (buildup)**, а **на точном `drop_sec` взрывался главный кадр кульминации**!
2. **Подбери 5–9 выразительных сцен** (смесь 4–6 кастомных 9:16 артов с канон-рефами + при желании резкий видео-клип из `@TosterScriptTwo`!), где длительность КАЖДОЙ сцены строго попадает в бит (`0.6–1.8с` на дропе — динамично, НЕ держи один кадр по 5 секунд!):
   - `motion`:
     - на подводке: `"dramatic_push"` (нарастающий наезд) или `"slow_zoom_out"`, `flash_in=False`, `rgb_split=False`;
     - на бит-дропе и сильных ударах баса: **`"shake_hit"`** (ударная тряска + наклон камеры), **`"zoom_punch"`** (резкий зум-удар с отскоком), **`"whip_pan_left"` / `"whip_pan_right"`** (резкий смазанный переброс камеры), **`"pulse_beat"`** (пульсация в ритм)!
   - `color_grade`: `"yandere_crimson"` (глубокий чёрно-алый для яндере/драмы), `"bw_crimson"` (ч/б нуар с горящим алым — как Sin City), `"dark_anime"`, `"cyber_neon"`, `"warm_vintage"`, `"none"`.
   - `flash_in=True` + `flash_color="white"|"crimson"` + `rgb_split=True` (хроматическая аберрация на ударе бита!) + `vignette=True`.
   - `text`: короткие ударные слова/строчки песни или фразы в бит (`1–4` слова, `text_pos="center"|"bottom"|"top"`, `text_color="white"|"crimson"|"gold"` — сами «впечатываются» с анимацией удара!).
3. **Пример сборки за 1 вызов `build_beat_edit`:**
   ```python
   res = build_beat_edit(
       scenes=[
           {"src": "scene_01_shadow.png", "duration": 2.2, "motion": "dramatic_push", "color_grade": "bw_crimson", "flash_in": True, "flash_color": "black", "rgb_split": False, "text": "I'M YOUR BIGGEST FAN", "text_pos": "bottom"},
           {"src": "scene_02_eyes.png",   "duration": 2.0, "motion": "dramatic_push", "color_grade": "yandere_crimson", "flash_in": True, "flash_color": "crimson", "rgb_split": True, "text": "UNTIL YOU'RE MINE", "text_pos": "bottom", "text_color": "crimson"},
           # <-- ТОЧНО НА БИТ-ДРОПЕ: КУЛЬМИНАЦИЯ!
           {"src": "scene_03_pin.png",    "duration": 1.4, "motion": "shake_hit",     "color_grade": "yandere_crimson", "flash_in": True, "flash_color": "white", "rgb_split": True, "text": "PA-PA-PAPARAZZI", "text_pos": "top", "text_color": "crimson"},
           {"src": "scene_04_close.png",  "duration": 1.1, "motion": "zoom_punch",    "color_grade": "bw_crimson",      "flash_in": True, "flash_color": "crimson", "rgb_split": True},
           {"src": "scene_05_pin2.png",   "duration": 1.3, "motion": "whip_pan_left", "color_grade": "yandere_crimson", "flash_in": True, "flash_color": "white", "rgb_split": True, "text": "BABY", "text_pos": "center", "text_color": "crimson"},
           {"src": "raw_toster.mkv",      "duration": 1.6, "motion": "zoom_punch",    "color_grade": "dark_anime",      "flash_in": True, "flash_color": "white", "rgb_split": True, "start_sec": 0.5},
           {"src": "scene_06_outro.png",  "duration": 2.0, "motion": "slow_zoom_out", "color_grade": "yandere_crimson", "flash_in": True, "flash_color": "crimson", "rgb_split": True, "text": "PAPARAZZI", "text_pos": "center", "text_color": "crimson"},
       ],
       audio_path=aud["path"],
       dst="paparazzi_edit.mp4",
       audio_start=audio_start,
       voiceover_path="vo_intro.ogg",   # опционально: короткая реплика в подводке ДО дропа!
       voiceover_start=0.2,
       music_vol=0.95,
       voice_vol=1.30,
       fade_out=0.7,
   )
   ```

## 4. Внешний профессиональный Rust-видеоредактор Kimo (`kimo_*` через MCP)
На хосте подключён внешний headless-редактор **Kimo (`kimo-mcp v26.11.1`, 550+ команд, 14 доменов)** — без утяжеления контейнера! Идеален для **кинетической типографики, векторной моушн-графики (как в клипах про `p(doom)`), многослойных композиций, кейфреймов, частиц, SVG/фигур, аудио-микса и Engine Eyes**:
- `kimo_status()` — проверить статус и 14 доменов (`project`, `timeline`, `animate`, `effects`, `masks`, `text`, `graphics`, `vfx3d`, `tracking`, `color_grade`, `color_science`, `scopes`, `audio`, `output`).
- `kimo_tools(query="keyframe")` / `kimo_tools(query="particle")` / `kimo_tools(query="shape")` — поиск среди 550+ команд и эффектов с точными аргументами.
- `kimo_describe("add_shape")` или `kimo_describe("graphics")` — точная сигнатура действия или список всех действий домена.
- `kimo_call("<домен>", action="<действие>", ...)` — вызов Kimo (все пути `/workspace/...` мапятся автоматически; Engine Eyes-кадры сохраняются в `res["saved_frames"]` → осматривай их через `inspect_image()`!).
- `kimo_reset()` — сбросить текущий проект Kimo перед новым монтажом.
- **Рабочий каркас в Kimo MCP:**
  ```python
  kimo_reset()
  kimo_call("project", action="project_set", width=854, height=480, fps=24)
  v1 = kimo_call("timeline", action="add_track", name="BG")["data"]["track_id"]
  v2 = kimo_call("timeline", action="add_track", name="FX")["data"]["track_id"]
  v3 = kimo_call("timeline", action="add_track", name="TEXT")["data"]["track_id"]
  # Импорт медиа/аудио или добавление фигур, текста, SVG, эффектов, кейфреймов:
  kimo_call("project", action="import_media", path="/workspace/music.m4a")
  kimo_call("text", action="add_text", track_id=v3, text="P(DOOM) = 1.00", start=0.0, duration=2.5, size=64, color=[255, 110, 20, 255])
  # Визуальная самопроверка отдельного кадра (Engine Eyes):
  rf = kimo_call("output", action="render_frame", time=1.0, path="/workspace/tmp_kimo_f1.png", inline="always")
  # Финальный рендер в H.264 MP4 прямо в /workspace:
  kimo_call("output", action="export", path="/workspace/kimo_final.mp4", audio=True, low_memory=True)
  ```
- **Комбинируй лучшее:** для кинетической графики/слоёв/кейфреймов/частиц используй **Kimo MCP** (и при желании импортируй в Kimo заранее отрисованные Python/SVG/PNG-ассеты или музыку из `download_audio`), а для быстрых AMV-эдитов под бит — `build_beat_edit`!

## 5. Музыкальный sentence-mixing мешап («персонаж поёт песню» из нарезки слов!)
Когда просят, чтобы **один персонаж спел песню** из вырванных из контекста слов из разных видео **с видимым видеорядом и переходами между моментами вырезания**:
1. **Найди все слова песни у одного спикера за 1 вызов (`action="words"`):**
   ```python
   wres = toster_archive_query(
       action="words",
       query="всё что тебя касается всё что меня касается всё только начинается начинается",
       speaker="Тостер",
       limit=6,
   )
   print("Покрытие:", wres["coverage_pct"], "Не нашлось:", wres["missing_words"])
   ```
   - Если у запрошенной песни не хватает ключевых слов (покрытие < 100%) и разрешили выбрать другую песню — подбери культовую русскую песню со **100% покрытием**!
   - Для каждого слова в строке бери **РАЗНЫЕ `video_id`** (из `wres["words"][слово]`), чтобы при каждом слове зритель видел резкий переход на другой момент другого выпуска шоу!
2. **Скачай точные короткие фрагменты каждого слова + минусовку песни:**
   - Инструментал/караоке-минус: `tracks = search_music("<песня> минус караоке instrumental", limit=5)` → `bg = download_audio(tracks["results"][0]["url"], filename="backing_minus")` → `beats = detect_beats(bg["path"])`.
   - Клипы слов (с небольшим буфером `±0.08с`, `max_height=480` для скорости, `force_keyframes_at_cuts` режет точно!):
     ```python
     dl = download_media(f"https://youtu.be/{hit['video_id']}", filename=f"raw_w{i:02d}.mkv",
                         start_sec=max(0, hit["start_sec"] - 0.08), end_sec=hit["end_sec"] + 0.10, max_height=480)
     ```
3. **Собери мешап через `build_sentence_mashup` (видео 100% видно, НЕ скрывай кадры!):**
   ```python
   res = build_sentence_mashup(
       clips=[
           {"src": "raw_w00.mkv", "word": "Всё", "line": "Всё, что тебя касается!",
            "source_label": f"{hit['video'][:28]} · {hit['at']}", "target_dur": 0.42},
           ...
       ],
       dst="toster_sings_mashup.mp4",
       backing_audio_path=bg["path"],
       backing_start=chorus_start_sec,  # старт припева минусовки!
       width=1280, height=720,          # 16:9 сохраняет оригинальный кадр YouTube без обрезки персонажей!
       backing_vol=0.28, voice_vol=1.65,
       show_source_badge=True, show_lyric=True, cut_flash=True,
   )
   ```

## 6. Форматы и базовый монтаж `ffmpeg`
- **Рабочие файлы в `/workspace`:** `MKV` (`-c copy`) и `Opus` (`.ogg`).
- **Доставка в Telegram:**
  - Инлайн-плеер / кружок / GIF / WebM-стикер: `send_video("edit.mp4", caption=...)` (`as_circle=True` / `as_gif=True` / `make_video_sticker`).
  - Точный контейнер без перекодирования (`.mkv`, `.webm`, `.mov`, `.avi`, `.mp3`, `.flac`, `.ogg`): `convert_media(...)` → `send_video(..., as_document=True)` или `send_file(...)`.
- **Базовые кирпичики:** `probe_media`, `ffmpeg_run`, `trim_media`, `ken_burns_clip`, `concat_videos`, `stack_videos`, `overlay_caption`, `burn_subtitles`, `mix_or_replace_audio(..., mode="duck"|"mix"|"replace")`, `make_video_sticker`, `convert_media`.

## 7. ОБЯЗАТЕЛЬНАЯ САМОПРОВЕРКА ДО `send_video`
1. `qa = preflight_verify_media("/workspace/final.mp4", expect_audio=True)` — ловит чёрный кадр, нечётные размеры, потерю звука (`< 0.3 с`).
2. **`inspect_video("/workspace/final.mp4", question="Оцени ритм, попадание кульминации в дроп, читаемость текста, сходство персонажей и визуальные артефакты")`** (+ при необходимости `extract_frames` → `inspect_image`).
3. Нашёл косяк (плохой кадр, нечитаемый текст, слабая динамика, рассинхрон) — **пересобери и перепроверь**, только потом отправляй `send_video(...)`!
4. Черновики называй с префиксом `raw_` / `tmp_` / `frames_` (автоочистка через 45 мин).
