---
type: "Справочник"
title: "Глобальная архитектура и карта подсистем Slavik Bot"
description: "Уровень 2: общая карта 9 подсистем Slavik Bot v12.0 внутри единого процесса Python, 54 глобальных инструмента + чат-скоуп toster_archive (с умной маршрутизацией мешапов и авто-QA), видео-режиссёр GPT 6.2 Sol, диагностика провайдеров и лимитов CliProxy (providers_health.py), отложенная доставка media_outbox и graceful SIGTERM."
tags:
  - architecture
  - system-map
  - lifecycle
verified:
  - by: openwiki/0.9.0
    at: 2026-12-08T09:51:05.742Z
sources:
  - id: openwiki-source-fae10794006dd716e2af122e
    resource: repo://slavik_bot/album_batch.py
  - id: openwiki-source-c4565f3f9c047ed6f5cd77b7
    resource: repo://slavik_bot/clocktower/__init__.py
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-8403c7daf208164e60a83afc
    resource: repo://slavik_bot/games.py
  - id: openwiki-source-b69d73c61ccdd8e4b4d07f38
    resource: repo://slavik_bot/history_sync.py
  - id: openwiki-source-9ca2e5239d29a1df97a4f3bc
    resource: repo://slavik_bot/main.py
  - id: openwiki-source-b0fe2a8a953563513deb7329
    resource: repo://slavik_bot/panel/__init__.py
  - id: openwiki-source-f79f0f8bb17ea00735b070b5
    resource: repo://slavik_bot/panel/deps.py
  - id: openwiki-source-f06a85792b1b4065435c6587
    resource: repo://slavik_bot/providers_health.py
  - id: openwiki-source-dfd9270c3c67733eef9cdb15
    resource: repo://slavik_bot/stream_moments.py
  - id: openwiki-source-6073f7d77755812a5dc07983
    resource: repo://slavik_bot/tg_client.py
  - id: openwiki-source-59dba44789b6244b32f4392a
    resource: repo://slavik_bot/time_parser.py
  - id: openwiki-source-b682f18ea0656935c64dd889
    resource: repo://slavik_bot/tool_domains/chat_info.py
  - id: openwiki-source-42cc6cf7bb992f8f790da12a
    resource: repo://slavik_bot/tool_domains/schemas.py
  - id: openwiki-source-d13c129048288b0b1d570c33
    resource: repo://slavik_bot/web_panel.py
generated: { by: "antigravity", at: "2026-12-08T09:51:05.742Z" }
---

# Глобальная архитектура и карта подсистем

> **Аналогия:** представь Slavik Bot как единый командный пункт внутри одного Python-процесса (`asyncio`). В одном здании сидят оператор связи с Telegram (`SlavikUserbot`), пульт управления для владельца (`FastAPI` + `web_ui.html`), архивариус-аналитик (`MemoryEngine` + `SQLite` + `history_sync`), мастерская инструментов с изолированной лабораторией (`ToolExecutor` + Docker-песочница + `StreamMoments`), фотостудия с альбомным конвейером (`ArtPipeline` + `TurnAlbum`) и чёрный ящик телеметрии (`telemetry.py`). Все они делят общую память и базу данных без брокеров очередей и микросервисного зоопарка.

---

## Общая карта системы

```mermaid
flowchart TB
    subgraph External["Внешний мир и провайдеры"]
        TG["Telegram MTProto"]
        OG["OpenCode Go (LLM, Decision-1, Embeddings)"]
        CP["Local CliProxy (Chat/Vision/Image/Video Director)"]
        OR["OpenRouter (Video stealth/tinsel-alpha, STT word_times)"]
        GG["Google GenAI (Gemini TTS / direct STT)"]
        FA["Fish Audio (s3-pro-free TTS)"]
        TA[("toster.db (RO архив шоу)")]
        WEB["Интернет / Tavily / Pinterest / yt-dlp / LRCLIB"]
        DK["Docker Daemon (Python песочница + Kimo MCP)"]
    end

    subgraph Runtime["Единый asyncio-процесс (slavik_bot/main.py)"]
        MAIN["main.py (запуск, _Server SIGTERM, maintenance_loop)"]
        BOT["SlavikUserbot (tg_client.py, context_enrichment.py, history_sync.py)"]
        SEND["Доставка (burst_sender.py, media_outbox.py)"]
        LLM["LLMClient (llm.py, style_coach.py, video_director.py, gemini_tts.py, fish_voice.py)"]
        MEM["Память 3.0 (memory_engine/, memory.py, vector_memory.py, living_engine.py)"]
        TOOLS["ToolExecutor (tools.py, tool_domains/*, archive_clips.py, word_splice.py, sandbox_repl.py, sandbox_audio_mashup.py)"]
        VIS["Визуальный контур (ref_engine.py, art_pipeline.py, album_batch.py, media_gate.py, sticker_pack.py)"]
        QUOTA["QuotaManager (quotas.py)"]
        OBS["Наблюдаемость и оценка (telemetry.py, pricing.py, benchmark_suite.py, shadow_bench/*, diagnostics.py)"]
        WEBUI["Slavik Control Panel (web_panel.py, providers_health.py, panel/routers/*, web_ui.html, static/panel/*)"]
    end

    subgraph Storage["Локальное хранилище (data/)"]
        DB[("SQLite slavik.db (FTS5, векторы, память, media_sources, телеметрия)")]
        JSONL["JSONL + .gz архивы (slavik_events.jsonl)"]
        VAULT["Медиа-хранилище и бэкапы (data/media_vault/, backups/)"]
    end

    MAIN --> BOT
    MAIN --> WEBUI
    TG <--> BOT
    BOT --> SEND --> TG
    BOT --> QUOTA
    BOT --> MEM
    BOT --> LLM
    BOT --> TOOLS
    BOT --> VIS
    BOT --> OBS

    LLM --> OG
    LLM --> CP
    LLM --> OR
    LLM --> GG
    LLM --> FA
    TOOLS --> DK
    TOOLS --> TA
    TOOLS --> WEB
    TOOLS --> VIS
    TOOLS --> MEM

    WEBUI --> DB
    WEBUI --> BOT
    WEBUI --> OBS
    BOT --> DB
    MEM --> DB
    VIS --> VAULT
    OBS --> DB
    OBS --> JSONL
```

---

## Девять подсистем: зачем нужны, как связаны и что ломается при правках

| # | Подсистема | Ключевые файлы | Зачем существует (роль) | Главные связи | Последствия изменений (blast radius) |
|---|---|---|---|---|---|
| 1 | **Точка входа и жизненный цикл** | `slavik_bot/main.py`, `slavik_bot/config.py`, `scripts/restart_guard.py` | Собирает единый `asyncio`-процесс: инициализирует телеметрию, SQLite, `LLMClient`, `SlavikUserbot`, `FastAPI/Uvicorn` (подкласс `_Server`, не перебрасывающий `SIGTERM` до `finally`) и `maintenance_loop`. | Создаёт и соединяет все верхнеуровневые объекты; гарантирует штатный `bot.stop()` и сохранение незавершённых артов. | Ошибка в `main.py` или `Settings` ломает старт сервиса и панели, а обход `_Server` обрывает незавершённые ходы при рестарте. |
| 2 | **Telegram-ядро, обогащение и доставка** | `tg_client.py`, `burst_sender.py`, `media_outbox.py`, `commands.py`, `context_enrichment.py`, `history_sync.py`, `typos.py`, `harness.py` | Слушает живые чаты через `Telethon`, дозагружает пробелы истории (`history_sync`), доставляет ответы через `AntiBanSender` (с корректным `thread_id` при `reply_to=0`) и досылает отложенные рендеры из `data/outbox/` через тикер `media_outbox.py`. | Вызывает квоты, память, LLM, инструменты, визуальный контур и телеметрию. | Центральный узел системы; см. [Жизненный цикл хода в Telegram](../mechanisms/telegram-turn-lifecycle.md). |
| 3 | **LLM-шлюз, Decision-1, Video Director и голос** | `llm.py`, `video_director.py`, `style_coach.py`, `gemini_tts.py`, `fish_voice.py`, `persona.py`, `prompt_assembler.py` | Скрывает различия между OpenCode Go, CliProxy, OpenRouter (видео `stealth/tinsel-alpha` и пословный STT `word_times`), Google GenAI (с эскалируемым 429-кулдауном) и Fish Audio (`s3-pro-free` с 20 верифицированными голосами шоу ТостерСкрипт), запускает субагента `video_director` (`gpt-6.2-sol`). | Используется ботом, памятью, архивным мешап-конвейером, визуальным контуром и экзаменами. | Сбой роутинга, KV-кэша или STT-фолбеков ломает ответы, видео-QA и биллинг; см. [LLM-шлюз, роутинг моделей, Decision-1 и голос](../mechanisms/llm-models-and-voice.md). |
| 4 | **Память 3.0 и гибридный поиск** | `memory_engine/*`, `memory.py`, `vector_memory.py`, `living_engine.py` | Хранит долговременные факты, портреты людей, ассоциативный граф, векторные эмбеддинги (`gemini-embedding-2`) и поддерживает федерацию между чатами. | Читается перед каждым ходом (System 1 ≤50ms) и обновляется в фоне (System 2). | Изменения схемы или recall влияют на качество всех ответов и KV-cache; см. [Память 3.0, ассоциативный граф и гибридный поиск](../mechanisms/memory-3-and-graph.md). |
| 5 | **Инструменты (54 + `toster_archive`), видео-студия, архивные мешапы и игры** | `tools.py`, `tool_domains/*` (вкл. `schemas.py`, `dispatch.py`, `sandbox_bridge.py`, `toster_archive.py`, `archive_find.py`, `archive_mashup.py`, `chat_info.py`, `chat_history.py`, `primitives.py`), `archive_clips.py`, `word_splice.py`, `sandbox_repl.py`, `sandbox_worker.py`, `sandbox_audio_mashup.py`, `sandbox_video_helpers.py`, `video_director.py`, `kimo_mcp.py`, `stream_moments.py`, `skills_forge.py`, `games.py`, `clocktower/*`, `video_meme.py` | Даёт Славику 54 глобальных инструмента + чат-скоуп `toster_archive` (умная маршрутизация: простые фразы → быстрый `action='mashup'` с 1-листовым авто-QA спикеров, сложные эдиты/песни/правки → `video_director`), живые фоны на редкий TTS-фолбек, кэш брака `bad_speakers.json`, быстрые правки через `mashup_manifest.json`, выравнивание RMS/F0 в `word_splice` и бит-зум в `build_song_mashup`. | Вызывается из цикла `_generate_and_send_reply` через `ToolExecutor`; `video_director` работает в том же `/workspace` и `ToolExecutor`. | Контракты фасада проверяются AST-тестом `test_h1_static_ast_signatures`, бюджет `TOOL_SCHEMAS < 31 100` симв.; см. [Инструменты, видео-режиссёр, песочница и навыки](../mechanisms/tools-sandbox-and-skills.md) и [Чат-игры, ведущий и движок «Башня»](../mechanisms/chat-games-and-clocktower.md). |
| 6 | **Визуальный контур, TurnAlbum и медиа-безопасность** | `ref_engine.py`, `art_pipeline.py`, `album_batch.py`, `media_gate.py`, `media_utils.py`, `sticker_pack.py` | Ищет и пиксельно проверяет референсы персонажей, генерирует арты (до 6 за ход с Visual QA) и склеивает арты + веб-картинки хода в единый Telegram-альбом (`TurnAlbum`), а `MediaEgressGate` проверяет исходящие медиа (включая `send_album` песочницы). | Работает с `media_vault`, `LLMClient`, `QuotaManager` и `AntiBanSender`. | По Ст. 6 Конституции генерация артов опирается на фильтры самой модели-генератора (без локальных NSFW-цензоров); см. [Визуальный контур](../mechanisms/visual-refs-art-and-safety.md). |
| 7 | **Квоты, управление активностью и анти-абьюз** | `quotas.py`, `_do_be_quieter` в `tools.py`, кэши в `tg_client.py` | Ограничивает расход токенов и артов по 5-часовым и суточным окнам (`skip_cooldown` внутри батча артов одного хода при сохранении суточных лимитов), регулирует `context_ai` по просьбе админов и гасит флуд. | Проверяется до запуска LLM/арта, редактируется из веб-панели. | Сбой логики квот либо заблокирует чат, либо откроет неограниченный расход API; см. [Квоты, тарифные планы, управление активностью и защита от флуда](../mechanisms/quotas-and-antiabuse.md). |
| 8 | **Наблюдаемость, Shadow Bench (229) и ИИ-Экзаменатор** | `telemetry.py`, `pricing.py`, `telemetry_analytics.py`, `evolution_scoring.py`, `benchmark_suite.py`, `omni_polygon.py`, `shadow_bench/*`, `diagnostics.py`, `time_parser.py`, `scripts/*` | Записывает каждое действие в JSONL и SQLite, считает расход ₽/$, честный 5-столповый скоринг, гоняет 20/20 детерминированных экзаменов и 229-кейсовый изолированный Shadow Bench со 100% покрытием всех 52 тулов. | Подключена к `LLMClient`, `SlavikUserbot`, `MemoryEngine`, `panel/routers/telemetry.py`. | См. [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench (229) и ИИ-Оценщик](../mechanisms/observability-exams-and-ai-reviewer.md). |
| 9 | **Веб-панель управления и здоровье провайдеров** | `web_panel.py`, `providers_health.py`, `panel/*` (8 роутеров, включая `engine.py`, `games.py`, `games_sim.py`), `web_ui.html`, `static/panel/*` (`base.css`, `panel.css`, `views/games.js`, `views/telemetry_*.js`) | Единый интерфейс оператора (Owner) поверх Tailscale: настройка чатов, консоль «Игры и Башня» с живым Гримуаром, инспектор Памяти 3.0, Runtime/SQLite Health, виджет «Здоровье провайдеров и лимиты CliProxy» (`/api/v2/providers/health` с маскировкой аккаунтов/секретов и опросом квот Antigravity/Codex/xAI через Management API) и дашборд телеметрии/экзаменов. | Обращается напрямую к `Database`, `SlavikUserbot`, `LLMClient`, `MemoryEngine` и локальному `CliProxy` через `PanelContext`. | Несовпадение контрактов `/api/v2/*` ломает фронтенд без этапа сборки; секрет `cliproxy_management_password` фильтруется из `/api/status` и `/api/settings`; см. [Веб-панель управления и REST API](../reference/web-panel-and-api.md). |

---

## Жизненный цикл процесса (запуск, фон, остановка)

Точка входа — `slavik_bot/main.py` (`main()` → `asyncio.run(run())`). Весь бот и веб-панель работают в одном event loop:

```mermaid
sequenceDiagram
    participant Main as "main.py: run()"
    participant Tel as "Telemetry (JSONL)"
    participant DB as "Database (SQLite)"
    participant LLM as "LLMClient"
    participant Bot as "SlavikUserbot"
    participant Web as "FastAPI / Uvicorn"
    participant Loop as "maintenance_loop"

    Main->>Tel: init_telemetry(data_dir)
    Main->>DB: db.connect() + SCHEMA_SQL + MIGRATIONS
    Main->>LLM: LLMClient(settings)
    Main->>Bot: SlavikUserbot(settings, db, llm) + set_usage_callback
    Main->>Bot: await bot.start() (Telethon + bootstrap + MemoryEngine schema)
    Main->>Web: create_app(settings, db, llm, bot)
    Main->>Loop: asyncio.create_task(maintenance_loop(bot))
    Note over Loop: Снапшот при старте; каждые 15 мин сжатие истории; каждый час снапшот индекса + prune_old_records()
    Main->>Web: await server.serve()
    Note over Main: На остановке (finally): отмена maintenance_loop, bot.stop() (вкл. stream_moments), llm.close(), db.close()
```

### Как компоненты соединяются внутри `SlavikUserbot.__init__`

При создании `SlavikUserbot` (`slavik_bot/tg_client.py#L204-L255`) инстанцируются и связываются все доменные менеджеры:
- `LLMClient` сразу получает универсальный коллбэк учёта вызовов `self.llm.set_usage_callback(self._on_llm_usage)` для записи в `model_usage_log`.
- `HybridVectorMemory` передаётся в `MemoryEngine`, `MemoryManager` и `ArtPipeline`.
- `MemoryEngine` передаётся в `RefEngine` и `MemoryManager`.
- `MediaEgressGate`, `ContextEnrichmentEngine`, `ChatGameManager`, `SkillsForge`, `SlavikStickerPackManager`, `StreamMoments`, `DiagnosticsMonitor`, `QuotaManager` и `AntiBanSender` связываются с `ArtPipeline`, `CommandHandler`, `SandboxManager`, `LivingEngine` и прокидываются в `ToolContext` каждого хода.
- При завершении работы `SlavikUserbot.stop()` корректно отменяет фоновые задачи `stream_moments`, арт-пайплайна и песочницы.

При создании веб-приложения `create_app()` (`slavik_bot/web_panel.py`) эти же живые инстансы передаются в `PanelContext` (`slavik_bot/panel/deps.py`) и монтируются на `/api/v2/*` через `register_panel_v2()` (`slavik_bot/panel/__init__.py`) — восемь модульных роутеров (`recall`, `participants`, `world`, `graph`, `engine`, `telemetry`, `games`, `games_sim`).

---

## Подтверждённые факты, гипотезы и рекомендации

### Подтверждённые архитектурные решения (обоснованы кодом и `PRODUCT.md`)
1. **Единый процесс + локальный SQLite (`data/slavik.db`):** в `main.py` и `db.py` бот, панель, полнотекстовый поиск FTS5, векторный индекс, индекс `StreamMoments` и вся телеметрия работают на одном локальном файле SQLite без Redis, Postgres и внешних очередей. Запись сериализуется через `asyncio.Lock` (`_write_lock`, `_vec_lock`).
2. **Zero-bundler фронтенд для ARM64 (`Kubik`):** согласно `PRODUCT.md`, веб-панель состоит из `web_ui.html`, вынесенного дизайн-слоя `slavik_bot/static/panel/base.css` + `panel.css` и нативных ES-модулей в `slavik_bot/static/panel/`, чтобы не требовать Node/Webpack-сборки на сервере.
3. **Fail-closed защита веб-панели:** в `web_panel.py` пустой `WEB_PANEL_TOKEN` полностью блокирует API (`401`), браузерная сессия хранит серверный отзываемый токен вместо сырого мастер-ключа, `security_headers` выставляет `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer` и `Cache-Control: no-store`, а `verify_same_origin()` в `panel/deps.py` fail-closed отклоняет мутирующие cookie-запросы без валидного `Origin`/`Referer` (`/api/*`, `/api/v2/*`, `/api/login`, `/api/logout`).
4. **Независимая живучесть и graceful SIGTERM при остановке:** подкласс `_Server(uvicorn.Server)` в `slavik_bot/main.py` перехватывает `SIGINT`/`SIGTERM` для выхода из `server.serve()`, но не перебрасывает сигнал повторно (иначе `uvicorn` 0.29+ убивал процесс до `finally`), поэтому блок `finally` гарантированно отменяет `maintenance_loop`, вызывает `bot.stop()` (дренируя активные задачи, арты и `StreamMoments`), `llm.close()` и `db.close()`. Перед рестартом на Kubik запускается `scripts/restart_guard.py`.
5. **Очистка и авто-снапшоты по расписанию:** `maintenance_loop` в `slavik_bot/main.py` снимает глобальный начальный снапшот индекса (`chat_id=None`) при старте или смене `bot_version`, каждые 15 минут запускает сжатие истории активных чатов, а каждый час записывает глобальный снапшот в `benchmark_snapshots` и вызывает `db.prune_old_records()`.
6. **Конституция разработки (`AGENTS.md`):** в корневом `AGENTS.md` закреплены 10 статей Конституции Славика (включая Ст. 6 о передаче фильтрации генерации фото самой модели, Ст. 7 об ИИ-осознанности параметров, Ст. 8–10 о реальных контрактах тестов, безопасности промптов и чистой диагностике) и 6 правил операционного регламента.

### Наблюдения и последствия изменений на стыках
- **Общий объект `SlavikUserbot` как композиционный корень:** изменение сигнатуры любого менеджера (включая `StreamMoments`) требует синхронной правки `tg_client.py` / `web_panel.py` и автоматически проверяется статическим AST-тестом `tests/test_audit_fixes.py::test_h1_static_ast_signatures`.
- **Общая база `Database`:** одновременно используется Telegram-обработчиками, `history_sync`, `StreamMoments`, фоновыми задачами System 2 и HTTP-запросами админки; все записи защищены `db._write_lock`, а бэкапы `export_chat_context()` выполняются вне event loop через `asyncio.to_thread()`. Подробнее см. [База данных SQLite, миграции, бэкапы и синхронизация истории](../reference/database-and-state.md) и [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md).

---

## Связанные страницы
- [Быстрый старт и карта документации Slavik Bot](../quickstart.md)
- [Продукт Slavik Bot: назначение, возможности и сценарии](../product/overview-and-scenarios.md)
- [Жизненный цикл хода в Telegram, контекст и антибан-доставка](../mechanisms/telegram-turn-lifecycle.md)
- [LLM-шлюз, Decision-1, Vision, StyleCoach и голосовой контур](../mechanisms/llm-models-and-voice.md)
- [Агентные инструменты (52), батчинг, StreamMoments и песочница](../mechanisms/tools-sandbox-and-skills.md)
- [База данных SQLite, миграции, бэкапы и синхронизация истории](../reference/database-and-state.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
