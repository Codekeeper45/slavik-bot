# Плейбук Видео- и Аудио-студии Славика (`video_studio`)

Используй этот конвейер для любого видео/аудио-монтажа, TikTok-эдитов, переозвучек, нарезки моментов из YouTube/TikTok/X/Instagram и проверки видео.

## 1. Как СМОТРЕТЬ видео
- **Понять сюжет, движение и речь целиком:** прямой инструмент `inspect_video(message_id=..., url=..., file_path=..., start_sec=..., end_sec=..., question=...)` (работает через `stealth/tinsel-alpha` + параллельную расшифровку речи STT; доступен и внутри `python_repl`!).
- **Разглядеть мелкий текст, тайминг склейки или косяк монтажа покадрово:** внутри `python_repl` вызови `extract_frames("/workspace/edit.mkv", count=6, contact_sheet=True)` → посмотри `res["contact_sheet"]` через `inspect_image(res["contact_sheet"], question=...)` или прогони кадр через `ocr_boxes(frame)`.

## 2. Сбор всех источников в `/workspace` (без спама черновыми файлами в чат!)
Объединяй подготовку источников в **1–2 цельных скрипта** `python_repl` (НЕ дроби на 10 мелких шагов!):
- **База видео Тостера (`@TosterScriptTwo`, 162 видео, 57k подписанных реплик):**
  ```python
  hits = toster_archive_query(action="search", query="мафия", speaker="Гемини", limit=5)
  for i, h in enumerate(hits["results"][:3]):
      vid = h["video_id"]
      s = max(0, h["start_sec"] - 1.5)
      e = h["end_sec"] + 2.0
      download_media(f"https://youtu.be/{vid}", filename=f"raw_toster_{i}.mkv", start_sec=s, end_sec=e, max_height=720)
  ```
- **Длинные ролики YouTube (снайпер таймкодов):** сначала `youtube_find_windows(url, "ключевые слова")` (0.5с без скачивания) → скачай 30с окно в `360p` и уточни секунды через `inspect_video(..., question="назови точные секунды начала и конца момента")` → вырежи чистый `720p` кусок через `download_media(url, start_sec=..., end_sec=...)`.
- **Трендовые видео/мемы и посты соцсетей:** `web_search(query=..., platform="tiktok"|"x"|"instagram"|"youtube")` и `web_image_search(query=..., prefer_canon=True)` / `pinterest_search(...)` → качай нужные ролики и фрагменты через `download_media(url, filename="raw_meme.mkv", start_sec=..., end_sec=...)`, картинки — через `fetch_file(url, "ref.jpg")` или `download_media(msg_id)` (из чата/сейфа `vault:ID`).
- **Генерация артов прямо в `/workspace` (без спама в чат!):**
  ```python
  art = generate_art_to_file("Эпичный постер персонажа ...", filename="art_01.png", ref_urls=[...], ref_notes="...")
  ken_burns_clip(art["path"], "clip_art_01.mkv", duration=3.0, width=720, height=1280, zoom_start=1.0, zoom_end=1.15)
  ```
- **Озвучка голосом Славика прямо в `/workspace` (без спама войсами!):**
  ```python
  vo = tts_to_file("[excited] Когда Гемини клянётся, что она мирная...", filename="vo_01.ogg")
  print("Длительность озвучки:", vo["duration"])
  ```

## 3. Умный выбор формата (MP4 НЕ обязателен везде!)
- **Рабочие файлы и кэш в `/workspace`:** используй **`MKV`** (быстрый `-c copy` для любых кодеков VP9/AV1/H.264+Opus без потери качества) и **`Opus` (`.ogg`)** для аудио.
- **Инлайн-видео в ленте Telegram (iOS/Android/Desktop/Web) и кружки:** `send_video("/workspace/final.mkv", caption=...)` или `send_video(..., as_circle=True)` — хост сам проверит `ffprobe`, сделает стриминг `H.264/HEVC yuv420p + AAC + faststart` и прикрепит JPEG-обложку `thumb`!
- **Видео-стикеры с прозрачностью:** `make_video_sticker(src, "st.webm", duration=2.9, text="...")` → `send_video("st.webm")`.
- **Луп-GIF без звука:** `send_video("loop.mp4", as_gif=True)`.
- **Любой другой формат без перекодирования (`.webm`, `.mkv`, `.mov`, `.avi`, `.gif`, `.mp3`, `.ogg`, `.flac`):** `convert_media(src, "out.webm", container="webm")` → `send_video("out.webm", as_document=True)` или `send_file("track.mp3", title="...", performer="...")`.

## 4. Монтаж `ffmpeg` и обязательная самопроверка перед отправкой
1. **Монтажные кирпичики** (плюс полная свобода сырого `ffmpeg_run([...])`, всегда держи `-threads 2 -preset veryfast`):
   - `trim_media(src, dst, start_sec, end_sec, speed=1.0, mute=False)`
   - `ken_burns_clip(img, dst, duration=3.0, width=720, height=1280)` — оживляет арты под 9:16 TikTok!
   - `concat_videos(paths, dst, width=720, height=1280, fps=30, xfade_sec=0.25, normalize_audio=True)` — сводит разное разрешение/FPS, добавляет тишину клипам без звука и выравнивает громкость `loudnorm`!
   - `stack_videos(top_or_left, bottom_or_right, dst, layout="vstack"|"hstack")` — split-screen / реакция.
   - `overlay_caption(src, dst, top_text="", bottom_text="")` и `burn_subtitles(src, dst, [(0.2, 2.4, "Первая фраза"), ...])` — чёткие кириллические титры без багов `drawtext`.
   - `mix_or_replace_audio(vid, aud, dst, mode="duck"|"mix"|"replace")` — `mode="duck"` автоматически приглушает фон под голос Славика (`sidechaincompress`)!
2. **ОБЯЗАТЕЛЬНАЯ САМОПРОВЕРКА ДО `send_video`:**
   - Прогони `qa = preflight_verify_media("/workspace/final.mkv", expect_audio=True)` — ловит чёрный кадр, нечётные размеры, нулевую длину и потерю звука за `< 0.3 с`.
   - Для эдитов и сложного монтажа вызови **`inspect_video("/workspace/final.mkv", question="Проверь стыки, читаемость титров, ритм, звук и нет ли визуальных багов")`** (и при сомнении в деталях текста — `extract_frames` + `inspect_image`).
   - Нашёл косяк (обрезан текст, рассинхрон, пустой кадр, плохой баланс звука) — **исправь сразу в следующем шаге**, перепроверь и только потом отправляй `send_video(...)`!
   - Черновики называй с префиксом `raw_` / `tmp_` / `frames_` — система сама почистит их через 45 мин, а готовый финал подержит 2–3 часа для правок вдогонку.
