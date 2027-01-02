---
type: "Механизм"
title: "Инструменты, песочница, ResourceGovernor и навыки"
description: "Уровень 3: 56 базовых инструментов + динамические Camofox browser (лимит 35с на open), DeepSeek browser_agent, бесплатный веб-поиск, видео-режиссёр GPT 6.2 Sol, Kimo MCP, перекалиброванный под Кубик ResourceGovernor (3 слота, пол 900 МиБ, timeout_sec), SandboxWarmPool и трекинг происхождения голосов в artifact_versions."
tags:
  - tools
  - tool-domains
  - browser-agent
  - free-web-search
  - video-director
  - resource-governor
  - voice-provenance
  - primitives
  - chat-info
  - toster-archive
  - archive-mashups
  - video-studio
  - kimo-mcp
  - stream-moments
  - sandbox
  - skills
verified:
  - by: openwiki/0.9.0
    at: 2027-01-02T09:39:16.954Z
sources:
  - id: openwiki-source-fbd7d35a87bbdc08a3c27cb6
    resource: repo://slavik_bot/agent_loop.py
  - id: openwiki-source-60ede288c6c6d8cf5ee7aca3
    resource: repo://slavik_bot/analysis_jobs.py
  - id: openwiki-source-f15d02602bb91f630e852bf9
    resource: repo://slavik_bot/archive_clips.py
  - id: openwiki-source-db86aa7217494ed65a80064f
    resource: repo://slavik_bot/background_tasks.py
  - id: openwiki-source-d92c1e2a81087c893d101584
    resource: repo://slavik_bot/batch_manifest.py
  - id: openwiki-source-741bfac34f4a47f4116717f8
    resource: repo://slavik_bot/burst_sender.py
  - id: openwiki-source-afa7315a266159e380591a0d
    resource: repo://slavik_bot/capabilities.py
  - id: openwiki-source-c4565f3f9c047ed6f5cd77b7
    resource: repo://slavik_bot/clocktower/__init__.py
  - id: openwiki-source-b74b16f15cd5db7aad79119a
    resource: repo://slavik_bot/free_web_search.py
  - id: openwiki-source-8403c7daf208164e60a83afc
    resource: repo://slavik_bot/games.py
  - id: openwiki-source-11289b3517743bf323983e9d
    resource: repo://slavik_bot/kimo_mcp.py
  - id: openwiki-source-48405c1f28eb76331e89340b
    resource: repo://slavik_bot/link_digest.py
  - id: openwiki-source-652627c70f8888a9e8f94afd
    resource: repo://slavik_bot/netguard.py
  - id: openwiki-source-211a201b34278c8abcbd25f0
    resource: repo://slavik_bot/pinterest.py
  - id: openwiki-source-486eeefc357d351819967521
    resource: repo://slavik_bot/project_runtime.py
  - id: openwiki-source-55f3fec8b3de84c3e8f9802c
    resource: repo://slavik_bot/project_store.py
  - id: openwiki-source-2c2b3ad0227fec16537f913f
    resource: repo://slavik_bot/resource_governor.py
  - id: openwiki-source-8372b41612c87ae7b7b48d22
    resource: repo://slavik_bot/sandbox_repl.py
  - id: openwiki-source-fd23a0d85dfac9153b640bcc
    resource: repo://slavik_bot/sandbox_worker.py
  - id: openwiki-source-9f18f5d7b03eda47b7a18054
    resource: repo://slavik_bot/search_notebook.py
  - id: openwiki-source-e54de1a7d31f9d6882136a03
    resource: repo://slavik_bot/skills_forge.py
  - id: openwiki-source-052e91fb0488a4c65d787eb6
    resource: repo://slavik_bot/social_media.py
  - id: openwiki-source-dfd9270c3c67733eef9cdb15
    resource: repo://slavik_bot/stream_moments.py
  - id: openwiki-source-8c544461a81ca9bd1807198a
    resource: repo://slavik_bot/tool_domains/analytics.py
  - id: openwiki-source-b1e02c88ce3f9431c2fc51c5
    resource: repo://slavik_bot/tool_domains/archive_compare.py
  - id: openwiki-source-25bffe99442b7ee89d637565
    resource: repo://slavik_bot/tool_domains/archive_find.py
  - id: openwiki-source-89318d78ddc685cc8a521d01
    resource: repo://slavik_bot/tool_domains/archive_mashup.py
  - id: openwiki-source-a15d7d8782d58b9fed38dba0
    resource: repo://slavik_bot/tool_domains/archive_pending.py
  - id: openwiki-source-5fa9b8c44980ea511d4da98f
    resource: repo://slavik_bot/tool_domains/browser_agent.py
  - id: openwiki-source-939af4e3cbdae21d096bf165
    resource: repo://slavik_bot/tool_domains/browser.py
  - id: openwiki-source-82bab34d2edb9d2cd03da419
    resource: repo://slavik_bot/tool_domains/chat_history_digest.py
  - id: openwiki-source-c685f0d87c0d861ff3e94aec
    resource: repo://slavik_bot/tool_domains/chat_history_dispatch.py
  - id: openwiki-source-b682f18ea0656935c64dd889
    resource: repo://slavik_bot/tool_domains/chat_info.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-afe5088e7b1a5023eeb23ac8
    resource: repo://slavik_bot/tool_domains/media_social.py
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
  - id: openwiki-source-91dfd3ab435dca4d3713e40c
    resource: repo://slavik_bot/tool_domains/web_dispatch.py
  - id: openwiki-source-4d15b67b693d1461968c638a
    resource: repo://slavik_bot/tool_domains/web_suite.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-36a5b2ad03575cedd8ee0f08
    resource: repo://slavik_bot/turn_loop.py
  - id: openwiki-source-d0f29927376f194a06f778a4
    resource: repo://slavik_bot/video_director.py
  - id: openwiki-source-c6b16d56f0d0fd0a20840f26
    resource: repo://slavik_bot/video_meme.py
  - id: openwiki-source-b0a58ea0de3a85502a963947
    resource: repo://slavik_bot/word_splice.py
  - id: openwiki-source-542c033c61e265f6faa761ac
    resource: repo://tests/test_universal_investigation.py
  - id: openwiki-source-cc4ae8193e58df62410ff28a
    resource: repo://tests/test_v410_w0_w11_batch_and_ledger.py
generated: { by: "antigravity", at: "2027-01-02T09:39:16.954Z" }
---

# Агентные инструменты (56), Видео-режиссёр (GPT 6.2 Sol), Kimo MCP и песочница

Консультация style_consult получает поведенческую карточку из текущего контекста инструмента. Аргументы публичного вызова для этого расширять не требуется.

Для `find` с фильтром выпуска и пустой первой страницей v34.4 повторяет поиск по остальным выпускам без вектора запроса. Сохраняются даты, говорящий и режим точного совпадения. До 12 строк приходят в `fallback_other_videos`. Для подсчёта по запрошенному выпуску используйте основную выдачу.


Terra выбирает действия и окончательный ответ. GLM Flash предлагает подачу, GLM 5.4 помогает с творческой задачей или догадкой.

---

## Студия в Python (v41.2)

Каталог Python на первом шаге и `help_api` используют одни и те же описания возможностей с учётом прав чата. Для `tts_to_files` параллелизм по умолчанию равен трём, максимум четырём. Каждый синтез расходует отдельную единицу бюджета TTS. Результаты сохраняют порядок входа и ошибки отдельных строк.

```mermaid
flowchart TD
    D[dub_video] --> M[build_multivoice_track]
    M --> B[tts_to_files]
    B --> T[tts_to_file]
    T --> W[Промежуточные файлы в /workspace]
    T --> A[Результаты проекта в /artifacts]
    W --> V[Проверка файла для BatchManifest]
    A --> V
```

В проекте `workspace_only` и имена с префиксом `tmp_` или точкой оставляют клип в рабочем каталоге. Обычный прямой синтез сохраняет артефакт проекта. В манифесте оба корня проверяются через файловые дескрипторы. `send_voice` различает доставку, запуск фоновой работы, подготовку артефакта и ошибку. Для `send_file` с `voice_note` виден фактический тип отправки и причина смены формата.

Результаты поиска истории и SQL отражают доступный охват кэша. Отказы в реплае содержат идентификатор цели и счётчик. Строка ресурсов показывает использование памяти и уровень нагрузки. Связанные разделы — [голоса](./llm-models-and-voice.md) и [жизненный цикл хода](./telegram-turn-lifecycle.md).

## Пакетные RPC в Python (v41, W1.1)

`python_repl` входит в 56 базовых инструментов. `api.batch` принимает пары из имени и аргументов либо объекты `api.defer`. В ответе остаётся одна позиция на каждый запрос в исходном порядке. Большой пакет делится по размеру строки протокола, с сохранением индексов от нуля. У всех частей и одиночных RPC общий лимит 80 запусков за исполнение.

```mermaid
flowchart LR
    API["api.batch"] --> HOST["Общий бюджет и hard_deadline"]
    HOST --> R["Соседние безопасные чтения, от 1 до 6 одновременно"]
    HOST --> W["Мутация после завершения предыдущей группы"]
    HOST --> N["Нет бюджета до старта — not_started"]
    R --> L["sub_rpc_ledger"]
    W --> L
    L --> OUT["Результаты по входным индексам"]
    N --> OUT
```

Если обработчик вернул `{"ok": false, "error": "boom"}`, канал отработал успешно. В этом случае `transport_ok=true`, а `operation_ok` и `ok` ложны. Поле `result` сохраняет ответ, `error` содержит причину. В журнале остаются до 80 начатых операций. Таймаут начатой мутации отмечается как `uncertain`. При исчерпании времени до запуска в ответе остаётся `not_started` с индексом.

[Сводка раунда](./telegram-turn-lifecycle.md) учитывает квитанции даже при ошибке исполнения. [Телеметрия](./observability-exams-and-ai-reviewer.md) измеряет набор инструментов на шаге модели. В `tests/test_v410_w0_w11_batch_and_ledger.py` проверяются порядок записей, лимит RPC, ошибки канала и прикладные отказы.

## Проекты v39.0, волна 4A

В прямом ходе Telegram добавляет одну схему `project_control`. Старое имя `background_task` доступно через тот же диспетчер. `OperationController` направляет действие в менеджер проекта, анализа, браузера или арта по полю `kind`. Реестр показывает этап, активный шаг и счётчики без промежуточных публикаций в чат. Арт и браузер проверяют паузу на границах операций. У анализа сохраняется собственная таблица.

```mermaid
flowchart TD
    A["project_control"] --> B["ProjectStore, ревизия и аренда"]
    B --> C["ManagedStep и ProjectMailbox"]
    C --> D["Результат шага"]
    C --> E["Прерывание текущей попытки"]
    E --> F["Откат файлов и освобождение ресурсов"]
    F --> G["История с ответом на каждый вызов"]
    D --> G
    G --> H["Финализация без блокировки чата"]
    H --> I["Проверка перед отправкой"]
    I -->|Новая ревизия| C
    I -->|Отправка| J["Квитанции Telegram или неопределённый исход"]
```

Уточнение хранится в [записи проекта](../reference/database-and-state.md). Для `interrupt_current_step` должен совпасть `expected_step_id`. Если завершение и уведомление совпали, сохраняется результат. В противном случае прерывание начинается с отмены задачи. При задержке предусмотрены три секунды до TERM и ещё пять до принудительного снятия контейнера. Незавершённые и пропущенные вызовы получают отдельные результаты по своим ID.

У интерактивной сессии сохраняются ключ чата и роли, путь `sandbox/chat_…` и доступ к прогретому пулу. Проект использует отдельный `SandboxScope`, процесс и блокировки. Под `sandbox/projects/<project_id>/` находятся `workspace`, `staging` и `artifacts`. В Docker монтируется рабочая папка проекта. Перед шагом REPL создаётся копия для отката в `staging/<step_id>`. При прерывании исходное содержимое восстанавливается. Это требует дополнительного места на диске.

`ResourceGovernor` (в `v43` перекалиброван под реальные 12 ГиБ ОЗУ Кубика с `MemAvailable ~2.56 ГиБ`) учитывает запущенные контейнеры в лимите `MAX_HEAVY_CONTAINERS = 3`, держит нижний порог `MIN_MEM_AVAILABLE_BYTES = 900 МиБ` и реалистичный профиль `320 МиБ` на контейнер `interactive_repl` / `project_repl` / `browser_session` (`512 МиБ` на `media_render_ffmpeg`). В `acquire()`/`reserve()` добавлен `timeout_sec` (45 с в `sandbox_repl._get_or_spawn`), возвращающий `None` и диагностический `status_snapshot()` вместо вечного ожидания. `reconcile(sandbox)` привязывает реальный `unload` (`sandbox._force_rm_container`) для эвикции осиротевших контейнеров, а свободные интерактивные сессии (с `IDLE_TTL_SEC = 1200.0`, 20 мин) также могут мягко выгружаться с сохранением файлов `/workspace`.

### Новые RPC песочницы, лимит браузера и трекинг голосов (`v43`)
- **Маршрутизация `stage_media('A-<32hex>')` (`sandbox_bridge.py`):** идентификаторы артефактов вида `^A-[0-9a-fA-F]{32}$` направляются в `ArtifactRegistry` (`kind="artifact"`), не сталкиваясь с аватарами вида `A-1`.
- **Новые RPC и методы SDK (`sandbox_bridge.py`, `sandbox_worker.py`, `capabilities.py`):** `list_project_artifacts()` (инвентарь артефактов проекта), `check_chat_duplicates(items, max_hamming=5)` (проверка SHA-256 / URL / dHash по `chat_visual_index` и `media_vault`) и мульти-URL `api.send_web_image(..., urls=[...])`.
- **Происхождение голосов в аудио-артефактах (`sandbox_bridge.py`, `tools.py`, `memory_agency.py`):** каждый успешный вызов `tts_to_file` фиксирует метаданные голоса (`provider`, `voice_id`, `requested_voice`, `model`, `url` вида `https://fish.audio/m/<id>`) в `ToolContext.synthesized_voices_in_turn`. При отправке аудио/видео через `send_file` (включая доставку проекта с учётом `project_runtime.registry`) список `voices_used` сохраняется в `artifact_versions.meta` и в `messages.media_desc`, а `recall(lane="artifact_history", msg_id=...)` возвращает блок `artifact_versions` с точными ссылками на голоса.
- **Таймаут `browser(action="open")` и защита DDGS (`browser.py`, `free_web_search.py`):** `browser(open)` ограничен жёстким лимитом `35 с` (`http_to = 30 с`), а DDGS-подпроцессы троттлятся семафором `_ddgs_sem()` (`Semaphore(2)`) и возвращают хвост `stderr` вместо шаблонного `Traceback`.

Доставка проверяет [эпохи приватности](./memory-3-and-graph.md), аренду и наличие непрочитанных правок. Восстановление опирается на факты шага и файлы. Тесты 4A используют файловую SQLite и заменяют внешние вызовы Docker, модели и Telegram локальными ответами.

## Продолжение работы в v28

В группе `recall(lane="research")` показывает исследования автора в той же теме за 48 часов. `memory_open(ref="R-…", offset=0)` возвращает историю с продолжением, исходными запросами и ссылками на находки. `remember(research_ref="R-…", statement=…)` сохраняет причину отказа от кандидата или следующий шаг и выбирает это исследование для дальнейших поисков в ходе. Новизна измеряется по извлечённым ссылкам и идентификаторам. Полноту вывода проверяй по первоисточникам.

В архиве Тостера `events(queries, offset)` объединяет соседние совпадения в окна субтитров. Проверяй участников, время и речь вокруг совпадения, продолжай по `next_offset`. Число окон само по себе не отвечает на вопрос о количестве событий.

Оба браузерных инструмента проходят через веб-диспетчер. В `batch` передавай `steps` с действием на каждом шаге. После частичного успеха проверь `completed_steps` и состояние страницы. Фоновые задания разделены по автору, чату и исходной теме. Они учитываются при проверке перед рестартом. Подробнее см. [ход и доставка](./telegram-turn-lifecycle.md).

В песочнице `send_file` проверяет рендер SVG, длительность и кадры распространённых видеоформатов. Ошибка проверки возвращается до отправки. Для художественной проверки см. [визуальный контур](./visual-refs-art-and-safety.md).

## Поручения и проверка результата в v16

У `analysis_job` есть amend, add_source и compare. До начала отправки можно изменить инструкцию для отчёта, передать номер сообщения текущего чата или сравнить с готовой работой того же автора. Изменение критерия с reclassify требует новой классификации. Очередь может обрабатывать две страницы одновременно. Переход к отправке выполняется по актуальной версии записи.

В Python-песочнице `check_project` разбирает файлы и ZIP. Проверка синтаксиса и список импортов не подтверждают запуск. Для проверки запуска или тестов передают команды явно. `live_quote` получает котировки XPT, XPD, XAU и XAG с отметкой времени. Состояния инструментов видны в [телеметрии](./observability-exams-and-ai-reviewer.md).

## 0. Бесплатный веб-поиск без ключей и автономный DeepSeek `browser_agent`

1. **Кольцо бесплатного веб-поиска (`slavik_bot/free_web_search.py`, `tool_domains/web_suite.py`):**
   - Заменило платный Tavily: `free_web_search()` и `free_web_extract()` выполняют ротацию по бесплатным бэкендам без API-ключей (**Exa**, **Parallel**, **Keenable** + изолированный **DDGS**), используя SSRF-защиту `safe_get` / `assert_public_url`.
   - Работает для `web_search`, `web_extract`, `web_research` и дневных тем `LivingEngine`.
2. **Camofox `browser` v2 (`slavik_bot/tool_domains/browser.py`, `browser_files.py`, `deploy/browser/actions.mjs`):**
   - Быстрые DOM-примитивы (`read`, `find`, `links`, `scroll_to`, `wait_text`, `batch` до 8 шагов за 1 вызов, `screenshot` с `crop`, `vision`, `download`, `play`) поверх локального контейнера `slavik-browser:1.13.0-4` (`127.0.0.1:9381`).
   - При сбое `snapshot` срабатывает `_dom_fallback()`, а при `click` по тексту с `href_only` — автоматическое восстановление навигации.
3. **Автономный браузер-субагент `browser_agent` (`slavik_bot/tool_domains/browser_agent.py`):**
   - Подключается динамически рядом с `browser.TOOL_SCHEMA` (0 символов к базовому бюджету `TOOL_SCHEMAS`), модель по умолчанию — **`opencode-go/deepseek-v4.1-flash`** (настраивается через `browser_agent_model` в веб-панели).
   - Поддерживает `mode="sync"` (до 55 с / 12 шагов) и `mode="background"` (до 175 с / 20 шагов, лимит 2 активные задачи на чат, `action="status"` и `action="cancel"`).
   - Безопасность и изоляция: внутри субагента `send` принудительно выставляется в `False`, все данные страниц оборачиваются в `wrap_untrusted`, закрытие чужих вкладок вне `opened_tabs` заблокировано, а все открытые субагентом вкладки (`open` и `screenshot(url=...)`) автоматически закрываются в `finally`.
   - По завершении фоновой задачи `BrowserAgentManager._deliver_completion()` синтезирует живой ответ в голосе Славика (Terra) и доставляет результат (включая скриншот-артефакт при `want_screenshot=True`) в исходный `chat_id` / `thread_id` / `reply_to`.

## 1. Модульная архитектура `ToolExecutor` (`tools.py`, `tool_domains/*`, видео-режиссёр и Kimo MCP)

Все ключевые модули инструментов и студии удерживаются строго ниже порога `2 000` строк:

| Модуль | Строк | Ответственность |
|---|---:|---|
| `slavik_bot/tools.py` | 1 886 | Фасад `ToolExecutor`, `ToolContext` (вкл. `browser_agent`), `_do_chat_members`, `_do_react`, `_do_be_quieter`, реэкспорты |
| `tool_domains/schemas.py` | ~1 160 | Общий каталог из 56 схем. `browser`, `browser_agent` и `project_control` добавляются динамически. |
| `slavik_bot/video_director.py` | ~520 | Выделенный субагент-режиссёр видеомонтажа **`video_director`** на базе **`gpt-6.2-sol`** (`video_director_effort="medium"`, до 18 раундов, `420s` внутренний / `600s` внешний бюджет): авто-инъекция `skills/video_studio.md` + 20 верифицированных голосов ТостерСкрипт, проверка таблички говорящего (`inspect_video` + `mark_bad_archive_clip`), быстрые ~15с правки через `load_mashup_clips()`, запрет дисклеймеров и точный трекинг доставки |
| `tool_domains/video_inspect.py` | ~140 | `VideoInspectMixin`: `_do_inspect_video()` — просмотр видео/кружков/GIF/URL/`/workspace` через `llm.video_describe()` (`openrouter/meta/muse-ember-1.1:free` + параллельный STT с таймкодами `[MM:SS]`) |
| `tool_domains/browser.py` + `browser_agent.py` + `browser_files.py` | ~1 460 | Изолированный Camofox `browser` v2 (`read`/`find`/`links`/`batch`/`crop`/`play`), автономный DeepSeek субагент `browser_agent` (sync + background + автозакрытие вкладок) и actor-scoped пул файлов `browser_files` (до 25 МБ, TTL 30 мин) |
| `slavik_bot/free_web_search.py` | 667 | Бесплатный веб-поиск и извлечение контента без API-ключей (Exa / Parallel / Keenable / DDGS) с SSRF-защитой |
| `slavik_bot/video_studio.py` | 1 135 | Хостовый движок видео- и музыкальной студии: `download_external_media()`, `search_music_tracks()` / `download_audio_track()`, `find_youtube_timecode_windows()`, `preflight_verify_media()`, мультиформатный `prepare_telegram_video()`, 4-уровневый `MediaLifecycleManager` |
| `slavik_bot/kimo_mcp.py` | 463 | Внешний хостовый headless MCP JSON-RPC 2.0 stdio-мост к Rust-видеоредактору **`kimo-mcp v26.11.1`** (`~/.local/bin/kimo-mcp`, 550+ команд, 14 доменов): изоляция путей `/workspace` (`sanitize_kimo_args`), маскирование хостовых путей, `KIMO_SPECTATOR=off`, `KIMO_MEM_MB=1024`, авто-сохранение Engine Eyes PNG, LRU-пул (макс. 2 сессии, TTL 20 мин) |
| `slavik_bot/sandbox_video_helpers.py` | 1 672 | `SandboxVideoHelpersMixin` + `TavilySandboxClient` (монтируется `:ro`): RPC видео-студии, музыки, Kimo, `fetch_archive_words`, `trim_to_words`, `fetch_synced_lyrics`, `detect_beats()`, динамичный 30fps `make_edit_clip()`, `build_beat_edit()`, динамический поиск шрифтов `matplotlib` с `@lru_cache` |
| `slavik_bot/sandbox_audio_mashup.py` | 1 158 | `SandboxAudioMashupMixin` (монтируется `:ro`): `search_voices()`, `mark_bad_archive_clip()`, `verify_mashup_speakers()`, `load_mashup_clips(msg_id=0)` (быстрые правки из `mashup_manifest.json` + `*_clips.json`), `build_sentence_mashup()`, `build_song_mashup(..., beat_zoom=True)` (FFT `O(N log N)`, ритмический зум `1+0.07*exp(-t*10)+0.02`, вокальный `highpass=f=85`), `verify_mashup()`, sample-accurate 48kHz stereo NumPy PCM `build_multivoice_track()` и `dub_video()` |
| `slavik_bot/archive_clips.py` | 1 444 | Конвейер пословной и фразовой нарезки речи (`prepare_word_clips`, `pick_clip`, `live_video_clip`, `load_bad_speakers`, `mark_bad_speaker`, `trim_to_words`, `heard_verdict`): живые видеофоны `live_video_clip()` на редкий TTS-фолбек (с плавным 3% зумом по `still_frame` при сбое), персистентный кэш брака `bad_speakers.json` с эвикцией `picks.json` (±3 с), двухволновой поиск (`CANDIDATES=3`, `CANDIDATES_WIDE=6`), прямая нарезка YouTube (`Semaphore(2)` на `resolve_streams`), фонетика `heard_verdict`, `_pick_name_near_form()` + `_latin_to_cyrillic_candidates()` до TTS и запрет чужих голосов в `make_hooks.tts` |
| `slavik_bot/word_splice.py` | 297 | Склейка отсутствующих слов из 2 слов того же персонажа (`MIN_LEN=3`) с выравниванием активной RMS-громкости и F0-тона (`_match_gain_pitch`, `volume` + `rubberband=pitch=...:formant=preserved` с безопасным fallback без `librubberband`) и двойным прослушиванием (`stt` + `confirm`) |
| `tool_domains/toster_archive.py` | 1 244 | Чат-скоуп read-only инструмент `toster_archive` (`find`/`words`/`phrases`/`mashup`/`search`/`read`/`videos`/`schema`/`sql`): штраф `_in_unopened_quote_spillover()` против донат-переливов (`#763723`), 3-буквенные падежные `near_forms`, приоритет разных `video_id`, Unicode `lower`/`upper`/`LIKE` в read-only SQL |
| `tool_domains/archive_find.py` | 367 | Единый поиск `action="find"` (`exact` → `partial` с leave-one-out для 3–5 слов → `word_forms` включая 3-буквенные падежи → `meaning` со строгой фильтрацией `allowed`/`speaker` до top-k) с `е/ё`-развёрткой в FTS5 |
| `tool_domains/archive_mashup.py` | 180 | Быстрый шорткат `toster_archive(action="mashup")` (~1 мин): ранняя проверка прав чата и БД, `fetch_archive_words → verify_mashup_speakers` (при обнаружении чужой таблички вызывает `mark_bad_archive_clip` и автоматически пересобирает 1 раз) `→ build_sentence_mashup → verify_mashup → send_video`, подтверждение доставки через `ctx.media_sends_in_turn` |
| `tool_domains/dispatch.py` | 1 877 | Диспетчер `execute()` (вкл. `video_director` и `toster_archive` `action="mashup"`), `get_tool_result(query=...)`, `fish_voice_search` / `fish_voice_select` |
| `tool_domains/sandbox_bridge.py` | 1 973 | Мост `python_repl`, RPC хоста (`fetch_archive_words`, `trim_to_words`, `mark_bad_archive_clip`, `verify_mashup_speakers`, `tts_to_file` с блокировкой `is_unvoiced_toster_character()`, `transcribe_audio`/`media_index` на `default_audio_model`, `send_video` с записью `/workspace/mashup_manifest.json` и `MediaEgressGate`) |
| `tool_domains/memory_agency.py` | 686 | `recall` (`memory`/`lore`/`my_trace`/`artifact_history`), батч `memory_open(refs=[...])`, `remember`, `memory_change`, `forget_me` |
| `tool_domains/chat_history_dispatch.py` | 296 | Диспетчер `chat_read_history`, `count_mentions`, `chat_search`, `chat_read_context` |
| `tool_domains/web_dispatch.py` | 382 | Маршрутизация веб- и соцсетевых инструментов (`web_search(platform=...)`, `web_image_search(source=...)`), упорный поиск (до 10 поисков/ход) |
| `tool_domains/chat_info.py` | 498 | Прямой zero-Docker инструмент `chat_info` (`info` / `members` / `admins` / `user` / `my_chats`), приватный барьер по ЛС |
| `tool_domains/primitives.py` | 1 197 | Ортогональные примитивы: `read_skill`, `inspect_attachment`, `chat_sql`, `live_quote`, `telegram_poll` |
| `tool_domains/batch_helpers.py` | 894 | Контакт-лист Vision до 6 фото, `resolve_lyrics_for_voice`, `format_art_generation_meta` |
| `tool_domains/chat_history.py` | 1 896 | `_fetch_tg_history`, поиск по чату, `_do_chat_read_context(..., mode="window"|"thread")`, `_do_count_mentions` |
| `tool_domains/chat_history_digest.py` | 662 | `run_chat_digest` и `run_chat_ant_search` с честным раздельным учётом извлечённых и обработанных ID |
| `tool_domains/web_suite.py` | 1 340 | Батч `web_search(queries, platform)`, `web_image_search(source)`, `web_inspect_image`, `send_web_image`, `fetch_url`, `web_extract` |
| `slavik_bot/social_media.py` | ~956 | SSRF-safe публичные экстракторы соцсетей: Instagram, X/Twitter (`fxtwitter` → syndication → `yt-dlp`), TikTok (`oembed` → `yt-dlp`), YouTube |
| `tool_domains/media_social.py` | 691 | `send_voice`, стикеры, видео-мемы, игры, реакции и `reply_to_message` |
| `tool_domains/analytics.py` | 488 | Zero-RPC SQLite `chat_analytics` |
| `tool_domains/_shared.py` | 286 | Общие константы, ReDoS-паттерны, нормализаторы |

---

## 2. Видео- и музыкальная студия (`v11.4–v11.7.1`), субагент `video_director` (`GPT 6.2 Sol`) и Kimo MCP

```mermaid
flowchart LR
    SLAVIK["Основной Славик (gpt-6.1-terra)"] -->|"video_director(brief, mode, deliver)"| DIR["Субагент-режиссёр video_director (gpt-6.2-sol, effort=medium, до 18 раундов / 480s)"]
    DIR --> PREP["Подготовка в /workspace: inspect_video + download_media + search_music/download_audio + detect_beats"]
    PREP --> EDIT1["Бит-эдиты: make_edit_clip + build_beat_edit (30fps VFX под дроп)"]
    PREP --> EDIT2["Плавный мешап: toster_archive(action='words') + build_sentence_mashup (word_gap, phrase_pause, acrossfade, audio_glue)"]
    PREP --> EDIT3["Многоголосый дубляж: Fish s3-pro-free + sample-accurate NumPy PCM build_multivoice_track + dub_video"]
    PREP --> KIMO["Внешний Rust Kimo MCP (хост: ~/.local/bin/kimo-mcp, 550+ команд, Engine Eyes, /workspace confinement)"]
    EDIT1 & EDIT2 & EDIT3 & KIMO --> QA["Обязательный QA-гейт: preflight_verify_media + inspect_video (tinsel-alpha + gemini-2.5-flash STT)"]
    QA --> EGRESS["MediaEgressGate (fail-closed) → send_video (MP4/кружок/GIF/WebM/MKV)"]
```

### Выделенный субагент-режиссёр монтажа `video_director` (`slavik_bot/video_director.py`, `v11.7–v11.9.3`)
- **Зачем нужен:** выносит сложный многошаговый монтаж (эдиты под музыку, Kimo MCP моушн-графику, песенные мешапы и многоголосый дубляж) из разговорного контекста чата в специализированного режиссёра на **`gpt-6.2-sol`** (`Settings.default_video_director_model`, `reasoning_effort="medium"`, live-настройка `video_director_model` в веб-панели). Простые фразовые мешапы («персонаж говорит X») Славик напрямую гоняет через быстрый шорткат `toster_archive(action="mashup")`.
- **Архитектура, бюджет и QA-контроль:** работает в том же `ToolExecutor` и песочнице чата (`DIRECTOR_ALLOWED_TOOLS` без чат-спама и рекурсии); скрывается вместе с `python_repl` при `sandbox_allowed=False` (`tg_client.py#L4274-L4276`). В `v11.9.1` внутренний бюджет сбалансирован под 7 минут (`DIRECTOR_WALL_BUDGET_SEC=420s`, резерв `60s` на `_FALLBACK_CODE`, render nudge за `100s`, чистый ранний выход при `rem<=30s` после подтверждённого `send_video`, внешний таймаут `600s` в `tg_client.py`). Обязательный QA через `inspect_video` проверяет не только речь и субтитры, но и **табличку говорящего под хвостом речевого облака** (отсеивая донат-письма и ошибки разметки `toster.db`, например Мимо вместо Кими в `#4712`); для открытых запросов («участникам чата») режиссёр сначала проверяет имена кириллицей в `toster_archive`, предпочитая живые вырезки синтезу, а `strip_disclaimer_requests()` и напоминание в финале режут нежелательные дисклеймеры («фан-монтаж / целиком не говорил»).

### Ключевые возможности студии (`skills/video_studio.md`)
1. **Внешний профессиональный Rust-редактор Kimo (`slavik_bot/kimo_mcp.py`, `v11.5–v11.5.3`):**
   - Запускается на хосте (`~/.local/bin/kimo-mcp`, скомпилированный релиз `v26.11.1`, вне Docker-образа `slavik-sandbox:v5`) поверх MCP JSON-RPC 2.0 stdio с `KIMO_SPECTATOR=off` и `KIMO_MEM_MB=1024`.
   - Экспонирует в `python_repl` 5 обёрток: `kimo_status()`, `kimo_tools(query)` (через `search_tools` по всем 550+ командам и эффектам), `kimo_describe(name)` (автоматически различает 14 доменов `group` и отдельные действия `action`), `kimo_call(tool, **args)` и `kimo_reset()`.
   - Строгое удержание путей (`sanitize_kimo_args`): любой аргумент `/workspace/...` транслируется в каталог конкретного чата; попытки выхода (`/etc/passwd`, `../`, пути хоста) блокируются `ValueError`, а в ответах хостовый префикс маскируется обратно в `/workspace`. Inline PNG-кадры самопроверки Engine Eyes автоматически сохраняются в `/workspace/tmp_kimo_frame_*.png`.
   - Статус доступности выводится в `/api/health` (`kimo_mcp.available`, `web_panel.py#L392-L396`).
2. **Музыка, тренды X/TikTok и бит-эдиты (`video_studio.py`, `sandbox_video_helpers.py`):**
   - `search_music(query, source="youtube"|"soundcloud")` + `download_audio(query_or_url, start_sec, end_sec)` качают треки/минусовки/звуки соцсетей прямо в `/workspace`.
   - `detect_beats(audio_path)` через FFmpeg PCM + NumPy спектральный флюкс находит `bpm`, точный `drop_sec`, `beats`, `strong_beats` и `suggested_cuts`.
   - `make_edit_clip()` + `build_beat_edit()` собирают 30fps эдиты из фото и видео с кривыми движения (`zoom_punch`, `shake_hit`, `whip_pan_left/right`, `dramatic_push`, `slow_zoom_out`, `pulse_beat`), цветокором (`yandere_crimson`, `bw_crimson`, `dark_anime`, `cyber_neon`, `warm_vintage`), вспышками, RGB-сплитом, кинетическим текстом и авто-дакингом озвучки.
   - Поиск трендов и исходников в **X и TikTok** (`web_search(platform="tiktok"|"x")` → `download_media` → `inspect_video` → разбор структуры или переработка/дубляж).
3. **Конвейер архивных мешапов ТостерСкрипт (`archive_clips.py`, `word_splice.py`, `archive_find.py`, `archive_mashup.py`, `toster_archive.py`, `sandbox_audio_mashup.py`, `v11.8–v12.0`):**
   - **Поиск, защита от брака разметки и кэш `bad_speakers.json` (`v12.0`):** `toster_archive(action="find")` (`archive_find.py`) каскадно ищет `exact → partial → word_forms → meaning` с `е/ё`-развёрткой в FTS5; штраф `_in_unopened_quote_spillover()` понижает переливы донатов (`#763723`). Ошибочно размеченные клипы `toster.db`, пойманные визуальным QA (например, Мимо под именем Кими), записываются через `mark_bad_archive_clip()` (`sandbox_bridge.py#L542` → `archive_clips.mark_bad_speaker()`) в персистентный `cache/archive_words/bad_speakers.json` (под `_CACHE_IO_LOCK`, с немедленной эвикцией совпадений в `picks.json` в окне ±3 с) и автоматически фильтруются из кандидатов и фраз в `prepare_word_clips()`.
   - **Пословная, фразовая и TTS-сборка (`prepare_word_clips` / `fetch_archive_words`):**
     1. До поиска фраз (`arch.phrases`) и TTS для ненайденных заглавных имён подбирается форма из `near_forms` (`_pick_name_near_form`), а для латиницы — кириллическая транслитерация (`_latin_to_cyrillic_candidates`).
     2. Двухволновая проверка на слух (`CANDIDATES=3`, `CANDIDATES_WIDE=6`) через `word_times` + `hear_clip` и фонетический `heard_verdict`.
     3. Отсутствующие слова (`MIN_LEN=3`) склеивает `word_splice.py` из 2 слов того же персонажа с двойным прослушиванием (`stt` + `confirm`) и **выравниванием активной громкости RMS + формантосохраняющей подгонкой F0-тона** (`_match_gain_pitch`, `volume` + `rubberband=pitch=...:formant=preserved` с автоматическим fallback без `librubberband`, `v12.0`).
     4. Оставшиеся пробелы озвучиваются **только** верифицированным голосом из `TOSTERSCRIPT_FISH_VOICES` (20 голосов; `UNVOICED_TOSTER_CHARACTERS` блокируются). В `v12.0` вместо замороженного кадра `still_frame` на редких TTS-вставках сначала нарезается **живой немой видеоклип персонажа** (`live_video_clip()` с `-stream_loop -1`), а при его недоступности используется `still_frame` с плавным 3% зумом (`fixed crop`, `archive_clips.py#L1254-L1275`).
   - **Умная маршрутизация, 1-листовый авто-QA спикеров и быстрые ~15с правки (`v12.0`):**
     - `persona.py#L276` направляет простые фразы/диалоги Тостера в быстрый `toster_archive(action="mashup")` (~1 мин), а сложные эдиты, песни, Kimo, дубляж и правки — в `video_director`.
     - `archive_mashup.py` перед `send_video` запускает `verify_mashup_speakers()` (`sandbox_bridge.py#L556` — 1 контакт-лист 3×2 до 6 клипов в `vision_describe`); при выявлении чужой таблички клип автоматически помечается `mark_bad_archive_clip()` и пересобирается один раз.
     - `send_video` (`sandbox_bridge.py#L846-L871`) записывает `mashup_manifest.json` (`sent_msg_id`, `video`, `clips_json`, `caption`, `ts`, последние 12 записей), а `load_mashup_clips(msg_id=0)` (`sandbox_audio_mashup.py#L759-L803`) позволяет `video_director` за ~15 секунд заменить отдельный клип или музыку без повторного поиска по всему архиву.
     - Для песенных мешапов `build_song_mashup(..., beat_zoom=True)` (`sandbox_audio_mashup.py#L838-L1132`) добавляет ритмический микро-зум (`1+0.07*exp(-t*10)+0.02`) на долях такта и вокальный `highpass=f=85` для чистоты речи поверх минусовки.
4. **Многоголосая озвучка и перевод/дубляж присланных видео (`sandbox_audio_mashup.py`, `v11.6–v11.7`):**
   - `search_voices()` в песочнице и `fish_voice_search` в `dispatch.py` поднимают верифицированные голоса персонажей нейрошоу ТостерСкрипт (`TOSTERSCRIPT_FISH_VOICES`, `s3-pro-free`) наверх выдачи в фандомных чатах и по имени персонажа; в `sandbox_bridge.py` `tts_to_file` резолвит каст через `resolve_fish_character_voice()` строго ДО обращения к общему каталогу Fish Audio.
   - `build_multivoice_track(lines, dst)` в `v11.7` переписан на **точный sample-accurate 48 kHz stereo NumPy float32 PCM микшер** (обрезка тишины, нормализация RMS `-16 dBFS`, косинусные 12 мс фейды, точная укладка по сэмплу и мягкий лимитер), что полностью устранило наложение реплик из-за бага FFmpeg 7 `adelay`+`dynaudnorm`+`amix` и гарантирует чистый `timeline` (`start_sec`/`end_sec` каждой реплики).
   - `dub_video(src_video, lines, dst, mode="duck"|"replace", burn_subs=True)` в один вызов озвучивает/переводит присланное пользователем видео несколькими голосами персонажей, приглушает или заменяет оригинальный звук, вжигает синхронные кириллические субтитры через `burn_subtitles()` и проверяет результат через `preflight_verify_media()`.
5. **Дисковое управление `MediaLifecycleManager` (`video_studio.py`):** 4-уровневая очистка (`tmp_*`/`frames_*` через 45 мин, рабочие через 2.5 ч, максимум 6 ч, глобальный LRU-потолок 1.2 ГБ, аварийная 15-мин зачистка при `<2.0 ГБ` свободного места), защита активных сессий и `umask 0000` для беспроблемной уборки хостом.

---

## 3. Прямые zero-Docker инструменты и `toster_archive`

1. **`chat_info` (`tool_domains/chat_info.py#L42-L498`):** `info` / `members` / `admins` / `user` / `my_chats` с приватным барьером по ЛС (открыты только для Embro) и SQLite-fallback при `ChatAdminRequiredError`.
2. **`read_skill`, `inspect_attachment`, `chat_sql`, `live_quote`, `telegram_poll` (`primitives.py`):** хостовые примитивы без Docker; в `chat_sql` поддерживается Unicode `REGEXP` и лимит `2000` строк для RPC песочницы.
3. **Социальный поиск (`social_media.py`, `web_suite.py`, `web_dispatch.py`):** `web_search(platform="x"|"instagram"|"tiktok"|"youtube"|"reddit"|"github")` и `web_image_search(source=...)` с авто-обогащением постов и лимитом до 10 веб-поисков за ход.
4. **Архив шоу** доступен в Тостерчате и Светомафии. См. раздел «Охват архива шоу» ниже.
5. **Батч-инструменты, `memory_agency` и чат-игры (`chat_game`):** 8 батч-инструментов (вкл. `chat_inspect_image`/`web_inspect_image` до 6 фото), строгий граф `artifact_history`, честный охват `get_chat_digest` и 6 режимов `chat_game` (см. [Чат-игры, ведущий и движок «Башня»](./chat-games-and-clocktower.md)).

---

## 4. Хостовый нарезатор стримов `StreamMoments` (`slavik_bot/stream_moments.py`)

Тяжёлая индексация длинных стримов вынесена в хостовый `StreamMoments` (`media_index`, `media_status`, `media_find`, `media_clip`): SSRF-защита (`assert_public_url`), белый список `ALLOWED_YTDLP_EXTRACTORS`, изоляция `source_key` по `chat_id`, кэш `MAX_CACHE_BYTES = 800 МБ` / `24 ч`, лимит `30 мин` для не-владельцев (`8 ч` для Embro).

---

Перед отправкой через `send_file` воркер проверяет SVG и кадры видео в `_check_artifact`.

## 5. `SandboxWarmPool` и безопасный Docker REPL (`sandbox_repl.py`, `sandbox_bridge.py`, `sandbox_worker.py`)

```mermaid
flowchart LR
    BOOT["Старт бота (_on_authorized)"] --> WARM["SandboxManager.start_warm_pool(1)"]
    WARM --> C1["Standby-контейнер slavik-repl-warm-* (--network=none, --read-only, 1024MB, 2 CPU)"]
    C1 --> PRE["Фоновый пре-импорт numpy / pandas / matplotlib Agg / PIL / DejaVuSans"]
    CALL["Первый python_repl чата"] --> SWAP["O(1) rename swap /workspace (_swap_workspace_into_warm)"]
    SWAP --> EXEC["Исполнение в slavik-sandbox:v5 (/app/sandbox_worker.py + sandbox_video_helpers.py + sandbox_audio_mashup.py :ro)"]
    EXEC --> GATE["send_photo / send_video / send_album: preflight + sniff_media_kind + MediaEgressGate"]
```

- **Изоляция и монтирование (`sandbox_repl.py#L255-L275`):** контейнеры `slavik-sandbox:v5` (`FFmpeg 7.1.5`, OpenCV, NumPy, SciPy) монтируют `:ro` все три модуля воркера (`sandbox_worker.py`, `sandbox_video_helpers.py`, `sandbox_audio_mashup.py`) и каталог `/skills:ro`; действуют `--network=none`, `--read-only`, `--cap-drop=ALL`, `1024MB RAM`, `2.0 CPU`, `96 PIDs`, `250MB /workspace`, бюджеты `150s exec / 540s RPC / 80 RPC` (`160` для владельца), `IDLE_TTL_SEC = 1200.0` и `MediaLifecycleManager`.
- **Безопасность исходящих медиа (`sandbox_bridge.py`):** `send_photo`, `send_video` и `send_album` проверяются через `preflight_verify_media` / `_preflight_image_check`, `sniff_media_kind` и fail-closed `MediaEgressGate`.

---

## Связанные страницы
- [LLM-шлюз, роутинг моделей, Decision-1 и голос](./llm-models-and-voice.md)
- [Чат-игры, ведущий и движок «Башня» (Секты и Фиалки)](./chat-games-and-clocktower.md)
- [Жизненный цикл хода в Telegram, контекст и антибан-доставка](./telegram-turn-lifecycle.md)
- [Визуальный контур: RefEngine, арты, TurnAlbum, Visual QA и безопасность медиа](./visual-refs-art-and-safety.md)
- [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](./observability-exams-and-ai-reviewer.md)
- [Веб-панель управления и REST API](../reference/web-panel-and-api.md)

## Охват архива шоу

Славик читает готовые записи. Обработку кадров и пополнение ведут ноутбуки. Поиск ограничен Тостерчатом и Светомафией, в том числе для вызовов из песочницы. SQL работает на чтение. При запросе доли ролей `games.role_table` показывает участия до фильтра по роли, пустые роли и диапазон доли чёрных ролей. Отметки сомнительных игр учитываются отдельно. Для games и videos поле applied показывает фильтры. Если передан текст в query или queries, ignored перечисляет эти поля. Модель сама определяет период или название по источникам.

```mermaid
flowchart LR
    C[Канал] --> P[Субтитры без подписей]
    P --> A[Визуальная разметка и векторы]
    P --> Q[pending]
    A --> R[Архив только для чтения]
    R --> M[compare по партиям]
    M --> T
    R --> S[find и related]
    R --> V[scan по видео]
    V --> H[Проверка цитат и продолжение]
    H --> T[Модель диалога]
    S --> T
    Q --> T
```

Слитное написание нескольких слов в субтитрах попадает в подсказки `glued` отдельно от точных совпадений. Поиск по заголовку учитывает русское название и сохранённые названия этого же видео на других языках. При наличии `word_counts` схема описывает частоты по готовым выпускам. Модель может суммировать вхождения или посмотреть отдельные строки оригинала. В `find` фраза может продолжаться через несколько смежных строк одного говорящего. Для проверки доступны номера строк. В `find` точное число вхождений отделено от наводок словаря. `related` ищет по сохранённому вектору фрагмента с заданным таймкодом. `scan` хранит прогресс по выпускам, проверяет цитаты по строкам и возвращает продолжение для длинной выдачи. Охват чтения не измеряет качество выводов модели. Результат инструмента поступает в [ход Telegram](./telegram-turn-lifecycle.md).

### Сравнение игроков

Для чтения игрового индекса есть `toster_archive(action="compare")`. Модель задаёт видео или период публикации. В сводке остаются все игроки выборки, в том числе за пределами списка `players`. Имена сравниваются буквально. Для каждого игрока доступны участия, роли, исходы, напарники по мафии и число первых подписанных реплик. Поле `first_line` отражает субтитры в пределах партии и не гарантирует верного определения открывающего круг. Отдельно показаны неуверенные записи и игры без начальной реплики. Источники читаются страницами с `next_offset`. Итоги охватывают всю выборку. Номера сезонов и смысл совпадений интерпретирует Славик. Для свежих и незнакомых фактов служит `web_search`. Славик сначала сверяет факты по источникам, затем может предложить гипотезы для оставшихся пробелов. Для независимой версии можно вызвать [советника](./llm-models-and-voice.md).

### Сравнение наблюдений и проверка версий

Славик выбирает приёмы из `deep_research_and_context` и может запросить сигнатуру `compare_records` через `read_skill`. В песочнице функция получает строки с идентификатором объекта и признаком. Можно указать период, значение, ссылку на источник, состав выбранной группы и полный список объектов. Сводка различает положительный и отрицательный результат, категорию, противоречие, неизвестное значение и пропуск строки. Для перепроверки остаются исходные ссылки. Группы вне выборки видны отдельно. В разрешённых чатах для проверки сомнительных ролей и исходов игр также доступны реплики с таймкодами в `role_evidence`.

```mermaid
flowchart LR
    A[Строки с источниками] --> B[compare_records]
    B --> C[Сравнение групп по периодам]
    C --> D[Интерпретация моделью]
    D --> E[Черновик общего метода]
    E --> F[Проверка Embro]
```

С помощью `propose_skill` с `method=true` Славик может передать обезличенный метод в `code_recipe`. Черновик в Markdown ожидает проверки Embro. Обычные рецепты Python по-прежнему оформляются блоком кода.
