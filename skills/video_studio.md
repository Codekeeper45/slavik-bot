# Плейбук Видео-, Аудио- и Дубляж-Студии Славика (`video_studio`)

Используй этот конвейер для просмотра и переработки присланных видео (перевод, многоголосый дубляж, субтитры, правки), поиска трендов и исходников в **X и TikTok**, эпичных музыкальных TikTok/AMV-эдитов под бит, плавных музыкальных sentence-mixing мешапов, работы с внешним Rust-редактором **Kimo MCP** и визуально-аудиальной самопроверки.

## 0. Быстрый список готовых медиа-функций в `python_repl`
- **Скачать любую музыку/трек/классику/SFX по названию или URL (2–4с, YouTube → SoundCloud → Wikimedia):** `download_audio("Erik Satie Gymnopedie No 1 piano", filename="music_track")` / `search_music(query, limit=5)`
- **Скачать видео/рилс/клип (TikTok, X, YouTube, Instagram, Reddit):** `download_media(url, filename="raw.mkv", max_height=720)`
- **Скачать арт-галерею / медиа-пост (350+ сайтов):** `download_gallery(url, max_items=10)`
- **Собрать многоголосую озвучку Fish Audio:** `build_multivoice_track(lines=[...], dst="dialogue.ogg")` / `search_voices(query, language="ru")`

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
- **В фандоме ТостерСкрипт / НейроМафии (`Тостер Скрипт`, `Светомафия`, `Гетерошиппы`):** используй **настоящие верифицированные голоса персонажей нейрошоу** с Fish Audio! Можешь передавать прямо имя персонажа в `voice_id`:
  - `Тостер` (ведущий), `Гемини`, `Гемма` (жен.), `Клод` / `Опус`, `Дипсик`, `Мистраль`, `ЧатГПТ`, `Грок`, `Кодекс`, `Чат Твича`, `ГигаЧат`, `Перплексити`, `ЯндексГПТ`, `Минимакс`, `Алиса` (жен.), `Зая` (жен.), `Мимо`, `Девстраль` (жен.), `Хайку`, `Фэйбл`.
  - У `Кими`, `Квен`, `Флэш`, `Пикстраль`, `Солар`, `Астра` пока нет верифицированного голоса на Fish Audio — не подменяй их чужим голосом, собирай их реплики реальными словами из архива!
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
- **Любая музыка, треки, классика, фоны для видео, минусовки, slowed+reverb / phonk / edit audio / SFX (качается за 2–4с!):**
  ```python
  # В 1 вызов (сам ищет по каскаду YouTube -> SoundCloud -> Wikimedia Commons и сразу качает аудио!):
  aud = download_audio("Erik Satie Gymnopedie No 1 piano", filename="music_track")
  # Или сначала выбрать вариант вручную (source="youtube" | "soundcloud" | "wikimedia"):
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

## 6. Мешапы из архива Тостера: персонаж «говорит» или «поёт» (sentence mixing)
Фраза, диалог персонажей или песня, собранные из настоящих слов персонажей шоу. **Один вызов вместо ручной нарезки:**
```python
res = fetch_archive_words(lines=[
    {"speaker": "Мистраль", "text": "Хризоблеск крутая?"},
    {"speaker": "Тостер",   "text": "Чего? Мистраль, это мафия, а не донат почта"},
])          # или fetch_archive_words(text="...", speaker="Гемма")
print(res["ear_check"], res["voiced_by_tts"], res["elapsed_sec"])
```
- Каждое слово — свой MP4 в `res["clips"]` по порядку: точные границы слова (выравнивание по звуку), **каждое прослушано**
  (вырезка с куском соседнего слова подрезается или заменяется другим вхождением), разные выпуски.
- Имена/ники пиши **кириллицей в именительном падеже** («Тимур Замурий», «Ася Куран», а не латиницей и не «Замурия»/«Асе»):
  `fetch_archive_words` также сам подтягивает близкую падежную форму имени из `near_forms` и кириллическую транслитерацию до TTS.
  Для открытых запросов («другим участникам из чата») сначала проверь имена через `toster_archive(action='words', speaker=...)` и
  выбирай тех, кого персонаж **реально называл в шоу**, чтобы обойтись живыми вырезками без TTS.
- Слова, которых у персонажа нет, **уже озвучены его голосом** (Fish) на **живом видеофоне** этого персонажа — `kind: "tts"`. Не отказывай и не жди.
- **Кэш битых спикеров:** если на проверке кадров (`inspect_video`) попался чужой персонаж под ошибочной табличкой архива (напр. Мимо вместо Кими) или донат-письмо — вызови `mark_bad_archive_clip(video_id, start_sec, speaker, reason='...')`, чтобы этот кусок больше никогда не выбирался.
- **Быстрые правки за 15 с:** если просят заменить один клип, поменять музыку или паузы в уже отправленном ролике — вызови `load_mashup_clips(msg_id=...)` (подтягивает `*_clips.json` из `/workspace`) и пересобери `build_sentence_mashup` только с правкой, не скачивая остальные клипы заново.
- Не качай слова по одному через `toster_archive_query(action="words")` + `download_media`: это в 5–10 раз медленнее и упирается в лимит 8 скачиваний.

**Речь или диалог:**
```python
out = build_sentence_mashup(clips=res["clips"], dst="mashup.mp4", word_gap=0.10, phrase_pause=0.30,
                            crossfade_ms=25, audio_glue=True, show_source_badge=False, show_lyric=True)
print(verify_mashup("mashup.mp4", "Хризоблеск крутая? Чего? Мистраль, это мафия, а не донат почта"))
```

**Песня (слова на ритме, по желанию — в ноты):**
```python
ly = fetch_synced_lyrics("Счастье", "Нервы")              # строки с таймкодами оригинала
song = download_audio("Нервы Счастье", filename="song.m4a")  # оригинал; сверь длительность с ly["duration"]
minus = download_audio("Нервы Счастье минус караоке", filename="minus.m4a")  # если нашлась
chorus = [l for l in ly["lines"] if 60 <= l["t"] <= 80]  # нужный кусок; сдвинь t, если трек длиннее/короче
res = fetch_archive_words(text=" ".join(l["text"] for l in chorus), speaker="Гемма")
out = build_song_mashup(clips=res["clips"], song_path=song["path"], dst="song.mp4", lyrics=chorus,
                        minus_path=minus.get("path", ""), melody=True)
print(out["bpm"], out["slots"][:4]); print(verify_mashup("song.mp4", " ".join(l["text"] for l in chorus)))
```
- `build_song_mashup` ставит **начало каждого слова на долю** (сетка из `detect_beats`), растягивает слово под слот без смены
  тембра (rubberband), `melody=True` подтягивает слово к ноте вокала оригинала. Нет минусовки — центр (голос) вырезается из оригинала.
- Без `lyrics` слова идут по сетке долей от `song_start`.

**Правила:**
- **Результат есть всегда.** Неидеальный ролик лучше отказа; проверка не идеальна — одна пересборка, потом отправляй лучшее.
- **Никаких пометок** «монтаж», «не настоящая цитата», «фан-монтаж», «озвучено синтезом» ни в ролике, ни в подписи, ни в ответе:
  это мем-формат, всем понятно, а пометка убивает шутку.
- Подпись — короткая и в тон шутке (или без подписи).

## 7. Форматы, доставка и ОБЯЗАТЕЛЬНАЯ САМОПРОВЕРКА ДО `send_video`
- **Доставка:** `send_video("edit.mp4", caption=...)` (`as_circle=True` / `as_gif=True` / `as_document=True` для `.mkv`/`.webm`/`.mov`).
- **Самопроверка ОБЯЗАТЕЛЬНА:**
  1. `preflight_verify_media("/workspace/final.mp4", expect_audio=True)`.
  2. `inspect_video("/workspace/final.mp4", question="Оцени ритм, плавность речи и аудио (с таймкодами!), видимость исходного видео, читаемость текста/плашек и артефакты")` — теперь с рабочим `gemini-2.5-flash` STT ты СЛЫШИШЬ речь и проверяешь её глазами + ушами!
  3. Нашёл косяк (слишком быстро, резкий стык, плохой кадр, нечитаемый текст) — **подкрути паузы/параметры и пересобери**, только потом отправляй `send_video(...)`!
  4. Черновики называй с префиксом `raw_` / `tmp_` / `frames_` (автоочистка через 45 мин).
  5. Перед отправкой готового видео можно сделать быстрый визуальный лист `render_preview("/workspace/out.mp4")` + `inspect_artifact("/workspace/out.mp4")` (проверка длительности, кодеков, наличия звука и читаемости субтитров/титров на кадрах).
