---
type: "Механизм"
title: "Агентные инструменты, Docker-песочница, Видео-студия FFmpeg и навыки"
description: "Уровень 3: арсенал из 53 глобальных инструментов (вкл. inspect_video) + чат-скоуп toster_archive (Тостер, Светомафия, Гетерошиппы), Видео-студия FFmpeg (video_studio.py + sandbox_video_helpers.py + MediaLifecycleManager), модульная архитектура tool_domains/*, StreamMoments и SandboxWarmPool (v11.4)."
tags:
  - tools
  - tool-domains
  - primitives
  - chat-info
  - toster-archive
  - stream-moments
  - batching
  - sandbox
  - warm-pool
  - skills
verified:
  - by: openwiki/0.9.0
    at: 2026-12-07T14:51:22.444Z
sources:
  - id: openwiki-source-c4565f3f9c047ed6f5cd77b7
    resource: repo://slavik_bot/clocktower/__init__.py
  - id: openwiki-source-8403c7daf208164e60a83afc
    resource: repo://slavik_bot/games.py
  - id: openwiki-source-48405c1f28eb76331e89340b
    resource: repo://slavik_bot/link_digest.py
  - id: openwiki-source-652627c70f8888a9e8f94afd
    resource: repo://slavik_bot/netguard.py
  - id: openwiki-source-211a201b34278c8abcbd25f0
    resource: repo://slavik_bot/pinterest.py
  - id: openwiki-source-8372b41612c87ae7b7b48d22
    resource: repo://slavik_bot/sandbox_repl.py
  - id: openwiki-source-6079c2f5eedcf5ab8eef56ee
    resource: repo://slavik_bot/sandbox_video_helpers.py
  - id: openwiki-source-fd23a0d85dfac9153b640bcc
    resource: repo://slavik_bot/sandbox_worker.py
  - id: openwiki-source-e54de1a7d31f9d6882136a03
    resource: repo://slavik_bot/skills_forge.py
  - id: openwiki-source-052e91fb0488a4c65d787eb6
    resource: repo://slavik_bot/social_media.py
  - id: openwiki-source-dfd9270c3c67733eef9cdb15
    resource: repo://slavik_bot/stream_moments.py
  - id: openwiki-source-8c544461a81ca9bd1807198a
    resource: repo://slavik_bot/tool_domains/analytics.py
  - id: openwiki-source-df37e768100836f89312588f
    resource: repo://slavik_bot/tool_domains/batch_helpers.py
  - id: openwiki-source-82bab34d2edb9d2cd03da419
    resource: repo://slavik_bot/tool_domains/chat_history_digest.py
  - id: openwiki-source-c685f0d87c0d861ff3e94aec
    resource: repo://slavik_bot/tool_domains/chat_history_dispatch.py
  - id: openwiki-source-62640df9a45a30d950616eae
    resource: repo://slavik_bot/tool_domains/chat_history.py
  - id: openwiki-source-b682f18ea0656935c64dd889
    resource: repo://slavik_bot/tool_domains/chat_info.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-cc53dd4c12905bfddec161cd
    resource: repo://slavik_bot/tool_domains/memory_agency.py
  - id: openwiki-source-6bbdc3fa820fa766b14341f8
    resource: repo://slavik_bot/tool_domains/primitives.py
  - id: openwiki-source-5991afdf43173334a9887ae8
    resource: repo://slavik_bot/tool_domains/sandbox_bridge.py
  - id: openwiki-source-42cc6cf7bb992f8f790da12a
    resource: repo://slavik_bot/tool_domains/schemas.py
  - id: openwiki-source-da826c48c486675b27848930
    resource: repo://slavik_bot/tool_domains/toster_archive.py
  - id: openwiki-source-21e924afdb4ce93b78737c36
    resource: repo://slavik_bot/tool_domains/video_inspect.py
  - id: openwiki-source-91dfd3ab435dca4d3713e40c
    resource: repo://slavik_bot/tool_domains/web_dispatch.py
  - id: openwiki-source-4d15b67b693d1461968c638a
    resource: repo://slavik_bot/tool_domains/web_suite.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-c6b16d56f0d0fd0a20840f26
    resource: repo://slavik_bot/video_meme.py
  - id: openwiki-source-5f615f9b95ab5bcce7ec2c86
    resource: repo://slavik_bot/video_studio.py
generated: { by: "antigravity", at: "2026-12-07T14:51:22.444Z" }
---

# Агентные инструменты (53), Видео-студия FFmpeg, StreamMoments и песочница

> **Аналогия:** инструменты Славика разложены по 14 компактным доменным секциям `slavik_bot/tool_domains/*` вокруг фасада `ToolExecutor`. Быстрые операции (чтение скиллов, парсинг PDF/DOCX/XLSX/CSV/ZIP, SQL-срезы по чату, живые котировки, опросы, списки участников и групп `chat_info`, батч-осмотр до 6 картинок одним контакт-листом) выполняются напрямую на хосте за миллисекунды без запуска Docker; рядом дежурит прогретый `SandboxWarmPool`, а для длинных стримов и видео подключён защищённый хостовый `StreamMoments`.

---

## 1. Модульная архитектура `ToolExecutor` (`tools.py` + `slavik_bot/tool_domains/*`)

`slavik_bot/tools.py` (**`1 741` строк**) выступает компактным фасадом `ToolExecutor` вне списка монолитов `>2 000` строк:

| Модуль | Строк | Ответственность |
|---|---:|---|
| `slavik_bot/tools.py` | 1 741 | Фасад `ToolExecutor`, `ToolContext`, `_do_chat_members` (до 200 участников с `mention`/`status`/`is_premium`), `_do_react`, `_do_be_quieter`, реэкспорты |
| `tool_domains/schemas.py` | 1 019 | Байт-стабильные OpenAI-схемы всех **53 глобальных инструментов** (`30 249` симв. < лимита `31 100`; в `v11.4` добавлен `inspect_video` и `platform="youtube"` в `web_search`) |
| `tool_domains/video_inspect.py` | 133 | `VideoInspectMixin`: `_do_inspect_video()` — нативный просмотр видео/кружков/GIF/URL/`/workspace` через `llm.video_describe()` (`stealth/tinsel-alpha` + параллельный STT) |
| `slavik_bot/video_studio.py` | ~1 017 | Хостовый движок видео-студии: `download_external_media()` (YouTube с автопоиском JS-рантайма `deno/node/bun` + `ejs:github` + `download_ranges`, X FxTwitter, Instagram embed/`yt-dlp`, TikTok `yt-dlp` с локальной обрезкой, 2ч dedup-кэш, SSRF/85МБ), `find_youtube_timecode_windows()`, `preflight_verify_media()`, мультиформатный `prepare_telegram_video()` (MP4 H.264/HEVC+faststart+thumb, кружок, GIF, WebM VP9-стикер `<=256КБ`, точный контейнер `.mkv`/`.webm`/`.mov`), 4-уровневый `MediaLifecycleManager` |
| `slavik_bot/sandbox_video_helpers.py` | 946 | `SandboxVideoHelpersMixin` + `TavilySandboxClient` (монтируется `:ro` в `/app/sandbox_video_helpers.py`, удерживая `sandbox_worker.py < 2 000` строк): 7 RPC видео-студии (`download_media`, `youtube_find_windows`, `inspect_video`, `generate_art_to_file`, `tts_to_file`, `toster_archive_query`, `send_video`) и 13 локальных FFmpeg-хелперов (`probe_media`, `preflight_verify_media`, `ffmpeg_run`, `extract_frames`, `trim_media`, `ken_burns_clip`, `concat_videos` с `dynaudnorm`, `stack_videos`, `overlay_caption`, `burn_subtitles`, `mix_or_replace_audio`, `make_video_sticker`, `convert_media`) |
| `tool_domains/toster_archive.py` | ~605 | Чат-скоуп read-only инструмент `toster_archive` (`search`/`read`/`videos`/`stats`) поверх `TOSTER_ARCHIVE_DB`; в `v11.4` возвращает точные `video_id`, `start_sec`, `end_sec` для нарезки, расширен чатом «Гетерошиппы нейромафии» (`-1003931608844`) и DB-переопределением `toster_archive_chats` |
| `tool_domains/memory_agency.py` | 686 | `recall` (`memory`/`lore`/`my_trace` с окном до **400** ходов и статусом «доставка не подтверждена» при пустых `sent_msg_ids` без медиа-тулов / `artifact_history` с `msg_id`, чтением `c.reply_to_id`, строгим графом явных ссылок без смешивания соседних по времени артов и честным пробелом при отсутствующем ID), батч `memory_open(refs=[...])`, `remember`, `memory_change` (`self_note_*`), `forget_me` |
| `tool_domains/dispatch.py` | 1 804 | Диспетчер `execute()` (ниже порога 2 000 строк), `get_tool_result(query=...)`, `fish_voice_search` с различением `exact_match`/`similar_match`, `generate_art` с непустыми отказами `format_quota_denial_reason()`, корректным `refs_planned` для `participant_names=[sender_name]` и вшиванием/постановкой уточнений (`clarification_edit`), `find_chat_references` с `[src=...]` |
| `tool_domains/chat_history_dispatch.py` | 296 | Вынесенный в `v11.0` диспетчер `chat_read_history` (`unique_count` + `next_cursor`), `count_mentions` (3 раздельные метрики: вхождения / уникальные сообщения / уникальные авторы), `chat_search` и `chat_read_context` (метки `[ПРЕДОК]`/`[РОДИТЕЛЬ]`/`[>>> ЦЕЛЬ]`/`[ОТВЕТ]`/`[СОСЕД]`, `reply_to_sender`, форумные ссылки `t.me/c/<cid>/<tid>/<mid>`) |
| `tool_domains/web_dispatch.py` | 382 | Маршрутизация веб- и соцсетевых инструментов (`web_search(platform=...)`, `web_image_search(source=...)`), упорный поиск (бюджет `10` поисков/ход, anti-loop nudge с `>= 7`, конструктивная многоугольная подсказка при скудной выдаче `<= 2` хитов), вывод раскрытых постов соцсетей и маркеров `[candidate_uninspected]` |
| `tool_domains/chat_info.py` | 498 | Прямой zero-Docker инструмент `chat_info` (`info` / `members` / `admins` / `user` / `my_chats`), приватный барьер по ЛС, `[Имя](tg://user?id=ID)` |
| `tool_domains/primitives.py` | 1 197 | Ортогональные примитивы: `read_skill` (приоритет `exact -> name -> doc` для `include_api_help`), `inspect_attachment`, `chat_sql` (Unicode case-insensitive `REGEXP` UDF, подсказка валидных колонок при `no such column`, `max_limit=2000` для RPC песочницы), `live_quote`, `telegram_poll` (`create`/`vote`/`retract`/`list`) |
| `tool_domains/batch_helpers.py` | 894 | Контакт-лист Vision до 6 фото (`build_labeled_contact_sheet`), `resolve_lyrics_for_voice`, `format_art_generation_meta` (вкл. вердикт Visual QA) |
| `tool_domains/chat_history.py` | 1 896 | `_fetch_tg_history` (с защитой при `client=None`), поиск по чату, `_validate_safe_regex`, `_do_chat_read_context(..., mode="window"|"thread")` с обходом предков вверх (до 10 хопов) и прямых ответов вниз с изоляцией топика, `_do_count_mentions` с 3 метриками |
| `tool_domains/chat_history_digest.py` | 662 | `run_chat_digest` и `run_chat_ant_search`: строгая изоляция `thread_id`/`sender`; в `v11.1` раздельный учёт **извлечённых** vs **реально обработанных суммаризатором** уникальных ID (`Частичная сводка`, если часть отброшена срезом чанков, никогда не пишет «Полная сводка»!) и курсор продолжения на первую необработанную часть (`after_id = first_uncovered - 1`) |
| `tool_domains/web_suite.py` | 1 340 | Батч `web_search(queries=[...], platform=...)`, `web_image_search(source=...)` с авто-обогащением постов и картинок соцсетей, `web_inspect_image`, `send_web_image(urls=[...])` (с `social_download_headers` для CDN Instagram/X), `fetch_url`, `web_extract` |
| `slavik_bot/social_media.py` | ~956 | Портированные из `Raxel_bot` / `raxel-mvp` публичные экстракторы соцсетей (SSRF-safe `safe_get`, без обхода CAPTCHA): Instagram (`/p/.../embed/captioned/` + `PolarisEmbedSimple` карусели + `yt-dlp`), X/Twitter (`api.fxtwitter.com` → `cdn.syndication.twimg.com` → `yt-dlp`), TikTok (`tiktok.com/oembed` → `yt-dlp`), `youtube` в `SOCIAL_PLATFORM_DOMAINS`, свойство `video_urls` и ограниченный `AsyncSubprocessRunner` (`Semaphore(2)`, `killpg`) |
| `tool_domains/sandbox_bridge.py` | 1 640 | Мост `python_repl`, RPC хоста (`download_media`, `youtube_find_windows`, `inspect_video`, `generate_art_to_file`, `tts_to_file`, `toster_archive_query`, `send_video`, `chat_sql`, `live_quote`, `media_*` StreamMoments, защищённый `send_album` через `MediaEgressGate`) |
| `tool_domains/media_social.py` | 691 | `send_voice`, стикеры, видео-мемы, игры, реакции и `reply_to_message` (с живой проверкой игнор-листа на некэшированных сообщениях) |
| `tool_domains/analytics.py` | 488 | Zero-RPC SQLite `chat_analytics` (топ, `night_owls_00_05`, `early_birds_06_11`, пары реплаев, подсчёт терминов) |
| `tool_domains/_shared.py` | 286 | Общие константы, ReDoS-паттерны (`_REDOS_ADJACENT_WILDCARD_RE`), нормализаторы |

---

## 2. Прямые zero-Docker инструменты и новинки `v11.4` (арсенал **53**)

1. **`chat_info` (`tool_domains/chat_info.py#L42-L498`):** добавлен по итогам инцидента `sharysteam18/1/26955`, чтобы Славик видел списки участников, админов, профили и все группы, где он состоит, **без запуска Docker `python_repl`**:
   - Режимы: `info` (описание, число участников, онлайн, закреп, разделы форума), `members` (до 200 человек с `user_id`, `@username`, статусом, ролью и готовым упоминанием `[Имя](tg://user?id=ID)` для людей без ника), `admins`, `user` (профиль + био + портрет/факты из `MemoryEngine`), `my_chats` (каталог диалогов из БД + живых `iter_dialogs`).
   - **Приватный барьер:** для Embro (`is_owner`) открыты все диалоги, включая ЛС; для остальных участников доступны текущий чат и все группы/супергруппы/каналы, но личные переписки (`dm`) строго скрыты и отклоняются с `ОТКАЗ`.
   - **Честный fallback:** если Telegram скрыл список участников (`ChatAdminRequiredError`), инструмент явно сообщает об этом и подтягивает активных авторов из локального SQLite-архива сообщений.
2. **`style_consult` (`tool_domains/dispatch.py#L29`):** консультация у скрытого режиссёра стиля `StyleCoach` (доступен только при `style_coach_enabled == "1"`, градус ограничен глобальной настройкой Embro).
3. **`read_skill`, `inspect_attachment`, `chat_sql`, `live_quote`, `telegram_poll` (`primitives.py`):** мгновенные хостовые примитивы (включая `telegram_poll(action='vote'|'retract'|'list')`; в `v11.2` `exec_read_skill(include_api_help=...)` сортирует совпадения строго по приоритету **точное имя метода → подстрока в имени → docstring**, чтобы `send_file` не вытеснялся `media_clip`; в `chat_sql` добавлена Unicode-регистронезависимая UDF `REGEXP`, подсказка доступных колонок `chat_messages` при `no such column` и повышенный лимит `max_limit=2000` для RPC из `python_repl`).
4. **Социальный поиск и упорное веб-исследование (`v11.2`, `slavik_bot/social_media.py`, `web_suite.py`, `web_dispatch.py`, `link_digest.py`, `skills/web_and_files.md`):**
   - **Instagram, X/Twitter и TikTok без новых глобальных тулов (`52 тула < 31 100 симв.`):**
     - `web_search(..., platform="web"|"x"|"instagram"|"tiktok"|"reddit"|"github")` автоматически подмешивает домены выбранной платформы (`resolve_platform_domains`) и параллельно раскрывает до 2–3 найденных ссылок на посты через `enrich_social_urls()`, отдавая полный текст/подпись, статистику, цитируемый пост и прямые CDN-ссылки на фото (`pbs.twimg.com`, `cdninstagram.com`).
     - `web_image_search(..., source="all"|"web"|"x"|"instagram"|"tiktok")` ищет картинки напрямую в соцсетях (включая карусели Instagram до 10 слайдов и 4-фото посты X), прогоняет каждый URL через 1-й слой фильтра безопасности и отдаёт `[candidate_uninspected]` для `web_inspect_image` / `send_web_image` / `generate_art(ref_urls=...)`; `_fetch_and_verify_web_image()` подставляет `Referer`-заголовки (`social_download_headers`) для CDN Instagram и X.
     - `fetch_url`, `web_extract` и `web_digest_link` (`link_digest.py#L92-L108`) автоматически распознают ссылки Instagram, X и TikTok и извлекают содержимое до fallback на общий HTTP/Tavily.
   - **Упорный многоугольный поиск (`web_dispatch.py`, `persona.py`):** лимит веб-поисков за ход поднят до **`10`**, anti-loop nudge перенесён на **`>= 7`** с подсказкой менять угол/язык/платформу вместо преждевременной сдачи, а при скудной выдаче (`<= 2` результата без `answer` на шагах `<= 5`) инструмент сам напоминает проверить EN/оригинал, `topic="news"`, `search_depth="advanced"` и `platform="x"|"instagram"|"reddit"|"github"`.
5. **Восемь батч-инструментов:** `chat_inspect_image`, `web_inspect_image` (до 6 фото контакт-листом за 1 Vision-вызов), `web_search(queries)`, `web_image_search(queries)`, `fetch_url(urls)`, `chat_read_context(message_ids)`, `send_web_image(urls)` (в `web_suite.py#L552-L660` битые картинки отсеиваются на этапе `album_photo_bytes`, а при отказе альбома Telegram инструмент сам откатывается к поштучной отправке валидных фото без лишних LLM-шагов) и `memory_open(refs)`.
5. **Чат-игры и «Башня» (`chat_game`, `games.py`, `clocktower/*`, `skills/clocktower_snv.md`):** в рамках инварианта `52 тула / 30 832 симв.` инструмент `chat_game` расширен до 6 режимов (`clocktower`, `spy`, `danetki`, `quiz`, `crop_guess`, `custom_show`) с поддержкой ЛС-моста и судейского `scope="grimoire"` (см. [Чат-игры, ведущий и движок «Башня»](./chat-games-and-clocktower.md)). В `delete_my_message` (`tools.py#L974-L999`) перенос в другой топик (`move_to_topic > 0`) и орг-чистки логируются как `neutral`, не искажая негативный фидбек.
5. **Чат-скоуп `toster_archive` (`tool_domains/toster_archive.py`):** подключается к списку инструментов хода для разрешённых чатов (`Тостер Скрипт` `-1002567687026`, `Светомафия` `-1001953788663`, `Гетерошиппы нейромафии` `-1003931608844`, ЛС с Embro + настройка БД `toster_archive_chats`) при наличии `TOSTER_ARCHIVE_DB`, не занимая глобальный бюджет `TOOL_SCHEMAS`. Открывает БД в `mode=ro` (`timeout=15.0`) под единым `BEGIN DEFERRED`, фильтрует `stage='done'`, ищет через SQL-ограниченный FTS5 (`ё → е`) + L2-нормализованные векторные пассажи (RRF), поддерживает точный `order="oldest"|"newest"`, дробные таймкоды, алиасы спикеров и в `v11.4` отдаёт `video_id`, `start_sec`, `end_sec` напрямую для нарезки в `download_media()`.
6. **Нативный просмотр видео `inspect_video` и Видео-студия FFmpeg (`v11.4`, `video_studio.py`, `sandbox_video_helpers.py`, `video_inspect.py`, `skills/video_studio.md`):**
   - `inspect_video` принимает `message_id`, `url`, `file_path` (`/workspace`) или `media_id` (+ `start_sec`/`end_sec`) и передаёт ролик в `llm.video_describe()` (`openrouter/stealth/tinsel-alpha` + параллельный STT); `chat_inspect_image` автомаршрутизирует видео в `inspect_video`, а входящие короткие видео/кружки (`<=18 МБ`) в `_describe_incoming_media` также могут описываться через `video_describe()`.
   - Мультиформатная политика видео: рабочий контейнер в `/workspace` и кэше — `MKV` (`-c copy`) + `Opus` (`.ogg`), видеостикеры — `WebM (VP9 <=256 КБ)`, инлайн-плеер и кружки Telegram — `MP4 (H.264/HEVC + faststart + JPEG thumb)`, а произвольные контейнеры (`.mkv`, `.webm`, `.mov`, `.avi`) отправляются без потерь при `as_document=True`; весь эгресс проходит `preflight_verify_media()` и fail-closed `MediaEgressGate`.
   - 4-уровневый `MediaLifecycleManager` (`video_studio.py`): защищает активные заблокированные сессии, чистит `tmp_*`/`frames_*` через `45 мин`, рабочие файлы через `2.5 ч`, максимум `6 ч`, держит глобальный LRU-потолок `1.2 ГБ` и аварийную 15-мин зачистку при свободном диске `<2.0 ГБ` (поддиректории в контейнере создаются с `umask 0000` / `chmod 0777`, чтобы хост всегда мог их удалять).
   - Полный автономный конвейер монтажа (поиск реплики `toster_archive` → канон-рефы → `download_media` `@TosterScriptTwo` → `generate_art_to_file` → `tts_to_file` → FFmpeg `ken_burns_clip`/`concat_videos`/`burn_subtitles`/`mix_or_replace_audio` → самопроверка через `stealth/tinsel-alpha` → пересборка → `send_video`) проверен теневым экзаменом в `Тостер Скрипт (Chat)` (`100/100`, `0` ошибок).
6. **Агентная правка `self_note_*`, `my_trace` и строгий граф `artifact_history` (`v11.1`, `tool_domains/memory_agency.py#L28-L686`):** `memory_change` принимает `ref="self_note_..."` (а для Embro и базовый канон `self_*`). `recall(lane="my_trace")` сканирует до **400** последних ходов (с пометкой `has_older_traces` при наличии более старых) и при `sent_msg_ids=[]` без медиа-тула честно сообщает `доставка не подтверждена` (вместо ложного `выполнено`). `recall(lane="artifact_history", msg_id=...)` согласован по полю `msg_id` (схема, промпт и обработчик), читает `c.reply_to_id`, связывает версии **только по явным ссылкам** (`refs.msg_id`, общий `job_id`, прямые реплаи — без 30-минутной склейки чужих работ!) и при отсутствующем ID возвращает явный пробел без подстановки чужих артов.
7. **Честный охват дайджеста и ветко-изоляция (`v11.1`):** `get_chat_digest` (`chat_history_digest.py#L85-L240`) раздельно считает извлечённые (`fetched_unique_rows`) и реально дошедшие до суммаризатора (`processed_rows`) ID: при частичной обработке выводит `Частичная сводка` и курсор продолжения строго с первого необработанного сообщения (`after_id = first_uncov - 1`). `chat_read_context(mode="thread")` отделяет ветку реплаев (`[ПРЕДОК]`, `[РОДИТЕЛЬ]`, `[>>> ЦЕЛЬ]`, `[ОТВЕТ]`) от параллельных `[СОСЕД]`; `count_mentions` разделяет 3 единицы подсчёта; `voice_settings(action="search")` маркирует `exact_match` vs `similar_match`; `get_tool_result(query=...)` прыгает сразу к нужным строкам.

---

## 3. Хостовый нарезатор стримов `StreamMoments` (`slavik_bot/stream_moments.py`)

Тяжёлая индексация и нарезка длинных видео/стримов вынесены в хостовый сервис `StreamMoments`, доступный из `python_repl` через компактные RPC (`media_index`, `media_status`, `media_find`, `media_clip`, см. `sandbox_bridge.py#L1035-L1085` и `skills/stream_moments.md`):
- **Безопасность и SSRF (`stream_moments.py#L49-L115`, `#L208`):** обязательная проверка `assert_public_url` и `check_url_static` (включая разрешённый media URL), белый список экстракторов `ALLOWED_YTDLP_EXTRACTORS` (без `generic` и `file:`), запрет плейлистов/каналов и live-стримов, `socket_timeout=20`, `max_downloads=1` и лимиты `max_filesize`.
- **Изоляция и защита ФС:** `source_key` жёстко привязан к `chat_id` (проверяется в `status`, `find` и `clip`), запись клипа в `/workspace` идёт через хостовый временный файл и `safe_write_workspace` (`write_fn`, исключает symlink TOCTOU).
- **Ресурсы и блокировки:** все записи в SQLite (`media_sources`, `media_transcripts`) сериализованы под `db._write_lock`, в `v11.4` кэш диска ужесточён до `MAX_CACHE_BYTES = 800 МБ` и `CACHE_TTL_SEC = 24 ч` (плюс добавлен `instagram` в `ALLOWED_YTDLP_EXTRACTORS`), действуют таймауты `asyncio.wait_for` с `kill()+wait()` подпроцессов, per-turn RPC-лимиты, ограничение длительности `NON_OWNER_MAX_DURATION_SEC = 30 мин` (vs `8 ч` для Embro) и отмена фоновых задач в `StreamMoments.stop()`.

---

## 4. `SandboxWarmPool` и безопасный Docker REPL (`sandbox_repl.py`, `sandbox_bridge.py`, `sandbox_worker.py`)

```mermaid
flowchart LR
    BOOT["Старт бота (_on_authorized)"] --> WARM["SandboxManager.start_warm_pool(1)"]
    WARM --> C1["Standby-контейнер slavik-repl-warm-* (--network=none, --read-only, 1024MB, 2 CPU)"]
    C1 --> PRE["Фоновый пре-импорт numpy / pandas / matplotlib Agg / PIL / DejaVuSans"]
    CALL["Первый python_repl чата"] --> SWAP["O(1) rename swap /workspace (_swap_workspace_into_warm)"]
    SWAP --> EXEC["Мгновенное исполнение (boot_ms ≈ 0) + пополнение пула в фоне"]
    EXEC --> GATE["send_photo / send_album: preflight ≤15ms + sniff_media_kind + MediaEgressGate"]
```

- **Изоляция и лимиты (`sandbox_repl.py`):** контейнеры `slavik-sandbox:v5` (с `FFmpeg 7.1.5`, монтированием `/app/sandbox_worker.py:ro` и `/app/sandbox_video_helpers.py:ro`) с `--network=none`, `--read-only`, `--cap-drop=ALL`, `1024MB RAM`, `2.0 CPU`, `96 PIDs`, `250MB /workspace`, поднятыми в `v11.4` бюджетами `150s exec / 540s RPC` (макс. `80 RPC`, общий бюджет хода `MAX_TURN_WALL_SEC = 900s`), `IDLE_TTL_SEC = 7200.0` и автозапуском `MediaLifecycleManager` (`run_media_lifecycle_sweep()`).
- **Безопасность исходящего `send_album` (`sandbox_bridge.py#L745-L785`):** в `v10.3` каждый элемент альбома проходит `sniff_media_kind` + `MediaEgressGate` (`_assert_media_safe(data, mime=m_mime)`), действует суммарный лимит `100 МБ` на альбом, файлы неподходящих форматов (не фото/видео/GIF) отклоняются, а тип записи (`"video"` vs `"photo"`) и расход медиа-бюджета фиксируются точно после отправки.

---

## Связанные страницы
- [Чат-игры, ведущий и движок «Башня» (Секты и Фиалки)](./chat-games-and-clocktower.md)
- [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./telegram-turn-lifecycle.md)
- [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./visual-refs-art-and-safety.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
