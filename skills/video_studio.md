# Плейбук Видео-, Аудио- и Дубляж-Студии Славика (`video_studio`)

Используй этот конвейер для просмотра и переработки присланных видео (перевод, многоголосый дубляж, субтитры, правки), поиска трендов и исходников в **X и TikTok**, эпичных музыкальных TikTok/AMV-эдитов под бит, плавных музыкальных sentence-mixing мешапов, работы с внешним Rust-редактором **Kimo MCP** и визуально-аудиальной самопроверки.

## 1. Как СМОТРЕТЬ и ПОНИМАТЬ видео + работать с видео, которое прислал пользователь
- **Смотри КАЖДОЕ присланное видео/кружок/ссылку глазами + ушами:** `inspect_video(message_id=..., url=..., file_path=..., start_sec=..., end_sec=..., question=...)` (`stealth/tinsel-alpha` + параллельный STT `gemini-2.5-flash` с таймкодами `[MM:SS]` и речью!).
- **Если нужно детально разобрать мелкий текст, позы или тайминг:** `extract_frames("/workspace/in.mp4", count=6, contact_sheet=True)` → `inspect_image(res["contact_sheet"], question=...)`.
- **Работа с готовым видео от пользователя (перевести / озвучить / добавить текст, мемы, эффекты, музыку):**
  1. Посмотри и расшифруй оригинал: `inspect_video(message_id=MSG_ID, question="Разбери все сцены по секундам, кто говорит и что именно, видимый текст и эмоции")`.
  2. Скачай оригинал в `/workspace`: `download_media(f"#{MSG_ID}", filename="raw_in.mkv")`.
  3. **Перевод и многоголосый дубляж в 1 вызов (`dub_video`):** подбери голоса персонажей (раздел 2!), переведи реплики с учётом тайминга и собери готовый дубляж с приглушением оригинала + кириллическими субтитрами:
     ```python
     res = dub_video(
         "raw_in.mkv",
         lines=[
             {"speaker": "Гемини", "voice_id": "Гемини", "text": "[dramatic] Ты серьёзно думал, что уйдёшь отсюда?", "start_sec": 0.4},
             {"speaker": "Гемма",  "voice_id": "Гемма",  "text": "[chuckle] Конечно нет, я просто проверяла твои нервы.", "start_sec": 3.5},
         ],
         dst="dubbed_ru.mp4",
         mode="duck",      # "duck" оставляет приглушённый оригинал и эффекты, "replace" полностью меняет звук
         orig_vol=0.14, voice_vol=1.45, burn_subs=True,
     )
     ```
  4. **Добавить мемы / титры / зум / музыку / перемонтировать видео юзера:** режь и накладывай через `make_edit_clip` / `build_beat_edit` / `overlay_caption` / `burn_subtitles` / `kimo_call`!

## 2. Голоса Fish Audio `s3-pro-free` под тему чата + МНОГОГОЛОСАЯ ОЗВУЧКА
**НИКОГДА не залипай автоматически в свой дефолтный голос!** Подбирай голос(а) под тему чата, персонажей и сцену:
- **Движок по умолчанию:** **Fish Audio `s3-pro-free`** (нативный 48kHz Opus + теги эмоций `[chuckle]`, `[laugh]`, `[whisper]`, `[sigh]`, `[excited]`, `[sad]`, `[singing]`, `[pause]`).
- **В фандоме ТостерСкрипт / НейроМафии (`Тостер Скрипт`, `Светомафия`, `Гетерошиппы`):** используй **настоящие голоса персонажей нейрошоу** с Fish Audio! Можешь передавать прямо имя персонажа в `voice_id` (или искать через `search_voices(query)`):
  - `Тостер` (ведущий), `Гемини`, `Гемма` (жен.), `Клод` / `Опус`, `Дипсик`, `Мистраль`, `ЧатГПТ`, `Грок`, `Кодекс`, `Чат Твича`, `ГигаЧат`, `Перплексити`, `ЯндексГПТ`, `Минимакс`, `Алиса` (жен.).
- **В любых других чатах и фандомах:** ищи тематические голоса прямо из `python_repl` через `search_voices("имя персонажа / диктор / аниме / стиль", language="ru", limit=8)` (или `voice_settings(action="search")`)!
- **Многоголосая дорожка для монтажа, эдитов и диалогов (`build_multivoice_track`):**
  ```python
  mv = build_multivoice_track(
      lines=[
          {"speaker": "Тостер", "voice_id": "Тостер", "text": "[excited] Итак, голосование окончено, смотрим на результат!", "pause_after": 0.25},
          {"speaker": "Клод",   "voice_id": "Клод",   "text": "[sigh] Смотрю на расклад и вижу, что вы снова выгнали мирного.", "pause_after": 0.20},
          {"speaker": "Гемма",  "voice_id": "Гемма",  "text": "[whisper] А я предупреждала ещё на первом круге...", "pause_after": 0.15},
      ],
      dst="dialogue_s3.ogg",
      gap_sec=0.22,
  )
  # Дальше подкладывай mv["path"] в build_beat_edit(..., voiceover_path=mv["path"]) или в Kimo MCP / ffmpeg!
  ```
- **В прямом `send_voice` тоже работает многоголосие Fish `s3-pro-free`:** передай `speakers=[{"name": "Гемини", "voice": "Гемини"}, {"name": "Гемма", "voice": "Гемма"}]` и диалог построчно `Гемини: ...\nГемма: ...`!

## 3. Поиск трендов и исходников в X (Twitter), TikTok, YouTube и SoundCloud
Объединяй поиск и подготовку источников в **1–2 скрипта** `python_repl`:
- **Тренды, виральные эдиты, мемы и шаблоны из X и TikTok:**
  1. Ищи живые посты и трендовые ролики: `web_search("...", platform="tiktok")` и `web_search("...", platform="x")` (а визуальные рефы/скрины: `web_image_search("...", source="tiktok")` / `source="x"`).
  2. Скачивай найденные клипы прямо в `/workspace`: `download_media(url, filename="raw_trend.mkv", max_height=720)` (поддерживает TikTok, X/Twitter, Instagram Reels, YouTube, Reddit!).
  3. **Обязательно посмотри тренд глазами** (`inspect_video("raw_trend.mkv", question="Разбери структуру тренда: хук, темп, склейки, текст, звук и панчлайн")`) — так ты точно повторишь ритм или заберёшь нужный фрагмент/мемную вставку/тренд-звук (`download_audio(tiktok_or_x_url, filename="trend_audio")`)!
- **Любая музыка, треки, минусовки, slowed+reverb / phonk / edit audio:**
  ```python
  tracks = search_music("Lady Gaga Paparazzi Alximo slowed edit audio", limit=5, source="youtube")
  aud = download_audio(tracks["results"][0]["url"], filename="music_track")
  beats = detect_beats(aud["path"])
  print("BPM:", beats["bpm"], "DROP:", beats["drop_sec"], "STRONG BEATS:", beats["strong_beats"][:12])
  ```
- **База видео Тостера (`@TosterScriptTwo`, 162 видео, 57k подписанных реплик):**
  - Моменты по смыслу/цитате: `toster_archive_query(action="search", query="...", speaker="...", limit=5)` → `download_media(f"https://youtu.be/{h['video_id']}", filename="raw_toster.mkv", start_sec=max(0, h["start_sec"] - 0.5), end_sec=h["end_sec"] + 1.0, max_height=720)`.
- **Генерация серии 9:16 keyframe-артов прямо в `/workspace` (с канон-рефами и БЕЗ спама в чат!):**
  ```python
  art = generate_art_to_file(
      "Vertical 9:16 dramatic anime frame: ...",
      filename="scene_03_pin.png",
      ref_msg_ids=[...], ref_media_ids=[...], ref_urls=[...],
      ref_notes="Точно сохранить внешность, причёску и цвета персонажей с рефов; 9:16 вертикальный кадр без текста."
  )
  ```

## 4. Сборка ЭПИЧНОГО динамичного эдита под бит (`build_beat_edit` + `make_edit_clip`)
**НИКОГДА не делай музыкальный эдит статичным слайдшоу!** Используй `detect_beats` + `build_beat_edit`:
1. Найди бит-дроп (`beats["drop_sec"]`), выбери `audio_start = max(0, drop_sec - 5.5)` — первые 5–6с подводка (можно с многоголосой озвучкой персонажей из `build_multivoice_track`!), на точном `drop_sec` взрыв кульминации!
2. 5–9 выразительных сцен (`0.6–1.8с` на дропе):
   - `motion`: `"dramatic_push"` / `"slow_zoom_out"` (подводка); `"shake_hit"`, `"zoom_punch"`, `"whip_pan_left"`, `"whip_pan_right"`, `"pulse_beat"` (дроп и басы!).
   - `color_grade`: `"yandere_crimson"`, `"bw_crimson"`, `"dark_anime"`, `"cyber_neon"`, `"warm_vintage"`, `"none"`.
   - `flash_in=True`, `flash_color="white"|"crimson"`, `rgb_split=True`, `vignette=True`, `text="1-4 слова"` (`text_color="white"|"crimson"|"gold"`).

## 5. Внешний профессиональный Rust-видеоредактор Kimo (`kimo_*` через MCP)
На хосте подключён внешний headless-редактор **Kimo (`kimo-mcp v26.11.1`, 550+ команд, 14 доменов)** — без утяжеления контейнера! Идеален для **кинетической типографики, векторной моушн-графики, многослойных композиций, кейфреймов, частиц, SVG/фигур и Engine Eyes**:
- `kimo_status()` / `kimo_tools(query="...")` / `kimo_describe("add_shape"|"graphics")` / `kimo_call("<домен>", action="<действие>", ...)` / `kimo_reset()`.
- Рабочий каркас:
  ```python
  kimo_reset()
  kimo_call("project", action="project_set", width=854, height=480, fps=24)
  v1 = kimo_call("timeline", action="add_track", name="BG")["data"]["track_id"]
  v2 = kimo_call("timeline", action="add_track", name="TEXT")["data"]["track_id"]
  kimo_call("text", action="add_text", track_id=v2, text="P(DOOM) = 1.00", start=0.0, duration=2.5, size=64, color=[255, 110, 20, 255])
  rf = kimo_call("output", action="render_frame", time=1.0, path="/workspace/tmp_kimo_f1.png", inline="always")
  kimo_call("output", action="export", path="/workspace/kimo_final.mp4", audio=False, low_memory=True)
  # Если аудио удобнее свести отдельно — сразу сведи через mix_or_replace_audio("/workspace/kimo_final.mp4", music_path, "/workspace/final.mp4", mode="replace")!
  ```

## 6. ПЛАВНЫЙ музыкальный sentence-mixing мешап («персонаж поёт песню» из нарезки слов!)
Когда один персонаж «поёт» песню из вырванных из контекста слов с **видимым оригинальным видео** и **мягкими музыкальными переходами (БЕЗ спешки и резких аудио-обрывов!)**:
1. **Проверь 100% слов у спикера за 1 вызов (`action="words"`):**
   ```python
   wres = toster_archive_query(
       action="words",
       query="всё что тебя касается всё что меня касается всё только начинается начинается",
       speaker="Тостер", limit=6,
   )
   ```
   - Если нужен точный текст припева песни — **сам найди его через `web_search("<песня> текст припев")`** (НЕ проси пользователя присылать слова!).
   - Если у запрошенной песни покрытие < 100% — выбери культовую песню со **100% покрытием**!
   - Для каждого слова бери **РАЗНЫЕ `video_id`** из `wres["words"][слово]`, чтобы каждый раз зритель видел переход на новый момент другого выпуска.
   - **НЕ лепи куцый 5-секундный огрызок!** Собирай полноценный **10–18с припев** (например, 2 круга припева или припев + бридж — 16–24 клипа с естественным темпом пения!).
2. **Скачай слова с небольшим мягким запасом (`±0.10с`, `max_height=480`) + караоке-минусовку (`search_music` → `download_audio` → `detect_beats`).**
3. **Собери ПЛАВНЫЙ мешап через `build_sentence_mashup` (паузы + аудио-кроссфейды + склейка тембра `audio_glue`!):**
   - **Обязательно оставляй воздух между словами и строками**, чтобы слова не сливались в скороговорку и переходы в звуке были мягкими:
     - `word_gap=0.10` (небольшая естественная пауза между словами, можно тюнить индивидуально через `pause_after` у длинных слов!),
     - `phrase_pause=0.36` (автоматическая музыкальная пауза-вдох в конце каждой строки припева, чтобы мелодия минусовки дышала!),
     - `crossfade_ms=45` (реальный плавный аудио-кроссфейд между стыками слов — убирает резкие обрывы и щелчки!),
     - `audio_glue=True` (единая студийная эквализация + лёгкая комната + выравнивание громкости всей вокальной шины!),
     - `width=1280, height=720` (чистый HD 16:9 — и оригинальные кадры YouTube, и верхняя плашка с таймкодом, и караоке читаются идеально!).
   ```python
   res = build_sentence_mashup(
       clips=[
           {"src": "raw_w00.mkv", "word": "Всё", "line": "Всё, что тебя касается!",
            "source_label": f"{hit['video'][:26]} · {hit['at']}", "target_dur": 0.48},
           ...
       ],
       dst="toster_sings_mashup.mp4",
       backing_audio_path=bg["path"], backing_start=chorus_start_sec,
       width=1280, height=720,
       word_gap=0.10, phrase_pause=0.36, crossfade_ms=45.0, audio_glue=True,
       backing_vol=0.32, voice_vol=1.55,
       show_source_badge=True, show_lyric=True, cut_flash=True,
   )
   ```

## 7. Форматы, доставка и ОБЯЗАТЕЛЬНАЯ САМОПРОВЕРКА ДО `send_video`
- **Доставка:** `send_video("edit.mp4", caption=...)` (`as_circle=True` / `as_gif=True` / `as_document=True` для `.mkv`/`.webm`/`.mov`).
- **Самопроверка ОБЯЗАТЕЛЬНА:**
  1. `preflight_verify_media("/workspace/final.mp4", expect_audio=True)`.
  2. `inspect_video("/workspace/final.mp4", question="Оцени ритм, плавность речи и аудио (с таймкодами!), видимость исходного видео, читаемость текста/плашек и артефакты")` — теперь с рабочим `gemini-2.5-flash` STT ты СЛЫШИШЬ речь и проверяешь её глазами + ушами!
  3. Нашёл косяк (слишком быстро, резкий стык, плохой кадр, нечитаемый текст) — **подкрути паузы/параметры и пересобери**, только потом отправляй `send_video(...)`!
  4. Черновики называй с префиксом `raw_` / `tmp_` / `frames_` (автоочистка через 45 мин).
