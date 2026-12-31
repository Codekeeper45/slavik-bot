# Скилл: Веб-поиск, документы, соцсети, живой браузер и файлы
Справочник доступных веб- и файловых инструментов, их параметров и фактических возможностей.

## 1. Поиск, документы и изображения (без браузера)
- **`web_search(query|queries≤6, mode="fast"|"multi", providers=[...], topic="general"|"news"|"finance", time_range="day"|"week"|"month"|"year", platform="web"|"x"|"instagram"|"tiktok"|"telegram"|"youtube"|"reddit"|"github", include_domains, exclude_domains, read_top=1..5)`**
  - `mode="fast"` — быстрый проход по кольцу; `mode="multi"` — параллельный сбор из нескольких поисковиков с общим RRF-ранжированием.
  - `read_top=1..5` — сразу читает верхние найденные URL в том же ходе (текст, HTML-таблицы, даты с `date_source`, медиа).
  - Ссылки на X/Twitter, Instagram, TikTok и публичный Telegram (`t.me/<канал>/<id>`, `t.me/s/<канал>`) автоматически раскрываются с текстом, датой и прямыми URL медиа.
- **`web_extract(urls≤5, include_images=True)` / `fetch_url(url|urls≤5, offset)`**
  - Извлечение текста, таблиц, метаданных дат (`json_ld` / `meta` / `time_tag`) и кандидатов изображений (OpenGraph, Twitter Cards, JSON-LD `ImageObject`, `<picture>`/`srcset`, lazy-атрибуты, JSON-поля `img`/`image`, MediaWiki API по RSD).
  - `fetch_url` и `web_digest_link(url)` также читают YouTube (субтитры), GitHub, PDF, Pinterest и публичные посты/ленты Telegram (`t.me/<канал>/<id>`, `t.me/s/<канал>` с пагинацией `before=`/`after=`). Приватные ссылки (`t.me/+...`, `/c/`) возвращают `error_code="private"`.
- **`web_map(url)` / `web_crawl(url)`** — карта ссылок и обход разделов сайта.
- **`web_image_search`**
  - **По тексту (`query|queries≤5`):** параллельные ветви `image_providers` (`pages`, `bing_images`, `ddgs_images`, `commons` — Wikimedia Commons), фильтры `source`, `prefer_canon`, `time_range`, `region`, `size`, `image_type`, `include_domains`/`exclude_domains`, пагинация `cursor`/`next_cursor`.
  - **По картинке (`source_msg_id` / `media_id` / `file_path` / `image_url` / `artifact`):** обратный поиск по Yandex CBIR, IQDB, SauceNAO (с учётом cooldown при 429) и Trace.moe.
  - Параметр `crop=[x,y,w,h]` (доли `0..1` или пиксели) или пакет `regions=[{"id":"...","crop":[...],"op":"search"|"ocr"}]`: `op="ocr"` увеличивает фрагмент (2× Lanczos) и распознаёт текст без загрузки в обратные поисковики.
- **`pinterest_search(query)` / `pinterest_board(board_or_url)`** — поиск пинов и чтение публичных досок.
- **`web_inspect_image(url|urls≤6|artifact, question, compare_msg_id)`** — скачивание с проверкой безопасности, визуальный осмотр (до 6 кандидатов за раз) и прямое сравнение с изображением из чата (`compare_msg_id`). Возвращает блок `[Медиа: {"direct_url", "mime", "animated", "bytes"}]`.
- **`send_web_image(url|urls≤10, caption)` / `save_web_image(url)`** — отправка проверенной картинки/альбома в чат или сохранение в сейф.

## 2. Живой браузер (Camofox Firefox) и автономный браузер-субагент
- **`browser`** (для JS-сайтов, форм, кнопок, скриншотов, скачивания файлов с сайтов за Cloudflare до 25 МБ):
  - `open(url, view="snapshot"|"read"|"media"|"none")` — открывает вкладку и сразу возвращает выбранное представление + `timings_ms`.
  - `read(offset, limit)` — читает текст; `find(query)` — элементы с `center=[x,y]`; `links(query, limit)` — очищенные ссылки; `snapshot` — дерево доступности с `ref [e12]`.
  - `click(ref|query|x,y)`, `type(ref, text, clear, submit)`, `batch(steps≤8)`, `wait_text`, `scroll_to`, `hover`, `select`, `play(events)`.
  - `media(order="area"|"dom", include_tiny, frame_ref)` — извлечение медиа с ограниченным обходом iframe (`frames_total`, `frames_scanned`, `frames_pending`, `partial`, `elapsed_ms`) и `media_ref`/`variants[].ref`.
  - `resources`, `locate`, `interact(element_ref, operation)`, `scroll_collect(container_ref, scroll_steps=1..12)`.
  - `screenshot(full_page, crop, annotate=True, send)` / `vision(question, crop, annotate=True)` — `annotate=True` рисует нумерованные рамки (Set-of-Mark) только поверх видимых неперекрытых контролов и картинок.
  - `download(url|index|media_ref+variant|resource_ref|element_ref|download_id, method, send, as_file, workspace)` — использует байты реального ответа браузера (`response`-кэш) при наличии, иначе `context`/`element`/`public`. `download_many(items≤20)` → `manifest_id`.
  - `upload_file(message_id|media_id|file_path|artifact, crop, query|selector|x,y)` — загрузка файла/артефакта в публичную веб-форму.
  - `send(artifact)`, `tabs`, `close`.
- **`browser_agent(action="run"|"status"|"cancel", task, url, mode="sync"|"background", want_screenshot)`** — многошаговый автономный браузер-субагент с теми же примитивами (возвращает факты, URL, `artifacts` и `manifest_id`).

## 3. Файлы, аудио, видео и документы в песочнице (`python_repl`)
Хостовые SSRF-безопасные SDK-функции в `python_repl` (достают файлы, музыку, видео, архивы и документы практически с любых публичных сайтов):
- Поиск и чтение из кода: `web_search(...)`, `web_image_search(...)`, `web_extract(...)`, `tavily.search(...)`, `tavily.extract(...)`, `fetch_url(url)`.
- **Любая музыка, классика, треки, фоны, SFX по названию ИЛИ по URL (1 вызов, 2–4с!):**
  - `download_audio("Erik Satie Gymnopedie No 1")` / `download_audio("ностальгическая музыка пианино")` — **автоматически ищет и качает по каскаду YouTube → SoundCloud → Wikimedia Commons** (не нужно тратить 10 шагов на ручной поиск «CC0» в вебе!).
  - `search_music(query, limit=6, source="youtube"|"soundcloud"|"wikimedia")` — выбрать конкретный трек/исполнение и передать его URL в `download_audio(url)` → `send_file(res["path"], caption=...)` или подставить в видео (`mix_or_replace_audio`).
- **Любой публичный файл по URL до 48 МБ (`fetch_file` / `download_file`):**
  - `fetch_file(url, filename="", referer="")` — **5-движковый универсальный загрузчик**:
    - автоматически выбирает правильный `User-Agent` (RFC-вежливый для Wikimedia/Archive.org без `429`, браузерный Chrome для остальных + повтор на 403/429);
    - при TLS/Cloudflare/CDN-блоке (`403/429/503`) автоматически переключается на **`curl_cffi` Chrome TLS/HTTP2**, а затем на живой **Camofox Firefox**;
    - сам разворачивает страницы **Wikimedia Commons (`File:...`)**, **Internet Archive (`/details/...`)**, **GitHub (`blob/`, `/releases/latest`, `/tree/branch` → ZIP)**, **GitLab**, **Gist**, **HuggingFace (`/blob/` → `/resolve/`)**, **Google Docs/Sheets/Slides (экспорт в PDF/DOCX/XLSX/PPTX/CSV)**, **Google Drive**, **Dropbox**, **Яндекс.Диск**, **MediaFire**, **Gofile**, **Pixeldrain**, **SourceForge**, **Pastebin**;
    - если по URL пришла HTML-страница со встроенным `<audio>`/`<video>`/`<a download>`/`.m3u8` или это видео/аудио/арт-платформа — сам вытаскивает и качает реальный файл (`yt-dlp` ~1,800 сайтов / `gallery-dl` ~350 сайтов)!
- **Галереи, арты, альбомы, комиксы, фото-посты с ~350 сайтов:** `download_gallery(url, max_items=10, out_dir='/workspace/gallery')` (Pixiv, Danbooru, Gelbooru, Safebooru, DeviantArt, ArtStation, Pinterest, Imgur, Tumblr, Reddit, MangaDex, X/Twitter, Instagram, Flickr, Wikimedia) → сразу отдаёт `paths` готовые для `send_album(paths)`.
- **Видео/клип/отрезок с ~1,800 сайтов до 85 МБ:** `download_media(url, start_sec=..., end_sec=..., max_height=720, audio_only=False)` (YouTube, SoundCloud, Bandcamp, TikTok, X, Instagram, Reddit, VK, Rutube, Vimeo, Twitch, Freesound, Bilibili, Wikimedia, прямые ссылки и т.д.) → `send_video(res["path"])`.
- **Если файл скрыт за JS-кнопкой «Скачать»:** `browser(action="open", url=...)` → `links`/`click` → `browser(action="download", url=..., workspace=True)` (теперь сам открывает временную вкладку Camofox на `401/403/429/503`, если вкладки ещё нет).
- Длинные видео/стримы (>55 МБ): `youtube_find_windows(url, query)` или `media_index` / `media_find` / `media_clip`.
- Документы и сканы: быстрый верхнеуровневый `inspect_attachment(message_id=...)` или в `python_repl` `inspect_pdf(path, question=...)`, `pypdf`, `bs4`, `openpyxl`, `python-docx`, `reportlab`, `weasyprint`.
