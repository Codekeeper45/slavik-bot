---
type: "Справочник"
title: "Глобальная архитектура и карта подсистем Slavik Bot"
description: "Уровень 2: общая карта 9 подсистем Slavik Bot внутри единого процесса Python — дуэт GPT ↔ GLM (@HuntYourMind+), 54 базовых инструмента + динамические browser и автономный DeepSeek browser_agent над Camofox, бесплатное кольцо веб-поиска, оптимизированная Память 3.0, видео-режиссёр и веб-панель с 35 глобальными настройками."
tags:
  - architecture
  - system-map
  - lifecycle
verified:
  - by: openwiki/0.9.0
    at: 2026-12-31T10:20:35.800Z
sources:
  - id: openwiki-source-fae10794006dd716e2af122e
    resource: repo://slavik_bot/album_batch.py
  - id: openwiki-source-63c4977fd540243b21a63b19
    resource: repo://slavik_bot/art_pipeline.py
  - id: openwiki-source-32cf1170afa2fb5ffe3038a6
    resource: repo://slavik_bot/art_review.py
  - id: openwiki-source-db64028135e4ca703ddf1bc9
    resource: repo://slavik_bot/art_run_stages.py
  - id: openwiki-source-3ea3df107e81086c9d17bbd7
    resource: repo://slavik_bot/art_runner.py
  - id: openwiki-source-33c2f10c4635f473656fa411
    resource: repo://slavik_bot/art_sync.py
  - id: openwiki-source-e7d4af7b634e890f2638c8ed
    resource: repo://slavik_bot/chat_learner.py
  - id: openwiki-source-c4565f3f9c047ed6f5cd77b7
    resource: repo://slavik_bot/clocktower/__init__.py
  - id: openwiki-source-0d397c96fd7841323d21bfac
    resource: repo://slavik_bot/config.py
  - id: openwiki-source-252b243ba5222ff5ca8b8a1c
    resource: repo://slavik_bot/db_core.py
  - id: openwiki-source-4c5e0337e9fe13967cf231e2
    resource: repo://slavik_bot/db_lore.py
  - id: openwiki-source-c11bee1ab9dae3491ec1dfb7
    resource: repo://slavik_bot/db_schema.py
  - id: openwiki-source-2cc2d0c7e0978fbfc81bad3a
    resource: repo://slavik_bot/db.py
  - id: openwiki-source-1064d04439b23cf047f17fd5
    resource: repo://slavik_bot/emotion_engine.py
  - id: openwiki-source-8403c7daf208164e60a83afc
    resource: repo://slavik_bot/games.py
  - id: openwiki-source-b69d73c61ccdd8e4b4d07f38
    resource: repo://slavik_bot/history_sync.py
  - id: openwiki-source-c15e99b82227778eb0da2241
    resource: repo://slavik_bot/knowledge_base.py
  - id: openwiki-source-e1ea0690d48544640a1c53a8
    resource: repo://slavik_bot/llm_chat.py
  - id: openwiki-source-ae7a1d3ab74f6854bb6cb5c3
    resource: repo://slavik_bot/llm_core.py
  - id: openwiki-source-f53ee152d09007072150e327
    resource: repo://slavik_bot/llm_decisions.py
  - id: openwiki-source-0b68bf9afe47fbec950a92df
    resource: repo://slavik_bot/llm.py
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
  - id: openwiki-source-b68b760abb2f61ae01f3e8ae
    resource: repo://slavik_bot/tool_domains/_shared.py
  - id: openwiki-source-82bab34d2edb9d2cd03da419
    resource: repo://slavik_bot/tool_domains/chat_history_digest.py
  - id: openwiki-source-2634c28d2e6587b408b02aaa
    resource: repo://slavik_bot/tool_domains/dispatch.py
  - id: openwiki-source-d2fee580b7705edc07a28094
    resource: repo://slavik_bot/tools.py
  - id: openwiki-source-7650c3e1f2f5c0f16127e1ef
    resource: repo://slavik_bot/turn_gather.py
  - id: openwiki-source-36a5b2ad03575cedd8ee0f08
    resource: repo://slavik_bot/turn_loop.py
  - id: openwiki-source-679a9230afdee75b2ad91a44
    resource: repo://slavik_bot/turn_recall.py
  - id: openwiki-source-d13c129048288b0b1d570c33
    resource: repo://slavik_bot/web_panel.py
generated: { by: "antigravity", at: "2026-12-31T10:20:35.800Z" }
---

# Глобальная архитектура и карта подсистем

Профиль v35 выключен по умолчанию. Включённый профиль связывает фон дня с адресной оценкой эмоций. На ход фиксируется один снимок для режиссёра и консультаций. Только hybrid добавляет короткий эмоциональный ориентир в запрос Terra.

> **Аналогия:** представь Slavik Bot как единый командный пункт внутри одного Python-процесса (`asyncio`). В одном здании сидят оператор связи с Telegram (`SlavikUserbot`), пульт управления для владельца (`FastAPI` + `web_ui.html`), архивариус-аналитик (`MemoryEngine` + `HybridVectorMemory` + `SQLite` + `history_sync`), мастерская инструментов с изолированным браузером Camofox, DeepSeek-разведчиком и Docker-песочницей (`ToolExecutor` + `BrowserAgentManager` + `StreamMoments`), фотостудия с альбомным конвейером (`ArtPipeline` + `TurnAlbum`) и чёрный ящик телеметрии (`telemetry.py`). Все они делят общую память и базу данных без брокеров очередей и микросервисного зоопарка.

---

## Общая карта системы

```mermaid
flowchart TB
    subgraph External["Внешний мир и провайдеры"]
        TG["Telegram MTProto"]
        OG["OpenCode Go (GLM 5.3 Flash, GLM 5.4, DeepSeek v4.1 Flash, Decision-1, Gemini Embedding 2)"]
        CP["Local CliProxy (GPT-6.1 Terra, GPT-6.2 Sol, gpt-image-2.6)"]
        OR["OpenRouter (meta/muse-ember-1.1:free, scaledown/classify-1, STT word_times)"]
        CUS["Произвольный OpenAI-совместимый провайдер (custom/*)"]
        GG["Google GenAI (Gemini Chat / TTS / direct STT)"]
        FA["Fish Audio (s3-pro-free TTS)"]
        TA[("toster.db (RO архив шоу)")]
        WEB["Бесплатное кольцо веб-поиска (Exa / Parallel / Keenable / DDGS) + Pinterest / yt-dlp / LRCLIB"]
        CAMO["Camofox браузер (slavik-browser: 127.0.0.1:9381)"]
        DK["Docker Daemon (Python песочница + Kimo MCP)"]
    end

    subgraph Runtime["Единый asyncio-процесс (slavik_bot/main.py)"]
        MAIN["main.py (запуск, _Server SIGTERM, maintenance_loop)"]
        BOT["SlavikUserbot (tg_client.py, context_enrichment.py, history_sync.py)"]
        SEND["Доставка (burst_sender.py, forum_delivery.py, media_outbox.py)"]
        LLM["LLMClient (llm.py) и общая сессия LLMCore"]
        MEM["Память 3.0 (memory_engine/*, memory.py, vector_memory.py, living_engine.py)"]
        TOOLS["ToolExecutor (tools.py, tool_domains/*, browser.py, browser_agent.py, free_web_search.py, sandbox_repl.py)"]
        VIS["Визуальный контур (ref_engine.py, art_pipeline.py + art_base/art_* слои, art_evidence.py, art_lessons.py, album_batch.py, media_gate.py)"]
        QUOTA["QuotaManager (quotas.py)"]
        OBS["Наблюдаемость и оценка (telemetry.py, flight.py, scenes.py, pricing.py, benchmark_suite.py, shadow_bench/*)"]
        WEBUI["Slavik Control Panel (web_panel.py, providers_health.py, panel/routers/*, web_ui.html, static/panel/*)"]
    end

    subgraph Storage["Локальное хранилище (data/)"]
        DB[("SQLite slavik.db (FTS5, векторы, память, media_sources, телеметрия)")]
        JSONL["JSONL + .gz архивы (slavik_events.jsonl)"]
        VAULT["Медиа-хранилище, browser_files и бэкапы (data/)"]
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
    LLM --> CUS
    LLM --> GG
    LLM --> FA
    TOOLS --> DK
    TOOLS --> CAMO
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
| 1 | **Точка входа и жизненный цикл** | `slavik_bot/main.py`, `slavik_bot/config.py`, `scripts/restart_guard.py` | Собирает единый `asyncio`-процесс: инициализирует телеметрию, SQLite, `LLMClient` (включая `custom_llm_*` из БД), `SlavikUserbot`, `FastAPI/Uvicorn` (подкласс `_Server`, не перебрасывающий `SIGTERM` до `finally`) и `maintenance_loop`. | Создаёт и соединяет все верхнеуровневые объекты; гарантирует штатный `bot.stop()` и сохранение незавершённых артов. | Ошибка в `main.py` или `Settings` ломает старт сервиса и панели, а обход `_Server` обрывает незавершённые ходы при рестарте. |
| 2 | **Telegram-ядро, обогащение и доставка** | `tg_client.py`, `burst_sender.py`, `forum_delivery.py`, `media_outbox.py`, `commands.py`, `context_enrichment.py`, `history_sync.py`, `typos.py`, `harness.py` | Слушает живые чаты через `Telethon`, дозагружает пробелы истории (`history_sync`), доставляет ответы через `AntiBanSender` с сохранением тем форума (`forum_delivery.py`), верификацией доставки и очередью отложенных рендеров `media_outbox.py`. | Вызывает квоты, память, дуэт LLM, инструменты, визуальный контур и телеметрию. | Центральный узел системы; см. [Жизненный цикл хода в Telegram](../mechanisms/telegram-turn-lifecycle.md). |
| 3 | **LLM-шлюз, дуэт GPT ↔ GLM, Video Director и голос** | `llm.py`, `llm_base.py`, `llm_core.py`, [слои клиента](../mechanisms/llm-models-and-voice.md), `style_coach.py`, `video_director.py`, `gemini_tts.py`, `fish_voice.py`, `persona.py`, `prompt_assembler.py` | Маршрутизирует вызовы между OpenCode Go (`glm-5.3-flash`, `glm-5.4`, `deepseek-v4.1-flash`, `gemini-decision-1`, `gemini-embedding-2`), CliProxy (`gpt-6.1-terra`, `gpt-6.2-sol`, `gpt-image-2.6`), OpenRouter (`meta/muse-ember-1.1:free`, `scaledown/classify-1`, STT `word_times`), произвольным `custom/*` провайдером, Google GenAI и Fish Audio. Ведёт стиль Славика (`@HuntYourMind+`) на входе, в `style_consult` и в пост-туловом проходе. | Используется ботом, памятью, браузер-субагентом, визуальным контуром и экзаменами. | Сбой роутинга или KV-кэша ломает ответы и биллинг; см. [Маршрутизация моделей и голос Славика](../mechanisms/llm-models-and-voice.md). |
| 4 | **Память 3.0 и гибридный поиск** | `memory_engine/*`, `memory.py`, `vector_memory.py`, `living_engine.py`, `chat_learner.py` | Хранит долговременные факты, портреты людей, ассоциативный граф, локальный FTS5 и векторные эмбеддинги (`gemini-embedding-2` с гейтом шума `is_worth_msg_embedding`, 30-секундным микро-батчингом и 1-часовым кэшем запросов), поддерживает федерацию между чатами и ночной Сон. | Читается перед каждым ходом (System 1 ≤50 мс) и обновляется в фоне (System 2). | Изменения схемы или `dyn_ctx` влияют на качество всех ответов, KV-кэш и расход API; см. [Память 3.0, граф, «Послевкусие» и визуальная память](../mechanisms/memory-3-and-graph.md). |
| 5 | **Инструменты, бесплатный веб-поиск, Camofox + DeepSeek `browser_agent` и песочница** | `tools.py`, `tool_domains/*` (вкл. `schemas.py`, `dispatch.py`, `web_dispatch.py`, `browser.py`, `browser_agent.py`, `browser_files.py`, `sandbox_bridge.py`, `toster_archive.py`), `free_web_search.py`, `sandbox_repl.py`, `sandbox_worker.py`, `video_director.py`, `stream_moments.py`, `skills_forge.py`, `games.py`, `clocktower/*`, `deploy/browser/*` | Даёт Славику 54 базовых инструмента (бюджет `TOOL_SCHEMAS < 31 100` симв.) + динамически подключаемые `toster_archive`, `browser` (Camofox) и автономный многошаговый `browser_agent` на DeepSeek (синхронный и фоновый режимы с пробуждением в чат), бесплатный веб-поиск без ключей (`free_web_search.py`), видео-режиссёр и Docker-песочницу Python. | Вызывается из цикла `_generate_and_send_reply` через `ToolExecutor`; `BrowserAgentManager` хранит фоновые браузер-задачи и доставляет итог голосом Славика. | Контракты фасада проверяются AST-тестом `test_h1_static_ast_signatures`; см. [Инструменты, браузер-субагент, видео-режиссёр, Docker-песочница и навыки](../mechanisms/tools-sandbox-and-skills.md) и [Чат-игры, ведущий и движок «Башня»](../mechanisms/chat-games-and-clocktower.md). |
| 6 | **Визуальный контур, TurnAlbum и медиа-безопасность** | `ref_engine.py`, `art_pipeline.py` (фасад), `art_base.py`, слои `art_core..art_submit`, `art_run_state.py`, `art_run_stages.py`, `art_evidence.py`, `art_lessons.py`, `art_review.py`, `image_utils.py`, `album_batch.py`, `media_gate.py`, `sticker_pack.py` | Ищет и пиксельно проверяет референсы, ведёт визуальную память концептов (`art_evidence.py`) и опциональные ночные уроки (`art_lessons.py`), генерирует арты по 7 этапам (`art_run_stages.py` + `ArtRun`) с lock стиля/плана и геометрией рук, проверяет хиральность кистей в Visual QA и собирает альбомы через `TurnAlbum`. | Работает с `media_vault`, `LLMClient`, `QuotaManager` и `AntiBanSender`. | По Ст. 6 Конституции генерация артов опирается на фильтры самой модели; см. [Визуальный контур: референсы, арты и безопасность медиа](../mechanisms/visual-refs-art-and-safety.md). |
| 7 | **Квоты, управление активностью и анти-абьюз** | `quotas.py`, `_do_be_quieter` в `tools.py`, кэши в `tg_client.py` | Ограничивает расход сообщений и артов по 5-часовым и суточным окнам (`skip_cooldown` внутри батча артов одного хода при сохранении суточных лимитов), регулирует `context_ai` и гасит флуд. | Проверяется до запуска LLM/арта, редактируется из веб-панели. | Сбой логики квот блокирует чат или снимает лимиты; см. [Квоты, тарифы и защита от флуда](../mechanisms/quotas-and-antiabuse.md). |
| 8 | **Наблюдаемость, Flight/Scenes, Shadow Bench и ИИ-Оценщик** | `telemetry.py`, `flight.py`, `scenes.py`, `pricing.py`, `telemetry_analytics.py`, `benchmark_suite.py`, `shadow_bench/*`, `diagnostics.py`, `scripts/*` | Пишет структурированные события в JSONL и SQLite, прогоняет изолированные теневые ветки и экзамены на копии БД без отправки в Telegram. | Подключена к `LLMClient`, `SlavikUserbot`, `MemoryEngine`, `panel/routers/telemetry.py`. | См. [Наблюдаемость, 6-фазный Waterfall, Экзамен 20/20, Shadow Bench и ИИ-Оценщик](../mechanisms/observability-exams-and-ai-reviewer.md). |
| 9 | **Веб-панель управления и здоровье провайдеров** | `web_panel.py`, `providers_health.py`, `panel/*` (8 роутеров), `web_ui.html`, `static/panel/*` | Единый интерфейс оператора (Embro) поверх Tailscale: все 35 глобальные настройки, по-чатовые квоты/тарифы/режимы, статус Camofox и фоновых задач `browser_agent`, консоль игр, инспектор Памяти 3.0 и виджет здоровья провайдеров (`/api/v2/providers/health`). | Обращается напрямую к `Database`, `SlavikUserbot`, `LLMClient`, `MemoryEngine` и `CliProxy` через `PanelContext`. | Секреты (`cliproxy_management_password`, `custom_llm_api_key`) фильтруются через `SECRET_SETTINGS`; см. [Веб-панель управления и REST API](../reference/web-panel-and-api.md). |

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
    Main->>LLM: restore_decisions_cooldown(db) + configure_custom_provider(...)
    Main->>Bot: SlavikUserbot(settings, db, llm) + set_usage_callback
    Main->>Bot: await bot.start() (Telethon + bootstrap + MemoryEngine schema)
    Main->>Web: create_app(settings, db, llm, bot)
    Main->>Loop: asyncio.create_task(maintenance_loop(bot))
    Note over Loop: Снапшот при старте; каждые 15 мин сжатие истории; каждый час снапшот, prune_old_records() и GC теневых веток
    Main->>Web: await server.serve()
    Note over Main: На остановке (finally): отмена maintenance_loop, bot.stop(), llm.close(), db.close()
```

### Как компоненты соединяются внутри `SlavikUserbot.__init__`

Бот и панель получают один экземпляр `LLMClient`. Его слои используют общий HTTP-клиент из `llm_core.py`. В `SlavikUserbot.__init__` подключаются менеджеры подсистем.

- `LLMClient` получает универсальный коллбэк учёта вызовов `self.llm.set_usage_callback(self._on_llm_usage)` для записи в `model_usage_log`.
- `HybridVectorMemory` инициализируется с `enable_micro_batch=True, batch_delay_sec=30.0` и передаётся в `MemoryEngine`, `MemoryManager` и `ArtPipeline`.
- `MemoryEngine` передаётся в `RefEngine` и `MemoryManager`; `MemeLifecycleTracker` и `OpenLoopCallbackTracker` подключаются для отслеживания жизненного цикла мемов и открытых веток.
- `MediaEgressGate`, `ContextEnrichmentEngine`, `ChatGameManager` (`bind_bot_game_runtime`), `SkillsForge`, `SlavikStickerPackManager`, `StreamMoments`, **`BrowserAgentManager`**, `DiagnosticsMonitor`, `QuotaManager` и `AntiBanSender` связываются с `ArtPipeline`, `CommandHandler`, `SandboxManager`, `LivingEngine` и прокидываются в `ToolContext` каждого хода.
- При создании веб-приложения `create_app()` (`slavik_bot/web_panel.py`) эти же живые инстансы передаются в `PanelContext` (`slavik_bot/panel/deps.py`) и монтируются на `/api/v2/*` через `register_panel_v2()` (`slavik_bot/panel/__init__.py`) — восемь модульных роутеров (`recall`, `participants`, `world`, `graph`, `engine`, `telemetry`, `games`, `games_sim`).

---

## Сохранность контекста и результата в v34.1

Ветка v34.1 меняет передачу данных между подсистемами. Конфигурация конкретного процесса и применение на сервере проверяются отдельно.

| Граница | Проверяемый контракт |
|---|---|
| Telegram и инструменты | Наличие поля `new_text` выбирает правку. Пустая правка не может привести к удалению. Оба действия используют общую проверку прав. Историческая разметка применяется только при совпадении с текущим текстом. |
| Память и поиск | Для разных людей, чатов, чисел и отрицаний сохраняются отдельные факты. Очистка запроса оставляет короткие номера и URL. При задержке гибридного поиска можно использовать готовую лексическую выдачу. После мутации старое чтение не может заново наполнить кэш лора. |
| История и исследования | Дайджест различает объём выборки, успешно обработанные сообщения и уникальные сообщения с видимыми ссылками в результате. Оборванная выжимка помечается частичной. Автоматическое изучение термина допускает общий охват только при явном `is_universal_knowledge=true`. |
| Изображения | Если исходник №1 недоступен, правка прекращается. Для остальных загруженных картинок сохраняются номера слотов. Полный заказ включает слова пользователя и текущую версию поручения. Если рецензент недоступен, конвейер передаёт готовое изображение дальше без перерисовки. Факт доставки проверяется отдельно. |
| Модели и диагностика | Без подходящего префикса провайдера для `gemini-*` клиент выбирает официальный ключ Google. Массовое чтение `chat_digest` и `chat_scan` исключает Terra даже из основной позиции. Пауза ScaleDown при HTTP 402 восстанавливается из настроек. Сбой помощника и доставка уведомления учитываются отдельно. |

Проверки описаны в [справочнике оператора](../reference/config-deployment-and-tests.md). Реализация и перечень граничных случаев собраны в `tests/test_v341_astra_fixes.py`.

## Подтверждённые факты, гипотезы и рекомендации

### Подтверждённые архитектурные решения (обоснованы кодом и `PRODUCT.md`)
1. **Единый процесс + локальный SQLite (`data/slavik.db`):** в `main.py` и `db.py` (тонкий 46-строчный фасад `Database` поверх `db_schema.py`, `db_base.py` и 16 плоских наследуемых слоёв `db_core..db_vectors`, строго без пакета `db/`) бот, панель, полнотекстовый поиск FTS5, векторный индекс, индекс `StreamMoments` и вся телеметрия работают на одном локальном файле SQLite без Redis, Postgres и внешних очередей. Запись сериализуется через `asyncio.Lock` (`_write_lock`, `_vec_lock`).
2. **Zero-bundler фронтенд для ARM64 (`Kubik`):** согласно `PRODUCT.md`, веб-панель состоит из `web_ui.html`, CSS-слоя `slavik_bot/static/panel/base.css` + `panel.css` и нативных ES-модулей в `slavik_bot/static/panel/`, без Node/Webpack-сборки на сервере.
3. **Fail-closed защита веб-панели:** пустой `WEB_PANEL_TOKEN` полностью блокирует API (`401`), браузерная сессия хранит серверный отзываемый токен, `SECRET_SETTINGS` не отдаёт наружу ключи/пароли, `verify_same_origin()` в `panel/deps.py` отклоняет мутирующие cookie-запросы без валидного `Origin`/`Referer`.
4. **Независимая живучесть и graceful SIGTERM при остановке:** подкласс `_Server(uvicorn.Server)` в `slavik_bot/main.py` перехватывает `SIGINT`/`SIGTERM` без повторного переброса, поэтому блок `finally` гарантированно отменяет `maintenance_loop`, вызывает `bot.stop()`, `llm.close()` и `db.close()`. Перед рестартом на Kubik запускается `scripts/restart_guard.py`.
5. **Очистка, снапшоты и GC по расписанию:** `maintenance_loop` в `slavik_bot/main.py` снимает начальный снапшот и чистит просроченные теневые ветки при старте, каждые 15 минут сжимает историю активных чатов, а каждый час записывает снапшот, вызывает `db.prune_old_records()` и `gc_expired_shadow_branches`.
6. **Конституция разработки (`AGENTS.md`):** закрепляет 10 статей свободы агента, анти-костыльный закон, проверку фактов, права памяти и обязательную проверку по реальному результату.

### Наблюдения и последствия изменений на стыках
- **Общий объект `SlavikUserbot` как композиционный корень:** изменение сигнатуры любого менеджера требует синхронной правки `tg_client.py` / `web_panel.py` и проверяется AST-тестом `tests/test_audit_fixes.py::test_h1_static_ast_signatures`.
- **Общая база `Database`:** одновременно обслуживает Telegram-обработчики, `history_sync`, `StreamMoments`, фоновые задачи System 2 и HTTP-запросы админки; все записи защищены `db._write_lock`, а бэкапы выполняются через `asyncio.to_thread()`. Подробнее см. [База данных SQLite и управление состоянием](../reference/database-and-state.md) и [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md).

---

## Связанные страницы
- [Быстрый старт и карта документации Slavik Bot](../quickstart.md)
- [Обзор продукта и пользовательские сценарии](../product/overview-and-scenarios.md)
- [Жизненный цикл хода в Telegram](../mechanisms/telegram-turn-lifecycle.md)
- [Маршрутизация моделей и голос Славика](../mechanisms/llm-models-and-voice.md)
- [Инструменты, браузер-субагент, видео-режиссёр, Docker-песочница и навыки](../mechanisms/tools-sandbox-and-skills.md)
- [Веб-панель управления и REST API](../reference/web-panel-and-api.md)
- [База данных SQLite и управление состоянием](../reference/database-and-state.md)
- [Технический долг, архитектурные риски и дорожная карта](../governance/tech-debt-risks-and-roadmap.md)
