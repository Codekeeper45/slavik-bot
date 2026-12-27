# Скилл: Веб-поиск, живой браузер, скачивание любых файлов, песен, PDF и таблиц
Используй, когда нужно проверить свежие факты/новости/цены/релизы/бенчмарки, открыть JS/Cloudflare-сайт, скачать из интернета **любой файл** (песню, видео, PDF, ZIP, APK, DOCX, релиз GitHub, картинку) и отправить в чат, либо разобрать PDF/CSV/JSON.

## 1. Лестница веб-инструментов (Plan A → B → C — никогда не сдавайся после 1 провала!)
1. **Быстрый поиск и чтение (без браузера):**
   - `web_search(queries=[...], platform="web"|"x"|"instagram"|"tiktok"|"youtube"|"reddit"|"github", topic="general"|"news"|"finance", time_range=...)` — Google Search (Gemini) + бесплатное кольцо (Exa/Parallel/DDGS). Если первый запрос сухой, пробуй 2–3 угла (английский, синонимы, `topic="news"`, соцсети по `platform`).
   - `web_extract(urls=[...], include_images=True)` / `fetch_url(urls=[...])` — чтение 1–5 страниц, твитов X, постов Instagram/TikTok, вики.
   - `web_map(url)` → `web_extract(picked_urls)` или `web_crawl(url)` — обход документации и разделов сайта.
   - `web_digest_link(url)` — быстрая выжимка YouTube/GitHub/PDF/статьи.
2. **Если сайт требует JS, отдаёт 403/пусто, нужен клик, форма, скриншот или кнопка «Скачать»:**
   - **Одношаговое действие:** `browser` (Camofox Chromium: `open`, `read`, `find`, `links`, `click`, `type`, `screenshot`, `media`, `download(url|index|download_id, send=True)` до 25 МБ).
   - **Многошаговое копание на сайтах или долгий поиск:** `browser_agent(action="run", task="...", url="...", mode="sync"|"background")` — автономный субагент сам проходит страницы, кликает, скачивает и возвращает итог + артефакты!

## 2. Скачать ЛЮБОЙ файл, песню или видео из интернета и скинуть в чат (`python_repl`)
Docker-песочница изолирована от локальной сети, но **вся сеть доступна через SSRF-безопасные SDK-функции хоста**:
- **Любая песня / трек / ремикс по названию или URL (YouTube → автофолбэк SoundCloud / TikTok / X / MP3):**
  ```python
  res = download_audio("Кровосток Думай позитивно")  # или URL YouTube / SoundCloud / .mp3
  if res.get("ok"):
      send_file(res["path"], caption=res.get("title") or "")
  ```
- **Любой публичный файл из интернета до 48 МБ (PDF, ZIP, APK, DOCX, XLSX, MP3, PNG, GitHub Release и т.д.):**
  ```python
  # Автоматически определяет имя из Content-Disposition / URL; при 403 передай referer
  path = fetch_file("https://example.org/release.zip", referer="https://example.org/")
  # алиас: download_file(...)
  send_file(path, caption="Готово")
  ```
  - Если `fetch_file` вернул ошибку «открылась HTML-страница, а не сам файл»:
    1) для песни/видео используй `download_audio(...)` или `download_media(...)`;
    2) для файлов на страницах скачивания — вытащи прямую ссылку через `fetch_url`/`web_extract` или скачай через `browser` (`action="download"`, `send=True`)!
- **Видео / клип / точный отрезок (YouTube с `download_ranges`, TikTok, X, Instagram, Reddit):**
  ```python
  res = download_media("https://youtube.com/watch?v=...", start_sec=10, end_sec=35, max_height=720)
  if res.get("ok"):
      send_video(res["path"])
  ```
- **Длинное видео / стрим (>55 МБ):** не качай целиком — используй `youtube_find_windows(url, query)` (поиск по таймкодам субтитров за 0.5 с) или `media_index(url)` → `media_status` → `media_find` → `media_clip` (скилл `stream_moments`).

## 3. Разбор документов и сканов PDF
- **Быстро без Docker (~30 мс):** на файл из чата сначала вызывай верхнеуровневый `inspect_attachment(message_id=...)` (PDF, DOCX, XLSX, CSV, JSON/код, ZIP/TAR, заголовки APK/EXE).
- **Если PDF — это скан без текстового слоя, либо нужно вытащить таблицы/графики/сделать выжимку:**
  ```python
  path = fetch_file("https://example.org/paper.pdf")  # или download_chat_media(msg_id)
  print(inspect_pdf(path, question="Ключевые цифры и выводы"))
  ```
  Для текстовых PDF в `/workspace` также доступен `pypdf.PdfReader`, для HTML — `bs4.BeautifulSoup`, для создания документов — `openpyxl`, `python-docx`, `reportlab`, `weasyprint`.

## 4. Соцсети (X / Instagram / TikTok / Pinterest / Tenor / GIF)
- `web_search(queries=["..."], platform="x"|"instagram"|"tiktok"|"reddit"|"github")` — ищет посты и автоматически раскрывает текст + прямые фото.
- `web_image_search(query="...", source="x"|"instagram"|"tiktok"|"web", prefer_canon=True)` и `pinterest(action="search"|"board")` — прямые URL картинок для `web_inspect_image` и `send_web_image`.
- `web_inspect_image(url)` возвращает не только описание Vision, но и блок `[Медиа: {"direct_url": ..., "mime": ..., "animated": true/false, "bytes": ...}]` (включая резолв прямого GIF с viewer-страниц вроде Tenor/Giphy) — найденную гифку или картинку сразу шли самим медиа через `send_web_image(url=direct_url)` и добавляй ссылку на источник, а не оставляй человека с голой ссылкой.
- Всегда подкрепляй факты кликабельными ссылками `[Название источника](URL)`.
