---
type: "Справочник"
title: "Глобальная архитектура и карта подсистем Slavik Bot"
description: "Уровень 2: общая карта 9 подсистем Slavik Bot внутри единого процесса Python, связи, хранилища, фоновый maintenance_loop (включая 24ч GC shadow-веток) и последствия изменений."
tags:
  - architecture
  - system-map
  - lifecycle
verified:
  - by: openwiki/0.9.0
    at: 2026-12-03T14:05:23.831Z
sources:
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-9ca2e5239d29a1df97a4f3bc
    resource: repo://slavik_bot/main.py
  - id: openwiki-source-b0fe2a8a953563513deb7329
    resource: repo://slavik_bot/panel/__init__.py
  - id: openwiki-source-f79f0f8bb17ea00735b070b5
    resource: repo://slavik_bot/panel/deps.py
  - id: openwiki-source-6073f7d77755812a5dc07983
    resource: repo://slavik_bot/tg_client.py
  - id: openwiki-source-59dba44789b6244b32f4392a
    resource: repo://slavik_bot/time_parser.py
  - id: openwiki-source-42cc6cf7bb992f8f790da12a
    resource: repo://slavik_bot/tool_domains/schemas.py
  - id: openwiki-source-d13c129048288b0b1d570c33
    resource: repo://slavik_bot/web_panel.py
generated: { by: "antigravity", at: "2026-12-03T14:05:23.831Z" }
---


# Глобальная архитектура и карта подсистем

> **Аналогия:** представь Slavik Bot как единый командный пункт внутри одного Python-процесса (`asyncio`). В одном здании сидят оператор связи с Telegram (`SlavikUserbot`), пульт управления для владельца (`FastAPI` + `web_ui.html`), архивариус-аналитик (`MemoryEngine` + `SQLite`), мастерская инструментов с изолированной лабораторией (`ToolExecutor` + Docker-песочница) и чёрный ящик телеметрии (`telemetry.py`). Все они делят общую память и базу данных без брокеров очередей и микросервисного зоопарка.

---

## Общая карта системы

```mermaid
flowchart TB
    subgraph External["Внешний мир и провайдеры"]
        TG["Telegram MTProto"]
        OG["OpenCode Go (LLM, Decision-1, Embeddings)"]
        CP["Local CliProxy (Chat/Vision/Image)"]
        GG["Google GenAI (Gemini TTS / STT)"]
        FA["Fish Audio (TTS)"]
        WEB["Интернет / Tavily / Pinterest"]
        DK["Docker Daemon (Python песочница)"]
    end

    subgraph Runtime["Единый asyncio-процесс (slavik_bot/main.py)"]
        MAIN["main.py (запуск, Uvicorn, maintenance_loop)"]
        BOT["SlavikUserbot (tg_client.py)"]
        SEND["AntiBanSender (burst_sender.py)"]
        LLM["LLMClient (llm.py, gemini_tts.py, fish_voice.py)"]
        MEM["Память 3.0 (memory_engine/, memory.py, vector_memory.py, living_engine.py)"]
        TOOLS["ToolExecutor (tools.py, tool_domains/*, sandbox_repl.py, skills_forge.py, netguard.py)"]
        VIS["Визуальный контур (ref_engine.py, art_pipeline.py, media_gate.py, sticker_pack.py)"]
        QUOTA["QuotaManager (quotas.py)"]
        OBS["Наблюдаемость и оценка (telemetry.py, pricing.py, telemetry_analytics.py, benchmark_suite.py, diagnostics.py, time_parser.py)"]
        WEBUI["Slavik Control Panel (web_panel.py, panel/routers/*, web_ui.html, static/panel/*)"]
    end

    subgraph Storage["Локальное хранилище (data/)"]
        DB[("SQLite slavik.db (FTS5, векторы, память, телеметрия)")]
        JSONL["JSONL + .gz архивы (slavik_events.jsonl)"]
        VAULT["Медиа-хранилище (data/media_vault/)"]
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
    LLM --> GG
    LLM --> FA
    TOOLS --> DK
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
| 1 | **Точка входа и жизненный цикл** | `slavik_bot/main.py`, `slavik_bot/config.py` | Собирает единый `asyncio`-процесс: инициализирует телеметрию, SQLite, `LLMClient`, `SlavikUserbot`, `FastAPI/Uvicorn` и фоновый `maintenance_loop`. | Создаёт и соединяет все верхнеуровневые объекты. | Ошибка в `main.py` или `Settings` ломает старт всего сервиса и панели одновременно. |
| 2 | **Telegram-ядро и доставка** | `tg_client.py`, `burst_sender.py`, `commands.py`, `typos.py`, `harness.py` | Слушает живые чаты через userbot-клиент `Telethon`, решает, когда отвечать, ведёт цикл хода и доставляет ответы без бана Telegram. | Вызывает квоты, память, LLM, инструменты, визуальный контур и телеметрию. | Центральный узел системы; см. [Жизненный цикл сообщения и хода агента](../mechanisms/telegram-turn-lifecycle.md). |
| 3 | **LLM-шлюз, Decision-1 и голос** | `llm.py`, `gemini_tts.py`, `fish_voice.py`, `persona.py`, `prompt_assembler.py` | Скрывает различия между OpenCode Go, CliProxy, Google GenAI и Fish Audio, держит fallback-цепочки, оценивает вклинивания Decision-1 и синтезирует голос. | Используется ботом, памятью, визуальным контуром и live-экзаменами. | Сбой роутинга или формата usage ломает ответы, кэш и биллинг; см. [LLM-шлюз, Decision-1, Vision и голосовой контур](../mechanisms/llm-models-and-voice.md). |
| 4 | **Память 3.0 и гибридный поиск** | `memory_engine/*`, `memory.py`, `vector_memory.py`, `living_engine.py` | Хранит долговременные факты, портреты людей, ассоциативный граф, векторные эмбеддинги (`gemini-embedding-2`) и поддерживает федерацию между чатами. | Читается перед каждым ходом (System 1 ≤50ms) и обновляется в фоне (System 2). | Изменения схемы или recall влияют на качество всех ответов и KV-cache; см. [Память 3.0, ассоциативный граф и гибридный поиск](../mechanisms/memory-3-and-graph.md). |
| 5 | **Инструменты, песочница и навыки** | `tools.py`, `tool_domains/{schemas,analytics,memory_agency}.py`, `sandbox_repl.py`, `sandbox_worker.py`, `skills_forge.py`, `netguard.py`, `games.py`, `link_digest.py`, `pinterest.py`, `video_meme.py` | Даёт Славику «руки» (45 тулов за фасадом `ToolExecutor`): локальная аналитика чата, активная память, поиск по чату/вебу, Docker-песочница Python, игры и генерация навыков. | Вызывается из цикла `_generate_and_send_reply` через `ToolExecutor`. | Ошибка в классификации read-only или контрактах фасада проверяется AST-тестом `test_h1_static_ast_signatures`; см. [Инструменты агента, Docker-песочница и навыки](../mechanisms/tools-sandbox-and-skills.md). |
| 6 | **Визуальный контур и медиа-безопасность** | `ref_engine.py`, `art_pipeline.py`, `media_gate.py`, `media_utils.py`, `sticker_pack.py` | Находит и пиксельно проверяет референсы персонажей, генерирует арты и стикерпаки, фильтрует небезопасный контент по принципу fail-closed (вкл. красные линии 18+). | Работает с `media_vault`, `LLMClient`, `QuotaManager` и `AntiBanSender`. | Ложные срабатывания фильтров блокируют легитимные арты, а ослабление грозит утечкой запрещённого контента; см. [Визуальный контур](../mechanisms/visual-refs-art-and-safety.md). |
| 7 | **Квоты и анти-абьюз** | `quotas.py`, блоки защиты в `tg_client.py` | Ограничивает расход токенов и артов по 5-часовым и суточным окнам, делает read-only pre-flight арт-квоты (`peek_art_remaining`), динамически сжимает лимиты и гасит флуд. | Проверяется до запуска LLM/арта, редактируется из веб-панели. | Сбой логики квот либо заблокирует чат, либо откроет неограниченный расход API; см. [Квоты, тарифные планы и защита от флуда](../mechanisms/quotas-and-antiabuse.md). |
| 8 | **Наблюдаемость, Shadow-полигон и ИИ-Экзаменатор** | `telemetry.py`, `pricing.py`, `telemetry_analytics.py`, `evolution_scoring.py`, `benchmark_suite.py`, `omni_polygon.py`, `shadow_bench/*`, `diagnostics.py`, `time_parser.py`, `scripts/*` | Записывает каждое действие в JSONL и SQLite, считает расход ₽/$, честный 5-столповый скоринг, гоняет 16 офлайн-экзаменов и 60-кейсовый изолированный Shadow-бенчмарк в реальных чатах (с 24ч GC в `maintenance_loop`) и готовит пакеты для Antigravity. | Подключена к `LLMClient`, `SlavikUserbot`, `MemoryEngine`, `panel/routers/telemetry.py`. | См. [Наблюдаемость, бенчмарки, Shadow-полигон и ИИ-Экзаменатор](../mechanisms/observability-exams-and-ai-reviewer.md). |
| 9 | **Веб-панель управления** | `web_panel.py`, `panel/*`, `web_ui.html`, `static/panel/*` (вкл. `views/telemetry_charts.js`, `views/telemetry_exams.js`, `views/telemetry_reviewer.js`) | Единый интерфейс оператора (Owner) поверх Tailscale: настройка чатов, квот, персон, инспектор Памяти 3.0 и модульный дашборд телеметрии + запуск Shadow-бенчмарка и Матрица регрессий. | Обращается напрямую к `Database`, `SlavikUserbot`, `LLMClient` и `MemoryEngine` через `PanelContext`. | Несовпадение контрактов `/api/v2/*` ломает фронтенд без этапа сборки; см. [Веб-панель управления и REST API](../reference/web-panel-and-api.md). |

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
    Note over Main: На остановке (finally): отмена maintenance_loop -> bot.stop() -> llm.close() -> db.close()
```

### Как компоненты соединяются внутри `SlavikUserbot.__init__`

При создании `SlavikUserbot` (`slavik_bot/tg_client.py`) инстанцируются и связываются между собой почти все доменные менеджеры:
- `LLMClient` сразу получает универсальный коллбэк учёта вызовов `self.llm.set_usage_callback(self._on_llm_usage)` для записи в `model_usage_log`.
- `HybridVectorMemory` → передаётся в `MemoryEngine`, `MemoryManager` и `ArtPipeline`.
- `MemoryEngine` → передаётся в `RefEngine` и `MemoryManager`.
- `MediaEgressGate`, `SlavikStickerPackManager`, `QuotaManager`, `AntiBanSender` → передаются в `ArtPipeline` и `CommandHandler`.
- `SandboxManager`, `LivingEngine`, `SkillsForge`, `ChatGameManager`, `DiagnosticsMonitor` → привязываются к `SlavikUserbot` и передаются в `ToolContext` при каждом ходе.

При создании веб-приложения `create_app()` (`slavik_bot/web_panel.py`) эти же живые инстансы передаются в `PanelContext` (`slavik_bot/panel/deps.py`) и монтируются на `/api/v2/*` через `register_panel_v2()` (`slavik_bot/panel/__init__.py`) — шесть роутеров (`recall`, `participants`, `world`, `graph`, `engine`, `telemetry`).

---

## Подтверждённые факты, гипотезы и рекомендации

### Подтверждённые архитектурные решения (обоснованы кодом и `PRODUCT.md`)
1. **Единый процесс + локальный SQLite (`data/slavik.db`):** в `main.py` и `db.py` бот, панель, полнотекстовый поиск FTS5, векторный индекс и вся телеметрия работают на одном локальном файле SQLite без Redis, Postgres и внешних очередей. Запись сериализуется через `asyncio.Lock` (`_write_lock`, `_vec_lock`).
2. **Zero-bundler фронтенд для ARM64 (`Kubik`):** согласно `PRODUCT.md`, веб-панель состоит из одного HTML (`web_ui.html`) и нативных ES-модулей в `slavik_bot/static/panel/`, чтобы не требовать Node/Webpack-сборки на сервере.
3. **Fail-closed защита веб-панели:** в `web_panel.py` пустой `WEB_PANEL_TOKEN` полностью блокирует API (`401`), а браузерная сессия хранит серверный отзываемый токен вместо сырого мастер-ключа, плюс `verify_same_origin()` в `panel/deps.py` и `require_auth` защищает все мутирующие cookie-запросы (`/api/*`, `/api/v2/*`, `/api/login`, `/api/logout`) от CSRF.
4. **Независимая живучесть при остановке:** блок `finally` в `main.py` последовательно останавливает `maintenance_loop`, `bot.stop()`, `llm.close()` и `db.close()`, перехватывая ошибки каждого шага отдельно, чтобы сбой одного компонента не мешал закрыть базу.
5. **Очистка и авто-снапшоты по расписанию:** `maintenance_loop` в `slavik_bot/main.py` снимает глобальный начальный снапшот индекса (`chat_id=None`) при старте или смене `bot_version`, каждые 15 минут запускает сжатие истории активных чатов, а каждый час записывает глобальный снапшот в `benchmark_snapshots` и вызывает `db.prune_old_records()`.
6. **Конституция разработки (`AGENTS.md`):** в корневом `AGENTS.md` закреплён инженерный контракт Slavik Bot — запрет туннельных regex-костылей, приоритет расширения возможностей над урезанием, неприкосновенность характера и настроек владельца (`spontaneous`), не-регрессия через AST-страж и «Экзамен Славика», активная субъектность памяти и честная наблюдаемость.

### Наблюдения и последствия изменений на стыках
- **Общий объект `SlavikUserbot` как композиционный корень:** поскольку почти все подсистемы создаются внутри `SlavikUserbot.__init__`, изменение сигнатуры любого менеджера требует синхронной правки `tg_client.py`, `web_panel.py` (если объект идёт в `PanelContext`) и проверяется статическим AST-тестом `tests/test_audit_fixes.py::test_h1_static_ast_signatures`.
- **Общая база `Database`:** одновременно используется Telegram-обработчиками, фоновыми задачами System 2 и HTTP-запросами админки. Долгие транзакции или тяжёлые синхронные запросы в одном месте могут задерживать отклик остальных. Подробнее см. [База данных SQLite, миграции и управление состоянием](../reference/database-and-state.md) и [Технический долг, архитектурные риски и управление развитием](../governance/tech-debt-risks-and-roadmap.md).

---

## Связанные страницы
- [Продукт Slavik Bot: назначение, возможности и сценарии](../product/overview-and-scenarios.md)
- [Жизненный цикл сообщения и хода агента](../mechanisms/telegram-turn-lifecycle.md)
- [LLM-шлюз, Decision-1, Vision и голосовой контур](../mechanisms/llm-models-and-voice.md)
- [Память 3.0, ассоциативный граф и гибридный поиск](../mechanisms/memory-3-and-graph.md)
- [База данных SQLite, миграции и управление состоянием](../reference/database-and-state.md)
- [Технический долг, архитектурные риски и управление развитием](../governance/tech-debt-risks-and-roadmap.md)
